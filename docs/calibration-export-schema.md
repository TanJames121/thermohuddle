# Calibration JSONL v1

Disabled unless `--calibration-dir DIR` is explicitly supplied to a worker after collection approval. No dashboard, network export, image, PCM or automatic training. One writer per stream in a private local directory outside Git. UTF-8, one object per newline, no NaN. `audio.jsonl` and `vision.jsonl` each rotate at 2,097,152 bytes with three backups (`.3` oldest, then `.2`, `.1`, current). Read complete lines only. Import by stream and UTC, retaining source file/offset and deduplicating copied records. Do not join streams by row number. A gap or absent file is missing data. Oversize or unwritable records log errors and are skipped.

Every top-level key is present. Nullable values mean unknown, unavailable or inapplicable. Never substitute 0, false, or the batch size.

- `schema_version`: integer 1. `stream`: `vision` or `audio`. `utc`: ISO 8601 UTC with +00:00, frame request or block end. `cycle`: 1, 2, 3 or null. `experiment_day`: positive integer or null. Set with `--cycle` and `--experiment-day`, independent of the vision growth day. No fixed cycle duration.
- `model`: null if not loaded, else `{name:string,version:string|null,sha256:string}`. SHA is 64 lowercase hex digits for the weights file (NCNN: bin; param/metadata hashes separately pinned). `config`: object per stream below. `latency_ms`: nonnegative number, vision capture plus prediction or audio analysis of the whole block, excluding I/O to files/MQTT.
- `sensors`: null when no fresh environmental packet is available, otherwise `{available:boolean|null,fan_on:boolean|null,ambient_temp_c:number|null,pv_c:number|null}`. `available` is the explicit availability flag or inverse floor probe fault if supplied. Temperatures are °C. Vision does not subscribe to sensors.
- `human_labels`: always null from the Pi. Reviewers must store annotations separately with reviewer identity, timestamp and record reference. Predictions are not truth.

## Vision

`config`: `{backend:string,image_size:integer,confidence:number,iou:number,min_area:number,day:integer,agnostic_nms:boolean,augment:false,marker_targets_cm:[[x,z],...],lens:boolean}`. `prediction`: `{count:integer|null,boxes:array|null,candidate_scores:array|null,lighting_ok:boolean,lighting_reason:string,mapped:boolean}`. Boxes `[left,top,right,bottom,score,class_id]` in full processed frame pixels after optional undistortion; class 0 is chick for vision_v1. Count and boxes are after NMS and geometric filtering. On lighting failure both are null; a valid empty frame gives 0 and []. Without mapping this is detector-only, not a valid floor observation for control. Candidate scores are pre-NMS, before final threshold, at or above min(0.05,confidence) for ONNX/NCNN, null for PT. They are not aligned with final boxes.

## Audio

`config`: `{sample_rate:16000,capture_rate:16000|48000,window_s:number,threshold:0.9059|null,vote:[3,5]|null}`. `prediction`: `{audio_class:string|null,audio_valid:boolean,fan_blanked:boolean,cnn_available:boolean,cnn_probability:number|null,cnn_vote:boolean|null,cnn_corroborated:boolean|null,cnn_windows:array}`. MFCC labels: QUIET, CALM_CHIRPING, DISTRESS_CHIRPING, AMBIENT_NOISE, FAN_MASKED. `cnn_windows` oldest first: `{ts:number,probability:number|null,vote:boolean|null}` per full second, end time in Unix UTC seconds; [] when masked, missing, or unavailable. Block probability and vote reference the last second. Vote is null until five consecutive valid seconds, then true for at least three positives. Corroboration requires a positive vote, current presence and valid MFCC distress. Raw CNN scores and votes alone never authorize an alarm or actuation.

Synthetic example, not a measured observation:

```json
{"schema_version":1,"stream":"audio","utc":"2026-12-18T00:00:00+00:00","cycle":1,"experiment_day":null,"model":{"name":"TinyDistressCNN","version":"audio_v1","sha256":"1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55"},"config":{"sample_rate":16000,"capture_rate":48000,"window_s":3,"threshold":0.9059,"vote":[3,5]},"latency_ms":1.2,"sensors":null,"prediction":{"audio_class":"FAN_MASKED","audio_valid":false,"fan_blanked":true,"cnn_available":false,"cnn_probability":null,"cnn_vote":null,"cnn_corroborated":null,"cnn_windows":[]},"human_labels":null}
```
