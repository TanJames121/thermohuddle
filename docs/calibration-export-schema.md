# Calibration JSONL v2

Disabled unless `--calibration-dir DIR` is explicitly supplied to a worker after collection approval. No dashboard, network export, or automatic training. Raw frames/audio clips are only written when explicitly enabled (`--media-every S` for vision, `--audio-media` for audio) inside the private calibration directory outside Git. One writer per stream in a private local directory (`0700`). UTF-8, one object per newline, no NaN.

`audio.jsonl` and `vision.jsonl` rotate at `--calibration-max-mb` MiB (default `2.0` MiB) with `--calibration-backups` backups (default `3`: `.3` oldest, then `.2`, `.1`, current). Read complete lines only. Import by stream and UTC, retaining source file/offset and deduplicating copied records. Do not join streams by row number. A gap or absent file is missing data. Oversize or unwritable records log errors and are skipped.

Every top-level key is present. Nullable values mean unknown, unavailable or inapplicable. Never substitute 0, false, or the batch size.

- `schema_version`: integer `2`. `stream`: `vision` or `audio`. `utc`: ISO 8601 UTC with `+00:00`, frame request or block end. `cycle`: `1`, `2`, `3`, `4` or `null`. `experiment_day`: positive integer or `null`. Set with `--cycle` and `--experiment-day`, independent of the vision growth day. No fixed cycle duration.
- `config_sha256`: 64-character lowercase SHA-256 of the active `thermohuddle.config.v2` file when `--approved-config` is supplied, else `null`.
- `model`: `null` if not loaded, else `{name:string,version:string|null,sha256:string}`. SHA is 64 lowercase hex digits for the weights file (NCNN: bin; param/metadata hashes separately pinned). `config`: object per stream below. `latency_ms`: nonnegative number, vision capture plus prediction or audio analysis of the whole block, excluding I/O to files/MQTT.
- `sensors`: `null` when no fresh environmental packet is available, otherwise `{available:boolean|null,fan_on:boolean|null,ambient_temp_c:number|null,pv_c:number|null}`. `available` is the explicit availability flag or inverse floor probe fault if supplied. Temperatures are °C. Vision does not subscribe to sensors.
- `human_labels`: always `null` from the Pi. Reviewers must store annotations separately with reviewer identity, timestamp and record reference. Predictions are not truth.

## Vision

`config`: `{backend:string,image_size:integer,confidence:number,iou:number,min_area:number,day:integer,agnostic_nms:boolean,augment:false,marker_targets_cm:[[x,z],...],lens:boolean}`.
`prediction`: `{count:integer|null,boxes:array|null,scored_boxes:array|null,score_floor:number|null,candidate_scores:array|null,lighting_ok:boolean,lighting_reason:string,mapped:boolean,quality:{luma_mean:number,luma_std:number,blur_var:number}|null,media:string|null}`.

- `boxes`: `[left,top,right,bottom,score,class_id]` after NMS, geometric filtering, and counting threshold (`confidence`).
- `scored_boxes`: post-NMS, geometrically filtered boxes down to `min(score_floor, confidence)` when `--score-floor` is supplied, else `null`.
- `score_floor`: configured floor when `--score-floor` is supplied, else `null`.
- `quality`: grayscale subsample luminance mean/std and Laplacian blur variance.
- `media`: relative path under `--calibration-dir` (e.g. `media/vision/<utc>.jpg`) when `--media-every` saves a frame, else `null`.
- On lighting failure `count`, `boxes`, `scored_boxes`, and `candidate_scores` are `null`; a valid empty frame gives `0` and `[]`.

## Audio

`config`: `{sample_rate:16000,capture_rate:16000|48000,window_s:number,threshold:number|null,vote:[k,n]|null,fan_blank_s:number,quiet_floor_db:number}`.
`prediction`: `{audio_class:string|null,audio_valid:boolean,fan_blanked:boolean,cnn_available:boolean,cnn_probability:number|null,cnn_vote:boolean|null,cnn_corroborated:boolean|null,cnn_windows:array,level_db:number|null,peak_hz:number|null,distress_ratio:number|null,media:string|null}`.

- MFCC labels: `QUIET`, `CALM_CHIRPING`, `DISTRESS_CHIRPING`, `AMBIENT_NOISE`, `FAN_MASKED`.
- `cnn_windows` oldest first: `{ts:number,probability:number|null,vote:boolean|null}` per full second, end time in Unix UTC seconds; `[]` when masked, missing, or unavailable.
- `media`: relative path under `--calibration-dir` (e.g. `media/audio/<utc>.wav`) when `--audio-media` saves a 16-bit mono WAV clip (triggered on any window probability `>= 0.50` or every `--audio-sample-every` seconds), else `null`.

## Recommended Cycle-1 Flags & Storage Check

Before starting Cycle-1 capture, verify free SD-card space (`df -h`), especially when saving media:

```bash
# Vision (Cycle 1 raw-score + periodic JPEG capture)
python3 pipeline/th_visiond.py --config deploy/vision_v1.example.json \
  --approved-config ~/thermohuddle-config --cycle 1 --experiment-day 1 \
  --calibration-dir ~/thermohuddle-cal/cycle1 \
  --calibration-max-mb 64 --calibration-backups 50 \
  --score-floor 0.05 --media-every 60 --cadence 1

# Audio (Cycle 1 ONNX + triggered/periodic WAV capture)
python3 pipeline/th_audiod.py --model-dir ~/thermohuddle-models/audio_v1 \
  --capture-rate 48000 --device 1 \
  --approved-config ~/thermohuddle-config --cycle 1 --experiment-day 1 \
  --calibration-dir ~/thermohuddle-cal/cycle1 \
  --calibration-max-mb 64 --calibration-backups 50 \
  --audio-media --audio-sample-every 300
```

Package the capture directory for the dashboard with:

```bash
python3 tools/calibration_bundle.py ~/thermohuddle-cal/cycle1 ~/thermohuddle-cal/cycle1-bundle
```

## Changelog

- **v2**: Added cycle `4`, top-level `config_sha256`, configurable rotation (`--calibration-max-mb`, `--calibration-backups`), vision `scored_boxes`/`score_floor`/`quality`/`media`, and audio `level_db`/`peak_hz`/`distress_ratio`/`media`.
- **v1**: Initial metadata-only schema (cycles 1–3, fixed 2 MiB × 3 backups).
