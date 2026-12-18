"""Package rotated Cycle-1 calibration JSONL + referenced media into a thermohuddle.batch.v1 bundle."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import shutil


def _iter_stream_files(src: Path, stream: str):
    prefix = f"{stream}.jsonl"
    backups = []
    for p in src.iterdir():
        if p.name.startswith(prefix + "."):
            suffix = p.name[len(prefix) + 1 :]
            if suffix.isdigit():
                backups.append((int(suffix), p))
    # Oldest backup (highest index) first, then current file last
    backups.sort(key=lambda item: item[0], reverse=True)
    ordered = [p for _, p in backups]
    current = src / prefix
    if current.is_file():
        ordered.append(current)
    return ordered


def _percentiles(values):
    nums = sorted(float(v) for v in values if type(v) in (int, float) and math.isfinite(v))
    if not nums:
        return {"count": 0, "p5": None, "p50": None, "p95": None}

    def pct(q: float) -> float:
        idx = (len(nums) - 1) * q
        lo = math.floor(idx)
        hi = math.ceil(idx)
        if lo == hi:
            return round(nums[lo], 4)
        return round(nums[lo] + (nums[hi] - nums[lo]) * (idx - lo), 4)

    return {"count": len(nums), "p5": pct(0.05), "p50": pct(0.50), "p95": pct(0.95)}


def _copy_media(src: Path, out: Path, rel_path: str):
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    src_file = src / rel
    if not src_file.is_file():
        return None
    data = src_file.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    dst_file = out / rel
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_file, dst_file)
    copied_sha = hashlib.sha256(dst_file.read_bytes()).hexdigest()
    if copied_sha != sha:
        raise ValueError(f"copied media hash mismatch for {rel_path}")
    return sha


def build_bundle(src_dir, out_dir) -> dict:
    src = Path(src_dir).expanduser()
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    seen = set()
    counts = {
        "vision_total": 0,
        "vision_with_media": 0,
        "audio_total": 0,
        "audio_with_media": 0,
        "duplicates_skipped": 0,
        "malformed_lines": 0,
        "non_v2_skipped": 0,
        "missing_media": 0,
    }
    cycles = set()
    config_shas = set()
    files_sha = {}
    vision_media_records = []
    audio_media_records = []

    lighting_reasons = Counter()
    luma_means = []
    blur_vars = []

    audio_fan_masked = 0
    level_db_by_fan = {"fan_on_true": [], "fan_on_false": [], "fan_on_null": []}

    for stream in ("vision", "audio"):
        for path in _iter_stream_files(src, stream):
            raw_text = path.read_text(encoding="utf-8", errors="replace")
            for line in raw_text.splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    counts["malformed_lines"] += 1
                    continue
                if not isinstance(rec, dict) or rec.get("stream") != stream or not isinstance(rec.get("utc"), str):
                    counts["malformed_lines"] += 1
                    continue
                if rec.get("schema_version") != 2:
                    counts["non_v2_skipped"] += 1
                    continue
                key = (stream, rec["utc"])
                if key in seen:
                    counts["duplicates_skipped"] += 1
                    continue
                seen.add(key)

                if rec.get("cycle") is not None:
                    cycles.add(rec["cycle"])
                if rec.get("config_sha256"):
                    config_shas.add(rec["config_sha256"])

                pred = rec.get("prediction") or {}
                media_rel = pred.get("media")
                has_media = False
                if isinstance(media_rel, str) and media_rel.strip():
                    sha = _copy_media(src, out, media_rel)
                    if sha is None:
                        counts["missing_media"] += 1
                    else:
                        files_sha[Path(media_rel).as_posix()] = sha
                        has_media = True

                if stream == "vision":
                    counts["vision_total"] += 1
                    reason = pred.get("lighting_reason") or "unknown"
                    lighting_reasons[reason] += 1
                    q = pred.get("quality") or {}
                    if "luma_mean" in q:
                        luma_means.append(q["luma_mean"])
                    if "blur_var" in q:
                        blur_vars.append(q["blur_var"])
                    if has_media:
                        counts["vision_with_media"] += 1
                        vision_media_records.append(rec)
                else:
                    counts["audio_total"] += 1
                    if pred.get("fan_blanked"):
                        audio_fan_masked += 1
                    sensors = rec.get("sensors") or {}
                    fan_on = sensors.get("fan_on")
                    bucket = (
                        "fan_on_true"
                        if fan_on is True
                        else "fan_on_false"
                        if fan_on is False
                        else "fan_on_null"
                    )
                    if pred.get("level_db") is not None:
                        level_db_by_fan[bucket].append(pred["level_db"])
                    if has_media:
                        counts["audio_with_media"] += 1
                        audio_media_records.append(rec)

    audio_total = counts["audio_total"]
    batch = {
        "schema": "thermohuddle.batch.v1",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "cycles": sorted(cycles),
        "config_sha256s": sorted(config_shas),
        "counts": counts,
        "files": dict(sorted(files_sha.items())),
        "vision": vision_media_records,
        "audio": audio_media_records,
        "summary": {
            "vision": {
                "frames": counts["vision_total"],
                "lighting_reason": dict(sorted(lighting_reasons.items())),
                "luma_mean": _percentiles(luma_means),
                "blur_var": _percentiles(blur_vars),
            },
            "audio": {
                "blocks": audio_total,
                "fan_masked_frac": round(audio_fan_masked / audio_total, 4) if audio_total else None,
                "level_db": {k: _percentiles(v) for k, v in level_db_by_fan.items()},
            },
        },
    }
    (out / "batch.json").write_text(json.dumps(batch, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return {"out": str(out), "counts": counts, "cycles": batch["cycles"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("src", type=Path, help="Calibration capture directory containing vision.jsonl/audio.jsonl")
    parser.add_argument("out", type=Path, help="Output directory for batch.json and copied media/")
    args = parser.parse_args(argv)
    report = build_bundle(args.src, args.out)
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
