"""ChickDetector (3-class YOLOv8n) detections with optional ArUco box mapping."""
import math
import hashlib
import logging
from collections import Counter
from pathlib import Path
import time

CORNER_MAP = {
    0: (-50.0, -40.0),  # Top-Left
    1: (50.0, -40.0),   # Top-Right
    2: (-50.0, 40.0),   # Bottom-Left
    3: (50.0, 40.0),    # Bottom-Right
}
BOX_PERIMETER_IDS = (0, 1, 3, 2)


def detect_aruco_markers(frame):
    """Detect DICT_4X4_50 ArUco markers {0,1,2,3} and return {id: (cx, cy)} pixel centers."""
    import cv2
    import numpy as np

    if frame is None or not isinstance(frame, np.ndarray) or frame.ndim < 2:
        return {}
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    # Detect at half scale on HD; restore pixel centers before fitting H.
    scale = 2 if min(gray.shape) >= 720 and all(n % 2 == 0 for n in gray.shape) else 1
    if scale == 2:
        gray = cv2.resize(gray, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    parameters = cv2.aruco.DetectorParameters()
    detector = cv2.aruco.ArucoDetector(dictionary, parameters)

    centers = {}
    for attempt in range(2):
        candidate = gray if not attempt else cv2.createCLAHE(clipLimit=2.0).apply(gray)
        corners, ids, _ = detector.detectMarkers(candidate)
        if ids is not None:
            for marker_corners, marker_id in zip(corners, ids.flatten()):
                mid = int(marker_id)
                if mid in CORNER_MAP and mid not in centers:
                    pts = (marker_corners.reshape(-1, 2) + .5) * scale - .5
                    centers[mid] = (float(pts[:, 0].mean()), float(pts[:, 1].mean()))
        if len(centers) == 4:
            break
    return centers


def map_point_homography(cx, cy, homography):
    """Transform a pixel point (cx, cy) through a 3x3 homography matrix."""
    import cv2
    import numpy as np

    pt = np.array([[[float(cx), float(cy)]]], dtype=np.float32)
    mapped = cv2.perspectiveTransform(pt, np.asarray(homography, dtype=np.float32))
    bx, bz = float(mapped[0, 0, 0]), float(mapped[0, 0, 1])
    return bx, bz


class ArucoBoxMapper:
    """Map pixels to centered physical cm; marker span assumes symmetric inset."""

    def __init__(self, marker_span_cm=(100, 80)):
        x, z = marker_span_cm
        if not (0 < x <= 100 and 0 < z <= 80):
            raise ValueError('invalid marker spacing')
        self.targets = [(a*x/100, b*z/80) for a,b in CORNER_MAP.values()]
        self.misses = 0
        self.homography = None
        self.corner_pixels = {}
        self.frame_shape = None

    def update(self, frame):
        """Detect ArUco corner markers and update or reuse cached perspective transform."""
        import cv2
        import numpy as np

        height, width = frame.shape[:2]
        if self.frame_shape != (height, width):
            self.homography = None
            self.corner_pixels = {}
            self.frame_shape = (height, width)

        detected = detect_aruco_markers(frame)
        detected_ids = sorted(detected.keys())

        self.misses += 1
        if self.misses > 3 or len(detected) == 4:
            self.homography = None
            self.corner_pixels = {}
        poly = np.asarray([detected[i] for i in BOX_PERIMETER_IDS if i in detected], np.float32)
        if (len(detected) == 4 and cv2.isContourConvex(poly)
                and cv2.contourArea(poly) > width * height * 0.01):
            src_pts = np.array([detected[i] for i in (0, 1, 2, 3)], dtype=np.float32)
            dst_pts = np.array(self.targets, dtype=np.float32)
            H = cv2.getPerspectiveTransform(src_pts, dst_pts)
            if H is not None and np.isfinite(H).all() and abs(float(np.linalg.det(H))) > 1e-6:
                self.misses = 0
                self.homography = H
                self.corner_pixels = {
                    mid: [round(px, 1), round(py, 1)] for mid, (px, py) in detected.items()
                }

        mapped = self.homography is not None and len(self.corner_pixels) == 4
        if mapped:
            corners_px = [self.corner_pixels[mid] for mid in BOX_PERIMETER_IDS]
            corners_norm = [
                [round(max(0.0, min(1.0, px / width)), 4),
                 round(max(0.0, min(1.0, py / height)), 4)]
                for px, py in corners_px
            ]
        else:
            corners_px = []
            corners_norm = []

        return {
            'mapped': mapped,
            'homography': self.homography,
            'detected_ids': detected_ids,
            'corners_px': corners_px,
            'corners_norm': corners_norm,
            'detected_pixels': {mid: [round(px, 1), round(py, 1)] for mid, (px, py) in detected.items()},
        }


class BoxTracks:
    """One-to-one greedy IoU association. Median never fabricates locations."""
    def __init__(self):
        self.previous = {}
        self.serial = 0
        self.counts = []

    def step(self, rows):
        from statistics import median_low
        remaining = self.previous.copy()
        ids = []
        for x, y, r, b, *_ in rows:
            best, key = .2, None
            for k, (u, v, s, t, *_) in remaining.items():
                area = max(0, min(r,s)-max(x,u)) * max(0, min(b,t)-max(y,v))
                iou = area / ((r-x)*(b-y) + (s-u)*(t-v) - area)
                if iou > best:
                    best, key = iou, k
            if key is None:
                self.serial += 1
                key = self.serial
            else:
                del remaining[key]
            ids.append(key)
        self.previous = dict(zip(ids, rows))
        self.counts = (self.counts + [len(rows)])[-5:] if rows else []
        return ids, median_low(self.counts) if self.counts else 0


class ChickenVision:
    """Load only the audited, revision-pinned checkpoint, never arbitrary pickle."""
    SHA256 = '3b11fc21f667e582e1d2c28ea209473a43508a6f34c9ae15ee6b585cd5a11581'
    # Chicks are small relative to the visible floor; a box covering ~1/3 of the
    # frame height is a person/foreground object the 3-class model was never
    # trained to reject (no negative images). Size, unlike appearance, cannot lie.
    MAX_BOX_HEIGHT_FRAC = 0.30

    def __init__(self, checkpoint, confidence=.30, image_size=640, iou=.50, agnostic_nms=True,
                 *, expected_sha256=None, single_class=False, calibration=None,
                 marker_span_cm=(100, 80), day=1, min_area=16, score_floor=None,
                 lighting_gates=None):
        checkpoint = Path(checkpoint)
        digest = self.SHA256 if expected_sha256 is None else expected_sha256
        if hashlib.sha256(checkpoint.read_bytes()).hexdigest() != digest:
            raise ValueError('camera checkpoint hash differs from verified Hub revision')
        if not 0 < confidence <= 1 or not 0 < iou <= 1 or image_size < 32:
            raise ValueError('invalid inference configuration')
        if score_floor is not None and not 0 < score_floor <= 1:
            raise ValueError('invalid score_floor')
        self.digest = digest
        self.backend = 'ncnn' if checkpoint.suffix == '.bin' else checkpoint.suffix.lstrip('.')
        if self.backend in ('onnx','ncnn'):
            from eyes_backend import Export
            self.model = Export(checkpoint, digest, image_size)
        else:
            import torch
            from ultralytics import YOLO
            torch.set_num_threads(2)
            self.model = YOLO(str(checkpoint), task='detect')
        names = {0: 'chick'} if single_class else {0: 'Healthy_chick', 1: 'Lame_chick', 2: 'chick'}
        if self.model.names != names:
            raise ValueError('unexpected camera class mapping')
        self.confidence, self.image_size = confidence, image_size
        self.score_floor = float(score_floor) if score_floor is not None else None
        self.lighting_gates = dict(lighting_gates) if lighting_gates is not None else None
        self.iou, self.agnostic_nms = iou, bool(agnostic_nms)
        self.aruco_mapper = ArucoBoxMapper(marker_span_cm)
        self.tracker = BoxTracks()
        self.single_class = single_class
        self.day = day
        if not 0 < min_area < float('inf'):
            raise ValueError('invalid minimum area')
        self.min_area = min_area
        self.lens = None
        self.maps = None
        if calibration:
            import numpy as np
            with np.load(Path(calibration).expanduser(), allow_pickle=False) as data:
                k = data['camera_matrix'].astype(float)
                d = data['dist_coeffs'].astype(float).ravel()
                size = tuple(data['image_size'].tolist())
            if (k.shape != (3,3) or not np.isfinite(k).all() or min(k[0,0], k[1,1]) <= 0
                    or d.size not in (4,5,8,12,14) or not np.isfinite(d).all()):
                raise ValueError('invalid lens calibration')
            self.lens = k, d, size

    def predict(self, frame):
        import numpy as np
        if (not isinstance(frame, np.ndarray) or frame.ndim != 3
                or frame.shape[2] != 3 or frame.dtype != np.uint8
                or min(frame.shape[:2]) < 1):
            raise ValueError('expected nonempty uint8 BGR frame')
        start = time.monotonic()
        import cv2
        height, width = frame.shape[:2]
        if self.lens is not None:
            k, d, size = self.lens
            if size != (width, height):
                raise ValueError('camera resolution differs from calibration')
            if self.maps is None:
                self.maps = cv2.initUndistortRectifyMap(k, d, None, k, size, cv2.CV_16SC2)
            frame = cv2.remap(frame, *self.maps, cv2.INTER_LINEAR)
        aruco_info = self.aruco_mapper.update(frame)
        h = aruco_info['homography']
        x = y = 0
        roi = frame
        if h is not None:
            floor = np.float32([list(CORNER_MAP.values())])
            quad = cv2.perspectiveTransform(floor, np.linalg.inv(h))[0]
            x, y = np.maximum(0, np.floor(quad.min(axis=0)).astype(int)).tolist()
            r, b = np.minimum([width,height], np.ceil(quad.max(axis=0)).astype(int)).tolist()
            roi = frame[y:b,x:r].copy()
            mask = np.zeros(roi.shape[:2], np.uint8)
            cv2.fillConvexPoly(mask, np.int32(quad[[0,1,3,2]] - [x,y]), 255)
            roi[mask == 0] = 0
        # Sample luminance, not full-resolution float64 RGB, on the Pi.
        gray_sub = cv2.cvtColor(roi[::4, ::4], cv2.COLOR_BGR2GRAY)
        quality = assess_frame_lighting_quality(gray_sub, gates=self.lighting_gates)
        blur_var = round(float(cv2.Laplacian(gray_sub, cv2.CV_64F).var()), 2)
        quality_summary = {
            'luma_mean': quality['luma_mean'],
            'luma_std': quality['luma_std'],
            'blur_var': blur_var,
        }
        rows = []
        pileup = False
        scores = None
        run_conf = min(self.score_floor, self.confidence) if self.score_floor is not None else self.confidence
        if quality['lighting_ok']:
            lab = cv2.cvtColor(roi, cv2.COLOR_BGR2YCrCb)
            lab[:,:,0] = cv2.createCLAHE(clipLimit=2.0).apply(lab[:,:,0])
            enhanced = cv2.cvtColor(lab, cv2.COLOR_YCrCb2BGR)
            if self.backend in ('onnx','ncnn'):
                detections, scores = self.model.detect(enhanced, run_conf, self.iou)
            else:
                result = self.model.predict(enhanced, conf=run_conf,
                                            iou=self.iou, agnostic_nms=self.agnostic_nms,
                                            imgsz=self.image_size, device='cpu', augment=False,
                                            max_det=1000, verbose=False)[0]
                detections = result.boxes.data.cpu().tolist()
            if len(detections) >= 1000:
                logging.warning('vision frame hit max_det=1000 at conf=%s', run_conf)
            for left, top, right, bottom, conf, cls in detections:
                rows.append([left+x, top+y, right+x, bottom+y, conf, cls])
            if h is not None:
                # Advisory only: a large bright connected component may be a feeder.
                _, binary = cv2.threshold(lab[:,:,0], 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                pileup = any(.06 <= cv2.contourArea(c)/binary.size <= .4 for c in contours)
        all_points, all_kept = filter_detections(
            rows, width, height, homography=h, min_area=self.min_area,
            max_box_height_frac=max_box_height_for_day(self.day)*roi.shape[0]/height)
        is_mapped = bool(aruco_info['mapped'])
        if self.score_floor is not None:
            scored_boxes = all_kept
            scored_points_cm = (
                [[round(p[0], 3), round(p[1] * 0.8, 3)] for p in all_points]
                if is_mapped else None
            )
            kept_rows = apply_counting_threshold(all_kept, self.confidence)
            points = [p for p, r in zip(all_points, all_kept) if r[4] >= self.confidence]
        else:
            scored_boxes = None
            scored_points_cm = None
            kept_rows = all_kept
            points = all_points
        track_ids, smoothed = self.tracker.step(kept_rows)
        tally = Counter(int(r[5]) for r in kept_rows)
        healthy, lame = tally.get(0, 0), tally.get(1, 0)
        return {'count': len(points), 'chicks': points, 'boxes': kept_rows,
                'scored_boxes': scored_boxes, 'scored_points_cm': scored_points_cm,
                'score_floor': self.score_floor,
                'candidate_scores': scores, 'aruco_pixels': aruco_info['corners_px'],
                'aruco_detected_pixels': aruco_info['detected_pixels'],
                'vision': {'model': 'single-class-chick' if self.single_class else 'ChickDetector-YOLOv8n',
                           'available': quality['lighting_ok'],
                           'lighting_ok': quality['lighting_ok'],
                           'lighting_reason': quality['reason'],
                           'quality': quality_summary,
                           'raw_count': len(points), 'smoothed_count': smoothed,
                           'track_ids': track_ids, 'possible_pileup': pileup,
                           'confidence_min': self.confidence,
                           'inference_ms': round((time.monotonic() - start) * 1000, 2),
                           'coordinate_system': 'uncalibrated_camera',
                           'calibrated': False,
                           'aruco_mapped': bool(aruco_info['mapped']),
                           'aruco_markers': aruco_info['detected_ids'],
                           'aruco_corners': aruco_info['corners_norm'],
                           'classes': {self.model.names[k]: v for k, v in tally.items()},
                           'lame_ratio': round(lame / (healthy + lame), 4)
                                         if not self.single_class and healthy + lame else None}}


def max_box_height_for_day(day: int) -> float:
    """Scale person-rejection height fraction from 0.30 (Day 1) to 0.38 (Day 14)."""
    clamped = max(1, min(14, int(day)))
    return round(0.30 + 0.08 * ((clamped - 1) / 13.0), 4)


def apply_counting_threshold(rows, threshold: float):
    """Return detection rows whose confidence score is at or above threshold."""
    return [row for row in rows if row[4] >= threshold]


def assess_frame_lighting_quality(frame, gates=None) -> dict:
    """Check NoIR/IR illumination quality without OpenCV dependency."""
    import numpy as np

    defaults = {
        "min_mean_luma": 15.0,
        "max_mean_luma": 240.0,
        "min_std_luma": 5.0,
        "max_dark_frac": 0.90,
        "max_bright_frac": 0.85,
    }
    if gates:
        defaults.update(gates)

    arr = np.asarray(frame, dtype=float)
    if arr.ndim == 3 and arr.shape[2] >= 3:
        luma = 0.114 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.299 * arr[:, :, 2]
    else:
        luma = arr
    mean_luma = float(luma.mean())
    std_luma = float(luma.std())
    dark_frac = float((luma <= 12.0).mean())
    bright_frac = float((luma >= 245.0).mean())
    base = {
        "luma_mean": round(mean_luma, 2),
        "luma_std": round(std_luma, 2),
        "dark_frac": round(dark_frac, 4),
        "bright_frac": round(bright_frac, 4),
    }
    if dark_frac > defaults["max_dark_frac"] or mean_luma < defaults["min_mean_luma"]:
        return {"lighting_ok": False, "reason": "underexposed_dark", **base}
    if bright_frac > defaults["max_bright_frac"] or mean_luma > defaults["max_mean_luma"]:
        return {"lighting_ok": False, "reason": "overexposed_glare", **base}
    if std_luma < defaults["min_std_luma"]:
        return {"lighting_ok": False, "reason": "low_contrast_flat", **base}
    return {"lighting_ok": True, "reason": "ok", **base}


def filter_detections(rows, width, height, homography=None, clip_to_box=True, max_box_height_frac=None, min_area=0):
    if width <= 0 or height <= 0:
        raise ValueError('invalid frame dimensions')
    frac = ChickenVision.MAX_BOX_HEIGHT_FRAC if max_box_height_frac is None else float(max_box_height_frac)
    cls_limit = frac * height
    positions = []
    kept_rows = []
    for row in rows:
        x1, y1, x2, y2, confidence, cls = row
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2, confidence, cls)):
            raise ValueError('non-finite detection')
        if x2 <= x1 or y2 <= y1 or (y2-y1)*(x2-x1) < min_area or (y2 - y1) > cls_limit:
            continue
        cx = min(width, max(0, (x1 + x2) / 2))
        cy = min(height, max(0, (y1 + y2) / 2))
        if homography is not None:
            bx, bz = map_point_homography(cx, cy, homography)
            if not (math.isfinite(bx) and math.isfinite(bz)):
                continue
            bz *= 1.25  # normalized transport only: +/-40 cm -> +/-50
            if clip_to_box:
                if abs(bx) > 55.0 or abs(bz) > 55.0:
                    continue
                bx = max(-50.0, min(50.0, bx))
                bz = max(-50.0, min(50.0, bz))
            positions.append([round(bx, 3), round(bz, 3)])
            kept_rows.append(row)
        else:
            positions.append([100 * cx / width - 50, 100 * cy / height - 50])
            kept_rows.append(row)
    return positions, kept_rows


def positions_from_boxes(rows, width, height, homography=None, clip_to_box=True, max_box_height_frac=None):
    positions, _ = filter_detections(
        rows, width, height, homography=homography, clip_to_box=clip_to_box,
        max_box_height_frac=max_box_height_frac,
    )
    return positions
