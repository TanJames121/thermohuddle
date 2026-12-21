"""Regression tests for DICT_4X4_50 ArUco marker detection, homography, caching, and worker observation."""
import sys
import unittest
from pathlib import Path
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))

try:
    import cv2
    HAS_CV2_ARUCO = hasattr(getattr(cv2, "aruco", None), "ArucoDetector") and hasattr(
        getattr(cv2, "aruco", None), "generateImageMarker"
    )
except ImportError:
    cv2 = None
    HAS_CV2_ARUCO = False

import chicken_vision as cv_mod
import th_visiond


def _make_synthetic_floor_frame(
    width=1280,
    height=720,
    ids=(0, 1, 2, 3),
    marker_px=100,
    dict_id=None,
    perspective_shift=0.0,
):
    """Render a synthetic overhead brooder frame with ArUco markers at corners."""
    frame = np.full((height, width, 3), 235, dtype=np.uint8)
    dictionary = cv2.aruco.getPredefinedDictionary(
        dict_id if dict_id is not None else cv2.aruco.DICT_4X4_50
    )
    # Corner centers: 0=TL, 1=TR, 2=BL, 3=BR
    positions = {
        0: (int(width * 0.18), int(height * 0.20)),
        1: (int(width * 0.82), int(height * 0.20)),
        2: (int(width * 0.18), int(height * 0.80)),
        3: (int(width * 0.82), int(height * 0.80)),
    }
    half = marker_px // 2
    for idx, mid in enumerate(ids):
        if mid is None:
            continue
        cx, cy = positions[idx]
        tag = cv2.aruco.generateImageMarker(dictionary, int(mid), marker_px)
        tag_bgr = cv2.cvtColor(tag, cv2.COLOR_GRAY2BGR)
        frame[cy - half : cy - half + marker_px, cx - half : cx - half + marker_px] = tag_bgr

    if perspective_shift:
        src = np.array([[0, 0], [width, 0], [width, height], [0, height]], dtype=np.float32)
        s = float(perspective_shift)
        dst = np.array(
            [[s, s * 0.5], [width - s * 0.8, s * 0.3], [width - s * 0.2, height - s * 0.4], [s * 0.3, height - s * 0.2]],
            dtype=np.float32,
        )
        M = cv2.getPerspectiveTransform(src, dst)
        frame = cv2.warpPerspective(frame, M, (width, height), borderValue=(235, 235, 235))
    return frame


@unittest.skipUnless(HAS_CV2_ARUCO, "Requires OpenCV with cv2.aruco.ArucoDetector and generateImageMarker")
class ArucoMappingTests(unittest.TestCase):
    def test_detect_and_map_all_four_markers_and_midpoint(self):
        frame = _make_synthetic_floor_frame()
        centers = cv_mod.detect_aruco_markers(frame)
        self.assertEqual(sorted(centers.keys()), [0, 1, 2, 3])

        mapper = cv_mod.ArucoBoxMapper(marker_span_cm=(100, 80))
        info = mapper.update(frame)
        self.assertTrue(info["mapped"])
        self.assertEqual(info["detected_ids"], [0, 1, 2, 3])
        self.assertEqual(len(info["corners_px"]), 4)

        # Midpoint of the 4 corners should map to (0, 0) cm within 1 cm
        mid_x = sum(p[0] for p in info["corners_px"]) / 4.0
        mid_y = sum(p[1] for p in info["corners_px"]) / 4.0
        bx, bz = cv_mod.map_point_homography(mid_x, mid_y, info["homography"])
        self.assertLess(abs(bx), 1.0)
        self.assertLess(abs(bz), 1.0)

    def test_perspective_warp_preserves_mapping_accuracy(self):
        frame = _make_synthetic_floor_frame(perspective_shift=45.0)
        mapper = cv_mod.ArucoBoxMapper(marker_span_cm=(100, 80))
        info = mapper.update(frame)
        self.assertTrue(info["mapped"])
        self.assertEqual(info["detected_ids"], [0, 1, 2, 3])

        # Each detected marker center should map back to its exact target corner within 1 cm
        for mid, target in zip((0, 1, 2, 3), mapper.targets):
            px, py = info["detected_pixels"][mid]
            bx, bz = cv_mod.map_point_homography(px, py, info["homography"])
            self.assertLess(abs(bx - target[0]), 1.0)
            self.assertLess(abs(bz - target[1]), 1.0)

    def test_occlusion_cache_holds_3_misses_and_expires_on_4th(self):
        good = _make_synthetic_floor_frame()
        blank = np.full_like(good, 235)
        mapper = cv_mod.ArucoBoxMapper()

        first = mapper.update(good)
        self.assertTrue(first["mapped"])

        for miss in range(1, 4):
            cached = mapper.update(blank)
            self.assertTrue(cached["mapped"], f"Expected cache valid on miss {miss}")
            self.assertEqual(cached["detected_ids"], [])

        expired = mapper.update(blank)
        self.assertFalse(expired["mapped"])
        self.assertIsNone(expired["homography"])

    def test_missing_or_wrong_ids_and_wrong_dictionary_do_not_map(self):
        mapper = cv_mod.ArucoBoxMapper()
        missing_one = _make_synthetic_floor_frame(ids=(0, 1, 2, None))
        self.assertFalse(mapper.update(missing_one)["mapped"])

        wrong_ids = _make_synthetic_floor_frame(ids=(4, 5, 6, 7))
        self.assertFalse(mapper.update(wrong_ids)["mapped"])

        wrong_dict = _make_synthetic_floor_frame(dict_id=cv2.aruco.DICT_6X6_50)
        self.assertFalse(mapper.update(wrong_dict)["mapped"])

    def test_resolution_change_invalidates_cached_homography(self):
        hd = _make_synthetic_floor_frame(width=1280, height=720)
        mapper = cv_mod.ArucoBoxMapper()
        self.assertTrue(mapper.update(hd)["mapped"])

        small_blank = np.full((480, 640, 3), 235, dtype=np.uint8)
        res = mapper.update(small_blank)
        self.assertFalse(res["mapped"])

    def test_vision_worker_observation_propagates_aruco_mapped(self):
        frame = _make_synthetic_floor_frame()
        mapper = cv_mod.ArucoBoxMapper()
        info = mapper.update(frame)
        self.assertTrue(info["mapped"])

        # Simulate worker output when ArUco is mapped vs unmapped
        mapped_result = {
            "chicks": [[0.0, 0.0], [10.0, 5.0], [-10.0, -5.0]],
            "vision": {
                "aruco_mapped": info["mapped"],
                "available": True,
                "lighting_ok": True,
                "raw_count": 3,
                "model": "test",
            },
        }
        obs_ok = th_visiond.observation(mapped_result, ts=1000.0, latency_ms=25.0)
        self.assertTrue(obs_ok["available"])
        self.assertTrue(obs_ok["aruco_mapped"])
        self.assertEqual(obs_ok["count"], 3)
        self.assertIsNotNone(obs_ok["spatial"])

        unmapped_result = {
            "chicks": [[0.0, 0.0]],
            "vision": {"aruco_mapped": False, "available": True, "lighting_ok": True, "raw_count": 1},
        }
        obs_bad = th_visiond.observation(unmapped_result, ts=1001.0, latency_ms=25.0)
        self.assertFalse(obs_bad["available"])
        self.assertFalse(obs_bad["aruco_mapped"])
        self.assertIsNone(obs_bad["count"])


if __name__ == "__main__":
    unittest.main()
