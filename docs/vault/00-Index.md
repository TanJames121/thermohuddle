# ThermoHuddle — Technical Obsidian Vault

> **Scope:** Technical architecture, verified code/firmware bugs, and offline-executable work while the Raspberry Pi 5 and hardware rig are disconnected. Manuscript/document formatting recommendations are intentionally excluded.

## Navigation
- **[Master Zero-Omission To-Do List](../../THERMOHUDDLE_TODO.md)** *(easy-to-call root checklist synced via GitHub)*
- [[01-Architecture/System-Architecture|System Architecture & Target Spec]]
- [[02-Technical-Audit/Code-and-Firmware-Bugs|Code & Firmware Audit (Verified Bugs & Gaps)]]
- [[02-Technical-Audit/Harsh-Critic-Defense-Audit|Harsh Critic Defense Audit]]
- [[02-Technical-Audit/Panelist-Recommendations-Map|Panelist Technical Recommendations Map]]
- [[02-Technical-Audit/Chick-Detection-Accuracy-Plan|Chick Detection Accuracy Plan & Archify Diagram]]
- [[03-Fix-Queue/Do-Right-Now-Offline|Prioritized Offline Fix Queue (No Pi Needed)]]
- [[04-Active-Sprint|Active Sprint & Baseline Checks]]
- [[Inbox/README|Inbox (Raw Hardware Logs & Captures)]]
- [[Inbox/Panelist-Recommendations-Raw|Raw Panelist Recommendations]]

---

## Repository Snapshot (`2026-12-13`)
- **Local Clone:** `e:\Thermo\thermohuddle`
- **Remote:** `https://github.com/TanJames121/thermohuddle.git`
- **`main`:** `1a24609` — *Publish illustrated ThermoHuddle presentation and speaker guide* (clean working tree)
- **`origin/proposal/temperature-control-flock-monitoring`:** `b933d2b` — *Expose dimensioned front and side elevations of sensor-equipped prototype* (11 files changed vs `main`: `+652 / -409` lines)
- **Root Legacy / Reference Script:** `e:\Thermo\thermohuddle_v3.py` (1,242 lines)

---

## Baseline Test Status (Windows 11, Python 3.12.10, Node v24.21.0)
- **Node Pilot Checks (`node tests/model-pilot-checks.js`):** **PASS** (18 passed — fresh, stale, failed, empty, and invalid-input states).
- **Python Unit Tests (`python -m unittest discover -s tests -p "test_*.py"`):** **25 passed, 7 skipped, 5 errors** out of 37 tests:
  - 3 errors in `tests/test_cloud_snapshot_bridge.py` (`KeyError: 'TMPDIR'` on Windows).
  - 2 errors in `tests/test_chicken_vision.py` (`ModuleNotFoundError: No module named 'cv2'` and `'torch'` — missing skip guards when optional ML packages are absent).

---

## Scope Boundary: Offline vs. Hardware-Blocked
- **Do Right Now (Offline):** Firmware bug fixes, Python unit/Windows test fixes, branch merge/alignment (`proposal/temperature-control-flock-monitoring`), pure-Python `th-brain` FSM / `th-sensord` PID+median+P1 / spatial metrics (Ripley's K, Clark–Evans R) / SQLite WAL outbox (`th-uplink`) / 4-stage offline ablation harness, and 3D Bento PWA browser verification & UI polish.
- **Deferred Until Hardware Arrives (Pi 5 + ESP32):** Live MIPI CSI-2 NoIR camera + physical ArUco calibration, live INMP441 I2S audio & fan-noise profiling, physical 150 W ceramic zero-cross AC dimmer + KSD301 45 °C trip bench verification, and the 14-day 20-chick trial.
