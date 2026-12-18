# Ears: TinyDistressCNN audio_v1

This model adds observation evidence. It does not alter heater commands or replace MFCC classification. Use the existing Pi venv. From `~/thermohuddle`:

```bash
source ~/thermohuddle-ai-env/bin/activate
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2
python3 -m pip install --only-binary=:all: onnxruntime==1.32.0
ls ~/Downloads/thermohuddle_audio_v1_bundle.zip ~/thermohuddle-models/audio_v1
(cd ~/thermohuddle-models/audio_v1 && sha256sum -c SHA256SUMS)
sha256sum pipeline/audio_features.py
python3 -m unittest discover -s tests -p test_observation_v1.py -v
PYTHONPATH=pipeline python3 -c 'import numpy as np; from chick_distress_onnx import Distress; d=Distress("~/thermohuddle-models/audio_v1"); print(d.session.get_providers(), d.predict(np.random.default_rng(123).normal(0,.01,16000)))'
```

`chick_distress.onnx` is 318,215 bytes, SHA-256 `1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55`. Manifest version audio_v1, 79,090 training parameters, class order not_distress, distress. The ZIP's feature source matched repository bytes (`ecdad86bcf8f19f64777b962f33cd5bc5355071d8063f9b6be4ec21d3860b108`); the downloaded script is not installed or executed. Use CPUExecutionProvider, one thread. Input `logmel` float32 [batch,1,64,98]; output `logits` float32 [batch,2]. Mono 16 kHz, FFT 512, Hann 400, hop 160, 64 bands from 200–8000 Hz, 10log10(mel+1e-10), clip mean removed. No torch/librosa needed. Other runtime packages already present: NumPy, sounddevice, scipy for resampling, paho-mqtt. See [paired benchmark commands](README_EYES.md).

## Device check and observation

```bash
arecord -l
pinctrl get 18-20
python3 -m sounddevice
# Only after microphone approval; recheck PortAudio index first:
python3 pipeline/th_audiod.py --offline --device 1 --capture-rate 48000 --model-dir ~/thermohuddle-models/audio_v1 --blocks 3
journalctl --user -u th-audiod.service -n 30 --no-pager
```

The Google voiceHAT capture device appeared as ALSA card 2 device 0, PortAudio index 1. Direct 16 kHz negotiation failed. The supported 48 kHz mono path downsamples 3:1 with `resample_poly`. Check GPIO18 clock, 19 WS, 20 data, 3.3 V and common ground with power disconnected. Enumeration cannot verify the physical INMP441 or channel. No overlays changed. Offline mode does not subscribe or publish; without fresh fan feedback the live analysis stays masked. Use the synthetic standalone test above to exercise inference independently of those gates. No recording or calibration export by default. Do not omit `--offline` for bench tests.

Default capture uses continuous three-second blocks, split into three whole seconds. Overflow, missing/invalid audio, digital silence, fan masking and timestamp gaps reset votes. At least 3 of 5 valid consecutive probabilities ≥0.9059 are required. A raw positive vote is not an alarm: corroboration also requires MFCC distress and current chick presence. Unknown fan blocks evidence; active fan extends blanking by 600 seconds. `cnn_available:false` and null CNN outputs indicate missing evidence. For invalid model or unavailable runtime the daemon logs a warning and retains MFCC. Do not treat silence or missing input as healthy. The Colab confusion matrix is not a Pi field test: 24 of 26 false positives were Mao background, and zero voted false alarms was evaluated only on ESC-50 sequences.

Ctrl+C stops foreground observation. For MFCC-only rollback run the same offline command without `--model-dir`. Existing services and their defaults are untouched. `~/thermohuddle-models/backups/before-eyes-ears.txt` lists the original environment. If validation fails check hashes, file size, feature spec and manifest; never lower the threshold or disable checks to get a prediction. See [local JSONL](docs/calibration-export-schema.md). Do not collect until approved.
