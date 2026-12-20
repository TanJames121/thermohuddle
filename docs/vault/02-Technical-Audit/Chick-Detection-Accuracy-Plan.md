# Pre-Buy Chick Detection Accuracy Plan (Zero Chicks Needed Yet)

**Last Updated:** `2026-12-17`
**Repo Commit:** `c331a7b3a19bcd03a96c380f344799acb28a77f2` (`fix/offline-core-and-audit`)
**Interactive Archify Diagram:** [chick-detection-accuracy.html](../01-Architecture/chick-detection-accuracy.html) (`tt-a1i/archify` v3.3.5 `validate`/`deliver`/`check`/`browser-check` PASS)

---

## 1. The Core Problem & How We Solve It **Before** You Buy Chicks

You do **not** have live chicks yet — and you do **not** need live chicks to fix 85–90% of the vision pipeline.

Right now, `ChickDetector-YOLOv8n` (`pipeline/chicken_vision.py`) fails because:
1. It was trained on **daytime RGB** poultry images, whereas your brooder uses a **Pi Camera Module 3 Wide NoIR + 850 nm IR LEDs**.
2. It was trained with **zero negative images**, so it hallucinates chicks on empty wood shavings, feeders, drinkers, ArUco tags, and hands.
3. It runs at **`640×480` full-frame without lens undistortion or floor cropping**, shrinking a `5.5 cm` day-old chick to ~`18–25 px` wide, while `augment=True` triples Pi 5 CPU latency.
4. It splits data into **3 classes** (`Healthy_chick`, `Lame_chick`, `chick`) and uses `iou=0.60`, which drops overlapping chicks when they huddle.

**How we train and prove it works BEFORE buying a single chick:**
- **Stage 1 (Empty Rig Optics & Calibration — 0 Chicks):** Mount diffused 850 nm IR LEDs, lock `Picamera2` shutter/gain at `1280×720+`, take 15 chessboard photos for `cv2.undistort()`, and verify `< 1 cm` ArUco floor mapping using a tape measure and plush/cardboard decoys.
- **Stage 2 (Pre-Buy Dataset — 0 Chicks):** Take public overhead chick datasets and convert them to **850 nm monochrome/IR simulation** (grayscale/red-channel + contrast/noise), then shoot **300–500 real empty-brooder photos** inside your actual box (wood shavings, feeder, drinker, ArUco tags, human hands, shadows) as **hard negatives** + **copy-paste** synthetic chicks onto your real floor.
- **Stage 3 (Single-Class Model + Pi 5 Fast Runtime — 0 Chicks):** Merge the 3 classes into 1 class (`chick`), unlock `ChickenVision.SHA256` / class check, add pre-YOLO CLAHE + floor crop + ByteTrack/median smoothing, and export to **NCNN/ONNX** (`augment=False`) for `<= 150 ms/frame`.
- **Stage 4 (Optional Day-1 Polish):** Only *after* the system passes all Pre-Buy gates and you buy the 20 chicks, optionally capture 150–300 real overhead IR frames on Day 1 for a quick 30-min fine-tune if needed.

---

## 2. Attribution: What the Panelists Suggested vs. What I (Engineer) Suggested

| Source | Suggestion / Requirement | Plain-English Reason | Current Status |
|---|---|---|---|
| **PANELIST (Rec #2b)** | **Lighting Independence** (24/7 NIR/LWIR regardless of visible light) | Visible light disturbs chicks; 850 nm IR keeps night/day consistent. | Hardware ready + `assess_frame_lighting_quality()` coded |
| **PANELIST (Rec #2c)** | **Growth Adaptation** (Day 1–14 chick size scaling) | Day-1 chicks are ~`5.5 cm`, Day-14 are ~`12.0 cm`; fixed box limits break. | `chick_diameter_cm(day)` & `max_box_height_for_day(day)` coded |
| **PANELIST (Rec #2a)** | **Feeding / Drinking Bias Suppression** | Chicks clustering at feeder/drinker are eating, not freezing. | `classify_resource_zone_bias()` + `th_brain` mask coded |
| **PANELIST (Rec #1, #6, #7)** | **Dispersion + Comfort Score + Cascade Control + Tropical Limit + Architecture** | Outer behavioral FSM + inner PID thermal loop + PH ambient limits. | Coded & unit-tested (`64` Python tests + `20` Node checks) |
| **ENGINEER (Mine)** | **Zero-Chick Pre-Buy Dataset (IR-Sim + Real Empty-Box Negatives)** | Stops empty-floor/feeder false positives before buying chicks. | Ready to build once empty rig & IR photos are captured |
| **ENGINEER (Mine)** | **Collapse 3 Classes → 1 `'chick'` + Unlock SHA256** | Lameness cannot be judged from 1 top-down IR frame; unlock `chicken_vision.py`. | Next offline code step |
| **ENGINEER (Mine)** | **Fisheye `cv2.undistort()` + Pre-YOLO ArUco Floor Crop + Pre-YOLO CLAHE** | Fixes edge distortion, doubles chick pixel size, boosts IR contrast for YOLO. | Next offline code step |
| **ENGINEER (Mine)** | **Pi 5 NCNN/ONNX Export (`augment=False`) + Huddle NMS + ByteTrack** | Cuts 3× CPU lag (`<= 150 ms`), recovers huddled chicks, stops count flicker. | Next offline code + Pi 5 bench step |

---

## 3. Must-Pass Gates **Before** Buying Chicks

- [ ] **0 False Positives on Empty Brooder:** Run for 10+ minutes over empty wood shavings, feeder, drinker, ArUco tags, and a waving hand — `count` must stay `0` (`<= 0.05` FP/frame).
- [ ] **ArUco Metric Accuracy `< 1 cm`:** Place 5–10 ~`5.5 cm` plush/paper decoys at known ruler coordinates; verify `map_point_homography()` error `< 1 cm` and `CORNER_MAP` matches true physical cm.
- [ ] **Pi 5 Speed `<= 150 ms/frame`:** Verified with NCNN/ONNX export and `augment=False`.
- [ ] **Safe Empty-Box Behavior:** `th_brain` stays `IDLE` at `count=0` (no fake `COLD`/`CROWDING` heat spikes, no empty-box distress alarms).
