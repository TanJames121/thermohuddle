"""Tests for versioned, reversible, cycle-frozen calibration config management."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

PIPE = Path(__file__).resolve().parents[1] / "pipeline"
sys.path.insert(0, str(PIPE))

import calibration_config as cc


class TestCalibrationConfig(unittest.TestCase):
    def _make_baseline(self, tmpdir, name="baseline.json", by="tester"):
        out = Path(tmpdir) / name
        cfg, sha = cc.write_baseline(out, by=by)
        return out, cfg, sha

    def test_baseline_round_trip_and_sha_matches_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, cfg, sha = self._make_baseline(tmp)
            raw = out.read_bytes()
            self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
            loaded = json.loads(raw.decode("utf-8"))
            self.assertEqual(loaded, cfg)
            cc.validate(loaded)
            self.assertEqual(loaded["schema"], "thermohuddle.config.v2")
            self.assertEqual(loaded["version"], 1)
            self.assertIsNone(loaded["parent_sha256"])
            self.assertEqual(loaded["eyes"]["counting_threshold"], 0.40)
            self.assertEqual(loaded["ears"]["threshold"], 0.9059)
            self.assertEqual(loaded["ears"]["vote_k"], 3)
            self.assertEqual(loaded["ears"]["vote_n"], 5)

    def test_unknown_or_missing_keys_rejected(self):
        base = cc.make_baseline(by="tester")
        cc.validate(base)

        extra_top = copy.deepcopy(base)
        extra_top["extra"] = 1
        with self.assertRaises(ValueError):
            cc.validate(extra_top)

        missing_top = copy.deepcopy(base)
        del missing_top["baseline"]
        with self.assertRaises(ValueError):
            cc.validate(missing_top)

        extra_lighting = copy.deepcopy(base)
        extra_lighting["eyes"]["lighting"]["foo"] = 1.0
        with self.assertRaises(ValueError):
            cc.validate(extra_lighting)

        missing_ears = copy.deepcopy(base)
        del missing_ears["ears"]["quiet_floor_db"]
        with self.assertRaises(ValueError):
            cc.validate(missing_ears)

    def test_invalid_field_values_rejected(self):
        base = cc.make_baseline(by="tester")
        mutations = [
            lambda c: c.__setitem__("schema", "thermohuddle.config.v1"),
            lambda c: c.__setitem__("version", 0),
            lambda c: c.__setitem__("version", True),
            lambda c: c.__setitem__("parent_sha256", "not-a-sha"),
            lambda c: c.__setitem__("parent_sha256", "A" * 64),
            lambda c: c.__setitem__("approved_by", "   "),
            lambda c: c.__setitem__("created_utc", "2026-12-18T00:00:00"),
            lambda c: c.__setitem__("approved_utc", "not-a-date"),
            lambda c: c["models"].__setitem__("eyes_sha256", "short"),
            lambda c: c["models"].__setitem__("ears_sha256", "G" * 64),
            lambda c: c["eyes"].__setitem__("counting_threshold", 0.04),
            lambda c: c["eyes"].__setitem__("counting_threshold", 0.96),
            lambda c: c["eyes"].__setitem__("counting_threshold", True),
            lambda c: c["eyes"].__setitem__("counting_threshold", float("nan")),
            lambda c: c["eyes"].__setitem__("iou", 0.0),
            lambda c: c["eyes"].__setitem__("iou", 1.1),
            lambda c: c["eyes"]["lighting"].__setitem__("min_mean_luma", -1.0),
            lambda c: c["eyes"]["lighting"].__setitem__("min_mean_luma", 101.0),
            lambda c: c["eyes"]["lighting"].__setitem__("max_mean_luma", 149.0),
            lambda c: c["eyes"]["lighting"].__setitem__("max_mean_luma", 256.0),
            lambda c: c["eyes"]["lighting"].__setitem__("min_std_luma", -0.1),
            lambda c: c["eyes"]["lighting"].__setitem__("min_std_luma", 50.1),
            lambda c: c["eyes"]["lighting"].__setitem__("max_dark_frac", 0.0),
            lambda c: c["eyes"]["lighting"].__setitem__("max_bright_frac", 1.01),
            lambda c: c["ears"].__setitem__("threshold", 0.49),
            lambda c: c["ears"].__setitem__("threshold", 0.996),
            lambda c: c["ears"].__setitem__("vote_k", 0),
            lambda c: c["ears"].__setitem__("vote_k", 6),
            lambda c: c["ears"].__setitem__("vote_n", 11),
            lambda c: c["ears"].__setitem__("vote_k", True),
            lambda c: c["ears"].__setitem__("fan_blank_s", -1),
            lambda c: c["ears"].__setitem__("fan_blank_s", 3601),
            lambda c: c["ears"].__setitem__("quiet_floor_db", -91.0),
            lambda c: c["ears"].__setitem__("quiet_floor_db", -19.0),
            lambda c: c["source"].__setitem__("cycle", 5),
            lambda c: c["source"].__setitem__("frames_labelled", -1),
            lambda c: c["baseline"].__setitem__("vote", [6, 5]),
        ]
        for idx, mutate in enumerate(mutations):
            with self.subTest(idx=idx):
                candidate = copy.deepcopy(base)
                mutate(candidate)
                with self.assertRaises(ValueError):
                    cc.validate(candidate)

    def test_activate_and_rollback_restores_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            f1, cfg1, sha1 = self._make_baseline(tmp, "v1.json")
            cc.activate(state, f1, by="alice")
            loaded, active_sha, lock = cc.load_active(state)
            self.assertEqual(active_sha, sha1)
            self.assertEqual(loaded["eyes"]["counting_threshold"], 0.40)
            self.assertIsNone(lock["cycle"])

            cfg2 = copy.deepcopy(cfg1)
            cfg2["version"] = 2
            cfg2["parent_sha256"] = sha1
            cfg2["eyes"]["counting_threshold"] = 0.45
            f2 = Path(tmp) / "v2.json"
            f2.write_text(json.dumps(cfg2, indent=2), encoding="utf-8")
            sha2 = cc.activate(state, f2, by="alice")
            self.assertNotEqual(sha1, sha2)

            loaded2, active_sha2, _ = cc.load_active(state)
            self.assertEqual(active_sha2, sha2)
            self.assertEqual(loaded2["eyes"]["counting_threshold"], 0.45)

            rolled_sha = cc.rollback(state, by="alice")
            self.assertEqual(rolled_sha, sha1)
            loaded3, active_sha3, _ = cc.load_active(state)
            self.assertEqual(active_sha3, sha1)
            self.assertEqual(loaded3["eyes"]["counting_threshold"], 0.40)

    def test_rollback_errors_when_no_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            f1, _, _ = self._make_baseline(tmp, "v1.json")
            cc.activate(state, f1, by="alice")
            with self.assertRaises(ValueError):
                cc.rollback(state, by="alice")

    def test_frozen_cycle_refuses_activate_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            f1, cfg1, sha1 = self._make_baseline(tmp, "v1.json")
            cc.activate(state, f1, by="alice")
            cc.start_cycle(state, 1, by="alice")

            cfg2 = copy.deepcopy(cfg1)
            cfg2["version"] = 2
            cfg2["parent_sha256"] = sha1
            cfg2["eyes"]["counting_threshold"] = 0.35
            f2 = Path(tmp) / "v2.json"
            f2.write_text(json.dumps(cfg2), encoding="utf-8")
            sha2 = cc.activate(state, f2, by="alice")

            lock = cc.start_cycle(state, 2, by="alice")
            self.assertEqual(lock["cycle"], 2)
            self.assertEqual(lock["frozen_sha"], sha2)

            with self.assertRaises(ValueError):
                cc.activate(state, f1, by="alice")
            with self.assertRaises(ValueError):
                cc.rollback(state, by="alice")

            # Cycle 3 succeeds with same frozen sha
            lock3 = cc.start_cycle(state, 3, by="alice")
            self.assertEqual(lock3["cycle"], 3)
            self.assertEqual(lock3["frozen_sha"], sha2)

    def test_tampered_active_or_version_file_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            f1, cfg1, sha1 = self._make_baseline(tmp, "v1.json")
            cc.activate(state, f1, by="alice")
            cc.start_cycle(state, 2, by="alice")

            # Tamper active.json to point to another valid stored version
            cfg2 = copy.deepcopy(cfg1)
            cfg2["version"] = 2
            cfg2["eyes"]["counting_threshold"] = 0.35
            b2 = json.dumps(cfg2).encode("utf-8")
            sha2 = hashlib.sha256(b2).hexdigest()
            (state / "versions" / f"{sha2}.json").write_bytes(b2)
            (state / "active.json").write_text(
                json.dumps({"sha": sha2, "activated_utc": "2026-12-18T00:00:00+00:00"}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                cc.load_active(state)
            with self.assertRaises(ValueError):
                cc.start_cycle(state, 3, by="alice")

            # Restore active.json, then tamper version file bytes
            (state / "active.json").write_text(
                json.dumps({"sha": sha1, "activated_utc": "2026-12-18T00:00:00+00:00"}),
                encoding="utf-8",
            )
            (state / "versions" / f"{sha1}.json").write_bytes(b2)
            with self.assertRaises(ValueError):
                cc.load_active(state)

    def test_cycle_cannot_go_backwards_and_abort_unlocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            f1, _, sha1 = self._make_baseline(tmp, "v1.json")
            cc.activate(state, f1, by="alice")
            cc.start_cycle(state, 2, by="alice")
            with self.assertRaises(ValueError):
                cc.start_cycle(state, 1, by="alice")
            with self.assertRaises(ValueError):
                cc.start_cycle(state, 2, by="alice")

            # Abort requires non-empty reason
            with self.assertRaises(ValueError):
                cc.abort_cycle(state, reason="   ", by="alice")

            cc.abort_cycle(state, reason="power outage invalidated run", by="alice")
            _, active_sha, lock = cc.load_active(state)
            self.assertEqual(active_sha, sha1)
            self.assertIsNone(lock["cycle"])
            self.assertIsNone(lock["frozen_sha"])

            # Now activation is permitted again
            cc.activate(state, f1, by="alice")

            # History is append-only with valid JSON lines
            lines = (state / "history.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 4)
            entries = [json.loads(line) for line in lines]
            self.assertEqual([e["action"] for e in entries], ["activate", "start-cycle", "abort-cycle", "activate"])
            self.assertEqual(entries[2]["reason"], "power outage invalidated run")

    def test_start_frozen_cycle_requires_active_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with self.assertRaises(ValueError):
                cc.start_cycle(state, 2, by="alice")

    def test_cli_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state")
            cfg_path = str(Path(tmp) / "base.json")
            self.assertEqual(cc.main(["baseline", "--out", cfg_path, "--by", "cli-user"]), 0)
            self.assertEqual(cc.main(["--state-dir", state, "activate", cfg_path, "--by", "cli-user"]), 0)
            self.assertEqual(cc.main(["--state-dir", state, "start-cycle", "1", "--by", "cli-user"]), 0)
            self.assertEqual(cc.main(["--state-dir", state, "show"]), 0)
            self.assertEqual(cc.main(["--state-dir", state, "history"]), 0)


if __name__ == "__main__":
    unittest.main()
