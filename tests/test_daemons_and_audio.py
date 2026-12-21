"""Unit and mocked-bus integration tests for th_audiod_core and 5-daemon runners."""
import ast
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))

import th_audiod_core
import th_brain_daemon
import th_sensord
import th_uplink_daemon


class AudioDaemonCoreTests(unittest.TestCase):
    def test_mfcc_and_distress_ratio_on_chirp_vs_fan_hum(self):
        sr = 16000
        t = np.arange(sr, dtype=float) / sr  # 1.0 s
        chirp = 0.25 * np.sin(2.0 * np.pi * 3200.0 * t)
        res_chirp = th_audiod_core.analyze_vocalization_window(chirp, sr)
        self.assertTrue(res_chirp["audio_valid"])
        self.assertFalse(res_chirp["fan_blanked"])
        self.assertEqual(len(res_chirp["mfcc_mean"]), 13)
        self.assertEqual(len(res_chirp["mfcc_std"]), 13)
        self.assertGreater(res_chirp["distress_ratio"], 0.85)
        self.assertEqual(res_chirp["audio_vote"], 1)

        fan_hum = 0.25 * np.sin(2.0 * np.pi * 120.0 * t)
        res_hum = th_audiod_core.analyze_vocalization_window(fan_hum, sr)
        self.assertTrue(res_hum["audio_valid"])
        self.assertLess(res_hum["distress_ratio"], 0.1)
        self.assertEqual(res_hum["audio_vote"], 0)

        silence = np.zeros(sr, dtype=float)
        res_sil = th_audiod_core.analyze_vocalization_window(silence, sr)
        self.assertFalse(res_sil["audio_valid"])

    def test_fan_blanking_suppresses_audio(self):
        sr = 16000
        t = np.arange(sr, dtype=float) / sr
        chirp = 0.25 * np.sin(2.0 * np.pi * 3200.0 * t)
        res_fan = th_audiod_core.analyze_vocalization_window(chirp, sr, fan_on=True)
        self.assertFalse(res_fan["audio_valid"])
        self.assertTrue(res_fan["fan_blanked"])
        self.assertIsNone(res_fan["mfcc_mean"])

        res_window = th_audiod_core.analyze_vocalization_window(
            chirp, sr, fan_on=False, now=100.0, fan_blank_until=150.0
        )
        self.assertFalse(res_window["audio_valid"])
        self.assertTrue(res_window["fan_blanked"])


class SensorDaemonIsolationAndWatchdogTests(unittest.TestCase):
    def test_zero_ai_imports_in_th_sensord(self):
        source = (ROOT / "pipeline/th_sensord.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"torch", "ultralytics", "cv2", "librosa", "numpy", "scipy", "sklearn"}
        self.assertFalse(imported & forbidden, f"AI import in th_sensord: {imported & forbidden}")

    def test_brain_trim_ignored_and_p1_overrides(self):
        published = []
        sd = th_sensord.SensorDaemon(lambda t, p: published.append((t, p)), brain_watchdog_s=90.0)
        sd.on_brain_trim(2.0, now=100.0)
        env1 = sd.process_cycle([33.0, 33.1, 33.0, 32.9], day=1, now=120.0)
        self.assertEqual(env1["trim_c"], 0.0)
        self.assertEqual(env1["setpoint_c"], 34.0)

        env2 = sd.process_cycle([33.0, 33.1, 33.0, 32.9], day=1, now=200.0)
        self.assertEqual(env2["trim_c"], 0.0)
        self.assertEqual(env2["setpoint_c"], 34.0)

        # P1 outlier >= 38 C forces duty 0.0 regardless of any trim call
        sd.on_brain_trim(2.0, now=205.0)
        env_p1 = sd.process_cycle([33.0, 33.1, 33.0, 38.2], day=1, now=210.0)
        self.assertTrue(env_p1["p1_tripped"])
        self.assertFalse(env_p1["heater_allowed"])
        self.assertEqual(env_p1["duty_pct"], 0.0)


class MockedBusIntegrationTests(unittest.TestCase):
    def test_end_to_end_sensor_brain_uplink_flow(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            uplink = th_uplink_daemon.UplinkDaemon(Path(tmpdir) / "outbox.db")
            bus_log = []

            def publish(topic, payload):
                bus_log.append((topic, payload))
                uplink.handle_message(topic, payload)

            sd = th_sensord.SensorDaemon(publish)
            bd = th_brain_daemon.BrainDaemon(publish)

            # Feed 5 cold-clustered windows -> advisory only, zero trim, no setpoint publish
            cold_pts = [[0.0, 0.0], [1.0, 1.0], [-1.0, 0.5], [0.5, -1.0], [-0.5, -0.5], [1.2, -0.2]]
            sr = 16000
            t = np.arange(sr, dtype=float) / sr
            chirp = 0.25 * np.sin(2.0 * np.pi * 3200.0 * t)
            audio_info = th_audiod_core.analyze_vocalization_window(chirp, sr)

            for i in range(5):
                ts = i * 30.0
                env = sd.process_cycle([31.5, 31.6, 31.4, 31.5], day=1, now=ts)
                ev = bd.process_window(
                    now=ts,
                    baseline_c=env["baseline_c"],
                    pv_c=env["pv_c"],
                    points_cm=cold_pts,
                    audio_info=audio_info,
                )
                sd.on_brain_trim(ev["trim_c"], now=ts)

            env_final = sd.process_cycle([31.5, 31.6, 31.4, 31.5], day=1, now=125.0)
            self.assertEqual(env_final["trim_c"], 0.0)
            self.assertEqual(env_final["setpoint_c"], 34.0)
            self.assertFalse(any(t == "thermohuddle/control/setpoint" for t, _ in bus_log))

            counts = uplink.outbox.pending_counts()
            self.assertGreaterEqual(counts["telemetry_raw"], 6)
            self.assertGreaterEqual(counts["behavior_windows"], 5)
            self.assertGreaterEqual(counts["control_events"], 5)
            uplink.close()


if __name__ == "__main__":
    unittest.main()
