# Section 4.3 — local image preparation

Run from repository root with Python 3, NumPy and OpenCV (markers need `cv2.aruco.generateImageMarker`). No camera, network, model or pipeline needed. Use **new** outputs under an existing directory outside version control. Inputs are flat folders of 8-bit PNG/JPEG files, oriented by stored pixels, not EXIF. Keep sources separate by provenance. `--origin` is your declaration, not something the software can verify. Use `synthetic` for fixtures and generated inputs; never deploy synthetic calibration or count simulated data toward physical gates.

```sh
python3 tools/prebuy.py calibrate boards camera_calibration.npz --origin real --board 9 6 --square-mm 20
python3 tools/prebuy.py markers printable
python3 tools/prebuy.py negatives empty negatives --origin real --confirmed-empty
python3 tools/prebuy.py simulate overhead simulated --origin real --seed 7
python3 tools/prebuy.py paste empty composites --origin real --confirmed-empty --cutout chick.png --seed 7
python3 -m unittest discover -s tests -p test_prebuy.py -v
```

* Calibration: substitute actual **inner** columns, rows and square side. Use 15–20 sharp, varied tilted views covering edges at identical deployment resolution and optics. Near-identical corner arrays and failed detections are skipped; 15 usable views required. Standard OpenCV pinhole model for `cv2.undistort`, not `cv2.fisheye`. NPZ includes `camera_matrix` (3×3), `dist_coeffs`, `image_size` (width, height), `origin`, `rms_px`, board parameters and used/rejected filenames. Read with `allow_pickle=False`. The 2 px RMS rejection is a sanity check, not proof of edge accuracy.
* Markers: DICT_4X4_50 IDs 0–3 with white margins. Physical matte mounting, center-to-center cm measurements, diffused 850 nm lighting, fixed exposure/gain at 1280×720 or better and independent ruler/decoy checks (<1 cm) remain unverified.
* Negatives: manually inspect **every** background for zero chicks before confirming. Nonempty adjacent `.txt` labels are rejected, but there is no detector. Aim for 300–500 unique real frames spanning shavings, feeder, drinker, tags, probes, hands and shadows. Outputs pair `images/*.png` with zero-byte `labels/*.txt`. `manifest.json` records sources, declared origin, duplicate and real-negative counts. Deduplication is exact decoded pixels within a run only.
* Simulate: use licensed, locally available overhead images with matching same-directory YOLO `.txt` files. Only use datasets where IDs 0/1/2 all mean chicks. Each row must be `class cx cy width height` normalized inside the image. All boxes become class 0 (`chick`). Red/grayscale blending, contrast and noise approximate monochrome appearance, **not** measured 850 nm response.
* Paste: provide one tightly masked, scale-appropriate RGBA PNG outside the empty folder. One simulated chick per background, positioned by seed; box follows nonzero alpha. Inspect scale, visibility and placement manually. Both simulation modes always report synthetic output. Separate held-out scenes **before** generation to avoid leakage; keep each derivative with its source. No training, export or go/no-go decision here.
