# `THERMOHUDDLE_TODO.md` — Master Zero-Omission Engineering & Pre-Buy Checklist

> **How to call this anytime (Windows PC, Raspberry Pi 5, or Hermes Agent):**
> Ask your agent: **`"Read THERMOHUDDLE_TODO.md"`** — everything for ThermoHuddle's code, hardware safety, Pre-Buy vision accuracy (0 chicks needed yet), panelist upgrades, Pi 5 daemons, Obsidian vault, and Hermes Agent migration is in this file and `docs/vault/`.

- **Thesis:** *ThermoHuddle: Behavioral Thermal Comfort Inference via Spatial Dispersion Analysis and Cascade Control for Closed-Loop Smart Brooders* (Rizal Technological University)
- **Repository:** `https://github.com/TanJames121/thermohuddle`
- **Observation branch:** `feature/pi-eyes-ears-integration` from `fix/offline-core-and-audit`. No merge or deployment approval.
- **Experiment:** One brooder, three successive cycles of 12 chicks (36 total), no separate biological control group. Proposed survival target >90%; cycle duration undecided. Cycle 1 advisory calibration permits human-reviewed changes. Freeze models, thresholds and configuration for validation in Cycle 2 and replication in Cycle 3. Batch size is never a visible-count label.
- **Hardware Status:** **0 live chicks yet.** Raspberry Pi 5 + ESP32 rig must pass every **Pre-Buy Go/No-Go Gate** below **before** buying any chicks.
- **Interactive Archify Diagram:** [docs/vault/01-Architecture/chick-detection-accuracy.html](docs/vault/01-Architecture/chick-detection-accuracy.html)
- **Portable Obsidian Vault:** [docs/vault/00-Index.md](docs/vault/00-Index.md)

---

## 1. Raspberry Pi 5 + Hermes Agent + Obsidian Sync (GitHub Workflow)

### 1.1 Pull Code + Vault + Hermes Config on Pi 5 (64-bit `aarch64` OS Required)
```bash
git clone https://github.com/TanJames121/thermohuddle.git ~/thermohuddle
cd ~/thermohuddle
git checkout fix/offline-core-and-audit   # or git checkout main after merging PR #2
```
*(To sync later between PC and Pi: `git pull` on whichever machine you are using.)*

### 1.2 Install Hermes Agent & Connect Obsidian Vault Headlessly (Zero GUI RAM Overhead)
```bash
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
source ~/.bashrc
hermes --version
hermes profile create thermohuddle
hermes setup
```
1. **Point Hermes at the GitHub-synced Obsidian vault:** Add to your `thermohuddle` profile `.env` inside `~/.hermes/`:
   ```env
   OBSIDIAN_VAULT_PATH="/home/<pi-user>/thermohuddle/docs/vault"
   ```
2. **Seed Hermes long-term memory:** Copy `~/thermohuddle/docs/hermes/MEMORY.md` into your `thermohuddle` profile memory directory (`~/.hermes/profiles/thermohuddle/MEMORY.md` or `~/.hermes/MEMORY.md`).
3. **Workspace rules (`AGENTS.md`):** Already at `~/thermohuddle/AGENTS.md` — Hermes loads it automatically when launched inside `~/thermohuddle`.
4. **Viewing Obsidian:** Leave `docs/vault/` headless on the Pi for Hermes (saves `500–900 MB` RAM for YOLO/audio) and open `docs/vault/` in Obsidian on your Windows PC via `git pull`. If you install Obsidian Linux ARM64 on the Pi desktop, **close it during live brooding runs**.

---

## 2. Verified Offline Baseline (Already Completed & Unit-Tested)

- [x] **Firmware bug fixes:**
  - `firmware/esp32_tests/05_all_sensors_mqtt/05_all_sensors_mqtt.ino`: added `#define DHT_TYPE DHT22`, fixed double-`]` JSON array bug, added `mq137ppm()` upper bound guard.
  - `firmware/ThermohaddleDht22Mq_nov13a/ThermohaddleDht22Mq_nov13a.ino`: guarded `estimateRelativeNH3(vOut)` against `vOut >= VCC_MQ` (`nan`/`inf` serial JSON crash), replaced blocking `Serial.readStringUntil('\n')` with non-blocking buffer, added Fig 4.7 pinout & level-shifting warnings (kept physical bench pins intact until hardware rewiring).
- [x] **Thesis Core & 5-Daemon Split (`pipeline/` + `deploy/systemd/`):**
  - `pipeline/spatial_metrics.py`: `100 × 80 cm` floor, `from_normalized_square()`, NND, Clark–Evans `R`, Ripley's `K(r)/L(r)`, `4×4` Shannon `H'`, `max_cell_fraction`.
  - `pipeline/th_sensord_core.py` + `pipeline/th_sensord.py` + `deploy/systemd/th-sensord.service`: **strictly zero AI imports**, 4-probe DS18B20 median + outlier exclusion (`85 °C`, `-127 °C`, CRC, `>5 °C` from median), P1 `38 °C` shutoff / `36 °C` resume (monitoring all plausible probes including outliers), `10-min` cold-side alert, fallback duty, inner PID, `90 s` brain watchdog.
  - `pipeline/th_brain.py` + `pipeline/th_brain_daemon.py` + `deploy/systemd/th-brain.service`: deterministic FSM, `30 s` windows, `4-of-5` agreement, weighted confidence gate `C = Σ(w·s)/Σw >= 0.60` (`w_t=0.45, w_v=0.35, w_a=0.20`, fan-blanking re-norm `0.5625/0.4375`), `±2.0 °C` trim (`10-min` dwell, `1 °C/h` ramp), `>45%` crowding rule (**no fan**), `DRAFT` trim `0.0`, P0–P4 arbitration.
  - `pipeline/th_audiod_core.py` + `pipeline/th_audiod.py` + `deploy/systemd/th-audiod.service`: pure-NumPy `16 kHz` 13-MFCC extractor, deterministic fan-blanking, 5 explicit chick noise states (`QUIET`, `CALM_CHIRPING`, `DISTRESS_CHIRPING`, `AMBIENT_NOISE`, `FAN_MASKED`), `combine_acoustic_evidence()`, empty-brooder distress suppression (`count == 0`).
  - `pipeline/th_uplink_outbox.py` + `pipeline/th_uplink_daemon.py` + `deploy/systemd/th-uplink.service`: SQLite WAL outbox + `NoRedirect` Supabase REST sync (`telemetry_raw`, `behavior_windows`, `control_events`, `model_accuracy`).
  - `pipeline/ablation_replay.py`: Cohen's Kappa (`>= 0.80` check) + 4-stage offline ablation replay (Stages A–D).
- [x] **Panelist Technical Upgrades (Already Coded & Tested):**
  - **Growth Adaptation (Rec #2c):** `chick_diameter_cm(day)` (`5.5 → 12.0 cm` Day 1–14), `nnd_normalized`, `max_box_height_for_day(day)` (`0.30 → 0.38`).
  - **Feeding / Drinking Bias Suppression (Rec #2a):** `classify_resource_zone_bias()` + `FEEDING_DRINKING_BIAS_SUPPRESSED` / `FEEDING_ACTIVITY` alert (still trips `CROWDING_RISK` if `>65%` pile-up).
  - **Behavioral Comfort Score (Rec #1):** `compute_comfort_score()` (`0–100` + `THERMAL_COMFORT`/`COLD_STRESS`/`HEAT_STRESS`/`DRAFT_STRESS`/`CROWDING_RISK`).
  - **Lighting Independence Check (Rec #2b):** `assess_frame_lighting_quality()` (detects `underexposed_dark`, `overexposed_glare`, `low_contrast_flat`).
  - **Tropical Location Limit (Rec #6):** `AMBIENT_COOLING_LIMITED` + exhaust fan trigger in `th_brain.py` when `HOT` and `ambient_temp_c >= target_sp - 0.5`.
- [x] **Selective 4-Zone & UI Port + Audio Surfacing:**
  - Ported `brooder-scene.js` (4 probes + camera + Front/Right elevations), `pipeline/four_zone.py` (`valid_temp` rejects `85.0 °C`), `esp32_sensor_bridge.py` (`floor_c` + Windows `COM*`), `cloud_snapshot_bridge.py` (`zones` allowlist), `cloud-feed.js` (`zones` forwarding fix), `pilot.js` (dynamic `YOLOv8n`/`YOLOv11m` + `16 kHz MFCC` chick noise states & distress banner when `count > 0`), `sw.js` (`v28`).
- [x] **Baseline Verification Commands (Run After Any Edit):**
  - `python -m unittest discover -s tests -p "test_*.py" -v` → **64 tests ran — OK** (`54` passed, `10` skipped for optional `torch`/`cv2`/`librosa`/POSIX-only checks, `0` errors, `0` failures).
  - `node tests/model-pilot-checks.js` → **20/20 passed + 11/11 existing pilot checks passed**.

---

## 3. CRITICAL Electrical & Hardware Safety Blockers (Fix Before Powering Rig)

- [ ] **CRITICAL #1 — `5 V` MQ-137 → `3.3 V` ADS1115 & ESP32 Over-Voltage:**
  - MQ-137 heater/bridge runs at `5 V` (`VCC_MQ = 5.0`), so `AOUT` and `DO` can swing to `5.0 V`, exceeding the `3.3 V`-powered ADS1115 absolute max (`VDD + 0.3 V = 3.6 V`) and stressing ESP32 `GPIO 25`.
  - **Fix:** Add a `2:1` or `10 kΩ / 18 kΩ` resistive voltage divider on `MQ-137 AOUT → ADS1115 A0` and `DO → GPIO 25`, OR power ADS1115 at `5 V` with a bidirectional I2C level shifter.
- [ ] **CRITICAL #2 — Measure Physical MQ-137 `RL` Load Resistor:**
  - `ThermohaddleDht22Mq_nov13a.ino` uses `RL_KOHM = 47.0` while `05_all_sensors_mqtt.ino` uses `MQ_RL = 1.0` (`47×` error in `Rs` and `nh3_rel_ppm`). Measure actual SMD `RL` on your MQ-137 PCB with a multimeter and update firmware.
- [ ] **CRITICAL #3 — KSD301 (`45 °C`) Mounting Offset & Zero-Cross AC Control:**
  - Bench-map `45 °C` manual-reset KSD301 NC thermal cutoff on a dummy load (too close to `250–350 °C` ceramic emitter false-trips; on cool outer wall floor overheats first).
  - Prefer **zero-cross time-proportional burst / SSR** (`1–2 s` window) over phase-angle TRIAC chopping to prevent 220 V AC EMI on 1-Wire (`DS18B20`) and I2C (`ADS1115`).
- [ ] **HIGH #4 — Unify ESP32 Production Firmware to Schematic Fig 4.7:**
  - Align `ThermohaddleDht22Mq_nov13a.ino` pins to Fig 4.7: `DS18B20 = GPIO 4` (with `4.7 kΩ` pull-up), `DHT22 = GPIO 15` (currently `13`), `I2C = GPIO 21/22`, `Dimmer ZC/PSM = GPIO 18/19`, `2-Ch 5 V Relay IN1/IN2 = GPIO 26/27` (currently `33`).
  - Add `DIM:<0-100>` command + unified JSON packet (`ambient_temp_c`, `humidity_pct`, `floor_c: {A,B,C,D}`, `mq137_raw`, `mq137_volts`, `nh3_rel_ppm`, `mq137_do_alert`, `fan_on`, `dimmer_pct`, `status`).
  - Verify `5 V` active-LOW opto-relay turns cleanly OFF at `3.3 V HIGH` (`JD-VCC` jumper removed or NPN/MOSFET low-side driver).
  - Resolve `FAILSAFE_TEMP_C = 36.0` conflict (matches Day-1 max setpoint `34 + 2 = 36 °C`).

---

## Eyes and Ears — observation only, NO-GO

- [x] Verify YOLO11n single-class PT/ONNX/NCNN and TinyDistressCNN ONNX on the Pi. [Eyes](README_EYES.md) · [Ears](README_EARS.md) · [Optional JSONL contract](docs/calibration-export-schema.md).
- [ ] Resolve undercount on mixed labeled replay (MAE >1), validate actual camera and mic, test empty scenes, real fan interference and huddles. Calibration exports stay off until approved.
- [ ] Verify end-to-end latency and perform a supervised 24–72 hour soak before any long-run claim. Retain all physical safeguards.

## Earlier Pi checkpoint — observation only, NO-GO

See [Pi validation](docs/pi-validation.md). The sketch now intentionally has no actuator path. Original checklist below is retained as acceptance criteria, not authorization to energize, purchase, or merge. The sensor runtime overrides the historical 25% simulation fallback with 0% on loss of all probes. Do not apply example resistor values without measuring maximum voltages and loading. Raising ADC supply voltage alone does not protect the ESP32 DO input.

## 4. Pre-Buy Chick Detection Accuracy Checklist (**0 Live Chicks Needed**)

### 4.1 Verified Root Causes in `pipeline/chicken_vision.py`
1. **RGB → 850 nm NoIR Domain Gap** (`L153`): Daytime RGB weights lose contrast under 850 nm IR.
2. **Zero Negative Images** (`L111–L114`): Causes empty-floor/feeder/drinker/hand false positives.
3. **120° Fisheye Distortion + `640×480` Tiny Scale** (`L43–L51`, `thermohuddle_draft_v2.py` `L61–L62`): No `cv2.undistort()`; day-old chick is ~`18–25 px` wide.
4. **3-Class Fragmentation + Tight-Huddle NMS Collapse** (`L116–L127`): `Healthy_chick`/`Lame_chick`/`chick` hurts recall; `iou=0.60` drops touching chicks during cold huddling.
5. **CLAHE Only Runs for ArUco, Not YOLO** (`L30` vs `L140`).
6. **`augment=True` 3× CPU Slowdown** (`L140–L144`).
7. **No Temporal Tracking / Count Smoothing** (`L148–L163`): Single-frame flicker (`20 → 13 → 19`).
8. **Hardcoded `SHA256` & 3-Class Lock** (`L110`, `L126`): Rejects new single-class IR `best.pt`.
9. **25% Z-Axis Stretch in `CORNER_MAP`** (`L8–L13`): Maps `100 × 80 cm` (`~90 × 70 cm` inset markers) into `[-50, 50]^2`.

### 4.2 Offline code upgrades — implementation, not hardware signoff
- [x] Configurable checkpoint digest and single-class mapping; keep legacy hash by default.
- [x] Optional resolution-checked npz undistortion before marker and model inference.
- [x] Mask/crop the floor; map to 100 × 80 cm with configurable symmetric marker inset. Preserve normalized MQTT coordinates.
- [x] Lighting rejection, bounded CLAHE, and `augment=False`.
- [x] Minimum area, growth-dependent maximum height, default IoU 0.50, and advisory contour warning only.
- [x] IoU associations and five-sample median count; empty detections reset immediately.
- [ ] Tune these settings against measured optics, real negatives and labeled huddles. No synthetic test establishes recall or physical accuracy.

### 4.3 Empty-Rig Optics, Calibration & Zero-Chick Dataset (Pi 5)
- [ ] **[PANELIST Rec #2b]** Mount diffused 850 nm IR emitters evenly overhead (zero center glare, zero dark corners).
- [ ] **[ENGINEER]** Configure `Picamera2` at `1280×720+` with locked fast shutter + fixed `AnalogueGain` (no motion-blur auto-exposure).
- [ ] **[ENGINEER]** Capture 15–20 chessboard frames inside empty brooder and generate `camera_calibration.npz`.
- [ ] **[ENGINEER]** Use matte laminated `DICT_4X4_50` ArUco tags (`0..3`) and measure exact physical center-to-center spacing (`cm`).
- [ ] **[ENGINEER]** Build Pre-Buy IR Dataset (**0 chicks needed**):
  - Convert public overhead chick datasets into 850 nm monochrome/IR simulation.
  - Capture **300–500 real empty-brooder photos** (wood shavings, feeder, drinker, ArUco tags, probes, human hands, shadows) as **hard negatives (0 labels)**.
  - Copy-paste synthetic IR chicks onto real empty-floor backgrounds; annotate everything as **1 class (`chick`)**; train with `mosaic`, light `mixup`, contrast jitter, `degrees=180`.
  - Export to **NCNN or ONNX FP16** on Pi 5 and run `augment=False`.

---

## 5. Pi 5 5-Daemon Runtime, INMP441 Audio & Cloud Wiring

- [ ] **Mosquitto + SQLite WAL + Supabase Sync (`th-uplink`):** Enable Mosquitto (`:1883` / WS `:9001`), configure Supabase env vars, verify `th_uplink_outbox.py` flushes `telemetry_raw`, `behavior_windows`, `control_events`, `model_accuracy` after simulated network outage.
- [ ] **INMP441 I2S `16 kHz` Audio (`th-audiod`):** Wire INMP441 (`Pi 5 GPIO 18/19/20`) into `th_audiod.py` / `th_audiod_core.py`, profile live 12 V exhaust fan noise floor, verify `FAN_MASKED` state suppresses false distress and `count == 0` suppresses alarms.
- [ ] **Systemd Services (`deploy/systemd/`):** Enable & verify `th-sensord.service`, `th-visiond.service`, `th-audiod.service`, `th-brain.service`, `th-uplink.service` (confirm `th-sensord` runs independently if `th-brain` stops).
- [ ] **Measure Physical Feeder & Drinker Zone Coordinates:** Record `(x_cm, z_cm, radius_cm)` for `classify_resource_zone_bias()` in `spatial_metrics.py`.

---

## 6. Mandatory Pre-Buy Go/No-Go Gate (**Must Pass BEFORE Buying Chicks**)

- [ ] **Empty-Box False Positive Gate:** Run 10+ minutes over empty shavings, feeder, drinker, ArUco tags, and waving hand → `0` false positives (`<= 0.05` FP/frame).
- [ ] **ArUco Metric Ruler + Decoy Gate:** Place `~5.5 cm` plush/cardboard decoys at known cm marks → mapping error `< 1 cm`.
- [ ] **Pi 5 Latency Gate:** End-to-end vision inference `<= 150 ms/frame` with NCNN/ONNX + `augment=False`.
- [ ] **Brain & Audio Safety Gate:** `th_brain` stays `IDLE` at `count = 0` (no fake heat spikes), `th_audiod` stays quiet/fan-masked, and P0/P1 thermal cutoffs verified on dummy load.

---

## 7. Cycle 1 calibration and trial targets

- [ ] **Optional 30-Min Day-1 Fine-Tune:** Capture 150–300 real overhead 850 nm IR chick frames on Day 1 only if needed to tighten accuracy on live birds.
- [ ] **Detection Acceptance Targets:** Sparse/Normal `mAP@0.5 >= 0.90`, Cold-Huddle `mAP@0.5 >= 0.80`, Count MAE `<= 1.0` chick.
- [ ] **Existing schedule checks, not a fixed trial duration:** `34 °C → 29 °C` schedule, Day 1–14 growth (`5.5 → 12.0 cm`), Cohen's Kappa `>= 0.80`, 4-stage ablation replay (Stages A–D via `pipeline/ablation_replay.py`).

---

## 8. Do-Not-Break Invariants

1. **Zero AI imports** inside `pipeline/th_sensord_core.py` and `pipeline/th_sensord.py` (enforced by AST test in `tests/test_daemons_and_audio.py`).
2. **Never enable exhaust fan on crowding** (`>45%` max cell fraction = priority alert only, no fan).
3. **`DRAFT` trim = `0.0`** (alert caretaker, leave heater setpoint unchanged).
4. **Never blindly merge PR #1** (`proposal/temperature-control-flock-monitoring` — strips behavioral trim).
5. **Preserve all 20 checks in `tests/model-pilot-checks.js`** (including strict future-timestamp rejection in `pilot.js` and `#m-nh3` staying `'—'` in observation-only mode) and all **64 Python tests**.
