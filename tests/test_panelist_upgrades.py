"""Tests for Panelist Technical Recommendations & Chick Noise/Detection Upgrades."""
from pathlib import Path
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))

import chicken_vision
import spatial_metrics
import th_audiod
import th_audiod_core
import th_brain
import th_brain_daemon


class ChickNoiseIdentificationTests(unittest.TestCase):
    def test_five_audio_classes_and_empty_brooder_suppression(self):
        sr = 16000
        t = np.arange(sr, dtype=float) / sr

        chirp = 0.25 * np.sin(2.0 * np.pi * 3200.0 * t)
        distress = th_audiod_core.analyze_vocalization_window(chirp, sr, chicks_present=True)
        self.assertEqual(distress["audio_class"], "DISTRESS_CHIRPING")
        self.assertTrue(distress["distress"])

        # Empty brooder suppresses DISTRESS_CHIRPING -> AMBIENT_NOISE
        empty = th_audiod_core.analyze_vocalization_window(chirp, sr, chicks_present=False)
        self.assertEqual(empty["audio_class"], "AMBIENT_NOISE")
        self.assertFalse(empty["distress"])

        # Calm chirping (mix of 1.8 kHz calm peep + soft background, distress_ratio in [0.20, 0.45))
        calm = 0.15 * np.sin(2.0 * np.pi * 1600.0 * t) + 0.10 * np.sin(2.0 * np.pi * 2500.0 * t)
        res_calm = th_audiod_core.analyze_vocalization_window(calm, sr, chicks_present=True)
        self.assertEqual(res_calm["audio_class"], "CALM_CHIRPING")
        self.assertFalse(res_calm["distress"])

        # Low-freq fan hum -> AMBIENT_NOISE
        hum = 0.25 * np.sin(2.0 * np.pi * 120.0 * t)
        self.assertEqual(th_audiod_core.analyze_vocalization_window(hum, sr)["audio_class"], "AMBIENT_NOISE")

        # Quiet / fan masked
        self.assertEqual(th_audiod_core.analyze_vocalization_window(np.zeros(sr), sr)["audio_class"], "QUIET")
        self.assertEqual(th_audiod_core.analyze_vocalization_window(chirp, sr, fan_on=True)["audio_class"], "FAN_MASKED")

    def test_combine_acoustic_evidence_and_audio_daemon(self):
        published = []
        ad = th_audiod.AudioDaemon(lambda topic, payload: published.append((topic, payload)), fan_blank_s=600.0)
        sr = 16000
        t = np.arange(sr, dtype=float) / sr
        chirp = 0.25 * np.sin(2.0 * np.pi * 3200.0 * t)

        ad.on_vision({"count": 10})
        out1 = ad.process_pcm(chirp, sr, now=10.0)
        self.assertEqual(out1["audio_class"], "DISTRESS_CHIRPING")

        ad.on_env({"fan_on": True}, now=20.0)
        out2 = ad.process_pcm(chirp, sr, now=25.0)
        self.assertEqual(out2["audio_class"], "FAN_MASKED")

        # CNN corroboration
        calm_res = {"audio_class": "CALM_CHIRPING", "audio_valid": True, "distress": False, "distress_score": 0.3, "audio_vote": 0}
        cnn_unhealthy = {"available": True, "label": "Unhealthy", "probabilities": {"Healthy": 0.1, "Noise": 0.1, "Unhealthy": 0.8}}
        comb = th_audiod_core.combine_acoustic_evidence(calm_res, cnn_unhealthy, chicks_present=True)
        self.assertTrue(comb["distress"])
        self.assertEqual(comb["audio_class"], "DISTRESS_CHIRPING")


class PanelistEngineeringUpgradesTests(unittest.TestCase):
    def test_growth_adaptation_and_comfort_score(self):
        self.assertAlmostEqual(spatial_metrics.chick_diameter_cm(1), 5.5)
        self.assertAlmostEqual(spatial_metrics.chick_diameter_cm(14), 12.0)
        self.assertAlmostEqual(chicken_vision.max_box_height_for_day(1), 0.30)
        self.assertAlmostEqual(chicken_vision.max_box_height_for_day(14), 0.38)

        even_pts = [
            [-37.5, -30.0], [-12.5, -30.0], [12.5, -30.0], [37.5, -30.0],
            [-37.5, 0.0], [-12.5, 0.0], [12.5, 0.0], [37.5, 0.0],
            [-37.5, 30.0], [-12.5, 30.0], [12.5, 30.0], [37.5, 30.0],
        ]
        m_even = spatial_metrics.compute_all_metrics(even_pts, day=1)
        self.assertEqual(m_even["comfort_band"], "THERMAL_COMFORT")
        self.assertGreater(m_even["comfort_score"], 65.0)

        crowd_pts = [[-38.0, -30.0]] * 7 + [[10.0, 10.0]] * 3
        m_crowd = spatial_metrics.compute_all_metrics(crowd_pts, day=1)
        self.assertEqual(m_crowd["comfort_band"], "CROWDING_RISK")
        self.assertLess(m_crowd["comfort_score"], m_even["comfort_score"])

    def test_feeding_drinking_bias_suppresses_false_cold_and_crowding(self):
        # 6 of 10 chicks clustered around feeder at (-25, -20), 4 spread out
        pts = [[-25.0, -20.0], [-24.0, -19.0], [-26.0, -21.0], [-23.0, -20.0], [-25.5, -18.5], [-24.5, -21.5],
               [10.0, 10.0], [30.0, -20.0], [25.0, 20.0], [-10.0, 25.0]]
        zones = [("feeder", -25.0, -20.0, 8.0)]
        bd = th_brain_daemon.BrainDaemon(lambda *_: None)
        for i in range(5):
            ev = bd.process_window(
                now=i * 30.0,
                baseline_c=34.0,
                pv_c=32.0,
                points_cm=pts,
                resource_zones=zones,
                day=1,
            )
        self.assertTrue(ev["feeding_bias_detected"])
        self.assertFalse(ev["crowding_active"])
        self.assertEqual(ev["trim_c"], 0.0)
        self.assertIn("FEEDING_ACTIVITY", ev["alerts"])

    def test_tropical_ambient_cooling_limit_and_lighting_check(self):
        brain = th_brain.SupervisoryBrain()
        ev = brain.evaluate_window(
            now=0.0,
            baseline_c=30.0,
            candidate_state="HOT",
            supports={"thermal": 0.9, "vision": 0.9},
            direction_votes={"thermal": -1, "vision": -1},
            valid_modalities={"thermal", "vision"},
            max_cell_frac=0.15,
            ambient_temp_c=30.2,
        )
        self.assertIn("AMBIENT_COOLING_LIMITED", ev["alerts"])
        self.assertTrue(ev["fan_request"])

        dark = np.zeros((100, 100, 3), dtype=np.uint8)
        self.assertFalse(chicken_vision.assess_frame_lighting_quality(dark)["lighting_ok"])
        bright = np.full((100, 100, 3), 255, dtype=np.uint8)
        self.assertFalse(chicken_vision.assess_frame_lighting_quality(bright)["lighting_ok"])
        rng = np.random.default_rng(42)
        normal = rng.integers(50, 180, size=(100, 100, 3), dtype=np.uint8)
        self.assertTrue(chicken_vision.assess_frame_lighting_quality(normal)["lighting_ok"])


if __name__ == "__main__":
    unittest.main()
