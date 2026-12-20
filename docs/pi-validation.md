# Pi checkpoint: observation only, NO-GO

Do not deploy this branch as a live control system. Physical outputs must be isolated; no fan, heater, or independent cutoff feedback has been verified. The observation sketch ignores all serial commands, including FAN and DIM. It replaces an earlier actuator-capable sketch and is **not** a drop-in replacement on a running rig. `fan_on:false` and `dimmer_pct:0` denote no command, not measured output. GPIO high impedance is not electrical isolation. The software has no evidence that a real KSD301 has opened. Keep all loads disconnected.

## Reproduction from repository root

Use `~/thermohuddle-ai-env/bin/python3 -m unittest discover -s tests -p 'test_*.py' -v`, `node tests/model-pilot-checks.js`, `systemd-analyze --user verify deploy/systemd/*.service` and `~/thermohuddle-ai-env/bin/python3 tools/vision_smoke.py`. System Python can omit checkpoint tests. User units assume this checkout and venv under the service user's home. Verification is static; it does not enable services.

An isolated Pi run using the pinned model, one repeated synthetic 1280×720 marker frame and ten warm predictions per size measured 320: median 93.4 ms / max 103.8 ms, first 172.4 ms; 384: median 123.9 / max 221.1 ms; 640: median 241.9 / max 257.1 ms. Camera capture excluded. The default 640 fails the latency target. 320 is a trial setting only: validate small-chick recall before accepting it. No inference speed measurement is evidence of detection accuracy.

## Offline evidence and next inputs

The Pi suite passed 96 Python tests without skips and 20 model plus 11 existing JavaScript checks. All five user units passed static verification and all five daemon CLIs accepted `--help`. [Recovery tests](uplink-recovery.md) use a local simulated HTTP outage, not the live cloud. [Dataset tools](../tools/README.md) prepare calibration, markers, negatives, and synthetic training examples. None of these results establish real flock accuracy or electrical safety.

Needed next: a consented empty scene, measured marker spans and resource positions, calibration images, and inspected sensor wiring. Use locally provisioned cloud settings only; do not put credentials in git or chat.

## Observation setup (after permission)

Use `deploy/vision.example.json` as a starting point for `~/.config/thermohuddle/vision.json`. In `detector`, set `marker_span_cm` to the measured horizontal and vertical marker center spans (symmetric insets only), `day` to 1–14, `calibration` to the local npz file (camera_matrix, dist_coeffs, image_size [1280,720]), and optionally `image_size` to 320. Never accept the default full-floor span for inset markers. Only use `single_class:true` with a trusted `{0: chick}` model and its independently verified `expected_sha256`. The camera is not geometrically validated just because a transform exists. Floor coordinates are centered cm; MQTT keeps normalized ±50 on both axes. Marker cache expires after three missed frames. Validate with 5–10 ruler/decoy points, max error <1 cm. Tracking and bright-blob warnings are advisory; smoothed counts cannot create locations or override an empty frame.

For a consented empty rig run, `~/thermohuddle-ai-env/bin/python3 pipeline/th_visiond.py --config ~/.config/thermohuddle/vision.json --seconds 610` processes frames in memory without MQTT. Confirm all scene challenges manually (shavings, equipment, tags, hands, shadows). Require zero positives, no invalid frames, at least 600 s, and ≤150 ms per frame including capture. The report alone cannot certify scene coverage. No IR training set, exported model, or 14-day live trial is implied.

Dedicated camera topics use `thermohuddle/telemetry/vision`; brain summaries use `thermohuddle/inference/window`. Do not run legacy ai_observer alongside the service stack. The brain takes `--zones` as JSON rows `[name,x_cm,z_cm,radius_cm]`. Set `--day` on sensord; align detector day manually. Verify the selected `--device` for audiod is the intended 16 kHz microphone, not the default desktop source. No live recording or fan calibration has been performed.

## Electrical signoff outstanding

Before power, have a qualified person verify actual wiring, AOUT and DO protection under worst-case tolerances, effective load including divider, reference calibration, relay isolation and off state. The build defaults to DHT GPIO13 and no probes. `TH_FIG47` opts into DHT GPIO15 and DS18B20 GPIO4 with DallasTemperature/OneWire; fill the verified ROM addresses A–D before bench use. No unverified mains switching or temperature-triggered fan command is implemented. ADC_FRACTION is ADC/module voltage. Zero calibration constants mean unknown gas, not clean air. Bench sketches use different indicative fits; never combine readings as calibrated ppm. Native C++ math tests are not an ESP32 build. Require board build, independent thermal cutoff and P1 dummy-load tests, and verified no-heating behavior on disconnected probes before any live deployment.
