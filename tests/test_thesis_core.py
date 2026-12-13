"""Unit tests for thesis-aligned offline core modules and draft v2 bug fixes."""
import ast
from pathlib import Path
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))

import spatial_metrics
import th_sensord_core
import th_brain
import thermohuddle_draft_v2 as draft_v2


class SpatialMetricsTests(unittest.TestCase):
    def test_from_normalized_square_scales_to_100x80_cm(self):
        pts = spatial_metrics.from_normalized_square([[-50.0, -50.0], [50.0, 50.0]])
        self.assertEqual(pts.tolist(), [[-50.0, -40.0], [50.0, 40.0]])

    def test_clustered_vs_uniform_clark_evans_and_ripleys(self):
        clustered = [[0.0, 0.0], [1.5, 1.0], [-1.0, 1.5], [0.5, -1.5], [-1.5, -0.5], [1.0, 0.5]]
        uniform = [
            [-37.5, -30.0], [-12.5, -30.0], [12.5, -30.0], [37.5, -30.0],
            [-37.5, -10.0], [-12.5, -10.0], [12.5, -10.0], [37.5, -10.0],
            [-37.5, 10.0], [-12.5, 10.0], [12.5, 10.0], [37.5, 10.0],
            [-37.5, 30.0], [-12.5, 30.0], [12.5, 30.0], [37.5, 30.0],
        ]
        m_c = spatial_metrics.compute_all_metrics(clustered)
        m_u = spatial_metrics.compute_all_metrics(uniform)
        self.assertLess(m_c["clark_evans_r"], 1.0)
        self.assertGreater(m_u["clark_evans_r"], 1.0)
        self.assertGreater(m_c["ripleys"][10.0]["L_minus_r"], 0.0)
        self.assertAlmostEqual(m_u["shannon_evenness"], 1.0, places=6)
        self.assertEqual(m_u["max_cell_fraction"], 1.0 / 16.0)

    def test_empty_and_single_point_are_safe(self):
        for pts in ([], [[0.0, 0.0]]):
            m = spatial_metrics.compute_all_metrics(pts)
            self.assertEqual(m["shannon_evenness"], 0.0)
            self.assertEqual(m["clark_evans_r"], 1.0)


class SensorDaemonCoreTests(unittest.TestCase):
    def test_zero_ai_imports_in_th_sensord_core(self):
        source = (ROOT / "pipeline/th_sensord_core.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"torch", "ultralytics", "cv2", "librosa", "numpy", "scipy", "sklearn"}
        self.assertFalse(imported & forbidden, f"AI/heavy import leaked into th_sensord_core: {imported & forbidden}")

    def test_ds18b20_validation_and_outlier_p1_monitoring(self):
        res = th_sensord_core.validate_ds18b20_probes([85.0, -127.0, 32.0, 32.4])
        self.assertAlmostEqual(res["pv_c"], 32.2)
        self.assertEqual(res["valid_count"], 2)

        # Probe 3 is +6 C above median -> excluded from PV, but still triggers P1 at 38.2 C!
        ctrl = th_sensord_core.SensorDaemonController()
        out = ctrl.step([32.0, 32.2, 32.1, 38.2], active_setpoint_c=34.0, now=100.0)
        self.assertAlmostEqual(out["pv_c"], 32.1)
        self.assertEqual(len(out["outliers"]), 1)
        self.assertTrue(out["p1_tripped"])
        self.assertFalse(out["heater_allowed"])
        self.assertEqual(out["duty_pct"], 0.0)

        # Still latched when outlier drops to 36.5 C (> 36.0 resume)
        out2 = ctrl.step([32.0, 32.2, 32.1, 36.5], active_setpoint_c=34.0, now=102.0)
        self.assertTrue(out2["p1_tripped"])
        self.assertEqual(out2["duty_pct"], 0.0)

        # Resumes once all plausible probes <= 36.0 C
        out3 = ctrl.step([32.0, 32.2, 32.1, 35.8], active_setpoint_c=34.0, now=104.0)
        self.assertFalse(out3["p1_tripped"])
        self.assertTrue(out3["heater_allowed"])

    def test_all_probes_failed_uses_fallback_duty_and_cold_alert(self):
        ctrl = th_sensord_core.SensorDaemonController()
        fault = ctrl.step([None, 85.0, -127.0, float("nan")], active_setpoint_c=34.0, now=0.0)
        self.assertTrue(fault["probe_fault"])
        self.assertEqual(fault["duty_pct"], 25.0)

        ctrl2 = th_sensord_core.SensorDaemonController()
        a1 = ctrl2.step([30.0, 30.0, 30.0, 30.0], active_setpoint_c=34.0, now=0.0)
        self.assertFalse(a1["under_temp_alert"])
        a2 = ctrl2.step([30.0, 30.0, 30.0, 30.0], active_setpoint_c=34.0, now=600.0)
        self.assertTrue(a2["under_temp_alert"])


class SupervisoryBrainTests(unittest.TestCase):
    def test_cross_modal_fan_blanking_renormalization(self):
        gate = th_brain.compute_cross_modal_confidence(
            {"thermal": 1.0, "vision": 0.5, "audio": 0.0},
            {"thermal", "vision"},  # audio blanked
        )
        self.assertAlmostEqual(gate["weights"]["thermal"], 0.5625, places=4)
        self.assertAlmostEqual(gate["weights"]["vision"], 0.4375, places=4)
        self.assertAlmostEqual(gate["confidence"], 0.5625 * 1.0 + 0.4375 * 0.5, places=4)

    def test_draft_never_trims_and_crowding_never_turns_on_fan(self):
        brain = th_brain.SupervisoryBrain()
        for i in range(5):
            ev = brain.evaluate_window(
                now=i * 30.0,
                baseline_c=34.0,
                candidate_state="DRAFT",
                supports={"thermal": 0.9, "vision": 0.9, "audio": 0.9},
                direction_votes={"thermal": 1, "vision": 1, "audio": 1},
                valid_modalities={"thermal", "vision", "audio"},
                max_cell_frac=0.60,
                nh3_ppm=5.0,
            )
        self.assertEqual(ev["trim_c"], 0.0)
        self.assertTrue(ev["crowding_active"])
        self.assertFalse(ev["fan_request"])
        self.assertIn("CROWDING_RISK", ev["alerts"])
        self.assertIn("DRAFT_SUSPECTED", ev["alerts"])

    def test_bounded_trim_dwell_rate_limit_and_negative_camera_decay(self):
        brain = th_brain.SupervisoryBrain()
        # 5 windows of HOT -> -0.5 C trim
        for i in range(5):
            ev = brain.evaluate_window(
                now=i * 30.0,
                baseline_c=34.0,
                candidate_state="HOT",
                supports={"thermal": 0.9, "vision": 0.9, "audio": 0.8},
                direction_votes={"thermal": -1, "vision": -1, "audio": -1},
                valid_modalities={"thermal", "vision", "audio"},
                max_cell_frac=0.15,
            )
        self.assertEqual(ev["trim_c"], -0.5)

        # Within 10-min dwell -> blocked
        ev_dwell = brain.evaluate_window(
            now=300.0,
            baseline_c=34.0,
            candidate_state="HOT",
            supports={"thermal": 0.9, "vision": 0.9, "audio": 0.8},
            direction_votes={"thermal": -1, "vision": -1, "audio": -1},
            valid_modalities={"thermal", "vision", "audio"},
            max_cell_frac=0.15,
        )
        self.assertEqual(ev_dwell["trim_c"], -0.5)
        self.assertEqual(ev_dwell["rule"], "DWELL_ACTIVE")

        # After 600 s dwell -> second -0.5 C trim (total 1.0 C in trailing hour)
        ev2 = brain.evaluate_window(
            now=750.0,
            baseline_c=34.0,
            candidate_state="HOT",
            supports={"thermal": 0.9, "vision": 0.9, "audio": 0.8},
            direction_votes={"thermal": -1, "vision": -1, "audio": -1},
            valid_modalities={"thermal", "vision", "audio"},
            max_cell_frac=0.15,
        )
        self.assertEqual(ev2["trim_c"], -1.0)

        # After another 600 s (still within 3600 s of first) -> blocked by 1 C/h rate limit
        ev_rate = brain.evaluate_window(
            now=1400.0,
            baseline_c=34.0,
            candidate_state="HOT",
            supports={"thermal": 0.9, "vision": 0.9, "audio": 0.8},
            direction_votes={"thermal": -1, "vision": -1, "audio": -1},
            valid_modalities={"thermal", "vision", "audio"},
            max_cell_frac=0.15,
        )
        self.assertEqual(ev_rate["trim_c"], -1.0)
        self.assertEqual(ev_rate["rule"], "RATE_LIMITED")

        # Camera lost -> negative trim decays linearly over 1800 s (not clamped to 0!)
        brain.evaluate_window(
            now=2000.0,
            baseline_c=34.0,
            candidate_state="HOT",
            supports={"thermal": 0.9},
            direction_votes={"thermal": -1},
            valid_modalities={"thermal"},
            max_cell_frac=0.0,
        )
        ev_mid = brain.evaluate_window(
            now=2900.0,  # halfway (900 / 1800)
            baseline_c=34.0,
            candidate_state="HOT",
            supports={"thermal": 0.9},
            direction_votes={"thermal": -1},
            valid_modalities={"thermal"},
            max_cell_frac=0.0,
        )
        self.assertAlmostEqual(ev_mid["trim_c"], -0.5, places=3)


class DraftV2FixesTests(unittest.TestCase):
    def test_draft_v2_fixes_verified(self):
        cfg = draft_v2.Config()
        tm = draft_v2.TrimManager(cfg)
        self.assertEqual(tm.STEP["DRAFT"], 0.0)

        # Negative trim camera loss decay
        tm.trim = -1.0
        tm.note_camera_lost(100.0)
        self.assertAlmostEqual(tm.update("HOT", 1000.0, conf=1.0), -0.5, places=3)

        # Crowding has no vent_burst
        cr = draft_v2.CrowdingOverride(cfg)
        for t in (0.0, 30.0, 60.0):
            res = cr.update(0.60, t)
        self.assertEqual(res["action"], "alarm+notify")

        # Clark-Evans uses 0.80 m^2
        stats = draft_v2.SpatialStats(cfg)
        self.assertAlmostEqual(cfg.floor_w_cm * cfg.floor_d_cm, 8000.0)
        pts = np.array([[0.0, 0.0], [10.0, 0.0]])
        expected_r = (10.0 / 100.0) / (0.5 * np.sqrt(0.80 / 2.0))
        self.assertAlmostEqual(stats.clark_evans(pts), expected_r, places=5)


if __name__ == "__main__":
    unittest.main()
