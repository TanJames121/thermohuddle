"""Safe Google Drive / rclone transport and local fake backend for ThermoHuddle archiving.

Guarantees:
- Never uses shell=True or shell interpolation; all subprocess calls use explicit argv + timeouts.
- Never uses destructive rclone sync or move.
- Originals are uploaded with `copy --immutable` and verified via exact unique remote path,
  byte size, and MD5 checksum (plus local SHA-256 tracking).
- Only explicitly mutable generated report files (CSV inventories, daily summaries) may update
  in place via `upload_report`.
- Path traversal and symlinks are strictly rejected.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional, Sequence, Tuple

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_TIMEOUT_S = 120.0
MAX_INBOX_BYTES = 256 * 1024


class ArchiveTransportError(RuntimeError):
    """Raised on network, rclone, quota, or verification failures."""

    def __init__(self, message: str, *, code: str = "transport_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RemoteEntry:
    path: str
    name: str
    size: int
    md5: Optional[str]
    is_dir: bool = False
    mod_time: Optional[str] = None


def validate_safe_id(value: str, label: str = "identifier") -> str:
    if not isinstance(value, str) or not SAFE_ID_RE.match(value):
        raise ValueError(f"invalid {label}: must match {SAFE_ID_RE.pattern}")
    return value


def safe_rel_posix(rel: str) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError("empty relative path")
    cleaned = rel.replace("\\", "/").strip("/")
    parts = PurePosixPath(cleaned).parts
    if not parts:
        raise ValueError("empty relative path")
    for part in parts:
        if part in ("", ".", "..") or ":" in part or "\x00" in part:
            raise ValueError(f"unsafe relative path: {rel!r}")
    return "/".join(parts)


def reject_symlink_chain(path: Path, root: Path) -> Path:
    """Verify `path` stays inside `root` and contains no symlinks from root downwards."""
    root_res = root.expanduser().resolve(strict=False)
    candidate = path.expanduser()
    if candidate.is_symlink():
        raise ValueError(f"symlink rejected: {candidate}")
    try:
        rel = candidate.resolve(strict=False).relative_to(root_res)
    except ValueError as exc:
        raise ValueError(f"path escapes trusted root {root_res}: {candidate}") from exc
    cur = root_res
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink rejected in path: {cur}")
    return root_res / rel


def file_digests(path: Path, chunk_size: int = 1024 * 1024) -> Tuple[int, str, str]:
    """Return (size_bytes, sha256_hex, md5_hex) for a regular non-symlink file."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular file: {path}")
    sha = hashlib.sha256()
    md5 = hashlib.md5()
    total = 0
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            total += len(buf)
            sha.update(buf)
            md5.update(buf)
    return total, sha.hexdigest(), md5.hexdigest()


def sha256_file(path: Path) -> str:
    return file_digests(path)[1]


def md5_file(path: Path) -> str:
    return file_digests(path)[2]


class DriveBackend:
    """Abstract transport for ThermoHuddle research archive."""

    def check_connection(self) -> Dict[str, object]:
        raise NotImplementedError

    def ensure_dir(self, remote_rel: str) -> None:
        raise NotImplementedError

    def upload_immutable(self, local_path: Path, remote_rel: str) -> None:
        """Copy an immutable original/bundle/timelapse file without overwriting existing remote data."""
        raise NotImplementedError

    def upload_report(self, local_path: Path, remote_rel: str) -> None:
        """Upload an explicitly mutable generated report (CSV inventory / daily JSON summary)."""
        raise NotImplementedError

    def list_dir(self, remote_rel: str, *, include_hashes: bool = True) -> List[RemoteEntry]:
        raise NotImplementedError

    def verify_remote_file(self, remote_rel: str, expected_size: int, expected_md5: str) -> RemoteEntry:
        """Verify exact unique remote file exists with matching byte size and MD5 hash."""
        rel = safe_rel_posix(remote_rel)
        p = PurePosixPath(rel)
        parent = "" if str(p.parent) == "." else str(p.parent)
        target_name = p.name
        entries = self.list_dir(parent, include_hashes=True)
        matches = [e for e in entries if not e.is_dir and e.name == target_name]
        if len(matches) == 0:
            raise ArchiveTransportError(f"remote file missing: {rel}", code="remote_missing")
        if len(matches) > 1:
            raise ArchiveTransportError(
                f"duplicate remote files detected ({len(matches)}) for {rel}",
                code="duplicate_remote",
            )
        entry = matches[0]
        if entry.size != expected_size:
            raise ArchiveTransportError(
                f"remote size mismatch for {rel}: expected {expected_size}, got {entry.size}",
                code="size_mismatch",
            )
        if not entry.md5 or entry.md5.lower() != expected_md5.lower():
            raise ArchiveTransportError(
                f"remote MD5 mismatch for {rel}: expected {expected_md5}, got {entry.md5}",
                code="hash_mismatch",
            )
        return entry

    def download_file(self, remote_rel: str, local_dest: Path, *, max_bytes: int = MAX_INBOX_BYTES) -> Tuple[int, str, str]:
        raise NotImplementedError

    def about(self) -> Optional[Dict[str, Optional[int]]]:
        return None


class RcloneDriveBackend(DriveBackend):
    """Production rclone transport using explicit argv arrays and timeouts."""

    def __init__(
        self,
        remote_root: str,
        *,
        rclone_bin: str = "rclone",
        config_path: Optional[Path] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        runner=subprocess.run,
    ) -> None:
        if not isinstance(remote_root, str) or ":" not in remote_root:
            raise ValueError("remote_root must be an rclone remote specification like 'gdrive:ThermoHuddle'")
        if any(ch in remote_root for ch in ("\n", "\r", "\x00")):
            raise ValueError("invalid characters in remote_root")
        self.remote_root = remote_root.rstrip("/")
        self.rclone_bin = rclone_bin
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.timeout_s = float(timeout_s)
        self._runner = runner

    def _remote_target(self, remote_rel: str) -> str:
        if not remote_rel:
            return self.remote_root
        rel = safe_rel_posix(remote_rel)
        if self.remote_root.endswith(":"):
            return f"{self.remote_root}{rel}"
        return f"{self.remote_root}/{rel}"

    def _base_cmd(self) -> List[str]:
        cmd = [self.rclone_bin]
        if self.config_path is not None:
            cmd.extend(["--config", str(self.config_path)])
        return cmd

    def _run(self, args: Sequence[str], *, timeout_s: Optional[float] = None) -> subprocess.CompletedProcess:
        cmd = self._base_cmd() + list(args)
        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s or self.timeout_s,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ArchiveTransportError(f"rclone binary not found: {self.rclone_bin}", code="rclone_missing") from exc
        except subprocess.TimeoutExpired as exc:
            raise ArchiveTransportError(f"rclone timed out: {' '.join(args[:2])}", code="timeout") from exc
        except OSError as exc:
            raise ArchiveTransportError(f"rclone execution failed: {exc}", code="os_error") from exc

        if proc.returncode != 0:
            err_text = (proc.stderr or proc.stdout or "").strip()
            low = err_text.lower()
            if "quota" in low or "storagequotaexceeded" in low or "insufficient storage" in low:
                raise ArchiveTransportError(f"Google Drive quota exceeded: {err_text[:240]}", code="quota_exceeded")
            if "not found" in low or "directory not found" in low or "object not found" in low:
                raise ArchiveTransportError(err_text[:240] or "remote path not found", code="remote_missing")
            if "offline" in low or "no such host" in low or "network is unreachable" in low or "dial tcp" in low:
                raise ArchiveTransportError(f"network unreachable: {err_text[:240]}", code="offline")
            raise ArchiveTransportError(
                f"rclone exit {proc.returncode}: {err_text[:240]}",
                code="rclone_error",
            )
        return proc

    def check_connection(self) -> Dict[str, object]:
        proc = self._run(["version"], timeout_s=15.0)
        first_line = (proc.stdout or "").splitlines()[0] if proc.stdout else "rclone"
        info = self.about()
        return {"ok": True, "version": first_line, "about": info}

    def about(self) -> Optional[Dict[str, Optional[int]]]:
        remote_name = self.remote_root.split(":", 1)[0] + ":"
        try:
            proc = self._run(["about", remote_name, "--json"], timeout_s=30.0)
            data = json.loads(proc.stdout or "{}")
            return {
                "total": data.get("total"),
                "used": data.get("used"),
                "free": data.get("free"),
                "trashed": data.get("trashed"),
            }
        except (ArchiveTransportError, json.JSONDecodeError):
            return None

    def ensure_dir(self, remote_rel: str) -> None:
        target = self._remote_target(remote_rel)
        self._run(["mkdir", target], timeout_s=30.0)

    def upload_immutable(self, local_path: Path, remote_rel: str) -> None:
        if local_path.is_symlink() or not local_path.is_file():
            raise ValueError(f"cannot upload non-regular file: {local_path}")
        rel = safe_rel_posix(remote_rel)
        p = PurePosixPath(rel)
        parent = "" if str(p.parent) == "." else str(p.parent)
        target_name = p.name
        # Copy via --immutable to prevent overwriting existing originals.
        # When local filename matches target_name we can use `copy --immutable` directly;
        # otherwise use `copyto --immutable` to rename cleanly on remote without mutating local file.
        if local_path.name == target_name:
            dest_dir = self._remote_target(parent)
            self._run(
                ["copy", "--immutable", "--no-traverse", str(local_path), dest_dir],
                timeout_s=self.timeout_s,
            )
        else:
            dest_file = self._remote_target(rel)
            self._run(
                ["copyto", "--immutable", str(local_path), dest_file],
                timeout_s=self.timeout_s,
            )

    def upload_report(self, local_path: Path, remote_rel: str) -> None:
        if local_path.is_symlink() or not local_path.is_file():
            raise ValueError(f"cannot upload non-regular report: {local_path}")
        dest_file = self._remote_target(remote_rel)
        self._run(["copyto", str(local_path), dest_file], timeout_s=self.timeout_s)

    def list_dir(self, remote_rel: str, *, include_hashes: bool = True) -> List[RemoteEntry]:
        target = self._remote_target(remote_rel)
        args = ["lsjson", "--no-mimetype"]
        if include_hashes:
            args.extend(["--hash", "--hash-type", "MD5"])
        args.append(target)
        try:
            proc = self._run(args, timeout_s=60.0)
        except ArchiveTransportError as exc:
            if exc.code == "remote_missing":
                return []
            raise
        try:
            raw = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise ArchiveTransportError(f"invalid lsjson output: {exc}", code="parse_error") from exc
        entries: List[RemoteEntry] = []
        prefix = safe_rel_posix(remote_rel) if remote_rel else ""
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("Name") or "")
            hashes = item.get("Hashes") or {}
            md5 = hashes.get("md5") or hashes.get("MD5")
            rel_path = f"{prefix}/{name}" if prefix else name
            entries.append(
                RemoteEntry(
                    path=rel_path,
                    name=name,
                    size=int(item.get("Size", 0) or 0),
                    md5=str(md5).lower() if md5 else None,
                    is_dir=bool(item.get("IsDir", False)),
                    mod_time=item.get("ModTime"),
                )
            )
        return entries

    def download_file(
        self,
        remote_rel: str,
        local_dest: Path,
        *,
        max_bytes: int = MAX_INBOX_BYTES,
    ) -> Tuple[int, str, str]:
        rel = safe_rel_posix(remote_rel)
        p = PurePosixPath(rel)
        parent = "" if str(p.parent) == "." else str(p.parent)
        entries = [e for e in self.list_dir(parent, include_hashes=True) if not e.is_dir and e.name == p.name]
        if len(entries) == 0:
            raise ArchiveTransportError(f"remote file missing: {rel}", code="remote_missing")
        if len(entries) > 1:
            raise ArchiveTransportError(f"duplicate remote file: {rel}", code="duplicate_remote")
        meta = entries[0]
        if meta.size <= 0 or meta.size > max_bytes:
            raise ArchiveTransportError(
                f"remote file size {meta.size} outside allowed bounds (1..{max_bytes})",
                code="size_bounds",
            )
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".dl_", dir=str(local_dest.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            self._run(["copyto", self._remote_target(rel), str(tmp_path)], timeout_s=60.0)
            size, sha, md5 = file_digests(tmp_path)
            if size != meta.size:
                raise ArchiveTransportError(
                    f"downloaded size mismatch: expected {meta.size}, got {size}",
                    code="size_mismatch",
                )
            if meta.md5 and md5.lower() != meta.md5.lower():
                raise ArchiveTransportError(
                    f"downloaded MD5 mismatch: expected {meta.md5}, got {md5}",
                    code="hash_mismatch",
                )
            os.replace(tmp_path, local_dest)
            return size, sha, md5
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)


class LocalFakeDriveBackend(DriveBackend):
    """Filesystem-backed Drive simulator for offline tests and local rehearsals."""

    def __init__(
        self,
        root_dir: Path,
        *,
        quota_bytes: Optional[int] = None,
    ) -> None:
        self.root = Path(root_dir).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.quota_bytes = quota_bytes
        self.offline = False
        self.corrupt_next_upload = False
        self.duplicate_paths: set[str] = set()
        self.upload_calls: List[str] = []

    def _check_online(self) -> None:
        if self.offline:
            raise ArchiveTransportError("simulated offline network", code="offline")

    def _used_bytes(self) -> int:
        total = 0
        for p in self.root.rglob("*"):
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        return total

    def _dest(self, remote_rel: str) -> Path:
        if not remote_rel:
            return self.root
        rel = safe_rel_posix(remote_rel)
        target = self.root / Path(*rel.split("/"))
        reject_symlink_chain(target, self.root)
        return target

    def check_connection(self) -> Dict[str, object]:
        self._check_online()
        return {"ok": True, "version": "fake-drive-1.0", "about": self.about()}

    def about(self) -> Optional[Dict[str, Optional[int]]]:
        if self.offline:
            return None
        used = self._used_bytes()
        total = self.quota_bytes if self.quota_bytes is not None else 400 * 1024 * 1024 * 1024
        free = max(0, total - used)
        return {"total": total, "used": used, "free": free, "trashed": 0}

    def ensure_dir(self, remote_rel: str) -> None:
        self._check_online()
        self._dest(remote_rel).mkdir(parents=True, exist_ok=True)

    def upload_immutable(self, local_path: Path, remote_rel: str) -> None:
        self._check_online()
        if local_path.is_symlink() or not local_path.is_file():
            raise ValueError(f"cannot upload non-regular file: {local_path}")
        rel = safe_rel_posix(remote_rel)
        dest = self._dest(rel)
        size = local_path.stat().st_size
        if self.quota_bytes is not None and (self._used_bytes() + size) > self.quota_bytes:
            raise ArchiveTransportError("simulated Drive quota exceeded", code="quota_exceeded")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            # --immutable: if identical bytes already exist, succeed idempotently; if different, refuse overwrite
            if file_digests(dest) == file_digests(local_path):
                self.upload_calls.append(rel)
                return
            raise ArchiveTransportError(f"immutable remote file already exists with different bytes: {rel}", code="immutable_conflict")
        data = local_path.read_bytes()
        if self.corrupt_next_upload:
            self.corrupt_next_upload = False
            data = data[:-1] + bytes([(data[-1] ^ 0xFF)]) if data else b"X"
        fd, tmp = tempfile.mkstemp(prefix=".up_", dir=str(dest.parent))
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            tmp_path.write_bytes(data)
            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        self.upload_calls.append(rel)

    def upload_report(self, local_path: Path, remote_rel: str) -> None:
        self._check_online()
        if local_path.is_symlink() or not local_path.is_file():
            raise ValueError(f"cannot upload non-regular report: {local_path}")
        rel = safe_rel_posix(remote_rel)
        dest = self._dest(rel)
        size = local_path.stat().st_size
        if self.quota_bytes is not None and (self._used_bytes() + size) > self.quota_bytes:
            raise ArchiveTransportError("simulated Drive quota exceeded", code="quota_exceeded")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".rep_", dir=str(dest.parent))
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            shutil.copy2(local_path, tmp_path)
            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        self.upload_calls.append(rel)

    def list_dir(self, remote_rel: str, *, include_hashes: bool = True) -> List[RemoteEntry]:
        self._check_online()
        target = self._dest(remote_rel)
        if not target.exists() or not target.is_dir():
            return []
        prefix = safe_rel_posix(remote_rel) if remote_rel else ""
        entries: List[RemoteEntry] = []
        for child in sorted(target.iterdir(), key=lambda p: p.name):
            if child.name.startswith("."):
                continue
            rel_path = f"{prefix}/{child.name}" if prefix else child.name
            if child.is_dir():
                entries.append(RemoteEntry(path=rel_path, name=child.name, size=0, md5=None, is_dir=True))
            elif child.is_file() and not child.is_symlink():
                size, _sha, md5 = file_digests(child)
                entry = RemoteEntry(
                    path=rel_path,
                    name=child.name,
                    size=size,
                    md5=md5 if include_hashes else None,
                    is_dir=False,
                )
                entries.append(entry)
                if rel_path in self.duplicate_paths:
                    entries.append(entry)
        return entries

    def download_file(
        self,
        remote_rel: str,
        local_dest: Path,
        *,
        max_bytes: int = MAX_INBOX_BYTES,
    ) -> Tuple[int, str, str]:
        self._check_online()
        rel = safe_rel_posix(remote_rel)
        if rel in self.duplicate_paths:
            raise ArchiveTransportError(f"duplicate remote file: {rel}", code="duplicate_remote")
        src = self._dest(rel)
        if not src.is_file():
            raise ArchiveTransportError(f"remote file missing: {rel}", code="remote_missing")
        size, sha, md5 = file_digests(src)
        if size <= 0 or size > max_bytes:
            raise ArchiveTransportError(f"remote file size {size} outside allowed bounds", code="size_bounds")
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".dl_", dir=str(local_dest.parent))
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            shutil.copy2(src, tmp_path)
            os.replace(tmp_path, local_dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return size, sha, md5
