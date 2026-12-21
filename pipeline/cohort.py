"""Persistent cohort Day 1..14 age tracking and advisory cross-referencing (pure stdlib).

Zero AI imports so th-sensord can safely import this module.
Tracks elapsed 24-hour UTC intervals from an explicitly started Day 1 cohort.
"""
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, Mapping, Optional, Tuple

COHORT_SCHEMA = "thermohuddle.cohort.v1"
DEFAULT_STATE_DIR = Path.home() / "thermohuddle-config"
MAX_STUDY_DAY = 14
SECONDS_PER_DAY = 86400.0

_REQUIRED_KEYS = {
    "schema",
    "cohort_id",
    "started_utc",
    "started_by",
    "note",
    "last_observed_utc",
    "last_observed_day",
}


def cohort_path(state_dir: Path | str = DEFAULT_STATE_DIR) -> Path:
    return Path(state_dir).expanduser() / "cohort.json"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be an ISO-8601 UTC string")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} is not valid ISO-8601: {exc}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"{label} must include a timezone offset")
    return dt.astimezone(timezone.utc)


def _check_nonempty_str(value: Any, label: str, max_len: int = 80) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValueError(f"{label} must be at most {max_len} characters")
    return cleaned


def _provisional_floor_target(day: int) -> float:
    clamped = max(1, min(MAX_STUDY_DAY, int(day)))
    frac = (clamped - 1) / max(1, MAX_STUDY_DAY - 1)
    return round(34.0 + (29.0 - 34.0) * frac, 3)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".cohort.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_record(obj: Any) -> dict:
    if not isinstance(obj, dict):
        raise ValueError("cohort record must be a JSON object")
    if set(obj.keys()) != _REQUIRED_KEYS:
        raise ValueError("cohort record key mismatch")
    if obj["schema"] != COHORT_SCHEMA:
        raise ValueError(f"cohort schema must be {COHORT_SCHEMA!r}")
    _check_nonempty_str(obj["cohort_id"], "cohort_id", max_len=64)
    started_dt = _parse_utc(obj["started_utc"], "started_utc")
    _check_nonempty_str(obj["started_by"], "started_by", max_len=60)
    if not isinstance(obj["note"], str) or len(obj["note"]) > 500:
        raise ValueError("note must be a string <= 500 chars")
    last_dt = _parse_utc(obj["last_observed_utc"], "last_observed_utc")
    if last_dt < started_dt:
        raise ValueError("last_observed_utc precedes started_utc")
    last_day = obj["last_observed_day"]
    if type(last_day) is not int or not (1 <= last_day <= MAX_STUDY_DAY):
        raise ValueError(f"last_observed_day must be an integer 1..{MAX_STUDY_DAY}")
    return obj


def _build_record(
    *,
    by: str,
    started_utc: Optional[str] = None,
    note: str = "",
    cohort_id: Optional[str] = None,
) -> dict:
    operator = _check_nonempty_str(by, "by", max_len=60)
    if not isinstance(note, str) or len(note) > 500:
        raise ValueError("note must be a string <= 500 chars")
    dt = _parse_utc(started_utc, "started_utc") if started_utc is not None else _utc_now()
    iso = dt.isoformat()
    cid = _check_nonempty_str(cohort_id, "cohort_id", max_len=64) if cohort_id is not None else f"cohort-{dt.strftime('%Y%m%dT%H%M%SZ')}"
    rec = {
        "schema": COHORT_SCHEMA,
        "cohort_id": cid,
        "started_utc": iso,
        "started_by": operator,
        "note": note,
        "last_observed_utc": iso,
        "last_observed_day": 1,
    }
    return _validate_record(rec)


def start_cohort(
    state_dir: Path | str = DEFAULT_STATE_DIR,
    *,
    by: str,
    started_utc: Optional[str] = None,
    note: str = "",
    cohort_id: Optional[str] = None,
) -> dict:
    """Explicitly start Day 1 for a new cohort. Refuses if a cohort already exists."""
    path = cohort_path(state_dir)
    if path.exists():
        raise ValueError("cohort already exists; use explicit reset_cohort with expected_started_utc")
    rec = _build_record(by=by, started_utc=started_utc, note=note, cohort_id=cohort_id)
    _atomic_write_json(path, rec)
    return rec


def reset_cohort(
    state_dir: Path | str = DEFAULT_STATE_DIR,
    *,
    by: str,
    expected_started_utc: str,
    started_utc: Optional[str] = None,
    note: str = "",
    cohort_id: Optional[str] = None,
) -> dict:
    """Explicitly reset cohort Day 1 after verifying expected prior started_utc."""
    path = cohort_path(state_dir)
    if not path.is_file():
        raise ValueError("no existing cohort to reset; use start_cohort instead")
    try:
        existing = _validate_record(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"existing cohort file is corrupt: {exc}") from exc
    if existing["started_utc"] != expected_started_utc:
        raise ValueError(
            f"expected_started_utc mismatch: got {expected_started_utc!r}, "
            f"active is {existing['started_utc']!r}"
        )
    rec = _build_record(by=by, started_utc=started_utc, note=note, cohort_id=cohort_id)
    _atomic_write_json(path, rec)
    return rec


def evaluate_cohort(
    state_dir: Path | str = DEFAULT_STATE_DIR,
    *,
    now_utc: Optional[datetime] = None,
    persist_high_water: bool = False,
) -> dict:
    """Evaluate current cohort age from elapsed 86400-second UTC intervals.

    Returns explicit status: active | missing | corrupt | clock_rollback | post_study.
    Never silently resets to Day 1 and never extrapolates past Day 14.
    """
    path = cohort_path(state_dir)
    now_dt = (now_utc.astimezone(timezone.utc) if now_utc is not None else _utc_now())

    if not path.exists():
        return {
            "status": "missing",
            "day": None,
            "elapsed_days": None,
            "started_utc": None,
            "started_by": None,
            "cohort_id": None,
            "note": None,
            "provisional_floor_target_c": None,
            "air_band_validated": False,
            "eligible_for_target": False,
            "reason": "Cohort Day 1 has not been started.",
        }

    try:
        rec = _validate_record(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "status": "corrupt",
            "day": None,
            "elapsed_days": None,
            "started_utc": None,
            "started_by": None,
            "cohort_id": None,
            "note": None,
            "provisional_floor_target_c": None,
            "air_band_validated": False,
            "eligible_for_target": False,
            "reason": f"Cohort file is corrupt: {exc}",
        }

    started_dt = _parse_utc(rec["started_utc"], "started_utc")
    last_dt = _parse_utc(rec["last_observed_utc"], "last_observed_utc")
    last_day = rec["last_observed_day"]
    elapsed_s = (now_dt - started_dt).total_seconds()
    elapsed_days = round(elapsed_s / SECONDS_PER_DAY, 4)

    base = {
        "started_utc": rec["started_utc"],
        "started_by": rec["started_by"],
        "cohort_id": rec["cohort_id"],
        "note": rec["note"],
        "elapsed_days": elapsed_days,
        "air_band_validated": False,
    }

    if elapsed_s < 0.0 or now_dt < last_dt:
        return {
            **base,
            "status": "clock_rollback",
            "day": None,
            "provisional_floor_target_c": None,
            "eligible_for_target": False,
            "reason": (
                f"System clock ({now_dt.isoformat()}) precedes cohort start or last observed time "
                f"({rec['last_observed_utc']})."
            ),
        }

    raw_day = int(elapsed_s // SECONDS_PER_DAY) + 1
    if raw_day < last_day:
        return {
            **base,
            "status": "clock_rollback",
            "day": None,
            "provisional_floor_target_c": None,
            "eligible_for_target": False,
            "reason": f"Computed day {raw_day} precedes last recorded day {last_day}.",
        }

    if raw_day > MAX_STUDY_DAY:
        return {
            **base,
            "status": "post_study",
            "day": None,
            "provisional_floor_target_c": None,
            "eligible_for_target": False,
            "reason": f"Elapsed age exceeds Day {MAX_STUDY_DAY} study schedule (day {raw_day}); no extrapolation.",
        }

    if persist_high_water and (raw_day > last_day or (now_dt - last_dt).total_seconds() >= 60.0):
        updated = dict(rec, last_observed_utc=now_dt.isoformat(), last_observed_day=raw_day)
        try:
            _atomic_write_json(path, updated)
        except OSError:
            pass

    return {
        **base,
        "status": "active",
        "day": raw_day,
        "provisional_floor_target_c": _provisional_floor_target(raw_day),
        "eligible_for_target": True,
        "reason": f"Day {raw_day} of {MAX_STUDY_DAY} (provisional floor schedule; air band unvalidated).",
    }


def _finite_temp(val: Any) -> Optional[float]:
    if type(val) in (int, float) and math.isfinite(val) and -40.0 <= float(val) < 85.0:
        return float(val)
    return None


def corroborate_advisory(
    *,
    floor_c: Optional[Mapping[str, Any]],
    ambient_temp_c: Any = None,
    humidity_pct: Any = None,
    day: Optional[int] = None,
    provisional_floor_target_c: Optional[float] = None,
    spatial_state: Optional[str] = None,
    mapped: bool = False,
    feeding_bias_detected: bool = False,
    audio_distress: Optional[bool] = None,
    air_limits: Optional[Tuple[float, float]] = None,
    floor_band_c: float = 1.0,
) -> Dict[str, Any]:
    """Cross-reference zone A-D floor temps, air/RH, age floor schedule, behavior, and distress.

    Advisory only: never commands heater or fan.
    - Never infers heat stress from dispersion alone without warm floor/air evidence.
    - Explicitly marks air comfort band unavailable unless validated air_limits are provided.
    - Audio distress escalates urgency only, never determines heating direction.
    """
    zones: Dict[str, Optional[float]] = {}
    for z in "ABCD":
        raw = (floor_c or {}).get(z) if isinstance(floor_c, Mapping) else None
        zones[z] = _finite_temp(raw)
    valid_floors = [v for v in zones.values() if v is not None]
    air = _finite_temp(ambient_temp_c)
    rh = float(humidity_pct) if type(humidity_pct) in (int, float) and 0.0 <= float(humidity_pct) <= 100.0 else None

    target = provisional_floor_target_c
    if target is None and type(day) is int and 1 <= day <= MAX_STUDY_DAY:
        target = _provisional_floor_target(day)

    if air_limits is not None:
        air_lo, air_hi = float(air_limits[0]), float(air_limits[1])
        if air is None:
            air_band_status = "sensor_missing"
        elif air < air_lo:
            air_band_status = "cool"
        elif air > air_hi:
            air_band_status = "warm"
        else:
            air_band_status = "in_band"
    else:
        air_band_status = "unavailable"

    floor_status = "unavailable"
    zone_status: Dict[str, str] = {}
    if target is not None and valid_floors:
        for z, v in zones.items():
            if v is None:
                zone_status[z] = "missing"
            elif v < target - floor_band_c:
                zone_status[z] = "cool"
            elif v > target + floor_band_c:
                zone_status[z] = "warm"
            else:
                zone_status[z] = "on_target"
        min_f, max_f = min(valid_floors), max(valid_floors)
        if max_f > target + floor_band_c and min_f < target - floor_band_c:
            floor_status = "gradient_conflict"
        elif min_f < target - floor_band_c:
            floor_status = "cool"
        elif max_f > target + floor_band_c:
            floor_status = "warm"
        else:
            floor_status = "on_target"
    else:
        for z, v in zones.items():
            zone_status[z] = "missing" if v is None else "unreferenced"

    behavior = spatial_state if mapped and spatial_state in ("clumped", "dispersed", "normal") else "unavailable"
    flags = []
    assessment = "insufficient_data"

    if not valid_floors or target is None:
        flags.append("missing_thermal_or_age_reference")
    if not mapped or behavior == "unavailable":
        flags.append("spatial_mapping_unavailable")
    if air_band_status == "unavailable":
        flags.append("air_comfort_band_unvalidated")

    if behavior == "clumped":
        if feeding_bias_detected:
            assessment = "possible_feeding_or_drinking_cluster"
            flags.append("feeding_bias")
        elif floor_status == "cool":
            assessment = "cold_corroborated"
        elif floor_status == "gradient_conflict":
            assessment = "possible_draft_or_uneven_floor"
            flags.append("floor_gradient")
        elif floor_status == "warm":
            assessment = "conflict_clumping_on_warm_floor"
            flags.append("thermal_behavior_conflict")
        elif floor_status == "on_target":
            assessment = "clumping_near_target_check_draft_or_sensor"
            flags.append("possible_draft")
        else:
            assessment = "clumping_without_thermal_reference"
    elif behavior == "dispersed":
        if floor_status == "warm" or air_band_status == "warm":
            assessment = "heat_stress_corroborated"
        elif floor_status == "cool":
            assessment = "conflict_dispersed_on_cool_floor"
            flags.append("thermal_behavior_conflict")
        else:
            # Dispersion alone is NOT proof of heat stress
            assessment = "dispersed_without_warm_thermal_evidence"
    elif behavior == "normal":
        if floor_status in ("cool", "warm", "gradient_conflict"):
            assessment = f"thermal_{floor_status}_normal_behavior"
        elif floor_status == "on_target":
            assessment = "comfortable_corroborated"
        else:
            assessment = "normal_behavior_unreferenced"

    urgency = "normal"
    if assessment in ("cold_corroborated", "heat_stress_corroborated", "possible_draft_or_uneven_floor",
                      "conflict_clumping_on_warm_floor", "conflict_dispersed_on_cool_floor"):
        urgency = "elevated"
    if audio_distress is True:
        flags.append("audio_distress_present")
        urgency = "urgent" if urgency == "elevated" else "elevated"

    return {
        "advisory_only": True,
        "day": day,
        "provisional_floor_target_c": target,
        "floor_c": zones,
        "zone_status": zone_status,
        "floor_status": floor_status,
        "ambient_temp_c": air,
        "humidity_pct": rh,
        "air_band_status": air_band_status,
        "spatial_state": behavior,
        "audio_distress": bool(audio_distress) if audio_distress is not None else None,
        "assessment": assessment,
        "urgency": urgency,
        "flags": flags,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show current cohort age status")

    p_start = sub.add_parser("start", help="Start Day 1 for a new cohort")
    p_start.add_argument("--by", required=True)
    p_start.add_argument("--started-utc", default=None)
    p_start.add_argument("--note", default="")
    p_start.add_argument("--cohort-id", default=None)

    p_reset = sub.add_parser("reset", help="Reset Day 1 with expected prior started_utc")
    p_reset.add_argument("--by", required=True)
    p_reset.add_argument("--expected-started-utc", required=True)
    p_reset.add_argument("--started-utc", default=None)
    p_reset.add_argument("--note", default="")
    p_reset.add_argument("--cohort-id", default=None)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "status":
            res = evaluate_cohort(args.state_dir)
        elif args.cmd == "start":
            res = start_cohort(
                args.state_dir,
                by=args.by,
                started_utc=args.started_utc,
                note=args.note,
                cohort_id=args.cohort_id,
            )
        else:
            res = reset_cohort(
                args.state_dir,
                by=args.by,
                expected_started_utc=args.expected_started_utc,
                started_utc=args.started_utc,
                note=args.note,
                cohort_id=args.cohort_id,
            )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        return 2
    print(json.dumps(res, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
