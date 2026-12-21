"""Tests for cohort age tracking, v3 config validation, local operator server, and E2E calibration roundtrip."""
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
PIPELINE_DIR = REPO_ROOT / "pipeline"
TOOLS_DIR = REPO_ROOT / "tools"
CAL_DOCS_DIR = REPO_ROOT.parent / "thermohuddle-calibration" / "docs"
for p in (PIPELINE_DIR, TOOLS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import calibration_config as cc
import calibration_export
import calibration_bundle
import cohort
import operator_server
import spatial_metrics
import th_audiod_core
import th_brain
import th_sensord


def _sample_v3(parent_sha: str, batch_sha: str, **overrides) -> dict:
    cfg = {
        "schema": "thermohuddle.config.v3",
        "version": 3,
        "parent_sha256": parent_sha,
        "created_utc": "2026-12-18T12:00:00+00:00",
        "approved_by": "James",
        "approved_utc": "2026-12-18T12:00:00+00:00",
        "note": "Cycle 1 reviewed config",
        "source": {
            "cycle": 1,
            "batch_sha256": batch_sha,
            "frames_labelled": 4,
            "audio_windows_labelled": 4,
        },
        "models": {
            "eyes_sha256": cc.EYES_ONNX_SHA,
            "ears_sha256": cc.EARS_ONNX_SHA,
        },
        "eyes": {
            "counting_threshold": 0.45,
            "iou": 0.5,
            "lighting": {
                "min_mean_luma": 20.0,
                "max_mean_luma": 235.0,
                "min_std_luma": 8.0,
                "max_dark_frac": 0.85,
                "max_bright_frac": 0.85,
            },
        },
        "ears": {
            "threshold": 0.85,
            "vote_k": 3,
            "vote_n": 5,
            "fan_blank_s": 600.0,
            "quiet_floor_db": -55.0,
        },
        "baseline": {
            "eyes_counting_threshold": 0.4,
            "ears_threshold": 0.9059,
            "vote": [3, 5],
        },
        "behavior": {
            "clumping_r_max": 0.85,
            "dispersion_r_min": 1.25,
            "voice_ratio_min": 0.30,
        },
    }
    cfg.update(overrides)
    return cfg


class CohortTests(unittest.TestCase):
    def test_missing_start_elapsed_days_rollback_post_study_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp)
            self.assertEqual(cohort.evaluate_cohort(st)["status"], "missing")

            t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
            rec = cohort.start_cohort(st, by="James", started_utc=t0.isoformat(), note="Cycle 1")
            self.assertEqual(rec["last_observed_day"], 1)

            with self.assertRaises(ValueError):
                cohort.start_cohort(st, by="James", started_utc=t0.isoformat())

            ev1 = cohort.evaluate_cohort(st, now_utc=t0 + timedelta(hours=23, minutes=59))
            self.assertEqual(ev1["status"], "active")
            self.assertEqual(ev1["day"], 1)
            self.assertEqual(ev1["provisional_floor_target_c"], 34.0)
            self.assertFalse(ev1["air_band_validated"])

            ev2 = cohort.evaluate_cohort(st, now_utc=t0 + timedelta(days=1), persist_high_water=True)
            self.assertEqual(ev2["day"], 2)

            ev14 = cohort.evaluate_cohort(st, now_utc=t0 + timedelta(days=13, hours=12), persist_high_water=True)
            self.assertEqual(ev14["status"], "active")
            self.assertEqual(ev14["day"], 14)
            self.assertEqual(ev14["provisional_floor_target_c"], 29.0)

            ev_post = cohort.evaluate_cohort(st, now_utc=t0 + timedelta(days=14, seconds=1))
            self.assertEqual(ev_post["status"], "post_study")
            self.assertIsNone(ev_post["day"])
            self.assertFalse(ev_post["eligible_for_target"])

            # Clock rollback before last_observed_utc must fault, never reset to Day 1
            ev_rb = cohort.evaluate_cohort(st, now_utc=t0 + timedelta(days=2))
            self.assertEqual(ev_rb["status"], "clock_rollback")
            self.assertFalse(ev_rb["eligible_for_target"])

            # Reset requires exact expected_started_utc
            with self.assertRaises(ValueError):
                cohort.reset_cohort(st, by="James", expected_started_utc="2020-01-01T00:00:00+00:00")
            new_t = t0 + timedelta(days=20)
            rec2 = cohort.reset_cohort(st, by="James", expected_started_utc=rec["started_utc"], started_utc=new_t.isoformat())
            self.assertEqual(rec2["started_utc"], new_t.isoformat())
            self.assertEqual(cohort.evaluate_cohort(st, now_utc=new_t + timedelta(hours=1))["day"], 1)

            # Corrupt file reports corrupt status
            cohort.cohort_path(st).write_text("{corrupt", encoding="utf-8")
            self.assertEqual(cohort.evaluate_cohort(st)["status"], "corrupt")


class V3ValidationTests(unittest.TestCase):
    def test_strict_json_and_v3_rejections(self):
        parent = "a" * 64
        batch = "b" * 64
        good = _sample_v3(parent, batch)
        cc.validate_reviewed_v3(good)

        # Duplicate nested key rejected
        dup_json = '{"schema":"thermohuddle.config.v3","behavior":{"clumping_r_max":0.7,"clumping_r_max":0.8}}'
        with self.assertRaises(ValueError):
            cc.loads_strict_json(dup_json)

        # Non-finite rejected
        with self.assertRaises(ValueError):
            cc.loads_strict_json('{"x": NaN}')

        # Extra key rejected
        extra = _sample_v3(parent, batch)
        extra["unexpected"] = 1
        with self.assertRaises(ValueError):
            cc.validate_reviewed_v3(extra)

        # Wrong model hash rejected
        bad_model = _sample_v3(parent, batch)
        bad_model["models"]["eyes_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            cc.validate_reviewed_v3(bad_model)

        # Invalid behavior range rejected
        bad_beh = _sample_v3(parent, batch)
        bad_beh["behavior"]["clumping_r_max"] = 0.99
        with self.assertRaises(ValueError):
            cc.validate_reviewed_v3(bad_beh)


class OperatorServerTests(unittest.TestCase):
    def _write_matching_acks(self, state_dir: Path, cfg: dict, sha: str, ts: float | None = None):
        beh = cc.get_behavior_settings(cfg)
        now_ts = time.time() if ts is None else ts
        cc.write_worker_ack(
            state_dir,
            "vision",
            config_sha256=sha,
            model_sha256=cfg["models"]["eyes_sha256"],
            effective={
                "counting_threshold": cfg["eyes"]["counting_threshold"],
                "iou": cfg["eyes"]["iou"],
                "lighting": dict(cfg["eyes"]["lighting"]),
                "clumping_r_max": beh["clumping_r_max"],
                "dispersion_r_min": beh["dispersion_r_min"],
            },
            ts=now_ts,
        )
        cc.write_worker_ack(
            state_dir,
            "audio",
            config_sha256=sha,
            model_sha256=cfg["models"]["ears_sha256"],
            effective={
                "threshold": cfg["ears"]["threshold"],
                "vote_k": cfg["ears"]["vote_k"],
                "vote_n": cfg["ears"]["vote_n"],
                "fan_blank_s": cfg["ears"]["fan_blank_s"],
                "quiet_floor_db": cfg["ears"]["quiet_floor_db"],
                "voice_ratio_min": beh["voice_ratio_min"],
            },
            ts=now_ts,
        )

    def test_operator_http_security_apply_verify_and_auto_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            base_path = root / "baseline.json"
            _, base_sha = cc.write_baseline(base_path, by="James")
            cc.activate(state_dir, base_path, by="James")
            cc.start_cycle(state_dir, 1, by="James")

            batch_file = root / "batch.json"
            batch_file.write_bytes(b'{"schema":"thermohuddle.batch.v1"}\n')
            batch_sha = hashlib.sha256(batch_file.read_bytes()).hexdigest()

            mode = {"ack_ok": True}

            def fake_restarter(services, timeout_s):
                if services != operator_server.INFERENCE_SERVICES:
                    return False, "wrong services"
                if mode["ack_ok"]:
                    cfg, sha, _ = cc.load_active(state_dir)
                    self._write_matching_acks(state_dir, cfg, sha, ts=time.time() + 0.05)
                return True, "restarted"

            svc = operator_server.OperatorService(
                state_dir=state_dir,
                batch_path=batch_file,
                service_restarter=fake_restarter,
                ack_timeout_s=0.3,
                ack_poll_s=0.05,
            )
            srv = operator_server.create_server(svc, port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def req(method, path, body=None, headers=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    hdrs = {"Host": f"127.0.0.1:{port}"}
                    if headers:
                        hdrs.update(headers)
                    data = None
                    if body is not None:
                        data = json.dumps(body).encode("utf-8")
                        hdrs["Content-Type"] = "application/json"
                        hdrs["Content-Length"] = str(len(data))
                    conn.request(method, path, body=data, headers=hdrs)
                    resp = conn.getresponse()
                    raw = resp.read()
                    conn.close()
                    return resp.status, dict(resp.getheaders()), raw

                # 1. Host header check
                st_code, _, _ = req("GET", "/api/operator/status", headers={"Host": "evil.example:8422"})
                self.assertEqual(st_code, 403)

                # 2. Static allowlist blocks private files
                st_code, _, _ = req("GET", "/pipeline/operator_server.py")
                self.assertEqual(st_code, 404)

                # 3. Status returns CSRF token and no-store
                st_code, hdrs, raw = req("GET", "/api/operator/status")
                self.assertEqual(st_code, 200)
                self.assertEqual(hdrs.get("Cache-Control"), "no-store")
                status = json.loads(raw)
                token = status["csrf_token"]
                self.assertEqual(status["active_sha"], base_sha)
                self.assertFalse(status["runtime_verification"]["all_verified"])

                # 4. POST without Origin / CSRF fails
                st_code, _, _ = req("POST", "/api/operator/preview", {"raw_json": "{}"})
                self.assertEqual(st_code, 403)

                auth_hdrs = {"Origin": f"http://127.0.0.1:{port}", "X-Operator-Token": token}
                v3_obj = _sample_v3(base_sha, batch_sha)
                v3_text = json.dumps(v3_obj, indent=2) + "\n"

                # 5. Preview succeeds
                st_code, _, raw = req("POST", "/api/operator/preview", {"raw_json": v3_text}, auth_hdrs)
                self.assertEqual(st_code, 200)
                prev = json.loads(raw)
                self.assertTrue(prev["valid"])
                self.assertTrue(prev["batch_verified"])

                # 6. Apply with missing ack triggers automatic rollback
                mode["ack_ok"] = False
                st_code, _, raw = req(
                    "POST",
                    "/api/operator/apply",
                    {"raw_json": v3_text, "by": "James", "expected_active_sha": base_sha, "confirm": True},
                    auth_hdrs,
                )
                self.assertEqual(st_code, 409)
                res_fail = json.loads(raw)
                self.assertFalse(res_fail["verified"])
                _, active_after_rb, _ = cc.load_active(state_dir)
                self.assertEqual(active_after_rb, base_sha)

                # 7. Apply with matching ack succeeds
                mode["ack_ok"] = True
                st_code, _, raw = req(
                    "POST",
                    "/api/operator/apply",
                    {"raw_json": v3_text, "by": "James", "expected_active_sha": base_sha, "confirm": True},
                    auth_hdrs,
                )
                self.assertEqual(st_code, 200)
                res_ok = json.loads(raw)
                self.assertTrue(res_ok["verified"])
                self.assertEqual(res_ok["sha256"], prev["sha256"])

                # 8. Rollback restores baseline
                st_code, _, raw = req(
                    "POST",
                    "/api/operator/rollback",
                    {"by": "James", "expected_active_sha": res_ok["sha256"], "confirm": True},
                    auth_hdrs,
                )
                self.assertEqual(st_code, 200)
                self.assertEqual(json.loads(raw)["sha256"], base_sha)

                # 9. Frozen Cycle 2 blocks preview/apply
                cc.start_cycle(state_dir, 2, by="James")
                st_code, _, _ = req("POST", "/api/operator/preview", {"raw_json": v3_text}, auth_hdrs)
                self.assertEqual(st_code, 400)
            finally:
                srv.shutdown()
                srv.server_close()


class EndToEndCalibrationRoundtripTests(unittest.TestCase):
    def test_full_export_bundle_js_calibrate_validate_activate_and_runtime_effect(self):
        if not (CAL_DOCS_DIR / "pi.js").is_file():
            self.skipTest("calibration repo not adjacent")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            cal_dir = root / "cycle1_raw"
            bundle_dir = root / "cycle1_bundle"
            (cal_dir / "media" / "vision").mkdir(parents=True, exist_ok=True)
            (cal_dir / "media" / "audio").mkdir(parents=True, exist_ok=True)

            # 1. Create baseline & start Cycle 1
            base_path = root / "baseline.json"
            _, base_sha = cc.write_baseline(base_path, by="James")
            cc.activate(state_dir, base_path, by="James")
            cc.start_cycle(state_dir, 1, by="James")

            # 2. Export synthetic vision & audio records via real calibration_export.Exporter
            v_exp = calibration_export.Exporter(
                cal_dir,
                "vision",
                1,
                1,
                model={"name": "YOLO11n", "version": "vision_v1", "sha256": cc.EYES_ONNX_SHA},
                config={"backend": "onnx", "confidence": 0.40, "iou": 0.50},
                config_sha256=base_sha,
            )
            a_exp = calibration_export.Exporter(
                cal_dir,
                "audio",
                1,
                1,
                model={"name": "TinyDistressCNN", "version": "audio_v1", "sha256": cc.EARS_ONNX_SHA},
                config={"sample_rate": 16000, "capture_rate": 16000, "window_s": 5, "threshold": 0.9059, "vote": [3, 5], "fan_blank_s": 600, "quiet_floor_db": -55.0},
                config_sha256=base_sha,
            )

            # 4 vision frames: true counts favor threshold 0.45 over baseline 0.40,
            # and spatial points favor clumping_r_max=0.90 / dispersion_r_min=1.05
            clump_tight = [[50.0, 40.0], [52.0, 40.0], [51.0, 42.0], [53.0, 41.0]]
            clump_mid = [[30.0, 25.0], [45.0, 25.0], [30.0, 40.0], [45.0, 40.0]]  # R ~ 0.67
            normal_pts = [[18.0, 18.0], [50.0, 18.0], [18.0, 58.0], [50.0, 58.0]]
            spread_pts = [[8.0, 8.0], [92.0, 8.0], [8.0, 72.0], [92.0, 72.0]]

            frames = [
                # Each frame has 4 real chicks >=0.48 plus 1 false positive at 0.42 (kept at 0.40, dropped at 0.45)
                ([0.90, 0.85, 0.80, 0.78, 0.42], clump_tight + [[70.0, 70.0]]),
                ([0.90, 0.85, 0.80, 0.78, 0.42], clump_mid + [[75.0, 70.0]]),
                ([0.90, 0.85, 0.80, 0.78, 0.42], normal_pts + [[80.0, 70.0]]),
                ([0.90, 0.85, 0.80, 0.78, 0.42], spread_pts + [[50.0, 40.0]]),
            ]
            for i, (scores, pts) in enumerate(frames):
                rel_img = f"media/vision/f{i}.jpg"
                (cal_dir / rel_img).write_bytes(f"fake-jpeg-{i}".encode("utf-8"))
                sboxes = [[j * 10, j * 10, j * 10 + 15, j * 10 + 15, sc, 0] for j, sc in enumerate(scores)]
                v_exp.write(
                    1700000000.0 + i * 5,
                    {
                        "count": sum(1 for sc in scores if sc >= 0.40),
                        "boxes": [b for b in sboxes if b[4] >= 0.40],
                        "scored_boxes": sboxes,
                        "scored_points_cm": pts,
                        "score_floor": 0.05,
                        "candidate_scores": scores,
                        "vision": {"available": True, "aruco_mapped": True, "lighting_ok": True, "lighting_reason": "ok", "quality": {"luma_mean": 115.0, "luma_std": 22.0, "blur_var": 90.0}},
                    },
                    latency_ms=32.0,
                    media=rel_img,
                )

            # 4 audio clips: distress positives have probs ~0.82 (missed at 0.9059, caught at ~0.80) and ratio >= 0.35;
            # non-distress ambient clips have ratio <= 0.25 -> tunes voice_ratio_min=0.30 and ears.threshold <= 0.82
            clips = [
                ([0.84, 0.83, 0.82, 0.20, 0.15], 0.45, True),
                ([0.83, 0.82, 0.81, 0.20, 0.15], 0.35, True),
                ([0.20, 0.15, 0.10, 0.10, 0.10], 0.25, False),
                ([0.15, 0.10, 0.10, 0.10, 0.10], 0.12, False),
            ]
            for i, (probs, ratio, is_d) in enumerate(clips):
                rel_wav = f"media/audio/a{i}.wav"
                (cal_dir / rel_wav).write_bytes(f"fake-wav-{i}".encode("utf-8"))
                t_start = 1700001000.0 + i * 10
                wins = [{"ts": t_start + k + 1, "probability": p, "vote": None} for k, p in enumerate(probs)]
                a_exp.write(
                    t_start + 5,
                    {
                        "audio_class": "DISTRESS_CHIRPING" if is_d else "AMBIENT_NOISE",
                        "audio_valid": True,
                        "fan_blanked": False,
                        "chick_voice": ratio >= 0.20,
                        "cnn_available": True,
                        "cnn_probability": probs[-1],
                        "cnn_vote": False,
                        "cnn_corroborated": False,
                        "cnn_windows": wins,
                        "level_db": -36.0,
                        "peak_hz": 3200.0,
                        "distress_ratio": ratio,
                    },
                    latency_ms=12.0,
                    env={"available": True, "fan_on": False, "ambient_temp_c": 29.5, "pv_c": 33.2},
                    media=rel_wav,
                )

            # 3. Bundle with real tools/calibration_bundle.py
            calibration_bundle.build_bundle(cal_dir, bundle_dir)
            batch_path = bundle_dir / "batch.json"
            self.assertTrue(batch_path.is_file())
            batch_sha = hashlib.sha256(batch_path.read_bytes()).hexdigest()

            # 4. Run real calibration docs/pi.js + main operator.js in Node
            js_script = f"""
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
import {{ pathToFileURL }} from 'node:url';

const pi = await import(pathToFileURL({json.dumps(str(CAL_DOCS_DIR / 'pi.js'))}).href);
const require = createRequire(import.meta.url);
const op = require({json.dumps(str(REPO_ROOT / 'operator.js'))});

const rawBatch = JSON.parse(fs.readFileSync({json.dumps(str(batch_path))}, 'utf8'));
const parsed = pi.parseBatch(rawBatch, 1);
const labels = {{
  eyes: {{
    [parsed.vision[0].key]: {{ manualCount: 4, clumped: true, dispersed: false, boxes: {{ 0: true, 1: true, 2: true, 3: true, 4: false }} }},
    [parsed.vision[1].key]: {{ manualCount: 4, clumped: true, dispersed: false, boxes: {{ 0: true, 1: true, 2: true, 3: true, 4: false }} }},
    [parsed.vision[2].key]: {{ manualCount: 4, clumped: false, dispersed: false, boxes: {{ 0: true, 1: true, 2: true, 3: true, 4: false }} }},
    [parsed.vision[3].key]: {{ manualCount: 4, clumped: false, dispersed: true, boxes: {{ 0: true, 1: true, 2: true, 3: true, 4: false }} }},
  }},
  ears: {{
    [parsed.audio[0].key]: {{ chickVoice: true, distress: true, label: 'Distress' }},
    [parsed.audio[1].key]: {{ chickVoice: true, distress: true, label: 'Distress' }},
    [parsed.audio[2].key]: {{ chickVoice: false, distress: false, label: 'Not distress' }},
    [parsed.audio[3].key]: {{ chickVoice: false, distress: false, label: 'Not distress' }},
  }},
}};
const approved = await pi.approve(parsed, labels, {{ eyesBaseline: 0.40, voteK: 3, voteN: 5 }}, 'James', {json.dumps(batch_sha)});
const validated = op.validateRawV3Text(approved.json);
const opSha = await op.sha256Hex(validated.normalized);
if (opSha && opSha !== approved.sha256) throw new Error('SHA mismatch between calibration export and operator.js');
console.log(JSON.stringify({{ json: approved.json, sha256: approved.sha256 }}));
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", js_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Node roundtrip failed: {proc.stderr}")
            node_out = json.loads(proc.stdout)
            v3_json = node_out["json"]
            v3_sha = node_out["sha256"]

            # 5. Preview and apply via OperatorService with fake restarter writing acks in temp state
            def fake_restarter(services, timeout_s):
                cfg, sha, _ = cc.load_active(state_dir)
                beh = cc.get_behavior_settings(cfg)
                now_ts = time.time() + 0.05
                cc.write_worker_ack(
                    state_dir, "vision", config_sha256=sha, model_sha256=cfg["models"]["eyes_sha256"],
                    effective={
                        "counting_threshold": cfg["eyes"]["counting_threshold"],
                        "iou": cfg["eyes"]["iou"],
                        "lighting": dict(cfg["eyes"]["lighting"]),
                        "clumping_r_max": beh["clumping_r_max"],
                        "dispersion_r_min": beh["dispersion_r_min"],
                    },
                    ts=now_ts,
                )
                cc.write_worker_ack(
                    state_dir, "audio", config_sha256=sha, model_sha256=cfg["models"]["ears_sha256"],
                    effective={
                        "threshold": cfg["ears"]["threshold"],
                        "vote_k": cfg["ears"]["vote_k"],
                        "vote_n": cfg["ears"]["vote_n"],
                        "fan_blank_s": cfg["ears"]["fan_blank_s"],
                        "quiet_floor_db": cfg["ears"]["quiet_floor_db"],
                        "voice_ratio_min": beh["voice_ratio_min"],
                    },
                    ts=now_ts,
                )
                return True, "restarted"

            svc = operator_server.OperatorService(
                state_dir=state_dir,
                batch_path=batch_path,
                service_restarter=fake_restarter,
                ack_timeout_s=0.5,
                ack_poll_s=0.05,
            )
            prev = svc.validate_and_preview(v3_json)
            self.assertEqual(prev["sha256"], v3_sha)
            applied = svc.apply_config(raw_text=v3_json, by="James", expected_active_sha=base_sha, confirm=True)
            self.assertTrue(applied["verified"])

            # 6. Prove real runtime decision functions change behavior under calibrated v3 config
            active_cfg, active_sha, _ = cc.load_active(state_dir)
            self.assertEqual(active_sha, v3_sha)
            beh = cc.get_behavior_settings(active_cfg)

            # Count/box: score 0.42 is kept under baseline 0.40, filtered under calibrated 0.45
            self.assertEqual(active_cfg["eyes"]["counting_threshold"], 0.45)
            sample_scores = [0.90, 0.85, 0.80, 0.78, 0.42]
            self.assertEqual(sum(1 for s in sample_scores if s >= 0.40), 5)
            self.assertEqual(sum(1 for s in sample_scores if s >= active_cfg["eyes"]["counting_threshold"]), 4)

            # Chick voice: ratio 0.25 is True under default 0.20, False under calibrated 0.30
            self.assertEqual(beh["voice_ratio_min"], 0.30)
            self.assertTrue(th_audiod_core.classify_chick_voice(level_db=-36.0, peak_hz=3200.0, distress_ratio=0.25, voice_ratio_min=0.20))
            self.assertFalse(th_audiod_core.classify_chick_voice(level_db=-36.0, peak_hz=3200.0, distress_ratio=0.25, voice_ratio_min=beh["voice_ratio_min"]))

            # Distress threshold: 0.82 fails baseline 0.9059, passes calibrated <= 0.82
            self.assertLessEqual(active_cfg["ears"]["threshold"], 0.82)
            self.assertFalse(0.82 >= 0.9059)
            self.assertTrue(0.82 >= active_cfg["ears"]["threshold"])

            # Spatial classification works with calibrated thresholds and never alters thermal actuation
            sp_out = spatial_metrics.classify_spatial_state(
                clump_tight,
                clumping_r_max=beh["clumping_r_max"],
                dispersion_r_min=beh["dispersion_r_min"],
            )
            self.assertEqual(sp_out["state"], "clumped")

            # Zero camera/audio actuator authority invariant remains intact
            brain = th_brain.SupervisoryBrain()
            out_quiet = brain.evaluate_window(
                now=1000.0,
                baseline_c=32.0,
                candidate_state="COLD",
                supports={"vision": 0.9, "audio": 0.0},
                direction_votes={"vision": 1, "audio": 0},
                valid_modalities={"vision", "audio"},
                max_cell_frac=0.60,
                nh3_ppm=5.0,
                ambient_temp_c=29.0,
                audio_class="QUIET",
                brooding_day=1,
            )
            out_distress = brain.evaluate_window(
                now=1030.0,
                baseline_c=32.0,
                candidate_state="COLD",
                supports={"vision": 0.95, "audio": 0.95},
                direction_votes={"vision": 1, "audio": 1},
                valid_modalities={"vision", "audio"},
                max_cell_frac=0.70,
                nh3_ppm=5.0,
                ambient_temp_c=29.0,
                audio_class="DISTRESS_CHIRPING",
                brooding_day=1,
            )
            self.assertEqual(out_quiet["trim_c"], 0.0)
            self.assertEqual(out_distress["trim_c"], 0.0)
            self.assertEqual(out_quiet["target_setpoint_c"], 32.0)
            self.assertEqual(out_distress["target_setpoint_c"], 32.0)
            self.assertFalse(out_distress["fan_request"])

            # 7. BrainDaemon hot-reloads calibrated thresholds without restart, clears history on SHA change,
            #    suppresses mismatched vision config_sha256, and restores baseline on rollback
            from th_brain_daemon import BrainDaemon
            bd = BrainDaemon(lambda *_: None, approved_config_dir=state_dir)
            self.assertEqual(bd.clumping_r_max, beh["clumping_r_max"])
            self.assertEqual(bd.dispersion_r_min, beh["dispersion_r_min"])
            env_live = {
                "ts": 2000.0, "available": True, "fan_on": False,
                "day": 1, "baseline_c": 34.0, "pv_c": 32.0,
                "floor_c": {"A": 32.0, "B": 32.0, "C": 32.0, "D": 32.0},
                "ambient_temp_c": 27.0, "heater_allowed": True, "inhibit_reasons": [],
            }
            vis_norm = [[x - 50.0, (y - 40.0) * 50.0 / 40.0] for x, y in clump_tight]
            # Mismatched vision config_sha256 must suppress spatial classification
            ev_mismatch = bd.process_latest(
                {
                    "env": env_live,
                    "vision": {"ts": 2000.0, "available": True, "aruco_mapped": True, "count": len(vis_norm), "chicks": vis_norm, "config_sha256": base_sha},
                },
                now=2000.0,
            )
            self.assertEqual(ev_mismatch["rule"], "INSUFFICIENT_DATA")
            self.assertEqual(ev_mismatch["trim_c"], 0.0)
            # Matching SHA populates history
            ev_match = bd.process_latest(
                {
                    "env": env_live,
                    "vision": {"ts": 2005.0, "available": True, "aruco_mapped": True, "count": len(vis_norm), "chicks": vis_norm, "config_sha256": v3_sha},
                },
                now=2005.0,
            )
            self.assertGreater(len(bd.brain.history), 0)
            self.assertEqual(ev_match["trim_c"], 0.0)
            # Rollback restores baseline thresholds and clears history on next window
            rb = svc.rollback_config(by="James", expected_active_sha=v3_sha, confirm=True)
            self.assertTrue(rb["verified"])
            bd.process_latest(
                {
                    "env": dict(env_live, ts=2010.0),
                    "vision": {"ts": 2010.0, "available": True, "aruco_mapped": True, "count": len(vis_norm), "chicks": vis_norm, "config_sha256": v3_sha},
                },
                now=2010.0,
            )
            self.assertEqual(bd.clumping_r_max, 0.75)
            self.assertEqual(bd.dispersion_r_min, 1.15)
            self.assertEqual(len(bd.brain.history), 0)

    def test_worker_verification_rejects_expired_future_bool_malformed_and_lighting_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            base_path = root / "baseline.json"
            cfg, base_sha = cc.write_baseline(base_path, by="James")
            cc.activate(state_dir, base_path, by="James")

            svc = operator_server.OperatorService(state_dir=state_dir, ack_ttl_s=20.0)
            now_ts = time.time()

            def write_both(ts, vision_extra=None):
                beh = cc.get_behavior_settings(cfg)
                vis_eff = {
                    "counting_threshold": cfg["eyes"]["counting_threshold"],
                    "iou": cfg["eyes"]["iou"],
                    "lighting": dict(cfg["eyes"]["lighting"]),
                    "clumping_r_max": beh["clumping_r_max"],
                    "dispersion_r_min": beh["dispersion_r_min"],
                }
                if vision_extra:
                    vis_eff.update(vision_extra)
                cc.write_worker_ack(
                    state_dir, "vision", config_sha256=base_sha,
                    model_sha256=cfg["models"]["eyes_sha256"], effective=vis_eff, ts=ts,
                )
                cc.write_worker_ack(
                    state_dir, "audio", config_sha256=base_sha,
                    model_sha256=cfg["models"]["ears_sha256"],
                    effective={
                        "threshold": cfg["ears"]["threshold"],
                        "vote_k": cfg["ears"]["vote_k"],
                        "vote_n": cfg["ears"]["vote_n"],
                        "fan_blank_s": cfg["ears"]["fan_blank_s"],
                        "quiet_floor_db": cfg["ears"]["quiet_floor_db"],
                        "voice_ratio_min": beh["voice_ratio_min"],
                    },
                    ts=ts,
                )

            # Fresh valid heartbeat passes
            write_both(now_ts)
            ver_ok = svc._worker_verification(cfg, base_sha, now_ts=now_ts + 5.0)
            self.assertTrue(ver_ok["all_verified"])

            # Expired heartbeat (>20s old) fails closed
            ver_exp = svc._worker_verification(cfg, base_sha, now_ts=now_ts + 25.0)
            self.assertFalse(ver_exp["all_verified"])
            self.assertIn("expired", ver_exp["workers"]["vision"]["reason"])

            # Future timestamp (>1s skew) fails closed
            write_both(now_ts + 5.0)
            ver_fut = svc._worker_verification(cfg, base_sha, now_ts=now_ts)
            self.assertFalse(ver_fut["all_verified"])
            self.assertIn("future", ver_fut["workers"]["vision"]["reason"])

            # Boolean timestamps (valid JSON) fail closed with 'invalid'; NaN/Inf fail closed either at parser or check
            for bad_ts in (True, False, float("inf"), float("nan")):
                ack_path = cc.worker_ack_path(state_dir, "vision")
                write_both(now_ts)
                raw_ack = json.loads(ack_path.read_text(encoding="utf-8"))
                raw_ack["ts"] = bad_ts
                ack_path.write_text(json.dumps(raw_ack, allow_nan=True), encoding="utf-8")
                ver_bad = svc._worker_verification(cfg, base_sha, now_ts=now_ts)
                self.assertFalse(ver_bad["all_verified"])
                if isinstance(bad_ts, bool):
                    self.assertIn("invalid", ver_bad["workers"]["vision"]["reason"])
                else:
                    self.assertTrue(
                        "invalid" in ver_bad["workers"]["vision"]["reason"]
                        or "no runtime ack" in ver_bad["workers"]["vision"]["reason"]
                    )

            # Vision lighting mismatch and missing lighting key both fail closed
            bad_light = dict(cfg["eyes"]["lighting"])
            bad_light["min_mean_luma"] = 99.0
            write_both(now_ts, vision_extra={"lighting": bad_light})
            ver_light = svc._worker_verification(cfg, base_sha, now_ts=now_ts + 1.0)
            self.assertFalse(ver_light["all_verified"])
            self.assertIn("lighting", ver_light["workers"]["vision"]["reason"])

            ack_path = cc.worker_ack_path(state_dir, "vision")
            write_both(now_ts)
            raw_ack = json.loads(ack_path.read_text(encoding="utf-8"))
            raw_ack["effective"].pop("lighting", None)
            ack_path.write_text(json.dumps(raw_ack), encoding="utf-8")
            ver_nolight = svc._worker_verification(cfg, base_sha, now_ts=now_ts + 1.0)
            self.assertFalse(ver_nolight["all_verified"])
            self.assertIn("lighting", ver_nolight["workers"]["vision"]["reason"])

            # Malformed active.json activation metadata fails closed
            write_both(now_ts)
            (state_dir / "active.json").write_text('{"sha":"' + base_sha + '","activated_utc":"not-a-date"}', encoding="utf-8")
            ver_meta = svc._worker_verification(cfg, base_sha, now_ts=now_ts + 1.0)
            self.assertFalse(ver_meta["all_verified"])
            self.assertIn("malformed", ver_meta["workers"]["vision"]["reason"])

    def test_missing_batch_fails_closed_and_concurrent_apply_serializes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            base_path = root / "baseline.json"
            _, base_sha = cc.write_baseline(base_path, by="James")
            cc.activate(state_dir, base_path, by="James")
            cc.start_cycle(state_dir, 1, by="James")

            missing_batch = root / "missing_batch.json"
            v3_text = json.dumps(_sample_v3(base_sha, "b" * 64), indent=2) + "\n"

            svc_nobatch = operator_server.OperatorService(
                state_dir=state_dir,
                batch_path=missing_batch,
                ack_timeout_s=0.3,
                ack_poll_s=0.05,
            )
            prev = svc_nobatch.validate_and_preview(v3_text)
            self.assertFalse(prev["batch_verified"])
            with self.assertRaisesRegex(ValueError, "batch\\.json"):
                svc_nobatch.apply_config(raw_text=v3_text, by="James", expected_active_sha=base_sha, confirm=True)

            # Now create batch.json and verify two concurrent apply_config calls serialize cleanly
            missing_batch.write_bytes(b'{"schema":"thermohuddle.batch.v1"}\n')
            batch_sha = hashlib.sha256(missing_batch.read_bytes()).hexdigest()
            v3_ok = json.dumps(_sample_v3(base_sha, batch_sha), indent=2) + "\n"
            calls = {"n": 0}

            def slow_restarter(services, timeout_s):
                calls["n"] += 1
                time.sleep(0.08)
                cfg, sha, _ = cc.load_active(state_dir)
                beh = cc.get_behavior_settings(cfg)
                now_ts = time.time() + 0.05
                cc.write_worker_ack(
                    state_dir, "vision", config_sha256=sha, model_sha256=cfg["models"]["eyes_sha256"],
                    effective={
                        "counting_threshold": cfg["eyes"]["counting_threshold"],
                        "iou": cfg["eyes"]["iou"],
                        "lighting": dict(cfg["eyes"]["lighting"]),
                        "clumping_r_max": beh["clumping_r_max"],
                        "dispersion_r_min": beh["dispersion_r_min"],
                    },
                    ts=now_ts,
                )
                cc.write_worker_ack(
                    state_dir, "audio", config_sha256=sha, model_sha256=cfg["models"]["ears_sha256"],
                    effective={
                        "threshold": cfg["ears"]["threshold"],
                        "vote_k": cfg["ears"]["vote_k"],
                        "vote_n": cfg["ears"]["vote_n"],
                        "fan_blank_s": cfg["ears"]["fan_blank_s"],
                        "quiet_floor_db": cfg["ears"]["quiet_floor_db"],
                        "voice_ratio_min": beh["voice_ratio_min"],
                    },
                    ts=now_ts,
                )
                return True, "restarted"

            svc_ok = operator_server.OperatorService(
                state_dir=state_dir,
                batch_path=missing_batch,
                service_restarter=slow_restarter,
                ack_timeout_s=0.5,
                ack_poll_s=0.05,
            )
            results = []
            errors = []

            def worker():
                try:
                    results.append(
                        svc_ok.apply_config(raw_text=v3_ok, by="James", expected_active_sha=base_sha, confirm=True)
                    )
                except Exception as exc:
                    errors.append(str(exc))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["verified"])
            self.assertEqual(len(errors), 1)
            self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
