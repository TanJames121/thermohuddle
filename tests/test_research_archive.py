"""Offline end-to-end tests for ThermoHuddle Research Archive, Drive sync, Timelapses,
Retention Safety Gates, Cycle 1 Bundle ZIP, and Pi Operator Return Inbox integration.
"""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
PIPELINE_DIR = REPO_ROOT / "pipeline"
TOOLS_DIR = REPO_ROOT / "tools"
for _p in (PIPELINE_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import archive_drive as drv
import archive_telemetry as atel
import archive_video as vid
import calibration_config as cc
import operator_server
import archive_core as ra


def _make_jpeg_bytes(color=(120, 160, 90), size=(160, 120)) -> bytes:
    from PIL import Image  # type: ignore

    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_wav_bytes() -> bytes:
    # Minimal valid 44-byte WAV header + 160 bytes of silence
    import struct

    data = b"\x00" * 160
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        len(data),
    )
    return hdr + data


def _write_v2_record(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as f:
        f.write((json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8"))


def _sample_v3(parent_sha: str, batch_sha: str) -> dict:
    return {
        "schema": "thermohuddle.config.v3",
        "version": 3,
        "parent_sha256": parent_sha,
        "created_utc": "2027-01-25T12:00:00+00:00",
        "approved_by": "James",
        "approved_utc": "2027-01-25T12:05:00+00:00",
        "note": "Cycle 1 reviewed via Drive Return Inbox",
        "source": {
            "cycle": 1,
            "batch_sha256": batch_sha,
            "frames_labelled": 10,
            "audio_windows_labelled": 6,
        },
        "models": {
            "eyes_sha256": cc.EYES_ONNX_SHA,
            "ears_sha256": cc.EARS_ONNX_SHA,
        },
        "eyes": {
            "counting_threshold": 0.44,
            "iou": 0.50,
            "lighting": {
                "min_mean_luma": 18.0,
                "max_mean_luma": 238.0,
                "min_std_luma": 6.0,
                "max_dark_frac": 0.88,
                "max_bright_frac": 0.85,
            },
        },
        "ears": {
            "threshold": 0.89,
            "vote_k": 3,
            "vote_n": 5,
            "fan_blank_s": 600,
            "quiet_floor_db": -55.0,
        },
        "baseline": {
            "eyes_counting_threshold": 0.40,
            "ears_threshold": 0.9059,
            "vote": [3, 5],
        },
        "behavior": {
            "clumping_r_max": 0.78,
            "dispersion_r_min": 1.18,
            "voice_ratio_min": 0.22,
        },
    }


class TestRcloneArgvMock(unittest.TestCase):
    """Verify RcloneDriveBackend constructs safe argv arrays without shell=True or sync/move."""

    def test_rclone_immutable_and_lsjson_verification(self):
        calls = []
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.jpg"
            p.write_bytes(b"hello-thermohuddle")
            size, _sha, md5 = drv.file_digests(p)

            def fake_runner(cmd, **kwargs):
                calls.append(cmd)
                if "lsjson" in cmd:
                    out = json.dumps([{"Name": "sample.jpg", "Size": size, "IsDir": False, "Hashes": {"md5": md5}}])
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            backend = drv.RcloneDriveBackend("gdrive:ThermoHuddle", runner=fake_runner)
            backend.upload_immutable(p, "Study1/02_Experiments/C01_Calibration/D01/sample.jpg")
            entry = backend.verify_remote_file("Study1/02_Experiments/C01_Calibration/D01/sample.jpg", size, md5)
            self.assertEqual(entry.size, size)
            self.assertEqual(entry.md5, md5)
            self.assertIn("--immutable", calls[0])
            self.assertNotIn("sync", calls[0])
            self.assertNotIn("move", calls[0])
            self.assertIn("lsjson", calls[1])
            self.assertIn("--hash", calls[1])

    def test_rclone_quota_and_offline_error_codes(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.jpg"
            p.write_bytes(b"123")

            def quota_runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error 403: storageQuotaExceeded")

            b_q = drv.RcloneDriveBackend("gdrive:ThermoHuddle", runner=quota_runner)
            with self.assertRaises(drv.ArchiveTransportError) as ctx:
                b_q.upload_immutable(p, "S/a.jpg")
            self.assertEqual(ctx.exception.code, "quota_exceeded")

            def offline_runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="dial tcp: lookup www.googleapis.com: no such host")

            b_off = drv.RcloneDriveBackend("gdrive:ThermoHuddle", runner=offline_runner)
            with self.assertRaises(drv.ArchiveTransportError) as ctx2:
                b_off.upload_immutable(p, "S/a.jpg")
            self.assertEqual(ctx2.exception.code, "offline")


class TestResearchArchiveEndToEnd(unittest.TestCase):
    """Full offline 4x10 sparse-day rehearsal, failure modes, timelapses, bundle & operator inbox."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="th_arch_test_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.archive_dir = self.tmp / "th-archive"
        self.drive_dir = self.tmp / "fake-gdrive"
        self.second_dir = self.tmp / "second-usb"
        self.state_dir = self.tmp / "th-config"
        self.bundle_dir = self.tmp / "cycle1-bundle"
        self.cal_root = self.tmp / "th-cal"
        self.second_dir.mkdir(parents=True, exist_ok=True)

        # Initialize real baseline config in state_dir
        base_file = self.tmp / "baseline.json"
        cc.write_baseline(base_file, by="james")
        cc.activate(self.state_dir, base_file, by="james")
        cc.start_cycle(self.state_dir, 1, by="james")
        _cfg, self.base_sha, _lock = cc.load_active(self.state_dir)

        self.t0_c1 = datetime(2027, 1, 15, 0, 0, 0, tzinfo=timezone.utc)  # 2027-01-15 08:00:00 PHT
        self.t0_c2 = self.t0_c1 + timedelta(days=12)
        self.clock = self.t0_c1 + timedelta(days=14)  # All 10 days of C1 closed, C2 D1-D2 closed

        self.cfg = ra.default_config_template(study_id="TH_Test_Study")
        self.cfg["state_dir"] = str(self.state_dir)
        self.cfg["bundle_out_dir"] = str(self.bundle_dir)
        self.cfg["second_backup_root"] = str(self.second_dir)
        self.cfg["media_grace_s"] = 0.0
        self.cfg["timelapse"]["width"] = 320
        self.cfg["timelapse"]["height"] = 180
        self.cfg["timelapse"]["fps"] = 10
        self.cfg["cycles"]["1"] = {
            "enabled": True,
            "src_dir": str(self.cal_root / "cycle1"),
            "started_utc": self.t0_c1.isoformat(),
            "days": 10,
        }
        self.cfg["cycles"]["2"] = {
            "enabled": True,
            "src_dir": str(self.cal_root / "cycle2"),
            "started_utc": self.t0_c2.isoformat(),
            "days": 10,
        }

        self.backend = drv.LocalFakeDriveBackend(self.drive_dir)
        self.same_device = False  # Simulate distinct USB device by default in tests

        self._populate_sparse_cycle(1, self.t0_c1, days=(1, 2, 10), frames_per_day=3)
        self._populate_sparse_cycle(2, self.t0_c2, days=(1,), frames_per_day=2)

    def _populate_sparse_cycle(self, cycle: int, start_dt: datetime, days=(1,), frames_per_day=2):
        cdir = self.cal_root / f"cycle{cycle}"
        (cdir / "media" / "vision").mkdir(parents=True, exist_ok=True)
        (cdir / "media" / "audio").mkdir(parents=True, exist_ok=True)
        slog = atel.SensorTelemetryLogger(cdir, cycle=cycle)

        for d in days:
            day_base = start_dt + timedelta(days=d - 1, hours=1)
            for idx in range(frames_per_day):
                # Space photos by 180s to trigger gap detection (>120s)
                cap_dt = day_base + timedelta(seconds=idx * 180)
                stamp = cap_dt.strftime("%Y%m%dT%H%M%S_%fZ")
                v_rel = f"media/vision/{stamp}.jpg"
                (cdir / v_rel).write_bytes(_make_jpeg_bytes(color=(40 + d * 10, 90 + idx * 30, 120)))
                v_rec = {
                    "schema_version": 2,
                    "stream": "vision",
                    "cycle": cycle,
                    "experiment_day": d,
                    "config_sha256": self.base_sha,
                    "utc": cap_dt.isoformat(),
                    "prediction": {
                        "count": 12,
                        "distribution": "Normal",
                        "lighting_ok": True,
                        "lighting_reason": "ok",
                        "mapped": True,
                        "quality": {"luma_mean": 110.0, "blur_var": 85.0},
                        "media": v_rel,
                    },
                    "sensors": {"available": True, "fan_on": False, "pv_c": 32.4, "ambient_temp_c": 28.0},
                    "latency_ms": 42.0,
                }
                # Write older day 1 into rotated .1 to prove rotation-aware ingestion
                target_v = cdir / ("vision.jsonl.1" if (cycle == 1 and d == 1) else "vision.jsonl")
                _write_v2_record(target_v, v_rec)

                # Write matching sensor telemetry for idx == 0 only (so idx > 0 verifies 'Unavailable' fallback)
                if idx == 0:
                    slog.write_payload(
                        "thermohuddle/telemetry/env",
                        {
                            "ts": cap_dt.timestamp(),
                            "pv_c": 32.4,
                            "humidity_pct": 61.0,
                            "heater_allowed": True,
                            "duty_pct": 35.0,
                            "fan_on": False,
                        },
                    )

            a_dt = day_base + timedelta(seconds=60)
            a_stamp = a_dt.strftime("%Y%m%dT%H%M%S_%fZ")
            a_rel = f"media/audio/{a_stamp}.wav"
            (cdir / a_rel).write_bytes(_make_wav_bytes())
            a_rec = {
                "schema_version": 2,
                "stream": "audio",
                "cycle": cycle,
                "experiment_day": d,
                "config_sha256": self.base_sha,
                "utc": a_dt.isoformat(),
                "prediction": {
                    "audio_class": "chick",
                    "audio_valid": True,
                    "fan_blanked": False,
                    "level_db": -34.0,
                    "media": a_rel,
                },
                "sensors": {"available": True, "fan_on": False, "pv_c": 32.4, "ambient_temp_c": 28.0},
                "latency_ms": 18.0,
            }
            _write_v2_record(cdir / "audio.jsonl", a_rec)

    def _make_archive(self) -> ra.ResearchArchive:
        return ra.ResearchArchive(
            self.archive_dir,
            config=self.cfg,
            backend=self.backend,
            now_fn=lambda: self.clock,
            same_device_fn=lambda a, b: self.same_device,
        )

    def test_full_pipeline_timelapses_bundle_retention_and_inbox(self):
        arch = self._make_archive()
        arch.ensure_remote_structure()
        res = arch.run_tick(execute_delete=False)

        # 1. Verify ingestion, sealed chunks, and Drive sync
        self.assertGreater(res["synced"]["verified"], 0)
        self.assertEqual(res["synced"]["failed"], 0)

        # 2. Verify Drive hierarchy labels & CSV inventories
        inv_dir = self.drive_dir / "TH_Test_Study" / "00_Inventory"
        for name in ("Master_Inventory.csv", "Backup_Verification.csv", "Missing_Data_Report.csv", "Experiment_Summary.csv"):
            self.assertTrue((inv_dir / name).is_file(), f"Missing uploaded inventory {name}")

        with (self.archive_dir / "reports" / "Missing_Data_Report.csv").open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertTrue(any(r["Cycle"] == "C01" and r["Day"] == "D01" and r["Status"] == "Incomplete_With_Gaps" for r in rows))

        # 3. Verify genuine FFmpeg daily, full-cycle, and condensed timelapses (if ffmpeg available)
        if vid.find_ffmpeg():
            self.assertEqual(res["timelapses"]["daily_built"], 4)  # C1 D1,D2,D10 + C2 D1
            self.assertEqual(res["timelapses"]["cycle_built"], 1)  # C1 closed
            self.assertEqual(res["timelapses"]["defense_built"], 1)
            c1_mp4 = self.archive_dir / "timelapses" / "Complete_Cycles" / "TH_C01_COMPLETE_TIMELAPSE.mp4"
            self.assertEqual(vid.count_video_frames(c1_mp4), 9)  # 3 days x 3 frames
            def_mp4 = self.archive_dir / "timelapses" / "Thesis_Defense" / "TH_ALL_CYCLES_CONDENSED_5X.mp4"
            # 11 total frames (9 from C1 + 2 from C2), stride 5 => indices 0, 5, 10 => 3 frames
            self.assertEqual(vid.count_video_frames(def_mp4), 3)

        # 4. Verify idempotence on second tick (zero duplicate uploads or re-encodes)
        res2 = arch.run_tick(execute_delete=False)
        self.assertEqual(res2["timelapses"]["daily_built"], 0)
        self.assertEqual(res2["timelapses"]["cycle_built"], 0)

        # 5. Build immutable Cycle 1 review bundle + ZIP
        b_res = arch.build_cycle1_bundle()
        batch_sha = b_res["batch_sha256"]
        zip_path = Path(b_res["zip_path"])
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("batch.json", names)
            self.assertTrue(any(n.startswith("media/vision/") for n in names))
            self.assertTrue(any(n.startswith("media/audio/") for n in names))
        arch.run_tick(execute_delete=False)
        self.assertTrue(
            (self.drive_dir / "TH_Test_Study" / "03_Calibration" / "01_Review_Bundle" / "Cycle_01" / "TH_C01_Review_Bundle.zip").is_file()
        )

        # 6. Retention safety gates:
        # 6a. Even with cleanup_enabled=True, C1 must stay protected until explicit release-c1
        self.cfg["cleanup_enabled"] = True
        arch = self._make_archive()
        # Copy verified Drive tree into independent second backup
        shutil.copytree(self.drive_dir / "TH_Test_Study", self.second_dir / "TH_Test_Study", dirs_exist_ok=True)
        ret_blocked = arch.run_retention(execute_delete=True)
        self.assertEqual(ret_blocked["deleted"], 0)
        self.assertGreater(ret_blocked["reasons"].get("cycle1_bundle_or_review_unreleased", 0), 0)

        # 6b. Same-device second backup must be refused
        arch.release_cycle1_for_cleanup(batch_sha256=batch_sha, by="james")
        self.same_device = True
        ret_same_dev = arch.run_retention(execute_delete=True)
        self.assertEqual(ret_same_dev["deleted"], 0)
        self.assertGreater(ret_same_dev["reasons"].get("second_backup_same_device", 0), 0)

        # 6c. Distinct-device second backup + release + >72h + complete timelapse => deletes only eligible originals, never batch.json
        self.same_device = False
        ret_ok = arch.run_retention(execute_delete=True)
        self.assertGreater(ret_ok["deleted"], 0)
        self.assertTrue((self.bundle_dir / "batch.json").is_file())

        # 7. Return Inbox staging + Operator Server preview endpoint (never auto-applies)
        v3_obj = _sample_v3(self.base_sha, batch_sha)
        inbox_remote_dir = self.drive_dir / "TH_Test_Study" / "03_Calibration" / "02_Return_Inbox"
        inbox_remote_dir.mkdir(parents=True, exist_ok=True)
        (inbox_remote_dir / "cycle1_approved_v3.json").write_text(json.dumps(v3_obj, indent=2) + "\n", encoding="utf-8")

        inbox_res = arch.poll_return_inbox()
        self.assertEqual(inbox_res["status"], "staged")
        staged_sha = inbox_res["sha256"]
        arch.write_status_snapshot()

        # Boot local OperatorService pointing at archive_dir and verify HTTP /api/operator/status + /api/operator/inbox/preview
        svc = operator_server.OperatorService(
            state_dir=self.state_dir,
            batch_path=self.bundle_dir / "batch.json",
            archive_dir=self.archive_dir,
        )
        server = operator_server.create_server(svc, port=0)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/operator/status", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            st = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(st["archive"]["available"])
            self.assertEqual(st["archive"]["inbox"]["status"], "staged")
            self.assertEqual(st["archive"]["inbox"]["sha256"], staged_sha)

            # Preview via inbox endpoint
            body = json.dumps({"expected_sha256": staged_sha})
            conn.request(
                "POST",
                "/api/operator/inbox/preview",
                body=body,
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "X-Operator-Token": st["csrf_token"],
                },
            )
            resp2 = conn.getresponse()
            prev = json.loads(resp2.read().decode("utf-8"))
            self.assertEqual(resp2.status, 200)
            self.assertTrue(prev["valid"])
            self.assertTrue(prev["batch_verified"])
            self.assertIn("raw_json", prev)

            # Active config must remain untouched (zero auto-apply)
            _cur_cfg, cur_sha, _cur_lock = cc.load_active(self.state_dir)
            self.assertEqual(cur_sha, self.base_sha)

            # Stale expected_sha256 must be rejected
            conn.request(
                "POST",
                "/api/operator/inbox/preview",
                body=json.dumps({"expected_sha256": "0" * 64}),
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "X-Operator-Token": st["csrf_token"],
                },
            )
            resp3 = conn.getresponse()
            resp3.read()
            self.assertEqual(resp3.status, 400)
        finally:
            server.shutdown()
            server.server_close()

    def test_failure_modes_offline_corrupt_duplicate_quota_and_ambiguous_inbox(self):
        arch = self._make_archive()
        arch.ingest_cycle(1)

        # 1. Offline network queues without failing ingestion or deleting originals
        self.backend.offline = True
        sync_off = arch.sync_pending()
        self.assertEqual(sync_off["stopped_reason"], "offline")
        self.assertGreater(sync_off["failed"], 0)

        # 2. Online + corrupted upload must fail MD5 verification
        self.backend.offline = False
        self.backend.corrupt_next_upload = True
        sync_corrupt = arch.sync_pending(max_items=1)
        self.assertEqual(sync_corrupt["verified"], 0)
        self.assertEqual(sync_corrupt["failed"], 1)

        # 3. Duplicate remote detection must fail verification
        rel_sample = None
        with arch._connect() as conn:
            row = conn.execute("SELECT archive_rel FROM archive_items WHERE status='queued' LIMIT 1").fetchone()
            rel_sample = row["archive_rel"]
        self.backend.duplicate_paths.add(rel_sample)
        sync_dup = arch.sync_pending(max_items=20)
        self.assertGreater(sync_dup["failed"], 0)
        self.backend.duplicate_paths.clear()

        # 4. Quota exceeded halts uploads and records alert
        self.backend.quota_bytes = 10
        sync_q = arch.sync_pending(max_items=5)
        self.assertEqual(sync_q["stopped_reason"], "quota_exceeded")
        self.backend.quota_bytes = None

        # 5. Ambiguous Return Inbox (2 JSON files) must be rejected
        inbox_dir = self.drive_dir / "TH_Test_Study" / "03_Calibration" / "02_Return_Inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        (inbox_dir / "a.json").write_text("{}", encoding="utf-8")
        (inbox_dir / "b.json").write_text("{}", encoding="utf-8")
        res_amb = arch.poll_return_inbox()
        self.assertEqual(res_amb["status"], "ambiguous")


if __name__ == "__main__":
    unittest.main()
