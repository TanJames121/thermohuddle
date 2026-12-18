# Eyes: Pi 5 observation-only vision

This is not an authorization to connect loads. No service, camera, collection or MQTT is needed for the offline benchmark. The current checkout needs the project venv with OpenCV ArUco, NumPy, psutil, Picamera2 and, for PT, Ultralytics 8.3.228 and torch 2.9.1+cpu. Use only the owner's verified PT file; Python checkpoints are not safe from untrusted sources.

```bash
cd ~/thermohuddle
source ~/thermohuddle-ai-env/bin/activate
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2
python3 -m pip install --only-binary=:all: onnxruntime==1.32.0 ncnn==1.0.20261020 portalocker==4.5.0
ls ~/Downloads/thermohuddle*zip ~/thermohuddle-models/vision_v1/
(cd ~/thermohuddle-models/vision_v1 && sha256sum -c SHA256SUMS)
python3 -m unittest discover -s tests -p test_eyes_ears.py -v
```

The download was `thermohuddle_v3_yolo11n_bundle.zip`, not `thermohuddle_chick_model_bundle.zip`. The manifest and export metadata identify YOLO11n, class 0 chick. PT SHA matches the manifest. ONNX and NCNN hashes were computed locally, not independently signed. The original ZIP is intact; downloaded Python and bytecode were excluded. V1 pins in `pipeline/eyes_backend.py`:

- best.pt `b5325a0bc09858853b55b8d7f991fce7c8b2c04ab756518c82d7c052038b52d5`
- best.onnx `009da90b9b796c2e284ecf90510c5e63c5e3fd8c438d0e7e6fa4b2d501d5f363`
- best_ncnn_model/model.ncnn.bin `4ed70ce28203f168257e8ad6838798e41cfe8a98b42379246e6b4219b7b0b611`
- best_ncnn_model/model.ncnn.param `c70298696b4ce8842ed0e3ed101db4e18f680a114e90d8de4c3ccedcde5f9186`
- best_ncnn_model/metadata.yaml `728903076b62c9de125860a280646fa54a15a75d4cd01928cc0e83d517397cdb`

## Reproduce offline

Both model directories are required for the paired tool. Default local image directory is `~/Desktop/Thesis/training/datasets/vision/merged-chick-detect/test` (or `--test PATH` with `images/*.jpg` and YOLO `labels/*.txt`). No raw media is written. Use a new output directory each run.

```bash
out=$(mktemp -d "$HOME/thermohuddle-models/run.XXXXXX")
for pair in onnx:640 ncnn:640 pt:320 pt:384 pt:640; do
  python3 tools/pi_inference.py --backend "${pair%:*}" --size "${pair#*:}" > "$out/${pair/:/-}.jsonl" || break
done
python3 tools/summarize_pi.py "$out"/*.jsonl
python3 tools/pi_inference.py --backend onnx --size 640 --seconds 600 > "$out/paired.jsonl" && python3 tools/summarize_pi.py "$out/paired.jsonl"
```

One process per backend, two vision threads, one ONNX audio thread, full prediction including lighting/ArUco/CLAHE/filter, excluding image decode, camera and MQTT. Independent cold loads exclude interpreter and common module startup. Each pass also computes MFCC and CNN on one generated second per image. Timed mode repeats the set at 1 Hz, not simultaneous camera/mic I/O. Guard aborts on current voltage/throttle/thermal flags, ≥75 °C or <512 MiB available. `process_cpu_pct` is per core, system CPU spans all cores. For the initial run see `~/thermohuddle-models/measurements/`. Inspect `vcgencmd get_throttled` and `vcgencmd measure_temp` before longer runs.

| Backend | Input | Load / first prediction ms | Warm median / p95 ms | Count MAE | Exact / 142 |
|---|---:|---:|---:|---:|---:|
| ONNX CPU |640|89 / 249|229 / 279|2.775|42|
| NCNN CPU |640|100 / 179|129 / 164|2.789|40|
| Ultralytics PT |320|2113 / 234|142 / 196|5.113|0|
| Ultralytics PT |384|2172 / 255|174 / 205|4.810|0|
| Ultralytics PT |640|3267 / 464|368 / 416|2.775|42|

143 mixed legacy images, 813 boxes. One lighting rejection (5 labels) is unavailable, never scored as zero. Counts include all chick classes in the reference. No guarantee of independence from the v3 training sources. ONNX counted 432 versus 808 annotations on the 142 usable images. PT640 agreed with ONNX on 142 counts, NCNN on 140. The 0.40 threshold, 0.50 NMS IoU, day-1 height filter and `augment=False` were retained. ONNX is the conservative reference; NCNN is faster but slightly less accurate here. Neither passes both targets. Do not infer field accuracy from this test. Fixed ONNX `[1,3,640,640]` and NCNN static 8400 anchors preclude smaller inputs. Do not resize those graphs by changing a flag.

## Paired replay result

600 seconds on Pi 5, ONNX 640 plus one synthetic audio second per scheduled frame, 600/600 slots, no exceptions or skipped slots. Four repeats of the same lighting rejection were unavailable. Median/p95: vision 232.69/273.38 ms, audio log-mel + ONNX + vote 3.22/4.46 ms, MFCC 2.41/3.34 ms. CPU 45.70% of one core for the process, 16.97% whole system including concurrent work. RSS 168.42 to 202.25 MiB, peak 202.25 MiB, +0.16 MiB after minute one. Swap 0 MiB, temperature ≤53.45 °C sampled, throttle flags 0x0. This supports 1 Hz replay, not the 150 ms target or two months of operation. Run a supervised 24–72 hour soak with real capture after hardware approval.

## Camera and rollback

```bash
rpicam-hello --list-cameras
# Only with an approved scene and detected camera, no --publish:
python3 pipeline/th_visiond.py --config deploy/vision_v1.example.json --seconds 30 --cadence 1
journalctl --user -u th-visiond.service -n 30 --no-pager
```

If no camera appears, check cable orientation and seating with power disconnected during an approved maintenance window. Do not change overlays or reboot automatically. For floor observations configure measured symmetric `marker_span_cm`, matching `calibration` NPZ and `day` in a separate config. Without mapping the detector still runs, but spatial telemetry is unavailable. See [export contract](docs/calibration-export-schema.md). Keep collection off. Do not use the production service for this test: it passes `--publish`. Ctrl+C stops a foreground run. No installed service or active config was changed. Return to the legacy checkpoint with `python3 pipeline/th_visiond.py --config deploy/vision.example.json --seconds 30` only after camera approval. Original example and units are backed up under `~/thermohuddle-models/backups/`. Never bypass hash errors; recheck the trusted archive instead.
