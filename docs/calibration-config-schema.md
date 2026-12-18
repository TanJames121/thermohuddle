# Approved Calibration Config (`thermohuddle.config.v2`)

Versioned, human-approved, reversible runtime parameters for Eyes (`th_visiond.py`) and Ears (`th_audiod.py`). A config's identity is the SHA-256 digest of its exact UTF-8 file bytes (no self-hash field, no canonicalization).

## Schema

Every key at every level is required; unknown or missing keys are rejected.

```json
{
  "schema": "thermohuddle.config.v2",
  "version": 1,
  "parent_sha256": null,
  "created_utc": "2026-12-18T00:00:00+00:00",
  "approved_by": "name",
  "approved_utc": "2026-12-18T00:00:00+00:00",
  "note": "",
  "source": {
    "cycle": 1,
    "batch_sha256": null,
    "frames_labelled": null,
    "audio_windows_labelled": null
  },
  "models": {
    "eyes_sha256": "009da90b9b796c2e284ecf90510c5e63c5e3fd8c438d0e7e6fa4b2d501d5f363",
    "ears_sha256": "1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55"
  },
  "eyes": {
    "counting_threshold": 0.40,
    "iou": 0.50,
    "lighting": {
      "min_mean_luma": 15.0,
      "max_mean_luma": 240.0,
      "min_std_luma": 5.0,
      "max_dark_frac": 0.90,
      "max_bright_frac": 0.85
    }
  },
  "ears": {
    "threshold": 0.9059,
    "vote_k": 3,
    "vote_n": 5,
    "fan_blank_s": 600,
    "quiet_floor_db": -55.0
  },
  "baseline": {
    "eyes_counting_threshold": 0.40,
    "ears_threshold": 0.9059,
    "vote": [3, 5]
  }
}
```

## Bounds

- `eyes.counting_threshold`: `[0.05, 0.95]`
- `eyes.iou`: `(0, 1]`
- `eyes.lighting`: `min_mean_luma ∈ [0, 100]`, `max_mean_luma ∈ [150, 255]`, `min_std_luma ∈ [0, 50]`, `max_dark_frac ∈ (0, 1]`, `max_bright_frac ∈ (0, 1]`
- `ears.threshold`: `[0.5, 0.995]`
- `ears.vote_k`, `ears.vote_n`: integers with `1 <= vote_k <= vote_n <= 10`
- `ears.fan_blank_s`: `[0, 3600]`
- `ears.quiet_floor_db`: `[-90, -20]`

## State Directory & Cycle Freezing

Managed by `pipeline/calibration_config.py` (default `~/thermohuddle-config`, mode `0700`):

- `versions/<sha256>.json`: immutable copy of exact config bytes.
- `active.json`: currently active SHA and activation UTC.
- `lock.json`: `{"cycle": int|null, "frozen_sha": str|null}`.
- `history.jsonl`: append-only audit log of `activate`, `rollback`, `start-cycle`, and `abort-cycle`.

### CLI

```bash
python3 pipeline/calibration_config.py baseline --out baseline.json --by "Your Name"
python3 pipeline/calibration_config.py activate baseline.json --by "Your Name"
python3 pipeline/calibration_config.py start-cycle 1 --by "Your Name"
# After Cycle 1 review & approval:
python3 pipeline/calibration_config.py activate calibrated_v2.json --by "Your Name"
python3 pipeline/calibration_config.py start-cycle 2 --by "Your Name"   # freezes config for Cycles 2-4
python3 pipeline/calibration_config.py rollback --by "Your Name"        # refused while frozen
python3 pipeline/calibration_config.py abort-cycle --reason "..." --by "Your Name"  # only unlock path
```
