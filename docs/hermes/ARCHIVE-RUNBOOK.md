# Hermes Runbook — ThermoHuddle 40-Day Research Archive, Google Drive Backup & Timelapses

> **Read this entire file before running any command.**
> This archive layer is completely isolated from the deterministic thermal control loop (`th-sensord` and `th-brain`). No Google Drive outage, FFmpeg encode, or storage alert may ever alter heater or fan behavior.

---

## §1 Core Boundaries & Defaults

- **Study schedule:** 4 experimental cycles × 10 days each = **40 experimental days** (12 chicks per cycle, 48 total).
  - **Cycle 1 (`C01_Calibration`):** Calibration collection + human blind review.
  - **Cycles 2–4 (`C02_Validation` .. `C04_Validation`):** Frozen validation holdout (thresholds stay frozen; timelapses and Drive archiving continue).
- **Day boundaries:** Elapsed 24-hour intervals from each cycle's explicitly approved `started_utc` in `~/th-archive/archive_config.json` (aligned with `pipeline/cohort.py`), labeled in Philippine Time (**PHT, UTC+8**). Setting **Flock Age** in the operator UI does **not** auto-populate `archive_config.json` or capture `--experiment-day`.
- **Offline test caveat:** Automated tests in `tests/test_research_archive.py` use sparse synthetic fixtures (not a full 40-day production-volume run). Complete a real Pi restore and verification check before ever considering retention cleanup.
- **Storage budget (measured vs. estimated):**
  - Pi microSD: **64 GB** | Google Drive: **400 GB** (user-reported; verify with `rclone about gdrive:`).
  - Scheduled media estimates: JPEGs (`--media-every 60`) ~150–250 MB/day + scheduled WAVs (`--audio-sample-every 300`) ~30 MB/day ≈ **1.8–2.8 GB/cycle** (**7.2–11.2 GB across 40 days**).
  - **Caveat:** Event-triggered chick-sound WAVs (`>= 0.50` probability), rotated JSONL streams, timelapses, and the Cycle 1 review bundle add extra usage. Measure real daily growth during rehearsal.
- **Safe defaults:**
  - `remote_root: ""` (offline dry-run until James connects Google Drive).
  - `cleanup_enabled: false` (report-only; zero local deletion until James explicitly enables cleanup **and** configures an independent second backup volume).
  - Never auto-start a cycle, auto-apply a Return Inbox config, or freeze Cycle 2.

---

## §2 Prerequisites (Pi 5)

Install only when authorized on the Raspberry Pi:

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg rclone
```

Verify tools and Python Pillow availability:

```bash
PY=~/thermohuddle-ai-env/bin/python3
ffmpeg -version | head -n 1
rclone version | head -n 1
$PY -c "import PIL; print('Pillow OK')"
```

---

## §3 Safe Offline Rehearsal (Zero Google Account, Zero Deletion)

Run this first to verify ingestion, CSV inventories, timelapses, and Cycle 1 bundle ZIP generation without touching Google Drive or deleting any files:

```bash
cd ~/thermohuddle
PY=~/thermohuddle-ai-env/bin/python3
$PY -m unittest tests.test_research_archive -v
```

To initialize a dry-run local archive state in `~/th-archive`:

```bash
$PY tools/research_archive.py --archive-dir ~/th-archive init --study-id ThermoHuddle_Thesis_2027
$PY tools/research_archive.py --archive-dir ~/th-archive status
```

---

## §4 Google Drive Authorization (James Only — Once)

**James must perform the Google OAuth browser sign-in personally.** Never share passwords or paste OAuth tokens into chat.

```bash
rclone config
# Create remote named: gdrive
# Storage type: drive (Google Drive)
# Scope: drive (or drive.file if restricting to rclone-created folders)
```

Verify connection and Drive quota:

```bash
rclone about gdrive: --json
```

Update `~/th-archive/archive_config.json` to set `"remote_root": "gdrive:ThermoHuddle"`, then create the canonical folder tree:

```bash
$PY tools/research_archive.py --archive-dir ~/th-archive setup-drive
```

This creates:

```text
ThermoHuddle/<study_id>/
├── 00_Inventory/                 (Master_Inventory.csv, Backup_Verification.csv, Missing_Data_Report.csv, Experiment_Summary.csv)
├── 01_Practice/                  (Camera_Test, Microphone_Test, Calibration_Rehearsal)
├── 02_Experiments/
│   ├── C01_Calibration/D01_YYYY-MM-DD/ ... D10_YYYY-MM-DD/
│   │   ├── 01_Photos/            (TH_C01_D01_YYYYMMDD_HHMMSS_UUUUUU_CAM01.jpg)
│   │   ├── 02_Audio/             (TH_C01_D01_YYYYMMDD_HHMMSS_UUUUUU_MIC01.wav)
│   │   ├── 03_Sensor_Data/       (sealed .jsonl.gz chunks)
│   │   ├── 04_Vision_Detections/ (sealed .jsonl.gz chunks)
│   │   ├── 05_Audio_Detections/  (sealed .jsonl.gz chunks)
│   │   ├── 06_Timelapse/         (TH_C01_D01_YYYYMMDD_TIMELAPSE.mp4)
│   │   └── 07_Daily_Report/
│   ├── C02_Validation/
│   ├── C03_Validation/
│   └── C04_Validation/
├── 03_Calibration/
│   ├── 01_Review_Bundle/Cycle_01/ (TH_C01_Review_Bundle.zip + batch.json)
│   ├── 02_Return_Inbox/           (James uploads 1 approved v3 .json here)
│   ├── 03_Approved_Configurations/
│   └── 04_Configuration_History/
├── 04_Timelapses/
│   ├── Daily/
│   ├── Complete_Cycles/
│   └── Thesis_Defense/
└── 05_Final_Reports/
```

---

## §5 Enabling Background Archiving & Optional Read-Only Sensor Logging

**Ask James before enabling or restarting systemd user units.**

1. **Explicitly configure each cycle in `~/th-archive/archive_config.json`:** `init` writes all four cycles with `"enabled": false` and `"started_utc": null`. Only when James explicitly starts Cycle `N` (`1`–`4`), set `cycles."N"` to `"enabled": true`, `"src_dir": "~/th-cal/cycleN"`, the approved ISO UTC `"started_utc"`, and `"days": 10`. Never infer complete 10-day coverage from a `TH_C01_COMPLETE_TIMELAPSE.mp4` filename alone — always check `Missing_Data_Report.csv`.
2. **Capture flags for each real cycle (`N` = 1, 2, 3, or 4) — the archive timer does NOT capture camera or mic data automatically, and do NOT pin `--experiment-day 1`:**
   - Vision: `--cycle N --calibration-dir ~/th-cal/cycleN --media-every 60 --calibration-max-mb 64 --calibration-backups 50`
   - Audio: `--cycle N --calibration-dir ~/th-cal/cycleN --audio-media --audio-sample-every 300 --calibration-max-mb 64 --calibration-backups 50`
   - Optional read-only sensor telemetry logger (`deploy/systemd/th-telemetry-log.service`): configure its output path for the active cycle so it logs `thermohuddle/telemetry/env` and `thermohuddle/status` to `~/th-cal/cycleN/sensors.jsonl` for timelapse overlays.
3. **Enable the 15-minute low-priority archive timer (`Nice=15`, `IOSchedulingClass=idle` — does NOT pass `--execute-delete`):**

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/th-archive.service deploy/systemd/th-archive.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now th-archive.timer
systemctl --user status th-archive.timer
```

---

## §6 Cycle 1 Review Bundle & Google Drive Return Inbox

1. At the end of Cycle 1 (after Day 10 closes), build **one** immutable review bundle + verified ZIP (do **not** build a second competing manifest with `calibration_bundle.py` if using `bundle-c1`):

```bash
$PY tools/research_archive.py --archive-dir ~/th-archive bundle-c1
$PY tools/research_archive.py --archive-dir ~/th-archive tick
```

- **Keep `~/th-cal/cycle1-bundle/batch.json` on the Pi** — the operator app requires it for SHA-256 provenance verification.
- On PC: download `03_Calibration/01_Review_Bundle/Cycle_01/TH_C01_Review_Bundle.zip`, extract it, open `https://tanjames121.github.io/thermohuddle-calibration/`, and click **Study → Open Pi bundle** (not *Import legacy JSON*).
- Complete the 5 blind checks, approve, and click **Export config** to download the small `thermohuddle.config.v3` JSON.
- Upload **only that `.json` file** into Google Drive `03_Calibration/02_Return_Inbox/`.
- On the next 15-minute tick (or `$PY tools/research_archive.py --archive-dir ~/th-archive poll-inbox`), the Pi downloads, verifies, and stages the file locally **without activating it**.
- Open the Pi-local operator app (`bash start_app.sh --operator` → `http://127.0.0.1:8422` on the Pi) → **Operator Tools → Import JSON** → click **Review from Drive** → inspect the diff → check confirmation → click **Apply & Verify on Pi**.
- **Manual fallback (USB / WinSCP):** If Google Drive is offline or unused, the **Import JSON manually** section in the exact same panel still lets you upload or paste the `.json` file directly.

---

## §7 Verified Cleanup & Second Independent Backup (Opt-In Only)

Local deletion is **disabled by default**. Even when `"cleanup_enabled": true` is set and `--execute-delete` is passed, every file must pass **all** gates:

1. No active `drive_offline` or `quota_exceeded` alert.
2. File is a known closed original (`photo` or `audio`) older than **72 hours**.
3. Fresh remote re-verification (`lsjson --hash` unique path + exact byte size + MD5).
4. Fresh local SHA-256 check matches the ingested original.
5. For photos: that day's daily timelapse MP4 is `complete` and present on disk.
6. For Cycle 1: the Cycle 1 bundle is verified **and** James has run explicit release bound to the exact `batch.json` SHA-256:
   ```bash
   $PY tools/research_archive.py --archive-dir ~/th-archive release-c1 --batch-sha <64-hex> --by james
   ```
7. A **second independent backup** on a separate mounted device (`second_backup_root`, e.g., mounted USB drive or synced PC volume; same-filesystem paths are automatically rejected) contains the exact same bytes (SHA-256 verified).

`batch.json`, calibration bundles, provenance logs, and active configs are **never** deleted by retention.

---

## §8 Failure Handling & Restore

- **Internet outage:** Capture and local timelapses continue normally; uploads remain queued in `~/th-archive/archive.sqlite3` and resume automatically on reconnection.
- **Google Drive quota full or Pi low disk (`< 4 GB`):** Alert surfaced in `~/th-archive/status.json` and the Pi operator UI **Storage & Backup** card; cleanup halts automatically.
- **Restore rehearsal:** Download `TH_C01_Review_Bundle.zip` from Drive, extract it, verify `sha256sum batch.json` matches `~/th-cal/cycle1-bundle/batch.json`, and open the extracted folder in the PC calibration website (**Study → Open Pi bundle**).
