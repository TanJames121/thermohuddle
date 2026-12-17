# Prioritized Offline Fix Queue (No Pi Needed)

Everything below can be fixed, built, and verified locally on Windows (`e:\Thermo\thermohuddle`) before the Raspberry Pi 5 is connected.

---

## Tier 1 — Immediate Bug & Test Fixes (Quick Wins)
1. **Fix `firmware/esp32_tests/05_all_sensors_mqtt/05_all_sensors_mqtt.ino`:**
   - Add `#define DHT_TYPE DHT22` before `DHT dht(DHT_PIN, DHT_TYPE);`.
   - Fix `grid` closing bracket so `n > 0` produces `[t1,t2,...]` instead of `[t1,t2,...]]`.
2. **Fix `firmware/ThermohaddleDht22Mq_nov13a/ThermohaddleDht22Mq_nov13a.ino`:**
   - Guard `estimateRelativeNH3(float vOut)` against `vOut >= VCC_MQ` (`return 0.0;` or clamp `vOut`) so `nan`/`inf` can never corrupt serial JSON.
3. **Fix Windows Test Suite (`tests/test_cloud_snapshot_bridge.py`, `tests/test_chicken_vision.py`):**
   - Replace `os.environ["TMPDIR"]` with `os.environ.get("TMPDIR")` in `test_cloud_snapshot_bridge.py`.
   - Add `@unittest.skipUnless` / `importlib.util.find_spec` guards for `cv2` and `torch` in `test_chicken_vision.py` (matching `test_chicken_audio.py`).
   - Goal: `python -m unittest discover -s tests -p "test_*.py"` exits `0` cleanly on Windows.
4. **Fix `TrimManager.STEP["DRAFT"]` in `pipeline/thermohuddle_draft_v2.py`:**
   - Change `"DRAFT": +0.5` to `"DRAFT": 0.0` and remove `ventilation burst` from `CrowdingOverride` docstring/comments.

---

## Tier 2 — Branch & Hardware Contract Alignment
1. **Review & Merge `origin/proposal/temperature-control-flock-monitoring` into `main`:**
   - Pull in `pipeline/four_zone.py`, the upgraded `brooder-scene.js` (4 probes + overhead camera + elevations), and `floor_c` schema updates.
2. **Unify ESP32 Pinout & Serial JSON Contract:**
   - Align firmware pins with Schematic Fig 4.7 (`DS18B20=GPIO4`, `DHT22=GPIO15`, `I2C=21/22`, `ZC=18`, `PSM=19`, `Relay=26/27`).
   - Standardize the ESP32 ↔ Pi serial JSON packet (`ambient_temp_c`, `humidity_pct`, `floor_c: {A,B,C,D}`, `mq137_raw`, `mq137_volts`, `nh3_rel_ppm`, `mq137_do_alert`, `fan_on`, `dimmer_pct`, `status`) and commands (`FAN:1/0`, `DIM:<0-100>`).
   - Add Windows `COM*` port enumeration (`serial.tools.list_ports`) to `esp32_sensor_bridge.py` for local USB bench testing.

---

## Tier 3 — Offline Core Modules (Pi-Ready & Unit-Tested)
1. **Spatial Point-Pattern Module (`th-visiond` math):**
   - Implement exact **Ripley's `K(r)` / `L(r)`** and **Clark–Evans `R`** on the `100 × 80 cm` floor alongside NND and `4×4` Shannon evenness `H'`, with deterministic unit tests.
2. **`th-brain` Supervisory FSM Module:**
   - `30 s` windows, `4-of-5` agreement, weighted cross-modal confidence gate `C = Σ(w·s)/Σw ≥ 0.60` (`w_t=0.45, w_v=0.35, w_a=0.20`, dynamic re-normalization when a modality is blanked/invalid), `±2.0 °C` trim (`10-min` dwell, `1 °C/h` ramp), `>45%` crowding rule (no fan), and P0–P4 arbitration.
3. **`th-sensord` Safety & Inner PID Module (Zero AI Imports):**
   - 4-probe DS18B20 median PV + outlier rejection (`85`, `-127`, CRC, `>5 °C` from median), P1 `38 °C` shutoff / `36 °C` resume (monitoring all plausible probes including outliers), `10-min` cold-side alert, and inner PID dimmer loop.
4. **`th-uplink` SQLite WAL Outbox + Supabase Sync:**
   - Local SQLite WAL queue (`telemetry_raw`, `behavior_windows`, `control_events`, `model_accuracy`) with offline outage buffering and mocked HTTP replay tests.
5. **4-Stage Offline Ablation Replay Harness (Stages A–D):**
   - Deterministic log replayer comparing Stage A (PID only), B (+ simple counts), C (+ spatial metrics), and D (+ audio) for missed events, false alerts/hour, wrong-direction trims, and uncertain decisions.

---

## Tier 4 — 3D Bento PWA Verification & Polish
1. Run existing browser check scripts (`tests/pilot-checks.js`, `tests/pilot-ui-checks.js`, `tests/cloud-feed-checks.js`, `tests/pilot-regressions.js`) against a local HTTP server (`1440px` & `390px` viewports, dark & light themes).
2. Verify 4-zone floor probe (`A/B/C/D`) rendering and simulated scenario parity.
3. Optional cleanup: replace `p5.min.js` vector/clock math with ~30 lines of vanilla JS so the PWA has zero unused framework overhead.

---

## Deferred Until Hardware Arrives (Pi 5 + ESP32)
- Live MIPI CSI-2 NoIR camera capture + physical `DICT_4X4_50` ArUco marker calibration.
- Live INMP441 I2S `16 kHz` audio capture & exhaust-fan noise masking calibration.
- Physical 150 W ceramic IR emitter + Zero-Cross AC dimmer + KSD301 `45 °C` trip bench test.
- 14-day live trial with 20 day-old chicks.
