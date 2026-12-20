# Harsh Critic Defense Audit (No Yes-Man)

> **Purpose:** Unvarnished principal-engineer critique of every electrical, algorithmic, architectural, and defense-panel flaw found across `e:\Thermo\thermohuddle` and the thesis spec.

---

## CRITICAL #1 — Electrical Over-Voltage Risk on ADS1115 & ESP32 GPIO
- **Where:** Schematic Fig 4.7 & `firmware/ThermohaddleDht22Mq_nov13a/ThermohaddleDht22Mq_nov13a.ino` (`L10–L13`, `L52–L58`).
- **The Flaw:** The MQ-137 module heater/bridge runs at `5 V` (`VCC_MQ = 5.0`), meaning its analog `AOUT` and comparator `DO` can swing up to `5.0 V`. Yet Schematic Fig 4.7 powers the ADS1115 at `VDD = 3.3 V` and `MQ137_DO_PIN` connects directly to `3.3 V` ESP32 `GPIO 25`.
- **Consequence:** Feeding `> 3.6 V` (`VDD + 0.3 V`) into a `3.3 V`-powered ADS1115 violates its absolute maximum rating (clipping or damaging the chip), and `5 V` into `GPIO 25` stresses the ESP32 input.
- **Required Fix (Hardware):** Add a `2:1` or `10k/18k` resistive voltage divider on `MQ-137 AOUT -> ADS1115 A0` (and `DO -> GPIO 25`), or power ADS1115 at `5 V` with a bidirectional I2C level shifter.

---

## CRITICAL #2 — Audio Architecture Mismatch (MITIGATED OFFLINE)
- **Where:** `pipeline/chicken_audio.py` (`L1–L141`) & `pipeline/th_audiod_core.py` (new).
- **Status (`2026-12-13`):** Built `pipeline/th_audiod_core.py` implementing genuine `16 kHz` 13-MFCC extraction + deterministic fan-blanking suppression + `2–5 kHz` distress scoring (verified by unit tests). Still needs live INMP441 I2S capture wiring on the Pi 5.

---

## CRITICAL #3 — KSD301 Physics, TRIAC EMI, and `RL_KOHM` Calibration
- **Where:** `ThermohaddleDht22Mq_nov13a.ino` (`L23`: `RL_KOHM = 47.0`) vs `05_all_sensors_mqtt.ino` (`L36`: `MQ_RL = 1.0`), plus 150 W Ceramic Emitter + KSD301 (`45 °C`) + Zero-Cross AC Dimmer.
- **The Flaws:**
  1. **KSD301 Placement Trap:** A `45 °C` KSD301 mounted near a `250–350 °C` ceramic emitter will false-trip immediately; mounted on a cool outer wall, the floor can overheat before the switch reaches `45 °C`. You must bench-measure the thermal offset at the exact mounting point.
  2. **Phase-Angle TRIAC EMI:** Chopping `220 V AC` mid-cycle with a phase-angle dimmer radiates switching noise onto unshielded 1-Wire (`DS18B20`) and I2C (`ADS1115`) lines. **Zero-cross time-proportional (burst/SSR) control** over a `1–2 s` window is cleaner and matches the high thermal inertia of a 150 W ceramic bulb.
  3. **MQ-137 `RL` Mismatch:** `47 kΩ` vs `1 kΩ` shifts calculated `Rs` by `47×`, invalidating `nh3_rel_ppm`. Measure the actual load resistor on your physical MQ-137 PCB with a multimeter.

---

## HIGH #4 — 25% Z-Axis Geometry Stretch in Production `chicken_vision.py`
- **Where:** `pipeline/chicken_vision.py` (`L8–L13`, `L178–L189`).
- **The Flaw:** `CORNER_MAP` maps the `100 × 80 cm` brooder (actually `90 × 70 cm` between 5 cm inset ArUco centers!) onto a `100 × 100` square `[-50, 50]²`. Computing NND, Clark–Evans `R`, or Ripley's `K` directly on `[-50, 50]²` stretches Z-axis distances by `25%–28.6%`.
- **Fix Status:** Added `from_normalized_square()` in `pipeline/spatial_metrics.py` to rescale to physical `100 × 80 cm` before computing spatial metrics. Still need to measure physical ArUco center-to-center spacing once printed/mounted.

---

## HIGH #5 — Silent `zones` Drop on `proposal/temperature-control-flock-monitoring` (FIXED)
- **Where:** `cloud-feed.js` (`L4–L8`, `cloudObservationOf`).
- **Status (`2026-12-13`):** **Fixed on `main`.** `cloudObservationOf()` now forwards `...(sample.zones ? { zones: sample.zones } : {})`, and `tests/model-pilot-checks.js` verifies both forwarding and `#zone-values` rendering.

---

## HIGH #6 — Pi 5 CPU Latency Budget (`augment=True` TTA)
- **Where:** `pipeline/chicken_vision.py` (`L124`, `L140–L144`).
- **The Flaw:** `augment=True` runs 3× test-time augmentation passes at `imgsz=640` on `torch.set_num_threads(2)`, roughly tripling inference latency on Raspberry Pi 5 CPU.
- **Required Fix:** Benchmark `augment=False` vs `augment=True` (and NCNN/ONNX export) on the Pi 5 once connected; keep `augment=False` if latency exceeds the ~10 s pipeline budget.

---

## HIGH #7 — Pinout Drift & 5 V Relay Logic Risk
- **Where:** `ThermohaddleDht22Mq_nov13a.ino` (`GPIO 13/25/33`) vs Schematic Fig 4.7 (`GPIO 15/26/27` + missing `GPIO 4` DS18B20 and `GPIO 18/19` Dimmer).
- **The Flaw:** Active-LOW `5 V` opto-relay modules driven directly by `3.3 V` ESP32 GPIOs can fail to turn cleanly OFF (`5 V - 3.3 V = 1.7 V` forward-biases the optocoupler LED). Verify with `JD-VCC` jumper removed or use an NPN/MOSFET low-side driver.

---

## MEDIUM #8 — Cloud Uplink & Unmerged Branch (RESOLVED OFFLINE)
- **Status (`2026-12-13`):**
  - Built `pipeline/th_uplink_outbox.py` (SQLite WAL outbox + `telemetry_raw` / `behavior_windows` / `control_events` / `model_accuracy` Supabase REST sync).
  - Selectively ported `four_zone.py`, upgraded `brooder-scene.js`, and `zones` pipeline from `proposal/temperature-control-flock-monitoring` **without** adopting that branch's removal of behavioral trim.
