"""Versioned, reversible, cycle-frozen calibration config management (v2 + v3)."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time

SCHEMA = "thermohuddle.config.v2"
SCHEMA_V3 = "thermohuddle.config.v3"
SUPPORTED_SCHEMAS = (SCHEMA, SCHEMA_V3)
DEFAULT_STATE_DIR = Path.home() / "thermohuddle-config"

EYES_ONNX_SHA = "009da90b9b796c2e284ecf90510c5e63c5e3fd8c438d0e7e6fa4b2d501d5f363"
EARS_ONNX_SHA = "1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55"

DEFAULT_LIGHTING_GATES = {
    "min_mean_luma": 15.0,
    "max_mean_luma": 240.0,
    "min_std_luma": 5.0,
    "max_dark_frac": 0.90,
    "max_bright_frac": 0.85,
}

DEFAULT_EYES = {
    "counting_threshold": 0.40,
    "iou": 0.50,
    "lighting": dict(DEFAULT_LIGHTING_GATES),
}

DEFAULT_EARS = {
    "threshold": 0.9059,
    "vote_k": 3,
    "vote_n": 5,
    "fan_blank_s": 600,
    "quiet_floor_db": -55.0,
}

DEFAULT_BEHAVIOR = {
    "clumping_r_max": 0.75,
    "dispersion_r_min": 1.15,
    "voice_ratio_min": 0.20,
}

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

_TOP_KEYS = {
    "schema",
    "version",
    "parent_sha256",
    "created_utc",
    "approved_by",
    "approved_utc",
    "note",
    "source",
    "models",
    "eyes",
    "ears",
    "baseline",
}
_TOP_KEYS_V3 = _TOP_KEYS | {"behavior"}
_SOURCE_KEYS = {"cycle", "batch_sha256", "frames_labelled", "audio_windows_labelled"}
_MODELS_KEYS = {"eyes_sha256", "ears_sha256"}
_EYES_KEYS = {"counting_threshold", "iou", "lighting"}
_LIGHTING_KEYS = {
    "min_mean_luma",
    "max_mean_luma",
    "min_std_luma",
    "max_dark_frac",
    "max_bright_frac",
}
_EARS_KEYS = {"threshold", "vote_k", "vote_n", "fan_blank_s", "quiet_floor_db"}
_BASELINE_KEYS = {"eyes_counting_threshold", "ears_threshold", "vote"}
_BEHAVIOR_KEYS = {"clumping_r_max", "dispersion_r_min", "voice_ratio_min"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_int(val) -> bool:
    return type(val) is int


def _is_num(val) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


def _check_keys(obj, expected: set, label: str) -> None:
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    actual = set(obj.keys())
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing {missing}")
        if extra:
            parts.append(f"unknown {extra}")
        raise ValueError(f"{label} key mismatch: {', '.join(parts)}")


def _check_sha(val, label: str, *, allow_none: bool = False) -> None:
    if val is None and allow_none:
        return
    if not isinstance(val, str) or not _SHA_RE.match(val):
        raise ValueError(f"{label} must be 64 lowercase hex characters")


def _check_utc(val, label: str) -> None:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{label} must be an ISO-8601 UTC string")
    try:
        parsed = datetime.fromisoformat(val)
    except ValueError as exc:
        raise ValueError(f"{label} is not valid ISO-8601: {exc}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include timezone offset")


def _check_range(val, lo: float, hi: float, label: str, *, lo_inclusive: bool = True, hi_inclusive: bool = True) -> None:
    if not _is_num(val):
        raise ValueError(f"{label} must be a finite number")
    ok_lo = val >= lo if lo_inclusive else val > lo
    ok_hi = val <= hi if hi_inclusive else val < hi
    if not (ok_lo and ok_hi):
        left = "[" if lo_inclusive else "("
        right = "]" if hi_inclusive else ")"
        raise ValueError(f"{label} must be in {left}{lo}, {hi}{right}")


def _check_nonempty_str(val, label: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return val.strip()


def normalize_config_text(text: str) -> bytes:
    """Normalize pasted/uploaded config text so CRLF and outer whitespace match exported bytes."""
    if not isinstance(text, str):
        raise ValueError("config text must be a string")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("config text is empty")
    return (normalized + "\n").encode("utf-8")


def _no_dup_object_pairs(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def _reject_constant(token: str):
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def loads_strict_json(raw: bytes | str):
    """Parse JSON while rejecting duplicate keys and NaN/Infinity constants."""
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_dup_object_pairs,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def get_behavior_settings(cfg: dict) -> dict:
    """Return effective behavior thresholds for v2 (defaults) or v3 configs."""
    beh = cfg.get("behavior") if isinstance(cfg, dict) else None
    if isinstance(beh, dict):
        return {
            "clumping_r_max": float(beh["clumping_r_max"]),
            "dispersion_r_min": float(beh["dispersion_r_min"]),
            "voice_ratio_min": float(beh["voice_ratio_min"]),
        }
    return dict(DEFAULT_BEHAVIOR)


def validate(obj) -> None:
    """Validate a thermohuddle.config.v2 or thermohuddle.config.v3 dictionary."""
    if not isinstance(obj, dict):
        raise ValueError("config must be an object")
    schema = obj.get("schema")
    if schema not in SUPPORTED_SCHEMAS:
        raise ValueError(f"schema must be {SCHEMA!r} or {SCHEMA_V3!r}")
    is_v3 = schema == SCHEMA_V3
    _check_keys(obj, _TOP_KEYS_V3 if is_v3 else _TOP_KEYS, "config")
    if not _is_int(obj["version"]) or obj["version"] < (3 if is_v3 else 1):
        raise ValueError("version must be an integer >= 3" if is_v3 else "version must be an integer >= 1")
    _check_sha(obj["parent_sha256"], "parent_sha256", allow_none=True)
    _check_utc(obj["created_utc"], "created_utc")
    approver = _check_nonempty_str(obj["approved_by"], "approved_by")
    if len(approver) > 60:
        raise ValueError("approved_by must be <= 60 characters")
    _check_utc(obj["approved_utc"], "approved_utc")
    if not isinstance(obj["note"], str) or len(obj["note"]) > 500:
        raise ValueError("note must be a string <= 500 characters")

    src = obj["source"]
    _check_keys(src, _SOURCE_KEYS, "source")
    if src["cycle"] is not None and (not _is_int(src["cycle"]) or src["cycle"] not in (1, 2, 3, 4)):
        raise ValueError("source.cycle must be null or 1..4")
    _check_sha(src["batch_sha256"], "source.batch_sha256", allow_none=True)
    for k in ("frames_labelled", "audio_windows_labelled"):
        if src[k] is not None and (not _is_int(src[k]) or src[k] < 0):
            raise ValueError(f"source.{k} must be null or integer >= 0")

    models = obj["models"]
    _check_keys(models, _MODELS_KEYS, "models")
    _check_sha(models["eyes_sha256"], "models.eyes_sha256")
    _check_sha(models["ears_sha256"], "models.ears_sha256")

    eyes = obj["eyes"]
    _check_keys(eyes, _EYES_KEYS, "eyes")
    _check_range(eyes["counting_threshold"], 0.05, 0.95, "eyes.counting_threshold")
    _check_range(eyes["iou"], 0.0, 1.0, "eyes.iou", lo_inclusive=False)

    light = eyes["lighting"]
    _check_keys(light, _LIGHTING_KEYS, "eyes.lighting")
    _check_range(light["min_mean_luma"], 0.0, 100.0, "eyes.lighting.min_mean_luma")
    _check_range(light["max_mean_luma"], 150.0, 255.0, "eyes.lighting.max_mean_luma")
    _check_range(light["min_std_luma"], 0.0, 50.0, "eyes.lighting.min_std_luma")
    _check_range(light["max_dark_frac"], 0.0, 1.0, "eyes.lighting.max_dark_frac", lo_inclusive=False)
    _check_range(light["max_bright_frac"], 0.0, 1.0, "eyes.lighting.max_bright_frac", lo_inclusive=False)

    ears = obj["ears"]
    _check_keys(ears, _EARS_KEYS, "ears")
    _check_range(ears["threshold"], 0.5, 0.995, "ears.threshold")
    vk, vn = ears["vote_k"], ears["vote_n"]
    if not (_is_int(vk) and _is_int(vn) and 1 <= vk <= vn <= 10):
        raise ValueError("ears.vote_k and ears.vote_n must be integers with 1 <= vote_k <= vote_n <= 10")
    _check_range(ears["fan_blank_s"], 0.0, 3600.0, "ears.fan_blank_s")
    _check_range(ears["quiet_floor_db"], -90.0, -20.0, "ears.quiet_floor_db")

    base = obj["baseline"]
    _check_keys(base, _BASELINE_KEYS, "baseline")
    _check_range(base["eyes_counting_threshold"], 0.05, 0.95, "baseline.eyes_counting_threshold")
    _check_range(base["ears_threshold"], 0.5, 0.995, "baseline.ears_threshold")
    vote = base["vote"]
    if (
        not isinstance(vote, list)
        or len(vote) != 2
        or not (_is_int(vote[0]) and _is_int(vote[1]) and 1 <= vote[0] <= vote[1] <= 10)
    ):
        raise ValueError("baseline.vote must be [k, n] integers with 1 <= k <= n <= 10")

    if is_v3:
        beh = obj["behavior"]
        _check_keys(beh, _BEHAVIOR_KEYS, "behavior")
        _check_range(beh["clumping_r_max"], 0.60, 0.90, "behavior.clumping_r_max")
        _check_range(beh["dispersion_r_min"], 1.05, 1.35, "behavior.dispersion_r_min")
        _check_range(beh["voice_ratio_min"], 0.05, 0.60, "behavior.voice_ratio_min")
        if beh["clumping_r_max"] >= beh["dispersion_r_min"]:
            raise ValueError("behavior.clumping_r_max must be < behavior.dispersion_r_min")


def validate_reviewed_v3(obj) -> None:
    """Strict validation for operator-imported reviewed Cycle 1 v3 configs."""
    validate(obj)
    if obj["schema"] != SCHEMA_V3:
        raise ValueError(f"import requires reviewed schema {SCHEMA_V3!r} (got {obj['schema']!r})")
    if obj["parent_sha256"] is None:
        raise ValueError("reviewed v3 config must include parent_sha256")
    src = obj["source"]
    if src["cycle"] != 1:
        raise ValueError("reviewed v3 config must come from real Cycle 1 (source.cycle == 1)")
    if src["batch_sha256"] is None:
        raise ValueError("reviewed v3 config must include source.batch_sha256")
    if not (_is_int(src["frames_labelled"]) and src["frames_labelled"] >= 1):
        raise ValueError("reviewed v3 config must have source.frames_labelled >= 1")
    if not (_is_int(src["audio_windows_labelled"]) and src["audio_windows_labelled"] >= 1):
        raise ValueError("reviewed v3 config must have source.audio_windows_labelled >= 1")
    if obj["models"]["eyes_sha256"] != EYES_ONNX_SHA:
        raise ValueError("models.eyes_sha256 does not match pinned YOLO11n ONNX digest")
    if obj["models"]["ears_sha256"] != EARS_ONNX_SHA:
        raise ValueError("models.ears_sha256 does not match pinned TinyDistressCNN ONNX digest")


def make_baseline(*, by: str, note: str = "Initial baseline defaults before Cycle 1 search") -> dict:
    """Build a version-1 baseline config from current code defaults."""
    approver = _check_nonempty_str(by, "by")
    now = _utc_now()
    cfg = {
        "schema": SCHEMA,
        "version": 1,
        "parent_sha256": None,
        "created_utc": now,
        "approved_by": approver,
        "approved_utc": now,
        "note": note,
        "source": {
            "cycle": 1,
            "batch_sha256": None,
            "frames_labelled": None,
            "audio_windows_labelled": None,
        },
        "models": {
            "eyes_sha256": EYES_ONNX_SHA,
            "ears_sha256": EARS_ONNX_SHA,
        },
        "eyes": {
            "counting_threshold": DEFAULT_EYES["counting_threshold"],
            "iou": DEFAULT_EYES["iou"],
            "lighting": dict(DEFAULT_LIGHTING_GATES),
        },
        "ears": dict(DEFAULT_EARS),
        "baseline": {
            "eyes_counting_threshold": DEFAULT_EYES["counting_threshold"],
            "ears_threshold": DEFAULT_EARS["threshold"],
            "vote": [DEFAULT_EARS["vote_k"], DEFAULT_EARS["vote_n"]],
        },
    }
    validate(cfg)
    return cfg


def write_baseline(out_path, *, by: str, note: str = "Initial baseline defaults before Cycle 1 search"):
    """Write a baseline config file and return (config_dict, sha256)."""
    cfg = make_baseline(by=by, note=note)
    raw = (json.dumps(cfg, indent=2, allow_nan=False) + "\n").encode("utf-8")
    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(out, raw)
    return cfg, hashlib.sha256(raw).hexdigest()


def _ensure_state_dir(state_dir) -> Path:
    root = Path(state_dir).expanduser()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "versions").mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, obj: dict) -> None:
    raw = (json.dumps(obj, indent=2, allow_nan=False) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)


def _read_lock(root: Path) -> dict:
    lock_path = root / "lock.json"
    if not lock_path.exists():
        return {"cycle": None, "frozen_sha": None}
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data.keys()) != {"cycle", "frozen_sha"}:
        raise ValueError("corrupted lock.json")
    return data


def _read_active_meta(root: Path):
    active_path = root / "active.json"
    if not active_path.exists():
        return None
    data = json.loads(active_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "sha" not in data:
        raise ValueError("corrupted active.json")
    _check_sha(data["sha"], "active.sha")
    return data


def _append_history(root: Path, *, action: str, sha, cycle, by: str, reason: str = "") -> None:
    entry = {
        "utc": _utc_now(),
        "action": action,
        "sha": sha,
        "cycle": cycle,
        "by": by,
        "reason": reason,
    }
    line = (json.dumps(entry, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
    hist = root / "history.jsonl"
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(hist, flags, 0o600), "ab") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def read_history(state_dir) -> list:
    root = Path(state_dir).expanduser()
    hist = root / "history.jsonl"
    if not hist.exists():
        return []
    entries = []
    for line in hist.read_text(encoding="utf-8").splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def _check_not_frozen(lock: dict) -> None:
    if lock["cycle"] is not None and lock["cycle"] >= 2:
        raise ValueError(
            f"config is frozen for cycle {lock['cycle']} (sha {lock['frozen_sha']}); "
            "use abort-cycle with a reason to unlock"
        )


@contextmanager
def state_lock(state_dir, timeout_s: float = 10.0):
    """Cross-process exclusive lock for state_dir mutations (CLI + local operator API)."""
    root = _ensure_state_dir(state_dir)
    lock_file = root / ".state.lock"
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    fd = None
    while True:
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode("utf-8"))
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise ValueError(f"state directory is busy (lock held: {lock_file})")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(lock_file)
        except OSError:
            pass


def worker_ack_path(state_dir, worker: str) -> Path:
    if worker not in ("vision", "audio"):
        raise ValueError("worker must be 'vision' or 'audio'")
    return Path(state_dir).expanduser() / "runtime" / f"{worker}.ack.json"


def write_worker_ack(
    state_dir,
    worker: str,
    *,
    config_sha256,
    model_sha256: str,
    effective: dict,
    pid: int | None = None,
    ts: float | None = None,
) -> Path:
    """Atomically record a fresh runtime acknowledgement after worker processing."""
    path = worker_ack_path(state_dir, worker)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    now_ts = float(time.time() if ts is None else ts)
    payload = {
        "worker": worker,
        "pid": int(os.getpid() if pid is None else pid),
        "ts": round(now_ts, 3),
        "utc": datetime.fromtimestamp(now_ts, timezone.utc).isoformat(),
        "config_sha256": config_sha256,
        "model_sha256": model_sha256,
        "effective": effective,
    }
    _atomic_write_json(path, payload)
    return path


def read_worker_ack(state_dir, worker: str) -> dict | None:
    path = worker_ack_path(state_dir, worker)
    if not path.is_file():
        return None
    try:
        data = loads_strict_json(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("worker") != worker:
        return None
    return data


def activate(state_dir, file_path, *, by: str) -> str:
    """Validate and activate a config file; returns its SHA-256."""
    actor = _check_nonempty_str(by, "by")
    src = Path(file_path).expanduser()
    raw = src.read_bytes()
    obj = loads_strict_json(raw)
    validate(obj)
    sha = hashlib.sha256(raw).hexdigest()

    with state_lock(state_dir):
        root = _ensure_state_dir(state_dir)
        lock = _read_lock(root)
        _check_not_frozen(lock)

        version_path = root / "versions" / f"{sha}.json"
        if not version_path.exists():
            _atomic_write_bytes(version_path, raw)
        elif hashlib.sha256(version_path.read_bytes()).hexdigest() != sha:
            raise ValueError(f"stored version file corrupted for {sha}")

        _atomic_write_json(root / "active.json", {"sha": sha, "activated_utc": _utc_now()})
        _append_history(root, action="activate", sha=sha, cycle=lock["cycle"], by=actor, reason=obj.get("note", ""))
    return sha


def rollback(state_dir, *, by: str) -> str:
    """Reactivate the previous distinct active SHA from history; refused when frozen."""
    actor = _check_nonempty_str(by, "by")
    with state_lock(state_dir):
        root = _ensure_state_dir(state_dir)
        lock = _read_lock(root)
        _check_not_frozen(lock)

        active = _read_active_meta(root)
        if active is None:
            raise ValueError("no active config to roll back from")
        current_sha = active["sha"]

        prev_sha = None
        for entry in reversed(read_history(root)):
            if entry.get("action") in ("activate", "rollback") and entry.get("sha") and entry["sha"] != current_sha:
                prev_sha = entry["sha"]
                break
        if prev_sha is None:
            raise ValueError("no previous config version in history to roll back to")

        version_path = root / "versions" / f"{prev_sha}.json"
        if not version_path.exists():
            raise ValueError(f"previous version file missing: {prev_sha}")
        raw = version_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != prev_sha:
            raise ValueError(f"previous version file hash mismatch: {prev_sha}")
        validate(loads_strict_json(raw))

        _atomic_write_json(root / "active.json", {"sha": prev_sha, "activated_utc": _utc_now()})
        _append_history(
            root,
            action="rollback",
            sha=prev_sha,
            cycle=lock["cycle"],
            by=actor,
            reason=f"rollback from {current_sha}",
        )
    return prev_sha


def start_cycle(state_dir, cycle: int, *, by: str) -> dict:
    """Transition state dir to cycle 1..4, freezing active config for cycles 2..4."""
    actor = _check_nonempty_str(by, "by")
    if not _is_int(cycle) or cycle not in (1, 2, 3, 4):
        raise ValueError("cycle must be an integer 1..4")
    root = _ensure_state_dir(state_dir)
    lock = _read_lock(root)

    if lock["cycle"] is not None and cycle <= lock["cycle"]:
        raise ValueError(f"cycle cannot move backwards or repeat (current={lock['cycle']}, requested={cycle})")

    active = _read_active_meta(root)
    active_sha = active["sha"] if active else None

    if cycle >= 2:
        if active_sha is None:
            raise ValueError(f"cycle {cycle} requires an active approved config")
        # Verify active bytes and lock integrity before advancing
        _, verified_sha, _ = load_active(root)
        if lock["frozen_sha"] is None:
            frozen_sha = verified_sha
        else:
            if verified_sha != lock["frozen_sha"]:
                raise ValueError(
                    f"active config {verified_sha} differs from frozen_sha {lock['frozen_sha']}"
                )
            frozen_sha = lock["frozen_sha"]
    else:
        frozen_sha = None

    new_lock = {"cycle": cycle, "frozen_sha": frozen_sha}
    _atomic_write_json(root / "lock.json", new_lock)
    _append_history(root, action="start-cycle", sha=active_sha, cycle=cycle, by=actor)
    return new_lock


def abort_cycle(state_dir, *, reason: str, by: str) -> dict:
    """Unlock a frozen cycle and record the invalidation reason in history."""
    actor = _check_nonempty_str(by, "by")
    clean_reason = _check_nonempty_str(reason, "reason")
    root = _ensure_state_dir(state_dir)
    lock = _read_lock(root)
    active = _read_active_meta(root)
    active_sha = active["sha"] if active else None
    old_cycle = lock["cycle"]
    new_lock = {"cycle": None, "frozen_sha": None}
    _atomic_write_json(root / "lock.json", new_lock)
    _append_history(root, action="abort-cycle", sha=active_sha, cycle=old_cycle, by=actor, reason=clean_reason)
    return new_lock


def load_active(state_dir):
    """Load and verify the active config; returns (config_dict, sha256, lock_dict)."""
    root = Path(state_dir).expanduser()
    active = _read_active_meta(root)
    if active is None:
        raise ValueError(f"no active config in {root}")
    sha = active["sha"]
    lock = _read_lock(root)
    if lock["frozen_sha"] is not None and lock["frozen_sha"] != sha:
        raise ValueError(
            f"active config {sha} does not match frozen_sha {lock['frozen_sha']} (cycle {lock['cycle']})"
        )
    version_path = root / "versions" / f"{sha}.json"
    if not version_path.exists():
        raise ValueError(f"active version file missing: {version_path}")
    raw = version_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != sha:
        raise ValueError(f"config file hash mismatch: expected {sha}, got {actual_sha}")
    cfg = loads_strict_json(raw)
    validate(cfg)
    return cfg, sha, lock


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_base = sub.add_parser("baseline", help="Write a version-1 baseline config from code defaults")
    p_base.add_argument("--out", type=Path, required=True)
    p_base.add_argument("--by", required=True)
    p_base.add_argument("--note", default="Initial baseline defaults before Cycle 1 search")

    p_act = sub.add_parser("activate", help="Validate and activate a config file")
    p_act.add_argument("file", type=Path)
    p_act.add_argument("--by", required=True)

    p_rb = sub.add_parser("rollback", help="Roll back to the previous distinct active config")
    p_rb.add_argument("--by", required=True)

    p_sc = sub.add_parser("start-cycle", help="Start cycle 1..4 (freezes config for cycles 2..4)")
    p_sc.add_argument("cycle", type=int, choices=(1, 2, 3, 4))
    p_sc.add_argument("--by", required=True)

    p_ab = sub.add_parser("abort-cycle", help="Invalidate and unlock the current cycle")
    p_ab.add_argument("--reason", required=True)
    p_ab.add_argument("--by", required=True)

    sub.add_parser("show", help="Print active config SHA and lock status")
    sub.add_parser("history", help="Print append-only config history")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "baseline":
            _, sha = write_baseline(args.out, by=args.by, note=args.note)
            print(json.dumps({"out": str(args.out), "sha256": sha}))
        elif args.cmd == "activate":
            sha = activate(args.state_dir, args.file, by=args.by)
            print(json.dumps({"action": "activate", "sha256": sha}))
        elif args.cmd == "rollback":
            sha = rollback(args.state_dir, by=args.by)
            print(json.dumps({"action": "rollback", "sha256": sha}))
        elif args.cmd == "start-cycle":
            lock = start_cycle(args.state_dir, args.cycle, by=args.by)
            print(json.dumps({"action": "start-cycle", **lock}))
        elif args.cmd == "abort-cycle":
            lock = abort_cycle(args.state_dir, reason=args.reason, by=args.by)
            print(json.dumps({"action": "abort-cycle", **lock}))
        elif args.cmd == "show":
            cfg, sha, lock = load_active(args.state_dir)
            print(json.dumps({"sha256": sha, "version": cfg["version"], "lock": lock, "eyes": cfg["eyes"], "ears": cfg["ears"]}))
        elif args.cmd == "history":
            for entry in read_history(args.state_dir):
                print(json.dumps(entry))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
