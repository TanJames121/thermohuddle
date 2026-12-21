# Hermes Runbook — ThermoHuddle Calibration (practice + Cycle 1)

> **Read this entire file before running any command.**
> - **Branch:** `feature/calibration-config`
> - **Owner:** James (software / backend)
> - **Date:** 2026-12-18

---

## §0 What This Is

- **Method:** Adaptive Multimodal Self-Calibration with Human-in-the-Loop Validation.
- **Study design:** **4 cycles × 12 chicks = 48 chicks total.**
- **Thermal authority boundary:** Camera and microphone have **zero physical actuator authority** (including zero behavioral temperature trim). Proposed heating is governed strictly by deterministic thermal sensors (all 4 DS18B20 floor probes + valid DHT22), valid Flock Age, and safety interlocks; software remains observation-only with no physical relay switching.
- **Cycle 1 (Calibration):** Eyes (YOLO11n v3 pinned ONNX) and Ears (ONNX distress CNN primary, MFCC secondary) log **schema-v2 JSONL capture records** plus sample JPEG frames and WAV clips. James reviews the bundle in the calibration website on PC across **5 blind human checks** (6 evaluated dimensions: visible chick count, independent clumping & dispersion labels, chick/not-chick boxes, chick vocalization, and distress calls) and approves **one** versioned **`thermohuddle.config.v3`** deployment file.
- **Cycles 2–4 (Frozen Validation):** `pipeline/calibration_config.py` locks the active config and refuses `activate` or `rollback` while `cycle >= 2`.
- **No retraining on the Pi.** Pinned ONNX weights stay fixed; only these runtime decision thresholds change between Cycle 1 and Cycles 2–4:
  - **Eyes:** counting threshold, IoU, lighting/image-quality gates.
  - **Behavior (`behavior`):** `clumping_r_max`, `dispersion_r_min`, `voice_ratio_min`.
  - **Ears:** distress threshold, `k`-of-`n` vote window, fan blanking duration, quiet floor.

---

## §1 Hard Rules

1. **No code edits, commits, pushes, merges, or branch switches** unless James explicitly asks.
2. **Never touch** `th-sensord`, heaters, relays, ESP32 firmware, 220 V wiring, or `deploy/systemd/`.
3. **Never stop or restart a running systemd service** without asking James first.
4. **Keep practice isolated:** practice captures stay in `~/th-practice/` and practice config state stays in `~/thermohuddle-config-practice/`. **Never** activate a practice config into `~/thermohuddle-config/`. **Never** run `start-cycle` on `~/thermohuddle-config/` unless James explicitly says `"start Cycle N"`.
5. **Practice / internet images are rehearsal only** and must **never** be used to choose real brooder thresholds.
6. **Circuit breaker:** max **3 attempts** per step; if the **same fix fails twice**, stop immediately and report the exact error.
7. **Check flags first:** run each tool with `--help` before first use, follow its actual flags, and report any discrepancy against this runbook.

---

## §2 Sync Repo and Run Tests

```bash
cd ~/thermohuddle
git status --short
```

- **STOP** and report if `git status --short` shows any modified files. Do **not** stash or discard anything.
- If the working tree is clean:

```bash
git fetch origin && git checkout feature/calibration-config && git pull --ff-only
PY=~/thermohuddle-ai-env/bin/python3
$PY -m unittest discover -s tests -p "test_*.py"
```

- Expected: `OK` (skipped tests are fine).
- If the venv (`$PY`) is missing, or any test fails, **STOP** and report the failing test names and traceback tail.

---

## §3 Verify Pinned Models

Check SHA-256 digests of both pinned ONNX models:

```bash
sha256sum ~/thermohuddle-models/vision_v1/best.onnx ~/thermohuddle-models/audio_v1/chick_distress.onnx
```

Expected hashes:
- `~/thermohuddle-models/vision_v1/best.onnx`: `009da90b9b796c2e284ecf90510c5e63c5e3fd8c438d0e7e6fa4b2d501d5f363`
- `~/thermohuddle-models/audio_v1/chick_distress.onnx`: `1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55`

If either file is missing or does not match:
1. Ask James to copy `thermohuddle_v3_yolo11n_bundle.zip` and `thermohuddle_audio_v1_bundle.zip` to `~/` via WinSCP or USB.
2. Unpack and re-hash:

```bash
mkdir -p ~/thermohuddle-models/vision_v1 ~/thermohuddle-models/audio_v1
unzip -o ~/thermohuddle_v3_yolo11n_bundle.zip -d ~/thermohuddle-models/vision_v1
unzip -o ~/thermohuddle_audio_v1_bundle.zip -d ~/thermohuddle-models/audio_v1
sha256sum ~/thermohuddle-models/vision_v1/best.onnx ~/thermohuddle-models/audio_v1/chick_distress.onnx
```

---

## §4 Check Free Disk Space

```bash
df -h ~
```

- **Practice:** at least **1 GB** free.
- **Real Cycle 1:** at least **10 GB** free.
- Rough daily storage estimates:
  - Vision JPEGs (`--media-every 60`): ~150–250 MB/day
  - Audio WAVs (`--audio-sample-every 300`): ~30 MB/day
  - Rotated JSONL (`--calibration-max-mb 64 --calibration-backups 50`): capped at ~3.3 GB per stream (64 MB × 51 files)

---

## §5 Practice A — Still-Image Replay (No Camera, No ArUco)

- **Preferred source:** the held-out labeled test split on the Pi (`~/Desktop/Thesis/training/datasets/vision/merged-chick-detect/test`), because `replay_images.py` reports MAE against `labels/*.txt`.
- **Alternative:** James places 30–50 overhead brooder-style photos in `~/th-practice/web-images/` (including a few empty-brooder, feeder, and hand negatives). Note: close-up single-chick photos will be filtered out by the max box-height size gate — that is expected.

Check `--help` first, then run replay and bundle:

```bash
$PY tools/replay_images.py --help
$PY tools/calibration_bundle.py --help

SRC=~/Desktop/Thesis/training/datasets/vision/merged-chick-detect/test
# Or: SRC=~/th-practice/web-images
$PY tools/replay_images.py "$SRC" --out ~/th-practice/replay1 --score-floor 0.05
$PY tools/calibration_bundle.py ~/th-practice/replay1 ~/th-practice/replay1-bundle
```

Report the JSON summary from both commands.

---

## §6 Practice B — Live Camera + INMP441 Mic (No ArUco, 10 Min)

Without ArUco markers, `th_visiond.py` logs `mapped: false` and counts over the full frame — acceptable for rehearsal only.

1. Initialize isolated practice config state (`--state-dir` goes **before** the subcommand):

```bash
CFG=~/thermohuddle-config-practice
mkdir -p ~/th-practice
$PY pipeline/calibration_config.py --state-dir "$CFG" baseline --out ~/th-practice/baseline-v1.json --by hermes
$PY pipeline/calibration_config.py --state-dir "$CFG" activate ~/th-practice/baseline-v1.json --by hermes
$PY pipeline/calibration_config.py --state-dir "$CFG" show
```

2. Ensure `~/.config/thermohuddle/vision.json` exists and uses `onnx`:

```bash
if [ ! -f ~/.config/thermohuddle/vision.json ]; then
  mkdir -p ~/.config/thermohuddle
  cp deploy/vision_v1.example.json ~/.config/thermohuddle/vision.json
fi
```

Verify `"backend": "onnx"` inside `~/.config/thermohuddle/vision.json`.

3. Check if background daemons are already running:

```bash
systemctl --user is-active th-visiond th-audiod
```

If either is `active`, **ask James before stopping it**.

4. Check `--help` on both daemons, then run in two terminals or `tmux` (~10 min):

- **Vision terminal:**
```bash
$PY pipeline/th_visiond.py \
  --config ~/.config/thermohuddle/vision.json \
  --approved-config "$CFG" \
  --calibration-dir ~/th-practice/live1 \
  --score-floor 0.05 \
  --media-every 60 \
  --calibration-max-mb 64 \
  --calibration-backups 50 \
  --seconds 600
```

- **Audio terminal:**
```bash
$PY pipeline/th_audiod.py \
  --offline \
  --model-dir ~/thermohuddle-models/audio_v1 \
  --approved-config "$CFG" \
  --calibration-dir ~/th-practice/live1 \
  --audio-media \
  --audio-sample-every 60 \
  --calibration-max-mb 64 \
  --calibration-backups 50 \
  --blocks 200
```

Notes:
- `--blocks` is the number of audio windows to capture (verify with `--help`).
- If no microphone is found, run `arecord -l` and pass `--device <name>`.
- In `--offline` mode, fan state is unknown so audio evidence is masked; that is expected for practice. Real runs use MQTT (no `--offline`).
- During the 10-minute run, move objects under the camera and play chick distress audio from a phone near the INMP441 mic to exercise both streams.

5. Bundle the live practice capture:

```bash
$PY tools/calibration_bundle.py ~/th-practice/live1 ~/th-practice/live1-bundle
```

---

## §7 Real Cycle 1 — ONLY When James Says `"start Cycle 1"`

**Do NOT run any command in §7 without explicit instruction from James.**

### Prerequisites
- 4 ArUco markers (`DICT_4X4_50`, IDs `0–3`) printed on paper via `$PY tools/prebuy.py markers ~/th-practice/markers` and mounted matte at the brooder floor corners.
- 12 chicks placed in the brooder.
- At least **10 GB** free disk space (`df -h ~`).
- Unit test suite (§2) passing.

### Setup & Launch
1. Initialize and start Cycle 1 in the real state directory:

```bash
REAL=~/thermohuddle-config
$PY pipeline/calibration_config.py --state-dir "$REAL" baseline --out ~/thermohuddle-config-baseline-v1.json --by james
$PY pipeline/calibration_config.py --state-dir "$REAL" activate ~/thermohuddle-config-baseline-v1.json --by james
$PY pipeline/calibration_config.py --state-dir "$REAL" start-cycle 1 --by james
```

2. Run `th_visiond.py` and `th_audiod.py` as in §6, with these changes:
   - Use `--approved-config "$REAL" --calibration-dir ~/th-cal/cycle1 --cycle 1` (do **not** hardcode `--experiment-day 1`; let cohort Day tracking and the 40-day archive pipeline label each day from `started_utc` in PHT).
   - **Remove** `--offline` on `th_audiod.py`
   - Set `--audio-sample-every 300`
   - **Remove** `--seconds` and `--blocks` so both run continuously
   - For automated Google Drive backup, 40-day inventory CSVs, daily/cycle/defense timelapses, and the Drive Return Inbox, follow [`docs/hermes/ARCHIVE-RUNBOOK.md`](ARCHIVE-RUNBOOK.md) (note: the `th-archive` timer does **not** capture camera or mic data automatically, and `archive_config.json` starts with all cycles disabled).

3. Check `df -h ~` daily (or inspect the **Storage & Backup** card in the Pi operator UI).
4. At the end of Cycle 1, build **one** review bundle manifest for James to copy to PC and **keep the original local `~/th-cal/cycle1-bundle/batch.json` on the Pi** for provenance verification:
   - **If using the Google Drive archive pipeline:** run `$PY tools/research_archive.py --archive-dir ~/th-archive bundle-c1` and `tick` (uploads `03_Calibration/01_Review_Bundle/Cycle_01/TH_C01_Review_Bundle.zip`).
   - **If using manual USB / WinSCP transfer only (without `bundle-c1`):** run:

```bash
$PY tools/calibration_bundle.py ~/th-cal/cycle1 ~/th-cal/cycle1-bundle
```

5. Review and deploy the approved `thermohuddle.config.v3` via the Pi-local operator UI (**only when James explicitly authorizes**):
   - On PC in the calibration website: click **Study → Open Pi bundle** (not *Import legacy JSON*), complete the 5 blind checks, click **Approve**, then **Export config** or **Copy v3 JSON** (plus optional **Copy SHA-256**).
   - **Preferred return path (Google Drive):** Upload only the exported `.json` file to `03_Calibration/02_Return_Inbox/`. Once staged on the Pi, open `http://127.0.0.1:8422` → **Import JSON** → click **Review from Drive** to load and verify it against local `batch.json`.
   - **Manual fallback (USB / WinSCP):** Copy the `.json` file to the Pi, open `http://127.0.0.1:8422` → **Import JSON → Import JSON manually**, upload or paste the JSON, and click **Validate & Preview**.
   - On the Pi, start the loopback-only operator server (default `start_app.sh` without `--operator` is static read-only):
     ```bash
     cd ~/thermohuddle && bash start_app.sh --operator
     ```
   - Open `http://127.0.0.1:8422` locally on the Pi. The operator drawer keeps **Name**, **Flock Age**, and **Import JSON** (with **Storage & Backup** + **Review from Drive** + manual fallback) in separate panels.
   - Enter and save your reviewer name in **Name** (session-only).
   - Confirm active parent SHA, Pi-local `batch.json` verification (`batch_verified: true`), pinned model identities, and parameter diffs.
   - Only after James explicitly confirms: click **Apply & Verify on Pi** and wait for both `th-visiond` and `th-audiod` to report verified effective settings (`th-brain` hot-reloads on its next processing window without restart). Automatic rollback is attempted if apply-time verification fails; a later expired worker heartbeat (`20 s` TTL) is a health warning rather than continuous background auto-rollback.
   - Before freezing Cycle 2, **Rollback Previous Config** remains available in the **Import JSON** panel.

6. Freeze Cycle 2 **only after separate explicit authorization from James**:

```bash
$PY pipeline/calibration_config.py --state-dir "$REAL" start-cycle 2 --by james
```

`start-cycle 2` freezes the approved `thermohuddle.config.v3` config for Cycles 2–4. Never run **Apply & Verify on Pi**, `activate`, or `start-cycle 2` without James.

---

## §8 Report Format

For every step you execute, report back with:
1. **Step** (e.g., `§2`, `§5`, `§6`)
2. **Exact command** run
3. **Exit code**
4. **Last 20 lines of output**
5. **Summary JSON** (if produced)
6. **Any deviation** from this runbook (including any flag difference found via `--help`)
