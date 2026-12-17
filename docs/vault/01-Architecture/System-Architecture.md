# System Architecture & Target Spec

Cross-reference between the thesis specification (`CHAPTER I–IV`), the `main` branch (`1a24609`), `origin/proposal/temperature-control-flock-monitoring` (`b933d2b`), and `pipeline/thermohuddle_draft_v2.py`.

---

## 1. Five-Daemon Edge Architecture (Raspberry Pi 5 — 8 GB RAM)

| Daemon | Target Responsibility | Current Implementation Status |
|---|---|---|
| `th-sensord` | Interfaces with ESP32 over USB serial (`esp32_sensor_bridge.py`). Computes PV as median of valid 4× DS18B20 probes (rejects `85 °C`, `-127 °C`, CRC errors, `>5 °C` from median; logs outlier & still monitors it for P1). Runs inner PID dimmer loop + P1 software limits with **zero AI imports**. | **Partial:** `esp32_sensor_bridge.py` reads DHT22 + MQ-137 + fan relay on `main`; `four_zone.py` on `proposal` branch adds 4-zone `floor_c` + `/sys/bus/w1/devices` reader; PID + P1 only exist in `thermohuddle_draft_v2.py` (with stubs). |
| `th-visiond` | Overhead NoIR Camera Module 3 Wide + 2× 3 W 850 nm IR LEDs. ArUco `DICT_4X4_50` IDs `0–3` homography, `ChickDetector-YOLOv8n` (`conf=0.30`, `>30%` frame-height person rejection), NND, Ripley's K / `L(r)`, Clark–Evans `R`, `4×4` Shannon entropy `H`. | **Partial:** `chicken_vision.py` + `ai_observer.py` implement YOLOv8n, `>30%` filter, and ArUco homography. `comfort_observer.py` computes NND, `4×4` entropy, `max_cell`, centroid, radius — **missing Ripley's K / `L(r)` and Clark–Evans `R`**. |
| `th-audiod` | 16 kHz I2S audio from INMP441 MEMS mic, fan-masked MFCC distress vocalization features. | **Different Model:** `chicken_audio.py` uses a 3-class PyTorch CNN (`Healthy`, `Noise`, `Unhealthy`) on 22.05 kHz log-mel spectrograms (`1.5 s` window), plus FFT `peak_hz` & `2–5 kHz` `distress_ratio` in `ai_observer.py`. |
| `th-brain` | Deterministic FSM over `30 s` windows, `4-of-5` window agreement, cross-modal confidence gate `C = Σ(w·s)/Σw ≥ 0.60` (`w_t=0.45`, `w_v=0.35`, `w_a=0.20`; audio blanked → `w_t=0.56`, `w_v=0.44`), `±2.0 °C` trim (`10-min` dwell, `1 °C/h` ramp), `>45%` max-cell crowding rule (no fan), P0–P4 arbitration. | **Not Unified:** `comfort_observer.py` is observation-only (`60 s` window, `control_allowed=False`, no `th-brain` fusion/trim). `thermohuddle_draft_v2.py` has `TrimManager` + `SafetyRules` + `CrowdingOverride` but lacks `C ≥ 0.60` weighted gate and has `DRAFT=+0.5` bug. |
| `th-uplink` | Local Mosquitto MQTT broker (`:1883` / WS `:9001`), SQLite WAL outbox, Supabase PostgreSQL sync (`telemetry_raw`, `behavior_windows`, `control_events`, `model_accuracy`). | **Partial:** `cloud_snapshot_bridge.py` polls JSON and upserts a single Supabase Storage object (`frames/telemetry/latest.json`). **No SQLite WAL outbox or Postgres table sync yet.** |

---

## 2. Priority Arbitration & Safety Limits (P0–P4)

1. **P0 (Hardware Interlock):** Manual-reset **KSD301** NC bimetallic cutoff (`45 °C` trip) wired in series with 220 V AC mains to the 150 W ceramic IR emitter.
2. **P1 (Software Hard Limit):** `th-sensord` turns heater **OFF** if any plausible DS18B20 probe reaches `38 °C` (including probes excluded from PV as outliers); resumes only when all plausible probes fall to `≤ 36 °C`. Cold-side alert if PV stays `> 2.0 °C` below active setpoint for `10 min` (flags failed lamp or tripped KSD301).
3. **P2 (Air Quality Hazard):** MQ-137 via ADS1115 (`0x48`) triggers 12 V DC exhaust fan relay (`25 ppm` nominal warning / `50 ppm` critical relative indication).
4. **P3 (Bounded Behavioral Trim):** `±2.0 °C` max around age baseline (`34 °C` Day 1 → `29 °C` Day 14; max possible Day-1 setpoint = `36 °C`, `2 °C` below P1). Decays to baseline if camera feed is lost. **Crowding (`>45%` in 1 cell):** priority alert only, **never** turn on exhaust fan (moving air chills chicks and tightens pile). **Draft:** alert caretaker, **leave heater setpoint unchanged**.
5. **P4 (Age-Based Schedule):** `34 °C → 29 °C` linear/stepped ramp over 14 days.

---

## 3. ESP32 Pinout: Schematic (Fig 4.7) vs. Firmware Reality

| Signal | Schematic Fig 4.7 | `ThermohaddleDht22Mq_nov13a.ino` | `esp32_tests/05_all_sensors_mqtt.ino` |
|---|---|---|---|
| 4× DS18B20 (1-Wire, 4.7 kΩ pull-up) | **GPIO 4** | *Not implemented* | **GPIO 4** |
| DHT22 (Ambient Temp/RH) | **GPIO 15** | **GPIO 13** (mismatch) | **GPIO 15** |
| ADS1115 I2C (`0x48`, MQ-137 `A0`) | **GPIO 21 (SDA) / 22 (SCL)** | **GPIO 21 / 22** | *Uses raw `GPIO 34` ADC1 instead* |
| Zero-Cross AC Dimmer (`Z-C` / `PSM`) | **GPIO 18 (ZC) / 19 (PSM)** | *Not implemented* | *Not implemented* |
| 2-Ch 5 V Relay (`IN1` Fan / `IN2` Aux) | **GPIO 26 (IN1) / 27 (IN2)** | **GPIO 33** (`FAN_RELAY_PIN`) | *Not implemented* |
| INMP441 I2S Mic | **Pi 5 GPIO 18/19/20** | — | *Separate sketch `04_inmp441_audio`* |
