# Active Sprint — Offline Pre-Hardware Phase

**Last Updated:** `2026-12-13`
**Repo:** `e:\Thermo\thermohuddle` (`fix/offline-core-and-audit` @ `7b3d52b`, PR: https://github.com/TanJames121/thermohuddle/pull/2)

## Eyes and Ears observation branch

`feature/pi-eyes-ears-integration` from `7d90013`. [Vision](../../README_EYES.md), [audio](../../README_EARS.md), [import schema](../calibration-export-schema.md). Both models run offline. Aggregate bench timing is not field accuracy. Count MAE failed on the mixed local set. Camera enumeration failed, ALSA input enumerated, field tests and long soak pending. No hardware or calibration collection enabled.

One brooder, 12 chicks per cycle × 3 successive cycles = 36, duration undecided, no separate biological control group, proposed survival >90%. Cycle 1 human-reviewed advisory development; Cycles 2 and 3 use the same frozen models and thresholds for validation and replication. Never use expected headcount as ground truth.

## Earlier Pi checkpoint

[Pi validation and blockers](../pi-validation.md). Offline interlocks, dedicated vision topic, configurable floor mapping, advisory tracking, input freshness and observation-only sensor firmware are implemented. Do not treat synthetic timing or software tests as physical clearance. All pre-buy gates remain open. The Pi suite passed 96 Python tests and 20 + 11 JavaScript checks. Serial timestamps expire after ten seconds, missing NH3 is explicitly unavailable, and unknown fan feedback masks audio. The offline outage simulation covered four tables, not a live Supabase deployment.

## Baseline & Verification Checks (`2026-12-13`)
- [x] Cloned `https://github.com/TanJames121/thermohuddle.git` to `e:\Thermo\thermohuddle`
- [x] `node tests/model-pilot-checks.js` → **20/20 passed + 11/11 existing pilot checks passed**
- [x] `python -m unittest discover -s tests -p "test_*.py" -v` → **64 tests ran: OK (54 passed, 10 skipped for missing `torch`/`cv2`/`librosa`/POSIX-only permissions, 0 errors, 0 failures)**
- [x] `python -m py_compile` on all new/modified Python modules → **PASS**
- [x] **Live Browser UI Verification (`http://localhost:8422/index.html`):** Zero uncaught JS/console errors, `#view-front`/`#view-side` `aria-pressed` toggles work, `#zone-values` visible, `0` horizontal overflow at `1440×900` & `390×844`. *(In-page `eval` of `pilot-ui-checks.js`/`cloud-feed-checks.js`/`pilot-regressions.js` blocked by `webview_browser` `page.evaluate` restriction.)*

## Completed Today (Offline)
- [x] **Tier 1 Fixed:**
  - `firmware/esp32_tests/05_all_sensors_mqtt/05_all_sensors_mqtt.ino` (`DHT_TYPE`, `mq137ppm()` upper guard, JSON `grid` double-`]` fix)
  - `firmware/ThermohaddleDht22Mq_nov13a/ThermohaddleDht22Mq_nov13a.ino` (`estimateRelativeNH3()` upper/finite guard, non-blocking `checkSerialCommands()`, Fig 4.7 pinout warning)
  - `pipeline/chicken_vision.py` (`filter_detections()` excludes `>30%` human boxes & out-of-box outliers from `vision['classes']` / `lame_ratio`)
  - `pilot.js` (`cameraLabel` dynamically shows `YOLOv8n` vs `YOLOv11m`)
  - `pipeline/thermohuddle_draft_v2.py` (`DRAFT` trim = `0.0`, no `vent_burst` on crowding, `0.80 m²` Clark–Evans, negative-trim camera decay, `1 °C/h` delta rate limiter, P1 multi-probe check, PID anti-windup)
  - `tests/test_cloud_snapshot_bridge.py` & `tests/test_chicken_vision.py` (Windows `TMPDIR` + dependency skip guards)
- [x] **Tier 3 Core Modules Built & Tested:**
  - `pipeline/spatial_metrics.py` (NND, Clark–Evans `R`, Ripley's `K/L(r)`, `4×4` Shannon `H'`, `from_normalized_square()`)
  - `pipeline/th_sensord_core.py` (zero-AI-imports DS18B20 validation, P1 `38/36 °C` + outlier monitoring, `10-min` cold alert, fallback duty, PID)
  - `pipeline/th_brain.py` (deterministic FSM, `C >= 0.60` weighted gate + fan-blanking re-norm, `4-of-5` 30 s windows, `±2.0 °C` trim, P0–P4 arbitration)
  - `tests/test_thesis_core.py` (unit tests for all 3 new modules + `draft_v2` fixes)
- [x] **Tier 2 Selectively Ported (Preserving Thesis Behavioral Trim):**
  - Ported `brooder-scene.js` (4 floor probes + camera + Front/Right elevations) & `pipeline/four_zone.py` from `origin/proposal/temperature-control-flock-monitoring` — **intentionally rejected** that branch's removal of behavioral trim (`sp = base` / `"Air cross-check"`).
  - Fixed `four_zone.py` (`valid_temp` rejects `85.0 °C`), `esp32_sensor_bridge.py` (`floor_c` parsing rejecting `85.0 °C` + Windows `COM*` port fallback), `cloud_snapshot_bridge.py` (`zones` allowlist), `ai_observer.py` (optional `--pi-probes`/`--temperature-limits`), `index.html`/`pilot.js`/`sw.js` (`Front`/`Right` views + `#zone-values` + no-fan crowding text + `v28`), and `cloud-feed.js` (`cloudObservationOf` now preserves `zones`).
- [x] **Tier 3 Remaining Modules Built & Tested:**
  - `pipeline/th_uplink_outbox.py` (SQLite WAL outbox for `telemetry_raw`, `behavior_windows`, `control_events`, `model_accuracy` with `NoRedirect` Supabase REST flush).
  - `pipeline/ablation_replay.py` (`cohens_kappa` with `>= 0.80` check + 4-stage offline ablation replay A/B/C/D per Thesis Sec 3.6).
  - `tests/test_uplink_and_ablation.py` (6 new unit tests).
- [x] **16 kHz MFCC + 5-Daemon Runtime Wrappers & `systemd` Units Built & Tested:**
  - `pipeline/th_audiod_core.py`: pure-NumPy `16 kHz` 13-MFCC extractor + deterministic fan-blanking suppression + `2–5 kHz` distress scoring.
  - `pipeline/th_sensord.py` (zero AI imports + brain watchdog), `pipeline/th_brain_daemon.py`, `pipeline/th_uplink_daemon.py`, and `deploy/systemd/*.service` (5 isolated user units).
  - `tests/test_daemons_and_audio.py`: 5 new tests including AST zero-AI check and end-to-end mocked MQTT bus integration (`SensorDaemon` → `BrainDaemon` → `UplinkDaemon` → SQLite WAL).
- [x] **Panelist Technical Upgrades + Chick Noise/Detection Completed (`2026-12-17`):**
  - `pipeline/th_audiod_core.py` & `pipeline/th_audiod.py` + `deploy/systemd/th-audiod.service`: 5-class `16 kHz` MFCC chick noise identification (`QUIET`, `CALM_CHIRPING`, `DISTRESS_CHIRPING`, `AMBIENT_NOISE`, `FAN_MASKED`), `combine_acoustic_evidence()`, and empty-brooder alarm suppression.
  - `pilot.js`: surfaces `16 kHz MFCC` chick noise classes & distress alert when chicks are in view.
  - `pipeline/spatial_metrics.py`, `pipeline/chicken_vision.py`, `pipeline/th_brain.py`, `pipeline/th_brain_daemon.py`: Growth Adaptation (`chick_diameter_cm`, `nnd_normalized`, `max_box_height_for_day`), Feeding/Drinking Bias suppression (`classify_resource_zone_bias`), `0–100` Comfort Score (`compute_comfort_score`), IR lighting quality check (`assess_frame_lighting_quality`), and tropical `AMBIENT_COOLING_LIMITED` alert.
  - Filed [[02-Technical-Audit/Panelist-Recommendations-Map]] & [[Inbox/Panelist-Recommendations-Raw]].
- [x] **Harsh Critic Defense Audit Filed:** [[02-Technical-Audit/Harsh-Critic-Defense-Audit]]
- [x] **Pre-Buy Chick Detection Plan + Archify Diagram (`2026-12-17`):** [[02-Technical-Audit/Chick-Detection-Accuracy-Plan]] and [chick-detection-accuracy.html](01-Architecture/chick-detection-accuracy.html) (Zero-Chick Pre-Buy workflow + Panelist vs Engineer attribution; `tt-a1i/archify` v3.3.5 `validate`/`deliver`/`check`/`browser-check` PASS).
- [x] **Roboflow Chick Training Notebook (`2026-12-17`):** Created `notebooks/train_chick_detector_roboflow.ipynb` (Colab/Jupyter 12-cell YOLOv8n pipeline pulling Roboflow Universe chick datasets, single-class `chick` remap, 850 nm IR-sim + CLAHE, optional empty-brooder hard negatives + synthetic copy-paste, Count MAE + FP gate, and Pi 5 PT/ONNX/NCNN export; JSON/AST + synthetic data-prep smoke test PASS).
- [x] **Audio Distress Training Notebook (`2026-12-18`):** `audio_v1`: Colab notebook `notebooks/train_chick_distress_audio.ipynb` (Mao 2022 + ESC-50 + LibriSpeech + synth fan, TinyCNN → ONNX). Pi loader parked in `scratch/pi_audio_parked`.
- [x] audio_v1 notebook cell 6: Figshare now ships zip; cell extracts Used_AudioAndLabels.pkl (commit `2fa820b`).

## Remaining Queue
- [ ] **Hardware-Blocked (Wait for Pi 5 + ESP32):** Fix `5 V` MQ-137 → `3.3 V` ADS1115/ESP32 voltage divider, unify ESP32 pins to Fig 4.7 (`ThermohaddleDht22Mq_nov13a.ino` + `DIM:<0-100>`), bench-characterize KSD301 offset + `RL_KOHM`, benchmark Pi 5 YOLO `augment=False` vs `True`, and wire INMP441 ALSA/sounddevice capture into `th_audiod_core.py`.
