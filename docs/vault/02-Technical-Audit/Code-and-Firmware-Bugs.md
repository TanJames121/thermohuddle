# Code & Firmware Audit (Verified Bugs & Gaps)

> **Status Update (`2026-12-13`):** Items #1, #2 (guard + non-blocking serial), #3, #6, and `pilot.js` `cameraLabel` have been **fixed and unit-tested** on `main` (see [[04-Active-Sprint]] and [[Harsh-Critic-Defense-Audit]]).

Every finding below was directly observed in `e:\Thermo\thermohuddle` (`main` @ `1a24609` and `origin/proposal/temperature-control-flock-monitoring` @ `b933d2b`).

---

## 1. `firmware/esp32_tests/05_all_sensors_mqtt/05_all_sensors_mqtt.ino`
- **Compile Error (`L41`):** `DHT dht(DHT_PIN, DHT_TYPE);` references `DHT_TYPE`, which is never `#define`d or declared in this sketch.
- **Malformed JSON Bug (`L105–L113`):**
  ```cpp
  String grid = "[";
  ...
  grid += (i < n - 1) ? "," : "]";
  ...
  grid += n ? "]" : "]";
  ```
  When `n > 0`, the loop already appends `"]"` on the last element, and `L113` appends a **second** `"]"` (`[31.2,31.4]]`), breaking JSON parsing on any subscriber.

## 2. `firmware/ThermohaddleDht22Mq_nov13a/ThermohaddleDht22Mq_nov13a.ino`
- **Pin Mismatches vs. Fig 4.7 Schematic:** `DHTPIN` is `13` (schematic: `15`), `FAN_RELAY_PIN` is `33` (schematic: `26`/`27`).
- **Missing Hardware Paths:** No 4× DS18B20 1-Wire floor array (`GPIO 4`) and no Zero-Cross AC Dimmer (`GPIO 18`/`19`).
- **Unguarded `estimateRelativeNH3(float vOut)` (`L61–L66`):**
  ```cpp
  float rs = ((VCC_MQ - vOut) / vOut) * RL_KOHM;
  float ratio = rs / R0_KOHM;
  return 34.67 * pow(ratio, -3.19);
  ```
  Only `vOut <= 0.01` is guarded. If `vOut >= VCC_MQ` (`5.0 V`, e.g., sensor saturation/fault with `GAIN_ONE` or wiring short), `rs <= 0`, making `pow(ratio, -3.19)` return `inf` or `NaN` — which `Serial.print(nh3EstPpm, 2)` prints as `nan`/`inf`, causing `json.loads()` in `esp32_sensor_bridge.py` to reject the entire packet.
- **Failsafe Threshold Conflict (`L29`):** `FAILSAFE_TEMP_C = 36.0` triggers the exhaust fan on ambient DHT22 `≥ 36.0 °C`, which matches the maximum Day-1 floor setpoint (`34 + 2 = 36 °C`) and could fight heating if ambient air approaches floor temperature.

## 3. `pipeline/thermohuddle_draft_v2.py`
- **Draft Trim Direction Bug (`L443`):**
  ```python
  STEP = {"COMFY": 0.0, "COLD": +0.5, "HOT": -0.5, "DRAFT": +0.5}
  ```
  Thesis spec states that on **Draft**, the system alerts the caretaker and **leaves the heater setting unchanged** (`0.0`), rather than trimming `+0.5 °C`.
- **Crowding Fan Contradiction (`L302`):** `CrowdingOverride` docstring specifies `ventilation burst`, whereas the safety rule explicitly forbids turning on the fan during crowding risk (moving air chills chicks and tightens the pile).
- **Incomplete Spatial Metrics & Stubs:** Missing Ripley's `K` / `L(r)`, and relies on `read_floor_temp_stub()` / `read_nh3_stub()` (`L845–L855`).

## 4. `pipeline/comfort_observer.py`
- **Window & Grid Mismatch:** Defaults to `window_s=60` (`L12`) instead of `30 s`, and bins into a square `[-50, 50]` grid (`L50–L51`) rather than the `100 × 80 cm` brooder footprint.
- **Missing Spatial Descriptors:** Computes `max_cell`, `nnd`, `centroid`, `radius`, and `entropy`, but omits **Ripley's `K` / `L(r)`** and **Clark–Evans `R`**.

## 5. `pipeline/esp32_sensor_bridge.py`
- **Missing `floor_c` & Dimmer Support on `main`:** `parse_esp32_line()` only parses `ambient_temp_c`, `humidity_pct`, and `mq137_*` / `nh3_rel_ppm` / `fan_on`. Only `FAN:1`/`FAN:0` commands exist (`L94–L96`).
- **Linux-Only Port Discovery (`L105`):** `discover_serial_ports()` only globs `/dev/serial/by-id/*`, `/dev/ttyUSB*`, `/dev/ttyACM*` (fails auto-discovery on Windows `COM*` during local bench testing).

## 6. `tests/test_cloud_snapshot_bridge.py` & `tests/test_chicken_vision.py`
- **Windows `KeyError: 'TMPDIR'` (`test_cloud_snapshot_bridge.py` L261, L308, L343):** Uses `os.environ["TMPDIR"]` directly instead of `os.environ.get("TMPDIR")` (or `tempfile.TemporaryDirectory()` default), causing 3 test errors on Windows.
- **Missing Optional-Dependency Skip Guards (`test_chicken_vision.py` L33, L44):** Imports `cv2` and instantiates `ChickenVision` (`import torch`) without `unittest.skipUnless`, causing 2 errors when ML packages aren't installed locally.

## 7. Unmerged Branch Drift (`origin/proposal/temperature-control-flock-monitoring` @ `b933d2b`)
- Contains 11 modified/added files vs `main`, including:
  - `pipeline/four_zone.py` (82 lines: `probe_ids_valid`, `read_pi_probes` via `/sys/bus/w1/devices`, `heat_request`, `ZoneMonitor` with `>45%` quadrant gathering).
  - Upgraded `brooder-scene.js` (`791` lines changed: models the 4 floor probes, overhead camera, and dimensioned front/side elevations).
  - Updated `index.html`, `pilot.js`, `ai_observer.py`, `cloud_snapshot_bridge.py`, `esp32_sensor_bridge.py`, `sw.js`, and `RASPI5_FOUR_ZONE_NOTES.txt`.

## 8. Backend & UI Technical Gaps
- **No SQLite WAL Outbox / Postgres Table Sync (`cloud_snapshot_bridge.py`):** Currently overwrites a single Supabase Storage JSON (`frames/telemetry/latest.json`). Needs local SQLite WAL buffering and sync to `telemetry_raw`, `behavior_windows`, `control_events`, and `model_accuracy`.
- **Legacy `p5.min.js` Dependency (`index.html` L7, L690–L730):** `p5.min.js` is still loaded solely for `p5.Vector` and simulation clock (`noCanvas()`), while `brooder-scene.js` renders `#p5canvas` with Three.js.
