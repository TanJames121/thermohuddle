"""ThermoHuddle 40-day Research Archive, Verified Drive Backup, Timelapse & Inbox Orchestrator.

Pure stdlib (+ optional Pillow/FFmpeg for timelapses). Completely isolated from
the deterministic thermal control loop (`th-sensord` / `th-brain`).
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import zipfile

PIPELINE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PIPELINE_DIR.parent
TOOLS_DIR = REPO_ROOT / "tools"
for _p in (PIPELINE_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import archive_drive as drv
import archive_video as vid
import calibration_config as cc

DEFAULT_ARCHIVE_DIR = Path.home() / "th-archive"
DEFAULT_BUNDLE_DIR = Path.home() / "th-cal" / "cycle1-bundle"
PHT_OFFSET_HOURS = 8
SECONDS_PER_DAY = 86400.0
DEFAULT_DAYS_PER_CYCLE = 10
DEFAULT_RETENTION_HOURS = 72.0
DEFAULT_MIN_FREE_GB = 4.0
DEFAULT_MEDIA_GRACE_S = 5.0
EXPECTED_PHOTOS_PER_FULL_DAY = 1440
SENSOR_MATCH_WINDOW_S = 90.0
VISION_MATCH_WINDOW_S = 15.0
STATUS_SCHEMA = "thermohuddle.archive.status.v1"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("empty timestamp")
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp must include timezone: {value!r}")
    return dt.astimezone(timezone.utc)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def atomic_write_json(path: Path, obj: Any) -> None:
    payload = (json.dumps(obj, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload)


def _cycle_folder_name(cycle: int) -> str:
    return "C01_Calibration" if cycle == 1 else f"C{cycle:02d}_Validation"


def _day_folder_name(day: int, date_pht: str) -> str:
    return f"D{day:02d}_{date_pht}"


def _pht_stamp(dt_utc: datetime, tz_offset_hours: int = PHT_OFFSET_HOURS) -> Tuple[str, str, str]:
    tz = timezone(timedelta(hours=tz_offset_hours))
    local_dt = dt_utc.astimezone(tz)
    return (
        local_dt.strftime("%Y%m%d"),
        local_dt.strftime("%H%M%S"),
        f"{local_dt.microsecond:06d}",
    )


def default_config_template(study_id: str = "ThermoHuddle_Thesis_2027") -> Dict[str, Any]:
    drv.validate_safe_id(study_id, "study_id")
    return {
        "schema": "thermohuddle.archive.config.v1",
        "study_id": study_id,
        "remote_root": "",
        "rclone_bin": "rclone",
        "rclone_config": None,
        "tz_offset_hours": PHT_OFFSET_HOURS,
        "days_per_cycle": DEFAULT_DAYS_PER_CYCLE,
        "retention_hours": DEFAULT_RETENTION_HOURS,
        "cleanup_enabled": False,
        "second_backup_root": None,
        "min_free_gb": DEFAULT_MIN_FREE_GB,
        "media_grace_s": DEFAULT_MEDIA_GRACE_S,
        "state_dir": str(cc.DEFAULT_STATE_DIR),
        "bundle_out_dir": str(DEFAULT_BUNDLE_DIR),
        "timelapse": {
            "enabled": True,
            "fps": vid.DEFAULT_FPS,
            "width": vid.DEFAULT_WIDTH,
            "height": vid.DEFAULT_HEIGHT,
            "threads": vid.DEFAULT_THREADS,
            "condensed_stride": 5,
            "ffmpeg_bin": None,
        },
        "practice": {
            "enabled": False,
            "src_dir": str(Path.home() / "th-practice"),
        },
        "cycles": {
            str(c): {
                "enabled": False,
                "src_dir": str(Path.home() / "th-cal" / f"cycle{c}"),
                "started_utc": None,
                "days": DEFAULT_DAYS_PER_CYCLE,
            }
            for c in (1, 2, 3, 4)
        },
    }


def _iter_rotated_stream_files(src: Path, stream: str) -> List[Path]:
    prefix = f"{stream}.jsonl"
    backups: List[Tuple[int, Path]] = []
    if not src.exists():
        return []
    for p in src.iterdir():
        if p.is_symlink() or not p.is_file():
            continue
        if p.name.startswith(prefix + "."):
            suffix = p.name[len(prefix) + 1 :]
            if suffix.isdigit():
                backups.append((int(suffix), p))
    backups.sort(key=lambda item: item[0], reverse=True)
    ordered = [p for _, p in backups]
    current = src / prefix
    if current.is_file() and not current.is_symlink():
        ordered.append(current)
    return ordered


def _file_identity(path: Path) -> Tuple[str, str]:
    st = path.stat()
    with path.open("rb") as f:
        first_line = f.readline(65536)
    first_hash = hashlib.sha256(first_line).hexdigest()[:24] if first_line else "empty"
    return f"{st.st_dev}:{st.st_ino}:{first_hash}", first_hash


def _default_same_device(path_a: Path, path_b: Path) -> bool:
    return path_a.stat().st_dev == path_b.stat().st_dev


class ResearchArchive:
    """Persistent, crash-safe archive, Drive sync, timelapse, bundle & inbox manager."""

    def __init__(
        self,
        archive_dir: Path = DEFAULT_ARCHIVE_DIR,
        *,
        config: Optional[Dict[str, Any]] = None,
        backend: Optional[drv.DriveBackend] = None,
        now_fn: Callable[[], datetime] = utc_now,
        same_device_fn: Callable[[Path, Path], bool] = _default_same_device,
    ) -> None:
        self.archive_dir = Path(archive_dir).expanduser().resolve()
        self.archive_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config_path = self.archive_dir / "archive_config.json"
        self.db_path = self.archive_dir / "archive.sqlite3"
        self.lock_path = self.archive_dir / "archive.lock"
        self.status_path = self.archive_dir / "status.json"
        self.chunks_dir = self.archive_dir / "chunks"
        self.derived_dir = self.archive_dir / "derived"
        self.reports_dir = self.archive_dir / "reports"
        self.timelapses_dir = self.archive_dir / "timelapses"
        self.inbox_dir = self.archive_dir / "inbox"
        for d in (self.chunks_dir, self.derived_dir, self.reports_dir, self.timelapses_dir, self.inbox_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._now_fn = now_fn
        self._same_device_fn = same_device_fn

        if config is not None:
            self.config = config
            atomic_write_json(self.config_path, self.config)
        elif self.config_path.is_file():
            self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        else:
            self.config = default_config_template()
            atomic_write_json(self.config_path, self.config)

        self.study_id = drv.validate_safe_id(str(self.config.get("study_id") or "ThermoHuddle_Thesis_2027"), "study_id")
        self.tz_offset_hours = int(self.config.get("tz_offset_hours", PHT_OFFSET_HOURS))
        self.days_per_cycle = int(self.config.get("days_per_cycle", DEFAULT_DAYS_PER_CYCLE))
        self.retention_hours = float(self.config.get("retention_hours", DEFAULT_RETENTION_HOURS))
        self.cleanup_enabled = bool(self.config.get("cleanup_enabled", False))
        self.min_free_gb = float(self.config.get("min_free_gb", DEFAULT_MIN_FREE_GB))
        self.media_grace_s = float(self.config.get("media_grace_s", DEFAULT_MEDIA_GRACE_S))

        self.backend = backend if backend is not None else self._build_backend_from_config()
        self._init_db()

    def _build_backend_from_config(self) -> Optional[drv.DriveBackend]:
        remote_root = str(self.config.get("remote_root") or "").strip()
        if not remote_root:
            return None
        if remote_root.startswith("local:"):
            local_dir = Path(remote_root[len("local:") :]).expanduser()
            return drv.LocalFakeDriveBackend(local_dir)
        cfg_path = self.config.get("rclone_config")
        return drv.RcloneDriveBackend(
            remote_root,
            rclone_bin=str(self.config.get("rclone_bin") or "rclone"),
            config_path=Path(cfg_path) if cfg_path else None,
        )

    @contextmanager
    def _exclusive_lock(self):
        fd = None
        for _ in range(40):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                break
            except FileExistsError:
                # Reap stale lock older than 30 minutes
                try:
                    if time.time() - self.lock_path.stat().st_mtime > 1800:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                time.sleep(0.05)
        if fd is None:
            raise RuntimeError(f"could not acquire archive lock: {self.lock_path}")
        try:
            yield
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            self.lock_path.unlink(missing_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stream_cursors (
                    cycle INTEGER NOT NULL,
                    stream TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    first_line_hash TEXT NOT NULL,
                    updated_utc TEXT NOT NULL,
                    PRIMARY KEY (cycle, stream, file_id)
                );

                CREATE TABLE IF NOT EXISTS archive_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    local_path TEXT NOT NULL,
                    source_root TEXT NOT NULL,
                    rel_source TEXT NOT NULL,
                    archive_rel TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL,
                    cycle INTEGER,
                    day INTEGER,
                    capture_utc TEXT,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    md5 TEXT NOT NULL,
                    is_original INTEGER NOT NULL DEFAULT 0,
                    mutable INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    remote_verified_utc TEXT,
                    remote_md5 TEXT,
                    remote_size INTEGER,
                    second_backup_verified_utc TEXT,
                    second_backup_path TEXT,
                    local_deleted_utc TEXT,
                    last_error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    updated_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_items_status ON archive_items(status);
                CREATE INDEX IF NOT EXISTS idx_items_cycle_day ON archive_items(cycle, day, category);

                CREATE TABLE IF NOT EXISTS day_stats (
                    cycle INTEGER NOT NULL,
                    day INTEGER NOT NULL,
                    date_pht TEXT NOT NULL,
                    vision_records INTEGER NOT NULL DEFAULT 0,
                    audio_records INTEGER NOT NULL DEFAULT 0,
                    sensor_records INTEGER NOT NULL DEFAULT 0,
                    photos_count INTEGER NOT NULL DEFAULT 0,
                    audio_files_count INTEGER NOT NULL DEFAULT 0,
                    missing_photo_gaps INTEGER NOT NULL DEFAULT 0,
                    max_gap_s REAL NOT NULL DEFAULT 0,
                    timelapse_status TEXT NOT NULL DEFAULT 'pending',
                    timelapse_sources_digest TEXT,
                    timelapse_local_path TEXT,
                    timelapse_frames INTEGER DEFAULT 0,
                    updated_utc TEXT NOT NULL,
                    PRIMARY KEY (cycle, day)
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_utc TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    code TEXT NOT NULL,
                    cycle INTEGER,
                    day INTEGER,
                    message TEXT NOT NULL,
                    resolved_utc TEXT
                );

                CREATE TABLE IF NOT EXISTS bundle_state (
                    cycle INTEGER PRIMARY KEY,
                    bundle_dir TEXT NOT NULL,
                    batch_sha256 TEXT NOT NULL,
                    zip_path TEXT,
                    zip_sha256 TEXT,
                    remote_zip_rel TEXT,
                    verified_utc TEXT,
                    review_released_utc TEXT,
                    released_by TEXT,
                    release_batch_sha256 TEXT
                );

                CREATE TABLE IF NOT EXISTS inbox_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    remote_rel TEXT,
                    remote_name TEXT,
                    staged_path TEXT,
                    sha256 TEXT,
                    size_bytes INTEGER,
                    remote_md5 TEXT,
                    staged_utc TEXT,
                    status TEXT NOT NULL,
                    error TEXT,
                    config_summary_json TEXT
                );

                CREATE TABLE IF NOT EXISTS cleanup_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_utc TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    archive_rel TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    second_backup_path TEXT,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """
            )

    def _remote_prefix(self, *parts: str) -> str:
        joined = "/".join([self.study_id] + [p.strip("/") for p in parts if p and p.strip("/")])
        return drv.safe_rel_posix(joined)

    def _record_alert(
        self,
        conn: sqlite3.Connection,
        *,
        severity: str,
        code: str,
        message: str,
        cycle: Optional[int] = None,
        day: Optional[int] = None,
    ) -> None:
        existing = conn.execute(
            "SELECT id FROM alerts WHERE code=? AND COALESCE(cycle,-1)=COALESCE(?,-1) "
            "AND COALESCE(day,-1)=COALESCE(?,-1) AND message=? AND resolved_utc IS NULL",
            (code, cycle, day, message),
        ).fetchone()
        if existing:
            return
        conn.execute(
            "INSERT INTO alerts(created_utc, severity, code, cycle, day, message) VALUES (?,?,?,?,?,?)",
            (self._now_fn().isoformat(), severity, code, cycle, day, message),
        )

    def _resolve_alert_code(self, conn: sqlite3.Connection, code: str, cycle: Optional[int] = None) -> None:
        now_iso = self._now_fn().isoformat()
        if cycle is None:
            conn.execute(
                "UPDATE alerts SET resolved_utc=? WHERE code=? AND resolved_utc IS NULL",
                (now_iso, code),
            )
        else:
            conn.execute(
                "UPDATE alerts SET resolved_utc=? WHERE code=? AND cycle=? AND resolved_utc IS NULL",
                (now_iso, code, cycle),
            )

    def _compute_day(self, capture_dt: datetime, started_dt: datetime, max_days: int) -> Tuple[Optional[int], Optional[str]]:
        elapsed = (capture_dt - started_dt).total_seconds()
        if elapsed < 0 or elapsed >= max_days * SECONDS_PER_DAY:
            return None, None
        day = int(elapsed // SECONDS_PER_DAY) + 1
        day_start = started_dt + timedelta(days=day - 1)
        date_pht = day_start.astimezone(timezone(timedelta(hours=self.tz_offset_hours))).strftime("%Y-%m-%d")
        return day, date_pht

    def _queue_item(
        self,
        conn: sqlite3.Connection,
        *,
        local_path: Path,
        source_root: Path,
        rel_source: str,
        archive_rel: str,
        category: str,
        cycle: Optional[int],
        day: Optional[int],
        capture_utc: Optional[str],
        is_original: bool,
        mutable: bool = False,
    ) -> bool:
        size, sha, md5 = drv.file_digests(local_path)
        now_iso = self._now_fn().isoformat()
        existing = conn.execute(
            "SELECT id, sha256, status FROM archive_items WHERE archive_rel=?",
            (archive_rel,),
        ).fetchone()
        if existing is not None:
            if mutable and existing["sha256"] != sha:
                conn.execute(
                    """
                    UPDATE archive_items
                    SET local_path=?, size_bytes=?, sha256=?, md5=?, status='queued',
                        remote_verified_utc=NULL, last_error=NULL, updated_utc=?
                    WHERE id=?
                    """,
                    (str(local_path), size, sha, md5, now_iso, existing["id"]),
                )
                return True
            return False

        conn.execute(
            """
            INSERT INTO archive_items(
                local_path, source_root, rel_source, archive_rel, category,
                cycle, day, capture_utc, size_bytes, sha256, md5,
                is_original, mutable, status, updated_utc
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?)
            """,
            (
                str(local_path),
                str(source_root),
                rel_source,
                archive_rel,
                category,
                cycle,
                day,
                capture_utc,
                size,
                sha,
                md5,
                1 if is_original else 0,
                1 if mutable else 0,
                now_iso,
            ),
        )
        return True

    def ensure_remote_structure(self) -> Dict[str, Any]:
        """Create the canonical Drive hierarchy when a backend is configured."""
        if self.backend is None:
            return {"ok": False, "reason": "offline_dry_run"}
        dirs = [
            self._remote_prefix("00_Inventory"),
            self._remote_prefix("01_Practice", "Camera_Test"),
            self._remote_prefix("01_Practice", "Microphone_Test"),
            self._remote_prefix("01_Practice", "Calibration_Rehearsal"),
            self._remote_prefix("02_Experiments"),
            self._remote_prefix("03_Calibration", "01_Review_Bundle", "Cycle_01"),
            self._remote_prefix("03_Calibration", "02_Return_Inbox"),
            self._remote_prefix("03_Calibration", "03_Approved_Configurations"),
            self._remote_prefix("03_Calibration", "04_Configuration_History"),
            self._remote_prefix("04_Timelapses", "Daily"),
            self._remote_prefix("04_Timelapses", "Complete_Cycles"),
            self._remote_prefix("04_Timelapses", "Thesis_Defense"),
            self._remote_prefix("05_Final_Reports"),
        ]
        for c in (1, 2, 3, 4):
            dirs.append(self._remote_prefix("02_Experiments", _cycle_folder_name(c)))
        for d in dirs:
            self.backend.ensure_dir(d)
        return {"ok": True, "created": len(dirs)}

    def ingest_cycle(self, cycle: int) -> Dict[str, Any]:
        """Incrementally ingest vision, audio, and sensor JSONL + stable media for one configured cycle."""
        cfg = (self.config.get("cycles") or {}).get(str(cycle))
        if not cfg or not cfg.get("enabled"):
            return {"cycle": cycle, "skipped": True, "reason": "disabled"}
        started_raw = cfg.get("started_utc")
        if not started_raw:
            return {"cycle": cycle, "skipped": True, "reason": "no_started_utc"}
        started_dt = parse_utc(started_raw)
        max_days = int(cfg.get("days") or self.days_per_cycle)
        src_dir = Path(cfg["src_dir"]).expanduser().resolve()
        if not src_dir.exists():
            return {"cycle": cycle, "skipped": True, "reason": "src_dir_missing"}

        now_ts = self._now_fn().timestamp()
        summary = {
            "cycle": cycle,
            "records_ingested": 0,
            "media_queued": 0,
            "chunks_sealed": 0,
            "warnings": 0,
        }

        media_records_path = self.derived_dir / f"media_records_c{cycle}.jsonl"
        sensor_index_path = self.derived_dir / f"sensor_index_c{cycle}.jsonl"
        vision_index_path = self.derived_dir / f"vision_index_c{cycle}.jsonl"

        with self._connect() as conn:
            for stream in ("vision", "audio", "sensors"):
                files = _iter_rotated_stream_files(src_dir, stream)
                # Detect potential history loss when prior cursor's files are all gone
                prior_rows = conn.execute(
                    "SELECT file_id, byte_offset FROM stream_cursors WHERE cycle=? AND stream=?",
                    (cycle, stream),
                ).fetchall()
                current_ids = set()
                file_infos = []
                for fpath in files:
                    fid, fhash = _file_identity(fpath)
                    current_ids.add(fid)
                    file_infos.append((fpath, fid, fhash))
                if prior_rows and files:
                    known_ids = {r["file_id"] for r in prior_rows}
                    if known_ids.isdisjoint(current_ids):
                        self._record_alert(
                            conn,
                            severity="warning",
                            code="rotation_gap",
                            cycle=cycle,
                            message=f"Cycle {cycle} {stream}.jsonl rotated past all previously tracked files; some records may have been lost before ingestion.",
                        )
                        summary["warnings"] += 1

                # Accumulate per-day sealed chunks in bounded batches
                day_buffers: Dict[Tuple[int, str], List[bytes]] = {}
                media_lines_to_append: List[bytes] = []
                sensor_lines_to_append: List[bytes] = []
                vision_lines_to_append: List[bytes] = []

                for fpath, fid, fhash in file_infos:
                    row = conn.execute(
                        "SELECT byte_offset FROM stream_cursors WHERE cycle=? AND stream=? AND file_id=?",
                        (cycle, stream, fid),
                    ).fetchone()
                    offset = int(row["byte_offset"]) if row else 0
                    file_size = fpath.stat().st_size
                    if offset > file_size:
                        self._record_alert(
                            conn,
                            severity="warning",
                            code="truncated_stream",
                            cycle=cycle,
                            message=f"Stream file {fpath.name} shrank below cursor offset ({file_size} < {offset}); resetting to 0.",
                        )
                        offset = 0
                        summary["warnings"] += 1
                    if offset == file_size:
                        continue

                    new_offset = offset
                    with fpath.open("rb") as f:
                        f.seek(offset)
                        while True:
                            line = f.readline()
                            if not line:
                                break
                            if not line.endswith(b"\n"):
                                # Partial trailing write: stop before this line
                                break
                            new_offset += len(line)
                            stripped = line.strip()
                            if not stripped:
                                continue
                            try:
                                rec = json.loads(stripped.decode("utf-8"))
                            except (UnicodeDecodeError, json.JSONDecodeError):
                                self._record_alert(
                                    conn,
                                    severity="warning",
                                    code="malformed_jsonl",
                                    cycle=cycle,
                                    message=f"Skipped malformed JSONL line in {fpath.name}",
                                )
                                summary["warnings"] += 1
                                continue

                            rec_cycle = rec.get("cycle")
                            if rec_cycle is not None and int(rec_cycle) != cycle:
                                self._record_alert(
                                    conn,
                                    severity="warning",
                                    code="cross_cycle_record",
                                    cycle=cycle,
                                    message=f"Record in cycle {cycle} folder claims cycle={rec_cycle}; quarantined without relabeling.",
                                )
                                summary["warnings"] += 1
                                continue

                            utc_str = rec.get("utc")
                            try:
                                cap_dt = parse_utc(utc_str)
                            except Exception:
                                summary["warnings"] += 1
                                continue

                            day, date_pht = self._compute_day(cap_dt, started_dt, max_days)
                            if day is None or date_pht is None:
                                self._record_alert(
                                    conn,
                                    severity="warning",
                                    code="out_of_window",
                                    cycle=cycle,
                                    message=f"Record {utc_str} outside Cycle {cycle} 10-day window; preserved locally without relabeling.",
                                )
                                summary["warnings"] += 1
                                continue

                            day_buffers.setdefault((day, date_pht), []).append(stripped + b"\n")
                            summary["records_ingested"] += 1

                            # Track compact indices for timelapse overlays and Cycle 1 bundling
                            if stream == "sensors":
                                s_payload = rec.get("sensors") or {}
                                compact = {
                                    "utc": cap_dt.isoformat(),
                                    "ts": cap_dt.timestamp(),
                                    "pv_c": s_payload.get("pv_c"),
                                    "humidity_pct": s_payload.get("humidity_pct"),
                                    "heater_allowed": s_payload.get("heater_allowed"),
                                    "duty_pct": s_payload.get("duty_pct"),
                                    "fan_on": s_payload.get("fan_on"),
                                }
                                sensor_lines_to_append.append(
                                    (json.dumps(compact, separators=(",", ":")) + "\n").encode("utf-8")
                                )
                            elif stream in ("vision", "audio"):
                                pred = rec.get("prediction") or {}
                                if stream == "vision":
                                    v_compact = {
                                        "utc": cap_dt.isoformat(),
                                        "ts": cap_dt.timestamp(),
                                        "count": pred.get("count"),
                                        "distribution": pred.get("distribution"),
                                        "media": pred.get("media"),
                                    }
                                    vision_lines_to_append.append(
                                        (json.dumps(v_compact, separators=(",", ":")) + "\n").encode("utf-8")
                                    )
                                media_rel = pred.get("media")
                                if isinstance(media_rel, str) and media_rel.strip():
                                    media_lines_to_append.append(stripped + b"\n")
                                    queued = self._try_queue_media(
                                        conn,
                                        src_dir=src_dir,
                                        media_rel=media_rel,
                                        stream=stream,
                                        cycle=cycle,
                                        day=day,
                                        date_pht=date_pht,
                                        cap_dt=cap_dt,
                                        now_ts=now_ts,
                                    )
                                    if queued:
                                        summary["media_queued"] += 1

                            # Update day_stats counts
                            col = (
                                "vision_records"
                                if stream == "vision"
                                else "audio_records"
                                if stream == "audio"
                                else "sensor_records"
                            )
                            conn.execute(
                                f"""
                                INSERT INTO day_stats(cycle, day, date_pht, {col}, updated_utc)
                                VALUES (?,?,?,1,?)
                                ON CONFLICT(cycle, day) DO UPDATE SET
                                    {col} = {col} + 1,
                                    updated_utc = excluded.updated_utc
                                """,
                                (cycle, day, date_pht, self._now_fn().isoformat()),
                            )

                    conn.execute(
                        """
                        INSERT INTO stream_cursors(cycle, stream, file_id, byte_offset, first_line_hash, updated_utc)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(cycle, stream, file_id) DO UPDATE SET
                            byte_offset = excluded.byte_offset,
                            updated_utc = excluded.updated_utc
                        """,
                        (cycle, stream, fid, new_offset, fhash, self._now_fn().isoformat()),
                    )

                # Flush durable sealed gzip chunks per day
                for (day, date_pht), lines in day_buffers.items():
                    if not lines:
                        continue
                    chunk_path, archive_rel, category = self._write_sealed_chunk(
                        cycle=cycle,
                        day=day,
                        date_pht=date_pht,
                        stream=stream,
                        lines=lines,
                    )
                    self._queue_item(
                        conn,
                        local_path=chunk_path,
                        source_root=self.chunks_dir,
                        rel_source=str(chunk_path.relative_to(self.chunks_dir)).replace("\\", "/"),
                        archive_rel=archive_rel,
                        category=category,
                        cycle=cycle,
                        day=day,
                        capture_utc=self._now_fn().isoformat(),
                        is_original=False,
                        mutable=False,
                    )
                    summary["chunks_sealed"] += 1

                if media_lines_to_append:
                    with media_records_path.open("ab") as mf:
                        mf.writelines(media_lines_to_append)
                if sensor_lines_to_append:
                    with sensor_index_path.open("ab") as sf:
                        sf.writelines(sensor_lines_to_append)
                if vision_lines_to_append:
                    with vision_index_path.open("ab") as vf:
                        vf.writelines(vision_lines_to_append)

            self._recompute_day_media_metrics(conn, cycle)
        return summary

    def _try_queue_media(
        self,
        conn: sqlite3.Connection,
        *,
        src_dir: Path,
        media_rel: str,
        stream: str,
        cycle: int,
        day: int,
        date_pht: str,
        cap_dt: datetime,
        now_ts: float,
    ) -> bool:
        try:
            rel_clean = drv.safe_rel_posix(media_rel)
            local_media = drv.reject_symlink_chain(src_dir / Path(*rel_clean.split("/")), src_dir)
        except ValueError as exc:
            self._record_alert(
                conn,
                severity="error",
                code="unsafe_media_path",
                cycle=cycle,
                day=day,
                message=f"Rejected unsafe media path {media_rel!r}: {exc}",
            )
            return False

        if not local_media.is_file():
            self._record_alert(
                conn,
                severity="warning",
                code="missing_media",
                cycle=cycle,
                day=day,
                message=f"Referenced media file missing: {rel_clean}",
            )
            return False

        st = local_media.stat()
        if st.st_size <= 0:
            return False
        if self.media_grace_s > 0 and (now_ts - st.st_mtime) < self.media_grace_s:
            return False

        ymd, hms, usec = _pht_stamp(cap_dt, self.tz_offset_hours)
        if stream == "vision":
            sub = "01_Photos"
            fname = f"TH_C{cycle:02d}_D{day:02d}_{ymd}_{hms}_{usec}_CAM01.jpg"
            category = "photo"
        else:
            sub = "02_Audio"
            fname = f"TH_C{cycle:02d}_D{day:02d}_{ymd}_{hms}_{usec}_MIC01.wav"
            category = "audio"

        archive_rel = self._remote_prefix(
            "02_Experiments",
            _cycle_folder_name(cycle),
            _day_folder_name(day, date_pht),
            sub,
            fname,
        )
        return self._queue_item(
            conn,
            local_path=local_media,
            source_root=src_dir,
            rel_source=rel_clean,
            archive_rel=archive_rel,
            category=category,
            cycle=cycle,
            day=day,
            capture_utc=cap_dt.isoformat(),
            is_original=True,
            mutable=False,
        )

    def _write_sealed_chunk(
        self,
        *,
        cycle: int,
        day: int,
        date_pht: str,
        stream: str,
        lines: Sequence[bytes],
    ) -> Tuple[Path, str, str]:
        raw = b"".join(lines)
        short_hash = hashlib.sha256(raw).hexdigest()[:12]
        ymd = date_pht.replace("-", "")
        tag = "VISION" if stream == "vision" else "AUDIO" if stream == "audio" else "SENSORS"
        sub = (
            "04_Vision_Detections"
            if stream == "vision"
            else "05_Audio_Detections"
            if stream == "audio"
            else "03_Sensor_Data"
        )
        category = (
            "vision_chunk"
            if stream == "vision"
            else "audio_chunk"
            if stream == "audio"
            else "sensor_chunk"
        )
        fname = f"TH_C{cycle:02d}_D{day:02d}_{ymd}_{tag}_{short_hash}.jsonl.gz"
        local_chunk = self.chunks_dir / f"C{cycle:02d}" / f"D{day:02d}" / fname
        local_chunk.parent.mkdir(parents=True, exist_ok=True)
        if not local_chunk.exists():
            gz_bytes = gzip.compress(raw, compresslevel=6, mtime=0)
            atomic_write_bytes(local_chunk, gz_bytes)
        archive_rel = self._remote_prefix(
            "02_Experiments",
            _cycle_folder_name(cycle),
            _day_folder_name(day, date_pht),
            sub,
            fname,
        )
        return local_chunk, archive_rel, category

    def _recompute_day_media_metrics(self, conn: sqlite3.Connection, cycle: int) -> None:
        days = conn.execute("SELECT day FROM day_stats WHERE cycle=?", (cycle,)).fetchall()
        for row in days:
            day = int(row["day"])
            photos = conn.execute(
                "SELECT capture_utc FROM archive_items WHERE cycle=? AND day=? AND category='photo' ORDER BY capture_utc",
                (cycle, day),
            ).fetchall()
            audios = conn.execute(
                "SELECT COUNT(*) AS n FROM archive_items WHERE cycle=? AND day=? AND category='audio'",
                (cycle, day),
            ).fetchone()["n"]
            gaps = 0
            max_gap = 0.0
            prev_ts = None
            for p in photos:
                ts = parse_utc(p["capture_utc"]).timestamp()
                if prev_ts is not None:
                    dt = ts - prev_ts
                    if dt > max_gap:
                        max_gap = dt
                    if dt > 120.0:
                        gaps += 1
                prev_ts = ts
            conn.execute(
                """
                UPDATE day_stats
                SET photos_count=?, audio_files_count=?, missing_photo_gaps=?, max_gap_s=?, updated_utc=?
                WHERE cycle=? AND day=?
                """,
                (len(photos), int(audios), gaps, round(max_gap, 1), self._now_fn().isoformat(), cycle, day),
            )

    def sync_pending(self, *, max_items: int = 200) -> Dict[str, Any]:
        """Upload queued/failed items to Google Drive and verify size + MD5."""
        result = {"uploaded": 0, "verified": 0, "failed": 0, "stopped_reason": None}
        if self.backend is None:
            result["stopped_reason"] = "offline_dry_run"
            return result

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM archive_items
                WHERE status IN ('queued', 'failed')
                ORDER BY mutable ASC, id ASC
                LIMIT ?
                """,
                (int(max_items),),
            ).fetchall()

            for row in rows:
                local_path = Path(row["local_path"])
                source_root = Path(row["source_root"])
                try:
                    drv.reject_symlink_chain(local_path, source_root)
                except ValueError as exc:
                    conn.execute(
                        "UPDATE archive_items SET status='failed', last_error=?, attempts=attempts+1, updated_utc=? WHERE id=?",
                        (str(exc), self._now_fn().isoformat(), row["id"]),
                    )
                    self._record_alert(
                        conn,
                        severity="error",
                        code="tamper_or_symlink",
                        cycle=row["cycle"],
                        day=row["day"],
                        message=str(exc),
                    )
                    result["failed"] += 1
                    continue

                if not local_path.is_file():
                    conn.execute(
                        "UPDATE archive_items SET status='failed', last_error='local file missing', attempts=attempts+1, updated_utc=? WHERE id=?",
                        (self._now_fn().isoformat(), row["id"]),
                    )
                    result["failed"] += 1
                    continue

                pre_size, pre_sha, pre_md5 = drv.file_digests(local_path)
                if not row["mutable"] and (pre_size != row["size_bytes"] or pre_sha != row["sha256"]):
                    msg = f"source file mutated before upload: {local_path.name}"
                    conn.execute(
                        "UPDATE archive_items SET status='failed', last_error=?, attempts=attempts+1, updated_utc=? WHERE id=?",
                        (msg, self._now_fn().isoformat(), row["id"]),
                    )
                    self._record_alert(
                        conn,
                        severity="error",
                        code="source_mutated",
                        cycle=row["cycle"],
                        day=row["day"],
                        message=msg,
                    )
                    result["failed"] += 1
                    continue

                try:
                    if row["mutable"]:
                        self.backend.upload_report(local_path, row["archive_rel"])
                    else:
                        self.backend.upload_immutable(local_path, row["archive_rel"])
                    result["uploaded"] += 1

                    entry = self.backend.verify_remote_file(row["archive_rel"], pre_size, pre_md5)
                    # Re-check local source did not change mid-upload
                    post_size, post_sha, _ = drv.file_digests(local_path)
                    if post_size != pre_size or post_sha != pre_sha:
                        raise drv.ArchiveTransportError(
                            f"local file changed during upload: {local_path.name}",
                            code="source_mutated",
                        )

                    now_iso = self._now_fn().isoformat()
                    conn.execute(
                        """
                        UPDATE archive_items
                        SET status='verified', size_bytes=?, sha256=?, md5=?,
                            remote_verified_utc=?, remote_md5=?, remote_size=?,
                            last_error=NULL, attempts=attempts+1, updated_utc=?
                        WHERE id=?
                        """,
                        (pre_size, pre_sha, pre_md5, now_iso, entry.md5, entry.size, now_iso, row["id"]),
                    )
                    conn.execute(
                        "INSERT INTO meta_kv(k,v) VALUES ('last_verified_utc',?) "
                        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (now_iso,),
                    )
                    self._resolve_alert_code(conn, "drive_offline")
                    self._resolve_alert_code(conn, "quota_exceeded")
                    result["verified"] += 1
                except drv.ArchiveTransportError as exc:
                    now_iso = self._now_fn().isoformat()
                    conn.execute(
                        "UPDATE archive_items SET status='failed', last_error=?, attempts=attempts+1, updated_utc=? WHERE id=?",
                        (f"{exc.code}: {exc}", now_iso, row["id"]),
                    )
                    result["failed"] += 1
                    if exc.code == "offline":
                        self._record_alert(
                            conn,
                            severity="warning",
                            code="drive_offline",
                            message=f"Google Drive unreachable; uploads queued locally ({exc})",
                        )
                        result["stopped_reason"] = "offline"
                        break
                    if exc.code == "quota_exceeded":
                        self._record_alert(
                            conn,
                            severity="error",
                            code="quota_exceeded",
                            message=f"Google Drive quota exceeded; cleanup halted ({exc})",
                        )
                        result["stopped_reason"] = "quota_exceeded"
                        break
                    self._record_alert(
                        conn,
                        severity="error",
                        code=exc.code,
                        cycle=row["cycle"],
                        day=row["day"],
                        message=str(exc),
                    )
        return result

    def verify_second_backup(self) -> Dict[str, Any]:
        """Verify verified Drive items against an independent mounted second backup volume."""
        root_raw = self.config.get("second_backup_root")
        if not root_raw:
            return {"configured": False, "verified": 0, "missing": 0, "mismatched": 0}
        backup_root = Path(root_raw).expanduser().resolve()
        if not backup_root.is_dir():
            return {"configured": True, "available": False, "verified": 0, "missing": 0, "mismatched": 0}

        verified = 0
        missing = 0
        mismatched = 0
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, local_path, source_root, archive_rel, size_bytes, sha256
                FROM archive_items
                WHERE is_original=1 AND status='verified' AND local_deleted_utc IS NULL
                """
            ).fetchall()
            for row in rows:
                src_root = Path(row["source_root"])
                if not src_root.exists():
                    continue
                if self._same_device_fn(src_root, backup_root):
                    self._record_alert(
                        conn,
                        severity="error",
                        code="second_backup_same_device",
                        message="second_backup_root resides on the same filesystem/device as capture source; refused.",
                    )
                    return {
                        "configured": True,
                        "available": True,
                        "same_device_blocked": True,
                        "verified": 0,
                        "missing": 0,
                        "mismatched": 0,
                    }
                rel = drv.safe_rel_posix(row["archive_rel"])
                candidate = backup_root / Path(*rel.split("/"))
                try:
                    drv.reject_symlink_chain(candidate, backup_root)
                except ValueError:
                    mismatched += 1
                    continue
                if not candidate.is_file():
                    missing += 1
                    continue
                size, sha, _ = drv.file_digests(candidate)
                if size == row["size_bytes"] and sha == row["sha256"]:
                    conn.execute(
                        "UPDATE archive_items SET second_backup_verified_utc=?, second_backup_path=? WHERE id=?",
                        (self._now_fn().isoformat(), str(candidate), row["id"]),
                    )
                    verified += 1
                else:
                    mismatched += 1
        return {
            "configured": True,
            "available": True,
            "verified": verified,
            "missing": missing,
            "mismatched": mismatched,
        }

    def release_cycle1_for_cleanup(self, *, batch_sha256: str, by: str) -> Dict[str, Any]:
        """Explicit human release binding Cycle 1 cleanup eligibility to the exact verified batch SHA."""
        actor = cc._check_nonempty_str(by, "by")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM bundle_state WHERE cycle=1").fetchone()
            if row is None or not row["verified_utc"]:
                raise ValueError("Cycle 1 bundle has not been built and verified yet")
            if row["batch_sha256"] != batch_sha256:
                raise ValueError(
                    f"batch_sha256 mismatch: expected {row['batch_sha256']}, got {batch_sha256}"
                )
            now_iso = self._now_fn().isoformat()
            conn.execute(
                """
                UPDATE bundle_state
                SET review_released_utc=?, released_by=?, release_batch_sha256=?
                WHERE cycle=1
                """,
                (now_iso, actor, batch_sha256),
            )
        return {"cycle": 1, "released_utc": now_iso, "by": actor, "batch_sha256": batch_sha256}

    def run_retention(self, *, execute_delete: bool = False) -> Dict[str, Any]:
        """Evaluate (and only when explicitly enabled + requested, delete) eligible original media."""
        allow_delete = bool(execute_delete and self.cleanup_enabled)
        now_dt = self._now_fn()
        min_age_s = self.retention_hours * 3600.0
        report = {
            "mode": "delete" if allow_delete else "dry_run",
            "eligible": 0,
            "deleted": 0,
            "protected": 0,
            "reasons": {},
        }

        def _bump(reason: str) -> None:
            report["protected"] += 1
            report["reasons"][reason] = report["reasons"].get(reason, 0) + 1

        root_raw = self.config.get("second_backup_root")
        backup_root = Path(root_raw).expanduser().resolve() if root_raw else None

        with self._connect() as conn:
            # Block all cleanup if Drive quota or offline alert is active
            active_blocker = conn.execute(
                "SELECT code FROM alerts WHERE code IN ('quota_exceeded','drive_offline') AND resolved_utc IS NULL LIMIT 1"
            ).fetchone()
            bundle_c1 = conn.execute("SELECT * FROM bundle_state WHERE cycle=1").fetchone()
            day_tl_map = {
                (int(r["cycle"]), int(r["day"])): (r["timelapse_status"], r["timelapse_local_path"])
                for r in conn.execute("SELECT cycle, day, timelapse_status, timelapse_local_path FROM day_stats").fetchall()
            }

            rows = conn.execute(
                """
                SELECT * FROM archive_items
                WHERE is_original=1 AND category IN ('photo','audio') AND local_deleted_utc IS NULL
                ORDER BY capture_utc ASC
                """
            ).fetchall()

            for row in rows:
                local_path = Path(row["local_path"])
                source_root = Path(row["source_root"])
                if active_blocker is not None:
                    _bump(f"blocked_{active_blocker['code']}")
                    continue
                if row["status"] != "verified" or not row["remote_verified_utc"]:
                    _bump("not_drive_verified")
                    continue
                if self.backend is None:
                    _bump("no_drive_backend")
                    continue
                if not row["capture_utc"]:
                    _bump("missing_capture_time")
                    continue
                age_s = (now_dt - parse_utc(row["capture_utc"])).total_seconds()
                if age_s < min_age_s:
                    _bump("within_retention_window")
                    continue
                if row["cycle"] == 1:
                    if (
                        bundle_c1 is None
                        or not bundle_c1["verified_utc"]
                        or not bundle_c1["review_released_utc"]
                        or bundle_c1["release_batch_sha256"] != bundle_c1["batch_sha256"]
                    ):
                        _bump("cycle1_bundle_or_review_unreleased")
                        continue
                if row["category"] == "photo":
                    tl_status, tl_path = day_tl_map.get((int(row["cycle"]), int(row["day"])), ("pending", None))
                    if tl_status != "complete" or not tl_path or not Path(tl_path).is_file():
                        _bump("timelapse_unfinished")
                        continue
                if backup_root is None or not backup_root.is_dir():
                    _bump("no_second_backup")
                    continue
                if not source_root.exists() or self._same_device_fn(source_root, backup_root):
                    _bump("second_backup_same_device")
                    continue
                try:
                    drv.reject_symlink_chain(local_path, source_root)
                except ValueError:
                    _bump("unsafe_local_path")
                    continue
                if not local_path.is_file():
                    _bump("local_already_missing")
                    continue

                # Fresh local + second backup + remote re-verification
                cur_size, cur_sha, cur_md5 = drv.file_digests(local_path)
                if cur_size != row["size_bytes"] or cur_sha != row["sha256"]:
                    _bump("local_hash_changed")
                    continue
                sec_rel = drv.safe_rel_posix(row["archive_rel"])
                sec_path = backup_root / Path(*sec_rel.split("/"))
                try:
                    drv.reject_symlink_chain(sec_path, backup_root)
                    if not sec_path.is_file():
                        _bump("second_backup_missing")
                        continue
                    sec_size, sec_sha, _ = drv.file_digests(sec_path)
                    if sec_size != cur_size or sec_sha != cur_sha:
                        _bump("second_backup_mismatch")
                        continue
                except ValueError:
                    _bump("second_backup_unsafe")
                    continue

                try:
                    self.backend.verify_remote_file(row["archive_rel"], cur_size, cur_md5)
                except drv.ArchiveTransportError as exc:
                    _bump(f"drive_reverify_{exc.code}")
                    continue

                report["eligible"] += 1
                now_iso = now_dt.isoformat()
                if allow_delete:
                    local_path.unlink()
                    conn.execute(
                        """
                        UPDATE archive_items
                        SET status='deleted', local_deleted_utc=?, second_backup_verified_utc=?,
                            second_backup_path=?, updated_utc=?
                        WHERE id=?
                        """,
                        (now_iso, now_iso, str(sec_path), now_iso, row["id"]),
                    )
                    conn.execute(
                        """
                        INSERT INTO cleanup_audit(ts_utc, local_path, archive_rel, sha256, second_backup_path, action, reason)
                        VALUES (?,?,?,?,?,'deleted','verified_drive_and_second_backup')
                        """,
                        (now_iso, str(local_path), row["archive_rel"], cur_sha, str(sec_path)),
                    )
                    report["deleted"] += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO cleanup_audit(ts_utc, local_path, archive_rel, sha256, second_backup_path, action, reason)
                        VALUES (?,?,?,?,?,'dry_run_eligible','cleanup_disabled_or_dry_run')
                        """,
                        (now_iso, str(local_path), row["archive_rel"], cur_sha, str(sec_path)),
                    )
        return report

    def _load_sorted_index(self, path: Path) -> List[Dict[str, Any]]:
        if not path.is_file():
            return []
        rows = []
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rows.append(json.loads(s))
                except json.JSONDecodeError:
                    continue
        rows.sort(key=lambda r: float(r.get("ts") or 0.0))
        return rows

    @staticmethod
    def _nearest_record(records: Sequence[Dict[str, Any]], target_ts: float, max_delta_s: float) -> Optional[Dict[str, Any]]:
        if not records:
            return None
        lo, hi = 0, len(records) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if float(records[mid].get("ts") or 0.0) < target_ts:
                lo = mid + 1
            else:
                hi = mid
        best = None
        best_dt = max_delta_s + 1.0
        for idx in (lo - 1, lo, lo + 1):
            if 0 <= idx < len(records):
                dt = abs(float(records[idx].get("ts") or 0.0) - target_ts)
                if dt <= max_delta_s and dt < best_dt:
                    best_dt = dt
                    best = records[idx]
        return best

    def generate_timelapses(self) -> Dict[str, Any]:
        """Generate daily, complete-cycle, and condensed thesis-defense timelapses for closed days."""
        tl_cfg = self.config.get("timelapse") or {}
        if not tl_cfg.get("enabled", True):
            return {"enabled": False, "daily_built": 0, "cycle_built": 0, "defense_built": 0}
        ffmpeg_bin = vid.find_ffmpeg(tl_cfg.get("ffmpeg_bin"))
        if not ffmpeg_bin:
            with self._connect() as conn:
                self._record_alert(
                    conn,
                    severity="warning",
                    code="ffmpeg_missing",
                    message="FFmpeg not installed; timelapse generation deferred.",
                )
            return {"enabled": True, "ffmpeg_missing": True, "daily_built": 0, "cycle_built": 0, "defense_built": 0}

        fps = int(tl_cfg.get("fps", vid.DEFAULT_FPS))
        width = int(tl_cfg.get("width", vid.DEFAULT_WIDTH))
        height = int(tl_cfg.get("height", vid.DEFAULT_HEIGHT))
        threads = int(tl_cfg.get("threads", vid.DEFAULT_THREADS))
        stride = int(tl_cfg.get("condensed_stride", 5))
        now_dt = self._now_fn()

        summary = {"enabled": True, "daily_built": 0, "cycle_built": 0, "defense_built": 0, "no_photo_days": 0}
        all_daily_mp4s: List[Path] = []

        with self._connect() as conn:
            for c_str, cfg in sorted((self.config.get("cycles") or {}).items()):
                if not cfg.get("enabled") or not cfg.get("started_utc"):
                    continue
                cycle = int(c_str)
                started_dt = parse_utc(cfg["started_utc"])
                max_days = int(cfg.get("days") or self.days_per_cycle)
                sensor_idx = self._load_sorted_index(self.derived_dir / f"sensor_index_c{cycle}.jsonl")
                vision_idx = self._load_sorted_index(self.derived_dir / f"vision_index_c{cycle}.jsonl")

                cycle_daily_mp4s: List[Path] = []
                cycle_total_frames = 0
                all_days_closed = now_dt >= (started_dt + timedelta(days=max_days))

                for day in range(1, max_days + 1):
                    day_end = started_dt + timedelta(days=day)
                    if now_dt < day_end:
                        continue
                    day_start = started_dt + timedelta(days=day - 1)
                    date_pht = day_start.astimezone(timezone(timedelta(hours=self.tz_offset_hours))).strftime("%Y-%m-%d")

                    photo_rows = conn.execute(
                        """
                        SELECT local_path, capture_utc, sha256, rel_source
                        FROM archive_items
                        WHERE cycle=? AND day=? AND category='photo' AND local_deleted_utc IS NULL
                        ORDER BY capture_utc ASC
                        """,
                        (cycle, day),
                    ).fetchall()

                    stat_row = conn.execute(
                        "SELECT timelapse_status, timelapse_sources_digest, timelapse_local_path, timelapse_frames "
                        "FROM day_stats WHERE cycle=? AND day=?",
                        (cycle, day),
                    ).fetchone()

                    if not photo_rows:
                        if stat_row and stat_row["timelapse_status"] == "complete" and stat_row["timelapse_local_path"] and Path(stat_row["timelapse_local_path"]).is_file():
                            cycle_daily_mp4s.append(Path(stat_row["timelapse_local_path"]))
                            cycle_total_frames += int(stat_row["timelapse_frames"] or 0)
                            continue
                        conn.execute(
                            """
                            INSERT INTO day_stats(cycle, day, date_pht, timelapse_status, updated_utc)
                            VALUES (?,?,?,'no_photos',?)
                            ON CONFLICT(cycle, day) DO UPDATE SET
                                timelapse_status='no_photos', updated_utc=excluded.updated_utc
                            """,
                            (cycle, day, date_pht, now_dt.isoformat()),
                        )
                        self._record_alert(
                            conn,
                            severity="warning",
                            code="no_photos_for_day",
                            cycle=cycle,
                            day=day,
                            message=f"Cycle {cycle} Day {day} ({date_pht}) closed with 0 photos; no timelapse generated.",
                        )
                        summary["no_photo_days"] += 1
                        continue

                    frames = []
                    digest_pairs = []
                    for pr in photo_rows:
                        p_path = Path(pr["local_path"])
                        if not p_path.is_file():
                            continue
                        cap_dt = parse_utc(pr["capture_utc"])
                        cap_ts = cap_dt.timestamp()
                        frames.append(
                            {
                                "path": p_path,
                                "capture_utc": cap_dt,
                                "sha256": pr["sha256"],
                                "sensor": self._nearest_record(sensor_idx, cap_ts, SENSOR_MATCH_WINDOW_S),
                                "vision": self._nearest_record(vision_idx, cap_ts, VISION_MATCH_WINDOW_S),
                            }
                        )
                        digest_pairs.append((p_path.name, pr["sha256"]))

                    if not frames:
                        continue
                    src_digest = vid.sources_manifest_digest(digest_pairs)
                    ymd = date_pht.replace("-", "")
                    fname = f"TH_C{cycle:02d}_D{day:02d}_{ymd}_TIMELAPSE.mp4"
                    out_mp4 = self.timelapses_dir / "Daily" / fname

                    if (
                        stat_row
                        and stat_row["timelapse_status"] == "complete"
                        and stat_row["timelapse_sources_digest"] == src_digest
                        and out_mp4.is_file()
                    ):
                        cycle_daily_mp4s.append(out_mp4)
                        cycle_total_frames += int(stat_row["timelapse_frames"] or len(frames))
                        continue

                    info = vid.build_daily_timelapse(
                        frames,
                        out_mp4,
                        cycle=cycle,
                        day=day,
                        fps=fps,
                        width=width,
                        height=height,
                        threads=threads,
                        tz_offset_hours=self.tz_offset_hours,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                    conn.execute(
                        """
                        INSERT INTO day_stats(
                            cycle, day, date_pht, timelapse_status, timelapse_sources_digest,
                            timelapse_local_path, timelapse_frames, updated_utc
                        ) VALUES (?,?,?,'complete',?,?,?,?)
                        ON CONFLICT(cycle, day) DO UPDATE SET
                            timelapse_status='complete',
                            timelapse_sources_digest=excluded.timelapse_sources_digest,
                            timelapse_local_path=excluded.timelapse_local_path,
                            timelapse_frames=excluded.timelapse_frames,
                            updated_utc=excluded.updated_utc
                        """,
                        (cycle, day, date_pht, src_digest, str(out_mp4), info["frames"], now_dt.isoformat()),
                    )
                    # Queue daily timelapse to both the day's 06_Timelapse folder and 04_Timelapses/Daily
                    self._queue_item(
                        conn,
                        local_path=out_mp4,
                        source_root=self.timelapses_dir,
                        rel_source=f"Daily/{fname}",
                        archive_rel=self._remote_prefix(
                            "02_Experiments",
                            _cycle_folder_name(cycle),
                            _day_folder_name(day, date_pht),
                            "06_Timelapse",
                            fname,
                        ),
                        category="timelapse_daily",
                        cycle=cycle,
                        day=day,
                        capture_utc=day_end.isoformat(),
                        is_original=False,
                        mutable=True,
                    )
                    self._queue_item(
                        conn,
                        local_path=out_mp4,
                        source_root=self.timelapses_dir,
                        rel_source=f"Daily/{fname}",
                        archive_rel=self._remote_prefix("04_Timelapses", "Daily", fname),
                        category="timelapse_daily",
                        cycle=cycle,
                        day=day,
                        capture_utc=day_end.isoformat(),
                        is_original=False,
                        mutable=True,
                    )
                    cycle_daily_mp4s.append(out_mp4)
                    cycle_total_frames += info["frames"]
                    summary["daily_built"] += 1

                all_daily_mp4s.extend(cycle_daily_mp4s)
                if all_days_closed and cycle_daily_mp4s:
                    cycle_fname = f"TH_C{cycle:02d}_COMPLETE_TIMELAPSE.mp4"
                    cycle_mp4 = self.timelapses_dir / "Complete_Cycles" / cycle_fname
                    cycle_digest = vid.sources_manifest_digest(
                        [(p.name, drv.sha256_file(p)) for p in cycle_daily_mp4s]
                    )
                    kv_key = f"cycle_tl_digest_{cycle}"
                    prev = conn.execute("SELECT v FROM meta_kv WHERE k=?", (kv_key,)).fetchone()
                    if not (prev and prev["v"] == cycle_digest and cycle_mp4.is_file()):
                        vid.build_cycle_timelapse(
                            cycle_daily_mp4s,
                            cycle_mp4,
                            expected_frames=cycle_total_frames,
                            fps=fps,
                            ffmpeg_bin=ffmpeg_bin,
                        )
                        conn.execute(
                            "INSERT INTO meta_kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                            (kv_key, cycle_digest),
                        )
                        self._queue_item(
                            conn,
                            local_path=cycle_mp4,
                            source_root=self.timelapses_dir,
                            rel_source=f"Complete_Cycles/{cycle_fname}",
                            archive_rel=self._remote_prefix("04_Timelapses", "Complete_Cycles", cycle_fname),
                            category="timelapse_cycle",
                            cycle=cycle,
                            day=None,
                            capture_utc=now_dt.isoformat(),
                            is_original=False,
                            mutable=True,
                        )
                        summary["cycle_built"] += 1

            if all_daily_mp4s:
                def_fname = f"TH_ALL_CYCLES_CONDENSED_{stride}X.mp4"
                def_mp4 = self.timelapses_dir / "Thesis_Defense" / def_fname
                def_digest = vid.sources_manifest_digest([(p.name, drv.sha256_file(p)) for p in all_daily_mp4s])
                prev_def = conn.execute("SELECT v FROM meta_kv WHERE k='defense_tl_digest'").fetchone()
                if not (prev_def and prev_def["v"] == def_digest and def_mp4.is_file()):
                    vid.build_condensed_timelapse(
                        all_daily_mp4s,
                        def_mp4,
                        stride=stride,
                        fps=fps,
                        threads=threads,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                    conn.execute(
                        "INSERT INTO meta_kv(k,v) VALUES ('defense_tl_digest',?) "
                        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (def_digest,),
                    )
                    self._queue_item(
                        conn,
                        local_path=def_mp4,
                        source_root=self.timelapses_dir,
                        rel_source=f"Thesis_Defense/{def_fname}",
                        archive_rel=self._remote_prefix("04_Timelapses", "Thesis_Defense", def_fname),
                        category="timelapse_defense",
                        cycle=None,
                        day=None,
                        capture_utc=now_dt.isoformat(),
                        is_original=False,
                        mutable=True,
                    )
                    summary["defense_built"] += 1

        return summary

    def build_cycle1_bundle(self, *, out_dir: Optional[Path] = None) -> Dict[str, Any]:
        """Build the immutable Cycle 1 review bundle, ZIP it, and queue for Drive upload.

        Strictly refuses Cycles 2–4 and refuses to overwrite a conflicting existing batch.json.
        """
        import calibration_bundle as cb

        cfg = (self.config.get("cycles") or {}).get("1")
        if not cfg or not cfg.get("enabled"):
            raise ValueError("Cycle 1 is not enabled in archive_config.json")
        src_dir = Path(cfg["src_dir"]).expanduser().resolve()
        if not src_dir.is_dir():
            raise ValueError(f"Cycle 1 source directory missing: {src_dir}")

        bundle_out = Path(out_dir or self.config.get("bundle_out_dir") or DEFAULT_BUNDLE_DIR).expanduser().resolve()
        existing_batch = bundle_out / "batch.json"

        # Reconstruct canonical deduplicated media-bearing v2 streams from durable derived log
        # (falling back to src_dir rotated files if derived log doesn't exist yet)
        staging = Path(tempfile.mkdtemp(prefix="th_c1_stage_", dir=str(self.archive_dir)))
        try:
            vision_out = staging / "vision.jsonl"
            audio_out = staging / "audio.jsonl"
            seen_keys = set()
            cycles_seen = set()
            config_shas = set()
            media_copied = 0

            media_log = self.derived_dir / "media_records_c1.jsonl"
            raw_sources: List[Path] = []
            if media_log.is_file() and media_log.stat().st_size > 0:
                raw_sources = [media_log]
            else:
                raw_sources = _iter_rotated_stream_files(src_dir, "vision") + _iter_rotated_stream_files(src_dir, "audio")

            with vision_out.open("wb") as vf, audio_out.open("wb") as af:
                for sp in raw_sources:
                    with sp.open("r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            s = line.strip()
                            if not s:
                                continue
                            try:
                                rec = json.loads(s)
                            except json.JSONDecodeError:
                                continue
                            if rec.get("schema_version") != 2:
                                continue
                            stream = rec.get("stream")
                            utc_val = rec.get("utc")
                            if stream not in ("vision", "audio") or not isinstance(utc_val, str):
                                continue
                            pred = rec.get("prediction") or {}
                            media_rel = pred.get("media")
                            if not isinstance(media_rel, str) or not media_rel.strip():
                                continue
                            key = (stream, utc_val)
                            if key in seen_keys:
                                continue
                            seen_keys.add(key)

                            rec_cycle = rec.get("cycle")
                            if rec_cycle is not None:
                                cycles_seen.add(int(rec_cycle))
                            if rec.get("config_sha256"):
                                config_shas.add(str(rec["config_sha256"]))

                            rel_clean = drv.safe_rel_posix(media_rel)
                            src_media = drv.reject_symlink_chain(src_dir / Path(*rel_clean.split("/")), src_dir)
                            if not src_media.is_file():
                                raise ValueError(f"Cycle 1 bundle aborted: missing media file {rel_clean}")
                            dst_media = staging / Path(*rel_clean.split("/"))
                            dst_media.parent.mkdir(parents=True, exist_ok=True)
                            if not dst_media.exists():
                                try:
                                    os.link(src_media, dst_media)
                                except OSError:
                                    shutil.copy2(src_media, dst_media)
                                media_copied += 1
                            blob = (json.dumps(rec, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
                            if stream == "vision":
                                vf.write(blob)
                            else:
                                af.write(blob)

            if media_copied == 0:
                raise ValueError("Cycle 1 bundle aborted: zero media-bearing records found")
            if cycles_seen and cycles_seen != {1}:
                raise ValueError(f"Cycle 1 bundle aborted: mixed or non-Cycle-1 records {sorted(cycles_seen)}")
            if len(config_shas) > 1:
                raise ValueError(f"Cycle 1 bundle aborted: multiple config_sha256 values {sorted(config_shas)}")

            # Build into a temporary output folder first so we never overwrite an existing batch.json
            tmp_bundle = Path(tempfile.mkdtemp(prefix="th_c1_out_", dir=str(self.archive_dir)))
            try:
                res = cb.build_bundle(staging, tmp_bundle)
                if res["counts"]["missing_media"] > 0:
                    raise ValueError(f"Cycle 1 bundle had missing media: {res['counts']['missing_media']}")
                new_batch = tmp_bundle / "batch.json"
                new_batch_sha = drv.sha256_file(new_batch)

                if existing_batch.is_file():
                    old_sha = drv.sha256_file(existing_batch)
                    if old_sha != new_batch_sha:
                        raise ValueError(
                            f"Refusing to overwrite existing Cycle 1 batch.json ({old_sha[:12]} != {new_batch_sha[:12]})"
                        )
                else:
                    bundle_out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(tmp_bundle, bundle_out, dirs_exist_ok=True)
                    if drv.sha256_file(bundle_out / "batch.json") != new_batch_sha:
                        raise ValueError("Copied Cycle 1 batch.json failed SHA-256 verification")
            finally:
                shutil.rmtree(tmp_bundle, ignore_errors=True)

            # Build a single verified ZIP archive preserving exact batch.json + media/... paths
            zip_path = self.derived_dir / "TH_C01_Review_Bundle.zip"
            tmp_zip = self.derived_dir / ".TH_C01_Review_Bundle.zip.tmp"
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
                for fpath in sorted(bundle_out.rglob("*")):
                    if fpath.is_file() and not fpath.is_symlink():
                        arcname = fpath.relative_to(bundle_out).as_posix()
                        zf.write(fpath, arcname=arcname)
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                names = set(zf.namelist())
                if "batch.json" not in names:
                    raise ValueError("Generated bundle ZIP missing batch.json")
                if zf.testzip() is not None:
                    raise ValueError("Generated bundle ZIP failed CRC check")
            os.replace(tmp_zip, zip_path)

            batch_sha = drv.sha256_file(bundle_out / "batch.json")
            zip_sha = drv.sha256_file(zip_path)
            remote_zip = self._remote_prefix("03_Calibration", "01_Review_Bundle", "Cycle_01", "TH_C01_Review_Bundle.zip")
            remote_manifest = self._remote_prefix("03_Calibration", "01_Review_Bundle", "Cycle_01", "batch.json")

            with self._connect() as conn:
                self._queue_item(
                    conn,
                    local_path=zip_path,
                    source_root=self.derived_dir,
                    rel_source=zip_path.name,
                    archive_rel=remote_zip,
                    category="bundle_zip",
                    cycle=1,
                    day=None,
                    capture_utc=self._now_fn().isoformat(),
                    is_original=False,
                    mutable=False,
                )
                self._queue_item(
                    conn,
                    local_path=bundle_out / "batch.json",
                    source_root=bundle_out,
                    rel_source="batch.json",
                    archive_rel=remote_manifest,
                    category="bundle_file",
                    cycle=1,
                    day=None,
                    capture_utc=self._now_fn().isoformat(),
                    is_original=False,
                    mutable=False,
                )
                conn.execute(
                    """
                    INSERT INTO bundle_state(cycle, bundle_dir, batch_sha256, zip_path, zip_sha256, remote_zip_rel, verified_utc)
                    VALUES (1,?,?,?,?,?,?)
                    ON CONFLICT(cycle) DO UPDATE SET
                        zip_path=excluded.zip_path,
                        zip_sha256=excluded.zip_sha256,
                        remote_zip_rel=excluded.remote_zip_rel,
                        verified_utc=excluded.verified_utc
                    """,
                    (str(bundle_out), batch_sha, str(zip_path), zip_sha, remote_zip, self._now_fn().isoformat()),
                )

            return {
                "cycle": 1,
                "bundle_dir": str(bundle_out),
                "batch_sha256": batch_sha,
                "zip_path": str(zip_path),
                "zip_sha256": zip_sha,
                "counts": res["counts"],
            }
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def poll_return_inbox(self) -> Dict[str, Any]:
        """Poll Drive 03_Calibration/02_Return_Inbox and stage a single valid v3 config by hash.

        Never activates or applies the configuration; only stages it for human operator review.
        """
        if self.backend is None:
            return {"status": "offline_dry_run"}
        inbox_rel = self._remote_prefix("03_Calibration", "02_Return_Inbox")
        pointer_path = self.inbox_dir / "staged.json"

        try:
            entries = [e for e in self.backend.list_dir(inbox_rel, include_hashes=True) if not e.is_dir]
        except drv.ArchiveTransportError as exc:
            with self._connect() as conn:
                self._record_alert(
                    conn,
                    severity="warning",
                    code="inbox_poll_failed",
                    message=f"Unable to list Return Inbox: {exc}",
                )
            return {"status": "error", "error": str(exc)}

        json_entries = [e for e in entries if e.name.lower().endswith(".json")]
        non_json = [e for e in entries if not e.name.lower().endswith(".json")]

        def _save_inbox(status: str, *, error: Optional[str] = None, entry: Optional[drv.RemoteEntry] = None, staged_path: Optional[Path] = None, sha: Optional[str] = None, summary: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            now_iso = self._now_fn().isoformat()
            payload = {
                "status": status,
                "error": error,
                "remote_rel": entry.path if entry else None,
                "remote_name": entry.name if entry else None,
                "staged_path": str(staged_path) if staged_path else None,
                "sha256": sha,
                "size_bytes": entry.size if entry else None,
                "remote_md5": entry.md5 if entry else None,
                "staged_utc": now_iso if staged_path else None,
                "config_summary": summary,
            }
            atomic_write_json(pointer_path, payload)
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO inbox_state(
                        id, remote_rel, remote_name, staged_path, sha256, size_bytes,
                        remote_md5, staged_utc, status, error, config_summary_json
                    ) VALUES (1,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                        remote_rel=excluded.remote_rel,
                        remote_name=excluded.remote_name,
                        staged_path=excluded.staged_path,
                        sha256=excluded.sha256,
                        size_bytes=excluded.size_bytes,
                        remote_md5=excluded.remote_md5,
                        staged_utc=excluded.staged_utc,
                        status=excluded.status,
                        error=excluded.error,
                        config_summary_json=excluded.config_summary_json
                    """,
                    (
                        payload["remote_rel"],
                        payload["remote_name"],
                        payload["staged_path"],
                        payload["sha256"],
                        payload["size_bytes"],
                        payload["remote_md5"],
                        payload["staged_utc"],
                        status,
                        error,
                        json.dumps(summary) if summary else None,
                    ),
                )
            return payload

        if non_json:
            return _save_inbox("rejected", error=f"Unexpected non-JSON file(s) in Return Inbox: {', '.join(e.name for e in non_json[:3])}")
        if len(json_entries) == 0:
            return _save_inbox("empty")
        if len(json_entries) > 1:
            return _save_inbox(
                "ambiguous",
                error=f"Return Inbox contains {len(json_entries)} JSON files; keep exactly 1 approved v3 JSON file.",
            )

        entry = json_entries[0]
        if entry.size <= 0 or entry.size > drv.MAX_INBOX_BYTES:
            return _save_inbox(
                "rejected",
                entry=entry,
                error=f"Inbox file size {entry.size} exceeds allowed limit ({drv.MAX_INBOX_BYTES} bytes).",
            )

        tmp_dl = self.inbox_dir / ".inbox_download.tmp"
        try:
            _dl_size, _dl_sha, _dl_md5 = self.backend.download_file(
                entry.path,
                tmp_dl,
                max_bytes=drv.MAX_INBOX_BYTES,
            )
            raw_text = tmp_dl.read_text(encoding="utf-8")
            norm_bytes = cc.normalize_config_text(raw_text)
            obj = cc.loads_strict_json(norm_bytes)
            cc.validate_reviewed_v3(obj)
            canonical_sha = hashlib.sha256(norm_bytes).hexdigest()
            staged_file = self.inbox_dir / f"{canonical_sha}.json"
            if not staged_file.exists():
                atomic_write_bytes(staged_file, norm_bytes)
            summary = {
                "schema": obj["schema"],
                "approved_by": obj["approved_by"],
                "approved_utc": obj["approved_utc"],
                "parent_sha256": obj["parent_sha256"],
                "batch_sha256": obj["source"]["batch_sha256"],
                "note": obj.get("note", ""),
            }
            return _save_inbox("staged", entry=entry, staged_path=staged_file, sha=canonical_sha, summary=summary)
        except Exception as exc:
            return _save_inbox("rejected", entry=entry, error=f"Invalid v3 config in Return Inbox: {exc}")
        finally:
            tmp_dl.unlink(missing_ok=True)

    def mirror_approved_config_history(self) -> Dict[str, Any]:
        """Mirror authorized local active config and history into Drive 03_Calibration (read-only)."""
        state_dir = Path(self.config.get("state_dir") or cc.DEFAULT_STATE_DIR).expanduser().resolve()
        if not state_dir.is_dir():
            return {"mirrored": 0}
        mirrored = 0
        with self._connect() as conn:
            active_path = state_dir / "active.json"
            if active_path.is_file() and not active_path.is_symlink():
                sha = drv.sha256_file(active_path)
                rel = self._remote_prefix("03_Calibration", "03_Approved_Configurations", f"active_{sha[:12]}.json")
                if self._queue_item(
                    conn,
                    local_path=active_path,
                    source_root=state_dir,
                    rel_source="active.json",
                    archive_rel=rel,
                    category="config_archive",
                    cycle=None,
                    day=None,
                    capture_utc=self._now_fn().isoformat(),
                    is_original=False,
                    mutable=False,
                ):
                    mirrored += 1
            hist_path = state_dir / "history.jsonl"
            if hist_path.is_file() and not hist_path.is_symlink():
                rel = self._remote_prefix("03_Calibration", "04_Configuration_History", "history.jsonl")
                if self._queue_item(
                    conn,
                    local_path=hist_path,
                    source_root=state_dir,
                    rel_source="history.jsonl",
                    archive_rel=rel,
                    category="report",
                    cycle=None,
                    day=None,
                    capture_utc=self._now_fn().isoformat(),
                    is_original=False,
                    mutable=True,
                ):
                    mirrored += 1
        return {"mirrored": mirrored}

    def generate_reports(self) -> Dict[str, Any]:
        """Generate Master_Inventory.csv, Backup_Verification.csv, Missing_Data_Report.csv, Experiment_Summary.csv."""
        now_dt = self._now_fn()
        master_path = self.reports_dir / "Master_Inventory.csv"
        backup_path = self.reports_dir / "Backup_Verification.csv"
        missing_path = self.reports_dir / "Missing_Data_Report.csv"
        summary_path = self.reports_dir / "Experiment_Summary.csv"

        with self._connect() as conn:
            day_rows = conn.execute("SELECT * FROM day_stats ORDER BY cycle ASC, day ASC").fetchall()
            item_rows = conn.execute("SELECT * FROM archive_items ORDER BY id ASC").fetchall()

            # 1. Master_Inventory.csv
            with master_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([
                    "Cycle", "Day", "Date_PHT", "Photos", "Expected_Photos_Full_Day",
                    "Audio_Files", "Vision_Records", "Audio_Records", "Sensor_Records",
                    "Missing_Photo_Gaps", "Max_Gap_Seconds", "Timelapse_Status", "Backup_Status",
                ])
                for dr in day_rows:
                    c, d = int(dr["cycle"]), int(dr["day"])
                    unverified = conn.execute(
                        "SELECT COUNT(*) AS n FROM archive_items WHERE cycle=? AND day=? AND status IN ('queued','failed')",
                        (c, d),
                    ).fetchone()["n"]
                    verified = conn.execute(
                        "SELECT COUNT(*) AS n FROM archive_items WHERE cycle=? AND day=? AND status IN ('verified','deleted')",
                        (c, d),
                    ).fetchone()["n"]
                    bstat = "Verified" if (verified > 0 and unverified == 0) else ("Pending" if unverified > 0 else "No_Data")
                    w.writerow([
                        f"C{c:02d}", f"D{d:02d}", dr["date_pht"], dr["photos_count"],
                        EXPECTED_PHOTOS_PER_FULL_DAY, dr["audio_files_count"],
                        dr["vision_records"], dr["audio_records"], dr["sensor_records"],
                        dr["missing_photo_gaps"], dr["max_gap_s"], dr["timelapse_status"], bstat,
                    ])

            # 2. Backup_Verification.csv
            with backup_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([
                    "Archive_Path", "Original_Rel_Path", "Category", "Cycle", "Day",
                    "Capture_UTC", "Size_Bytes", "SHA256", "MD5", "Status",
                    "Drive_Verified_UTC", "Second_Backup_Verified_UTC", "Local_Deleted_UTC", "Last_Error",
                ])
                for ir in item_rows:
                    w.writerow([
                        ir["archive_rel"], ir["rel_source"], ir["category"], ir["cycle"], ir["day"],
                        ir["capture_utc"], ir["size_bytes"], ir["sha256"], ir["md5"], ir["status"],
                        ir["remote_verified_utc"] or "", ir["second_backup_verified_utc"] or "",
                        ir["local_deleted_utc"] or "", ir["last_error"] or "",
                    ])

            # 3. Missing_Data_Report.csv
            with missing_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["Cycle", "Day", "Date_PHT", "Photos", "Expected_Full_Day", "Status", "Gaps_Over_120s", "Max_Gap_Seconds"])
                for dr in day_rows:
                    c, d = int(dr["cycle"]), int(dr["day"])
                    cfg = (self.config.get("cycles") or {}).get(str(c)) or {}
                    started_dt = parse_utc(cfg["started_utc"]) if cfg.get("started_utc") else None
                    is_closed = bool(started_dt and now_dt >= started_dt + timedelta(days=d))
                    if not is_closed:
                        dstat = "In_Progress"
                    elif int(dr["photos_count"]) == 0:
                        dstat = "No_Photos"
                    elif int(dr["photos_count"]) < EXPECTED_PHOTOS_PER_FULL_DAY or int(dr["missing_photo_gaps"]) > 0:
                        dstat = "Incomplete_With_Gaps"
                    else:
                        dstat = "Complete"
                    w.writerow([
                        f"C{c:02d}", f"D{d:02d}", dr["date_pht"], dr["photos_count"],
                        EXPECTED_PHOTOS_PER_FULL_DAY, dstat, dr["missing_photo_gaps"], dr["max_gap_s"],
                    ])

            # 4. Experiment_Summary.csv
            with summary_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["Cycle", "Role", "Enabled", "Started_UTC", "Days_Recorded", "Total_Photos", "Total_Audio", "Verified_Items", "Failed_Items"])
                for c in (1, 2, 3, 4):
                    cfg = (self.config.get("cycles") or {}).get(str(c)) or {}
                    role = "Calibration" if c == 1 else "Validation"
                    c_days = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(photos_count),0) AS p, COALESCE(SUM(audio_files_count),0) AS a FROM day_stats WHERE cycle=?", (c,)).fetchone()
                    ver = conn.execute("SELECT COUNT(*) AS n FROM archive_items WHERE cycle=? AND status IN ('verified','deleted')", (c,)).fetchone()["n"]
                    fail = conn.execute("SELECT COUNT(*) AS n FROM archive_items WHERE cycle=? AND status='failed'", (c,)).fetchone()["n"]
                    w.writerow([
                        f"C{c:02d}", role, bool(cfg.get("enabled")), cfg.get("started_utc") or "",
                        c_days["n"], c_days["p"], c_days["a"], ver, fail,
                    ])

            for rpath in (master_path, backup_path, missing_path, summary_path):
                self._queue_item(
                    conn,
                    local_path=rpath,
                    source_root=self.reports_dir,
                    rel_source=rpath.name,
                    archive_rel=self._remote_prefix("00_Inventory", rpath.name),
                    category="report",
                    cycle=None,
                    day=None,
                    capture_utc=now_dt.isoformat(),
                    is_original=False,
                    mutable=True,
                )

        return {"reports": [str(master_path), str(backup_path), str(missing_path), str(summary_path)]}

    def write_status_snapshot(self) -> Dict[str, Any]:
        """Write bounded atomic status.json for the Pi operator UI and Hermes monitoring."""
        now_dt = self._now_fn()
        usage = shutil.disk_usage(self.archive_dir)
        free_gb = round(usage.free / (1024 ** 3), 2)
        total_gb = round(usage.total / (1024 ** 3), 2)
        low_disk = free_gb < self.min_free_gb

        with self._connect() as conn:
            if low_disk:
                self._record_alert(
                    conn,
                    severity="error",
                    code="low_disk",
                    message=f"Low local disk space: {free_gb} GB free (threshold {self.min_free_gb} GB).",
                )
            else:
                self._resolve_alert_code(conn, "low_disk")

            q_counts = {"queued": 0, "verified": 0, "failed": 0, "deleted": 0}
            for row in conn.execute("SELECT status, COUNT(*) AS n FROM archive_items GROUP BY status").fetchall():
                if row["status"] in q_counts:
                    q_counts[row["status"]] = int(row["n"])

            lv = conn.execute("SELECT v FROM meta_kv WHERE k='last_verified_utc'").fetchone()
            bundle_row = conn.execute("SELECT * FROM bundle_state WHERE cycle=1").fetchone()
            inbox_row = conn.execute("SELECT * FROM inbox_state WHERE id=1").fetchone()
            tl_done = conn.execute("SELECT COUNT(*) AS n FROM day_stats WHERE timelapse_status='complete'").fetchone()["n"]
            tl_nophoto = conn.execute("SELECT COUNT(*) AS n FROM day_stats WHERE timelapse_status='no_photos'").fetchone()["n"]
            alert_rows = conn.execute(
                "SELECT severity, code, cycle, day, message, created_utc FROM alerts WHERE resolved_utc IS NULL ORDER BY id DESC LIMIT 12"
            ).fetchall()

        drive_about = self.backend.about() if self.backend is not None else None
        drive_free_gb = (
            round(drive_about["free"] / (1024 ** 3), 2)
            if drive_about and isinstance(drive_about.get("free"), (int, float))
            else None
        )

        inbox_info = None
        if inbox_row is not None:
            inbox_info = {
                "status": inbox_row["status"],
                "remote_name": inbox_row["remote_name"],
                "sha256": inbox_row["sha256"],
                "staged_utc": inbox_row["staged_utc"],
                "error": inbox_row["error"],
                "summary": json.loads(inbox_row["config_summary_json"]) if inbox_row["config_summary_json"] else None,
            }

        bundle_info = None
        if bundle_row is not None:
            bundle_info = {
                "cycle": 1,
                "batch_sha256": bundle_row["batch_sha256"],
                "zip_sha256": bundle_row["zip_sha256"],
                "verified_utc": bundle_row["verified_utc"],
                "review_released_utc": bundle_row["review_released_utc"],
            }

        status = {
            "schema": STATUS_SCHEMA,
            "updated_utc": now_dt.isoformat(),
            "study_id": self.study_id,
            "mode": "drive_active" if self.backend is not None else "offline_dry_run",
            "cleanup_enabled": self.cleanup_enabled,
            "retention_hours": self.retention_hours,
            "second_backup_configured": bool(self.config.get("second_backup_root")),
            "disk": {
                "free_gb": free_gb,
                "total_gb": total_gb,
                "min_free_gb": self.min_free_gb,
                "low_disk": low_disk,
            },
            "drive": {
                "configured": self.backend is not None,
                "reachable": drive_about is not None if self.backend is not None else False,
                "free_gb": drive_free_gb,
                "last_verified_utc": lv["v"] if lv else None,
            },
            "queue": q_counts,
            "timelapses": {
                "daily_complete": int(tl_done),
                "no_photo_days": int(tl_nophoto),
            },
            "bundle": bundle_info,
            "inbox": inbox_info,
            "alerts": [dict(r) for r in alert_rows],
        }
        atomic_write_json(self.status_path, status)
        return status

    def run_tick(self, *, execute_delete: bool = False) -> Dict[str, Any]:
        """Run one complete, lock-protected background archive cycle."""
        with self._exclusive_lock():
            ingested = []
            for c in (1, 2, 3, 4):
                ingested.append(self.ingest_cycle(c))
            timelapses = self.generate_timelapses()
            self.mirror_approved_config_history()
            reports = self.generate_reports()
            synced = self.sync_pending()
            second = self.verify_second_backup()
            retention = self.run_retention(execute_delete=execute_delete)
            inbox = self.poll_return_inbox()
            status = self.write_status_snapshot()
            return {
                "ingested": ingested,
                "timelapses": timelapses,
                "reports": reports,
                "synced": synced,
                "second_backup": second,
                "retention": retention,
                "inbox": inbox,
                "status": status,
            }


def read_safe_status(archive_dir: Path, *, max_age_s: float = 3600.0) -> Dict[str, Any]:
    """Read bounded archive status.json + inbox pointer safely for operator_server.py."""
    base = Path(archive_dir).expanduser().resolve()
    status_path = base / "status.json"
    if not status_path.is_file() or status_path.is_symlink():
        return {"available": False, "reason": "not_configured"}
    try:
        if status_path.stat().st_size > 128 * 1024:
            return {"available": False, "reason": "status_too_large"}
        data = json.loads(status_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != STATUS_SCHEMA:
            return {"available": False, "reason": "invalid_schema"}
        updated_raw = data.get("updated_utc")
        stale = False
        age_s = None
        if isinstance(updated_raw, str):
            age_s = max(0.0, (utc_now() - parse_utc(updated_raw)).total_seconds())
            stale = age_s > max_age_s
        return {
            "available": True,
            "stale": stale,
            "age_s": round(age_s, 1) if age_s is not None else None,
            **data,
        }
    except Exception:
        return {"available": False, "reason": "unreadable_status"}


def load_staged_inbox_raw(archive_dir: Path, *, expected_sha256: str) -> Tuple[str, Dict[str, Any]]:
    """Load exact staged v3 JSON text from archive_dir/inbox by verified SHA-256."""
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        raise ValueError("expected_sha256 must be a 64-character lowercase SHA-256 hex digest")
    base = Path(archive_dir).expanduser().resolve()
    inbox_dir = base / "inbox"
    pointer_path = inbox_dir / "staged.json"
    if not pointer_path.is_file() or pointer_path.is_symlink():
        raise ValueError("no staged Return Inbox configuration is available")
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    if pointer.get("status") != "staged":
        raise ValueError(f"Return Inbox is not in staged state (status={pointer.get('status')!r})")
    if pointer.get("sha256") != expected_sha256:
        raise ValueError("Return Inbox changed since last refresh; reload status before previewing")
    staged_file = drv.reject_symlink_chain(inbox_dir / f"{expected_sha256}.json", inbox_dir)
    if not staged_file.is_file():
        raise ValueError("staged Return Inbox file is missing on disk")
    if staged_file.stat().st_size > drv.MAX_INBOX_BYTES:
        raise ValueError("staged Return Inbox file exceeds maximum size")
    raw_bytes = staged_file.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError("staged Return Inbox file failed SHA-256 integrity re-check")
    return raw_bytes.decode("utf-8"), pointer
