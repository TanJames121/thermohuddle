"""Tests for Cycle-1 capture extensions (schema v2, raw scores, quality, media, config, bundle)."""
import copy
import hashlib
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest
import wave

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))
sys.path.insert(0, str(ROOT / "tools"))

import calibration_config as cc
import calibration_export as ce
import chicken_vision as cv_mod
import chick_distress_onnx as ears
import th_audiod_core as audio_core
from th_audiod import AudioDaemon
import th_visiond
import calibration_bundle as bundle


class TestCalibrationCapture(unittest.TestCase):
    def test_exporter_v2_cycles_1_to_4_config_sha_and_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            sha = "a" * 64
            for cycle in (1, 2, 3, 4):
                sub = Path(tmp) / f"c{cycle}"
                exp = ce.Exporter(sub, "vision", cycle, 1, config_sha256=sha, max_bytes=1024, backups=5)
                data = {
                    "count": 1,
                    "boxes": [[10, 10, 30, 30, 0.65, 0]],
                    "scored_boxes": [[10, 10, 30, 30, 0.65, 0], [40, 40, 60, 60, 0.20, 0]],
                    "score_floor": 0.05,
                    "candidate_scores": [0.65, 0.20],
                    "vision": {
                        "available": True,
                        "lighting_ok": True,
                        "lighting_reason": "ok",
                        "aruco_mapped": True,
                        "quality": {"luma_mean": 120.5, "luma_std": 25.1, "blur_var": 88.2},
                    },
                }
                exp.write(1700000000.0 + cycle, data, 12.5, media="media/vision/test.jpg")
                rec = json.loads((sub / "vision.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(rec["schema_version"], 2)
                self.assertEqual(rec["cycle"], cycle)
                self.assertEqual(rec["config_sha256"], sha)
                self.assertEqual(rec["prediction"]["scored_boxes"], data["scored_boxes"])
                self.assertEqual(rec["prediction"]["score_floor"], 0.05)
                self.assertEqual(rec["prediction"]["quality"], data["vision"]["quality"])
                self.assertEqual(rec["prediction"]["media"], "media/vision/test.jpg")

            with self.assertRaises(ValueError):
                ce.Exporter(Path(tmp) / "bad", "vision", 5, 1)

            # Generalized backups > 3
            rot_dir = Path(tmp) / "rot"
            exp = ce.Exporter(rot_dir, "audio", 1, 1, max_bytes=600, backups=5)
            for i in range(18):
                exp.write(
                    1700000000.0 + i,
                    {
                        "audio_class": "QUIET",
                        "audio_valid": True,
                        "fan_blanked": False,
                        "cnn_available": False,
                        "cnn_probability": None,
                        "cnn_vote": None,
                        "cnn_corroborated": None,
                        "cnn_windows": [],
                        "level_db": -60.0,
                        "peak_hz": 400.0,
                        "distress_ratio": 0.05,
                    },
                    1.5,
                    media=f"media/audio/w{i}.wav",
                )
            files = sorted(p.name for p in rot_dir.glob("audio.jsonl*"))
            self.assertGreater(len(files), 4)
            self.assertLessEqual(len(files), 6)
            rec = json.loads((rot_dir / "audio.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(rec["prediction"]["level_db"], -60.0)
            self.assertEqual(rec["prediction"]["peak_hz"], 400.0)
            self.assertEqual(rec["prediction"]["distress_ratio"], 0.05)
            self.assertTrue(rec["prediction"]["media"].startswith("media/audio/"))

    def test_apply_counting_threshold_invariance(self):
        rng = random.Random(42)
        width, height = 640, 480
        rows = []
        for _ in range(120):
            x1 = rng.uniform(0, 500)
            y1 = rng.uniform(0, 380)
            w = rng.uniform(5, 160)
            h = rng.uniform(5, 180)
            conf = rng.uniform(0.05, 0.99)
            rows.append([x1, y1, x1 + w, y1 + h, conf, 0])

        floor_rows = [r for r in rows if r[4] >= 0.05]
        _, kept_floor = cv_mod.filter_detections(
            floor_rows, width, height, min_area=16, max_box_height_frac=0.30
        )
        for thresh in (0.30, 0.35, 0.40, 0.45, 0.50):
            direct_rows = [r for r in rows if r[4] >= thresh]
            _, kept_direct = cv_mod.filter_detections(
                direct_rows, width, height, min_area=16, max_box_height_frac=0.30
            )
            sliced = cv_mod.apply_counting_threshold(kept_floor, thresh)
            self.assertEqual(sliced, kept_direct, f"mismatch at threshold {thresh}")

    def test_lighting_quality_gates_and_fractions(self):
        mid = np.full((64, 64), 100, dtype=np.uint8)
        mid[:, :32] = 140
        res = cv_mod.assess_frame_lighting_quality(mid)
        self.assertTrue(res["lighting_ok"])
        self.assertIn("dark_frac", res)
        self.assertIn("bright_frac", res)
        self.assertEqual(res["dark_frac"], 0.0)
        self.assertEqual(res["bright_frac"], 0.0)

        # Custom stricter min_mean_luma gate rejects same frame
        strict = cv_mod.assess_frame_lighting_quality(mid, gates={"min_mean_luma": 130.0})
        self.assertFalse(strict["lighting_ok"])
        self.assertEqual(strict["reason"], "underexposed_dark")

    def test_ears_vote_custom_k_n_and_quiet_floor(self):
        v = ears.Vote(threshold=0.80, k=2, n=4)
        outs = [v.add(p, i) for i, p in enumerate([0.85, 0.10, 0.82, 0.10, 0.10])]
        self.assertEqual(outs, [None, None, None, True, False])

        # Quiet floor parametrization
        t = np.arange(16000, dtype=np.float32) / 16000.0
        tone = (0.002 * np.sin(2 * np.pi * 3000.0 * t)).astype(np.float32)  # ~ -57 dB
        default_res = audio_core.analyze_vocalization_window(tone, 16000, chicks_present=True)
        self.assertEqual(default_res["audio_class"], "QUIET")
        lower_floor = audio_core.analyze_vocalization_window(
            tone, 16000, chicks_present=True, quiet_floor_db=-70.0
        )
        self.assertNotEqual(lower_floor["audio_class"], "QUIET")

    def test_audio_daemon_media_and_config_sha_in_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal_dir = Path(tmp) / "cal"
            sha = "b" * 64
            published = []
            d = AudioDaemon(
                lambda topic, payload: published.append((topic, payload)),
                config_sha256=sha,
                media_dir=cal_dir,
                audio_media=True,
                audio_sample_every=300.0,
            )

            class StubCNN:
                def __init__(self):
                    self.vote = ears.Vote()

                def predict(self, samples):
                    return 0.75

            d.cnn = StubCNN()
            d.exporter = ce.Exporter(cal_dir, "audio", 1, 1, config_sha256=sha)
            d.on_env({"fan_on": False, "ts": 100.0}, now=100.0)
            d.on_vision({"count": 3, "ts": 100.0}, now=100.0)
            pcm = np.full(48000, 0.05, dtype=np.float32)
            payload = d.process_pcm(pcm, 16000, now=103.0)
            self.assertEqual(payload["config_sha256"], sha)
            self.assertEqual(published[-1][1]["config_sha256"], sha)

            rec = json.loads((cal_dir / "audio.jsonl").read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec["config_sha256"], sha)
            rel_media = rec["prediction"]["media"]
            self.assertIsNotNone(rel_media)
            wav_path = cal_dir / rel_media
            self.assertTrue(wav_path.is_file())
            with wave.open(str(wav_path), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 16000)
                self.assertEqual(wf.getnframes(), 48000)

    def test_visiond_observation_includes_config_sha(self):
        result = {
            "chicks": [[0.0, 0.0]],
            "vision": {
                "aruco_mapped": True,
                "available": True,
                "lighting_ok": True,
                "raw_count": 1,
                "model": "single-class-chick",
                "smoothed_count": 1,
                "track_ids": [1],
                "possible_pileup": False,
            },
        }
        msg = th_visiond.observation(result, 100.0, 10.0, config_sha256="c" * 64)
        self.assertEqual(msg["config_sha256"], "c" * 64)
        msg_none = th_visiond.observation(result, 100.0, 10.0)
        self.assertIsNone(msg_none["config_sha256"])

    def test_calibration_bundle_rotation_dedupe_malformed_and_missing_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            out = Path(tmp) / "out"
            (src / "media" / "vision").mkdir(parents=True)
            (src / "media" / "audio").mkdir(parents=True)

            img_bytes = b"\xff\xd8\xff\xe0fakejpeg"
            (src / "media" / "vision" / "f1.jpg").write_bytes(img_bytes)
            wav_bytes = b"RIFFfakewav"
            (src / "media" / "audio" / "a1.wav").write_bytes(wav_bytes)

            sha = "d" * 64
            v_old = {
                "schema_version": 2,
                "stream": "vision",
                "utc": "2026-12-18T00:00:01+00:00",
                "cycle": 1,
                "experiment_day": 1,
                "config_sha256": sha,
                "model": {"name": "YOLO11n", "version": "vision_v1", "sha256": cc.EYES_ONNX_SHA},
                "config": {},
                "latency_ms": 20.0,
                "sensors": None,
                "prediction": {
                    "count": 2,
                    "boxes": [],
                    "scored_boxes": [],
                    "score_floor": 0.05,
                    "candidate_scores": [],
                    "lighting_ok": True,
                    "lighting_reason": "ok",
                    "mapped": True,
                    "quality": {"luma_mean": 110.0, "luma_std": 20.0, "blur_var": 55.0},
                    "media": "media/vision/f1.jpg",
                },
                "human_labels": None,
            }
            v_dup = copy.deepcopy(v_old)
            v_missing_media = copy.deepcopy(v_old)
            v_missing_media["utc"] = "2026-12-18T00:00:02+00:00"
            v_missing_media["prediction"]["media"] = "media/vision/missing.jpg"
            v_missing_media["prediction"]["quality"] = {"luma_mean": 130.0, "luma_std": 22.0, "blur_var": 75.0}
            v_v1_ignored = copy.deepcopy(v_old)
            v_v1_ignored["schema_version"] = 1
            v_v1_ignored["utc"] = "2026-12-18T00:00:03+00:00"

            (src / "vision.jsonl.1").write_text(json.dumps(v_old) + "\n", encoding="utf-8")
            (src / "vision.jsonl").write_text(
                json.dumps(v_dup) + "\n"
                + json.dumps(v_missing_media) + "\n"
                + json.dumps(v_v1_ignored) + "\n"
                + '{"truncated": true',
                encoding="utf-8",
            )

            a1 = {
                "schema_version": 2,
                "stream": "audio",
                "utc": "2026-12-18T00:00:01+00:00",
                "cycle": 1,
                "experiment_day": 1,
                "config_sha256": sha,
                "model": {"name": "TinyDistressCNN", "version": "audio_v1", "sha256": cc.EARS_ONNX_SHA},
                "config": {},
                "latency_ms": 2.0,
                "sensors": {"available": True, "fan_on": False, "ambient_temp_c": 32.0, "pv_c": 32.1},
                "prediction": {
                    "audio_class": "CALM_CHIRPING",
                    "audio_valid": True,
                    "fan_blanked": False,
                    "cnn_available": True,
                    "cnn_probability": 0.60,
                    "cnn_vote": False,
                    "cnn_corroborated": False,
                    "cnn_windows": [],
                    "level_db": -38.5,
                    "peak_hz": 2800.0,
                    "distress_ratio": 0.30,
                    "media": "media/audio/a1.wav",
                },
                "human_labels": None,
            }
            a2 = copy.deepcopy(a1)
            a2["utc"] = "2026-12-18T00:00:04+00:00"
            a2["sensors"]["fan_on"] = True
            a2["prediction"]["fan_blanked"] = True
            a2["prediction"]["level_db"] = -20.0
            a2["prediction"]["media"] = None
            (src / "audio.jsonl").write_text(json.dumps(a1) + "\n" + json.dumps(a2) + "\n", encoding="utf-8")

            report = bundle.build_bundle(src, out)
            batch = json.loads((out / "batch.json").read_text(encoding="utf-8"))
            self.assertEqual(batch["schema"], "thermohuddle.batch.v1")
            self.assertEqual(batch["cycles"], [1])
            self.assertEqual(batch["config_sha256s"], [sha])
            self.assertEqual(batch["counts"]["vision_total"], 2)
            self.assertEqual(batch["counts"]["vision_with_media"], 1)
            self.assertEqual(batch["counts"]["audio_total"], 2)
            self.assertEqual(batch["counts"]["audio_with_media"], 1)
            self.assertEqual(batch["counts"]["duplicates_skipped"], 1)
            self.assertEqual(batch["counts"]["malformed_lines"], 1)
            self.assertEqual(batch["counts"]["non_v2_skipped"], 1)
            self.assertEqual(batch["counts"]["missing_media"], 1)
            self.assertEqual(
                batch["files"]["media/vision/f1.jpg"],
                hashlib.sha256(img_bytes).hexdigest(),
            )
            self.assertEqual(
                batch["files"]["media/audio/a1.wav"],
                hashlib.sha256(wav_bytes).hexdigest(),
            )
            self.assertTrue((out / "media" / "vision" / "f1.jpg").is_file())
            self.assertTrue((out / "media" / "audio" / "a1.wav").is_file())
            self.assertEqual(batch["summary"]["vision"]["frames"], 2)
            self.assertEqual(batch["summary"]["vision"]["lighting_reason"]["ok"], 2)
            self.assertAlmostEqual(batch["summary"]["audio"]["fan_masked_frac"], 0.5)
            self.assertIsNotNone(batch["summary"]["audio"]["level_db"]["fan_on_false"]["p50"])
            self.assertIsNotNone(batch["summary"]["audio"]["level_db"]["fan_on_true"]["p50"])
            self.assertIsNone(batch["summary"]["audio"]["level_db"]["fan_on_null"]["p50"])
            self.assertEqual(report["counts"], batch["counts"])


if __name__ == "__main__":
    unittest.main()
