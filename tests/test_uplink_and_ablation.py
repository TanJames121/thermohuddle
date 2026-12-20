"""Tests for four_zone, floor_c bridge, cloud zones, WAL outbox, and 4-stage ablation."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))

import ablation_replay
import cloud_snapshot_bridge
import esp32_sensor_bridge
import four_zone
import th_uplink_outbox


class FourZoneAndBridgeTests(unittest.TestCase):
    def test_four_zone_rejects_85c_and_flags_gathering(self):
        self.assertFalse(four_zone.valid_temp(85.0))
        self.assertEqual(four_zone.heat_request([31.0, 85.0, 31.0, 31.0], 29.0, (32.0, 36.0, 35.0)), "sensor fault")
        self.assertEqual(four_zone.heat_request([31.0, 36.0, 31.0, 31.0], 29.0, (32.0, 36.0, 35.0)), "inhibit")
        self.assertEqual(four_zone.heat_request([31.0, 33.0, 33.0, 33.0], 29.0, (32.0, 36.0, 35.0)), "increase")

        mon = four_zone.ZoneMonitor(flock=10, wait=0.0, max_gap=30.0)
        pts = [[-10.0, -10.0]] * 6 + [[10.0, 10.0]] * 4
        sample = {"available": True, "floor_c": {"A": 33.0, "B": 33.0, "C": 33.0, "D": 33.0}, "ambient_temp_c": 29.0}
        res = mon.update(pts, True, sample, (32.0, 36.0, 35.0), now=10.0)
        self.assertIn("gathering A", res["alerts"])

    def test_esp32_bridge_parses_floor_c_and_rejects_85c(self):
        line = json.dumps({
            "status": "ok",
            "ambient_temp_c": 30.2,
            "humidity_pct": 60.0,
            "floor_c": {"A": 33.1, "B": 85.0, "C": 32.8, "D": 33.0},
            "mq137_raw": 1000,
            "mq137_volts": 0.4,
            "nh3_rel_ppm": 2.1,
            "mq137_do_alert": False,
            "fan_on": False,
        })
        parsed = esp32_sensor_bridge.parse_esp32_line(line, now=1700000000.0)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["floor_c"], {"A": 33.1, "B": None, "C": 32.8, "D": 33.0})

    def test_cloud_snapshot_bridge_preserves_valid_zones(self):
        src = {
            "ts": 1700000000.0, "seq": 1, "boot_id": "012345abcdef",
            "count": 1, "chicks": [[-10.0, -10.0]], "cam_ok": True,
            "zones": {
                "counts": [1, 0, 0, 0], "floors": [33.0, 33.2, 33.1, 32.9],
                "visible": 1, "flock": 20, "heat": "hold",
                "alerts": [], "watching": ["incomplete count"],
            },
        }
        out = cloud_snapshot_bridge.sanitize(src, now=1700000005.0)
        self.assertEqual(out["zones"]["counts"], [1, 0, 0, 0])
        bad = dict(src, zones={"counts": [1, 0, 0, 0], "floors": [85.0, 33.0, 33.0, 33.0],
                               "visible": 1, "flock": 20, "heat": "hold", "alerts": [], "watching": []})
        out_bad = cloud_snapshot_bridge.sanitize(bad, now=1700000005.0)
        self.assertNotIn("zones", out_bad)


class OutboxTests(unittest.TestCase):
    def test_wal_outbox_persists_offline_and_flushes_on_201(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "outbox.db"
            box = th_uplink_outbox.SQLiteOutbox(db_path)
            self.assertEqual(box.journal_mode(), "wal")
            box.enqueue_telemetry(100.0, {"pv_c": 33.5})
            box.enqueue_control_event(100.0, {"rule": "P4_SCHEDULE", "trim_c": 0.0})
            self.assertEqual(box.pending_counts()["telemetry_raw"], 1)
            self.assertEqual(box.pending_counts()["control_events"], 1)

            def fail_opener(req, timeout=10):
                raise urllib.error.HTTPError(req.full_url, 503, "down", {}, None)

            res_fail = box.flush_table("telemetry_raw", "thoissoyiupjrrsqmika", "secret-key", opener=fail_opener)
            self.assertFalse(res_fail["ok"])
            self.assertEqual(box.pending_counts()["telemetry_raw"], 1)

            seen = []

            def ok_opener(req, timeout=10):
                seen.append(json.loads(req.data.decode("utf-8")))
                resp = io.BytesIO(b"")
                resp.status = 201
                return resp

            res_ok = box.flush_table("telemetry_raw", "thoissoyiupjrrsqmika", "secret-key", opener=ok_opener)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["sent"], 1)
            self.assertEqual(box.pending_counts()["telemetry_raw"], 0)
            self.assertEqual(seen[0][0]["pv_c"], 33.5)
            box.close()


class AblationAndKappaTests(unittest.TestCase):
    def test_cohens_kappa_agreement_and_threshold(self):
        obs1 = ["COMFY", "COLD", "HOT", "DRAFT", "CROWDING"] * 4
        obs2 = list(obs1)
        res_perfect = ablation_replay.cohens_kappa(obs1, obs2)
        self.assertEqual(res_perfect["kappa"], 1.0)
        self.assertTrue(res_perfect["meets_threshold"])

        obs_poor = ["COMFY"] * 20
        res_poor = ablation_replay.cohens_kappa(obs1, obs_poor)
        self.assertFalse(res_poor["meets_threshold"])

    def test_four_stage_ablation_replay_detects_draft_and_crowding_missed_by_pid(self):
        even_pts = [
            [-37.5, -30.0], [-12.5, -30.0], [12.5, -30.0], [37.5, -30.0],
            [-37.5, 0.0], [-12.5, 0.0], [12.5, 0.0], [37.5, 0.0],
            [-37.5, 30.0], [-12.5, 30.0], [12.5, 30.0], [37.5, 30.0],
        ]
        draft_pts = [[35.0, 25.0], [38.0, 20.0], [32.0, 28.0], [40.0, 15.0], [36.0, 30.0], [30.0, 22.0]]
        crowd_pts = [[-38.0, -30.0]] * 7 + [[10.0, 10.0]] * 3

        events = [
            {"ts": 0.0, "baseline_c": 34.0, "probe_temps": [34.0, 34.1, 33.9, 34.0],
             "points_cm": even_pts, "audio_valid": True, "audio_support": 0.9, "audio_vote": 0, "ground_truth": "COMFY"},
            {"ts": 30.0, "baseline_c": 34.0, "probe_temps": [34.0, 34.0, 34.1, 33.9],
             "points_cm": draft_pts, "audio_valid": True, "audio_support": 0.8, "audio_vote": 0, "ground_truth": "DRAFT"},
            {"ts": 60.0, "baseline_c": 34.0, "probe_temps": [34.0, 34.0, 33.9, 34.1],
             "points_cm": crowd_pts, "audio_valid": True, "audio_support": 0.9, "audio_vote": 0, "ground_truth": "CROWDING"},
        ]
        report = ablation_replay.run_ablation_replay(events)
        self.assertEqual(report["A"]["missed_events"], 2)  # Stage A misses both DRAFT and CROWDING
        self.assertEqual(report["D"]["missed_events"], 0)  # Stage D catches both
        self.assertEqual(report["D"]["wrong_direction_trims"], 0)


if __name__ == "__main__":
    unittest.main()
