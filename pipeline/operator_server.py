"""Loopback-only local operator server for ThermoHuddle (pure stdlib).

Serves the allowlisted static dashboard assets AND provides a strict,
CSRF-protected local operator API on 127.0.0.1 for:
  - Strict thermohuddle.config.v3 preview, provenance check, activation & rollback
  - Verified runtime worker acknowledgement checking (th-visiond + th-audiod only)
  - Manual cohort Day 1 start & confirmed reset

Never exposes arbitrary files, shell commands, actuator controls, or CORS.
"""
import argparse
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

import calibration_config as cc
import cohort as cohort_mod
import archive_core as ra

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORT = 8422
DEFAULT_BATCH_PATH = Path.home() / "th-cal" / "cycle1-bundle" / "batch.json"
MAX_BODY_BYTES = 256 * 1024
INFERENCE_SERVICES = ("th-visiond.service", "th-audiod.service")

STATIC_ALLOWLIST = {
    "index.html",
    "brooder.css",
    "pilot.js",
    "cloud-feed.js",
    "operator.js",
    "p5.min.js",
    "brooder-scene.js",
    "vendor/three/three.module.min.js",
    "vendor/three/three.core.min.js",
    "mqtt.min.js",
    "manifest.json",
    "sw.js",
    "icon-192.png",
    "icon-512.png",
    "icon-maskable-512.png",
    "favicon-32.png",
}


def default_service_restarter(services: Tuple[str, ...], timeout_s: float = 20.0) -> Tuple[bool, str]:
    """Restart only the fixed user inference services via argument array (no shell)."""
    if tuple(services) != INFERENCE_SERVICES:
        return False, "refused to restart non-inference services"
    cmd = ["systemctl", "--user", "restart", *INFERENCE_SERVICES]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"service restart failed: {exc}"
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, f"systemctl restart failed: {msg[:240]}"
    return True, "restarted"


def _effective_matches_config(worker: str, ack: dict, cfg: dict, expected_sha: str) -> Tuple[bool, str]:
    if not isinstance(ack, dict):
        return False, f"{worker} ack missing"
    if ack.get("config_sha256") != expected_sha:
        return False, f"{worker} config_sha256 mismatch ({ack.get('config_sha256')} != {expected_sha})"
    eff = ack.get("effective")
    if not isinstance(eff, dict):
        return False, f"{worker} effective settings missing"
    beh = cc.get_behavior_settings(cfg)
    if worker == "vision":
        if ack.get("model_sha256") != cfg["models"]["eyes_sha256"]:
            return False, "vision model_sha256 mismatch"
        if eff.get("counting_threshold") != cfg["eyes"]["counting_threshold"]:
            return False, "vision counting_threshold mismatch"
        if eff.get("iou") != cfg["eyes"]["iou"]:
            return False, "vision iou mismatch"
        if eff.get("clumping_r_max") != beh["clumping_r_max"]:
            return False, "vision clumping_r_max mismatch"
        if eff.get("dispersion_r_min") != beh["dispersion_r_min"]:
            return False, "vision dispersion_r_min mismatch"
        if eff.get("lighting") != cfg["eyes"]["lighting"]:
            return False, "vision lighting mismatch"
        return True, "ok"
    if worker == "audio":
        if ack.get("model_sha256") != cfg["models"]["ears_sha256"]:
            return False, "audio model_sha256 mismatch"
        if eff.get("threshold") != cfg["ears"]["threshold"]:
            return False, "audio threshold mismatch"
        if eff.get("vote_k") != cfg["ears"]["vote_k"] or eff.get("vote_n") != cfg["ears"]["vote_n"]:
            return False, "audio vote window mismatch"
        if eff.get("fan_blank_s") != cfg["ears"]["fan_blank_s"]:
            return False, "audio fan_blank_s mismatch"
        if eff.get("quiet_floor_db") != cfg["ears"]["quiet_floor_db"]:
            return False, "audio quiet_floor_db mismatch"
        if eff.get("voice_ratio_min") != beh["voice_ratio_min"]:
            return False, "audio voice_ratio_min mismatch"
        return True, "ok"
    return False, f"unknown worker {worker}"


def _build_diff(current_cfg: Optional[dict], candidate_cfg: dict) -> list:
    if current_cfg is None:
        return []
    cur_beh = cc.get_behavior_settings(current_cfg)
    new_beh = cc.get_behavior_settings(candidate_cfg)
    pairs = [
        ("eyes.counting_threshold", current_cfg["eyes"]["counting_threshold"], candidate_cfg["eyes"]["counting_threshold"]),
        ("eyes.iou", current_cfg["eyes"]["iou"], candidate_cfg["eyes"]["iou"]),
        ("behavior.clumping_r_max", cur_beh["clumping_r_max"], new_beh["clumping_r_max"]),
        ("behavior.dispersion_r_min", cur_beh["dispersion_r_min"], new_beh["dispersion_r_min"]),
        ("behavior.voice_ratio_min", cur_beh["voice_ratio_min"], new_beh["voice_ratio_min"]),
        ("ears.threshold", current_cfg["ears"]["threshold"], candidate_cfg["ears"]["threshold"]),
        ("ears.vote_k", current_cfg["ears"]["vote_k"], candidate_cfg["ears"]["vote_k"]),
        ("ears.vote_n", current_cfg["ears"]["vote_n"], candidate_cfg["ears"]["vote_n"]),
        ("ears.fan_blank_s", current_cfg["ears"]["fan_blank_s"], candidate_cfg["ears"]["fan_blank_s"]),
        ("ears.quiet_floor_db", current_cfg["ears"]["quiet_floor_db"], candidate_cfg["ears"]["quiet_floor_db"]),
    ]
    return [
        {"field": name, "before": old, "after": new, "changed": old != new}
        for name, old, new in pairs
    ]


class OperatorService:
    """Stateful local operator logic shared by HTTP handlers and automated tests."""

    def __init__(
        self,
        *,
        state_dir: Path | str = cc.DEFAULT_STATE_DIR,
        batch_path: Optional[Path | str] = DEFAULT_BATCH_PATH,
        archive_dir: Path | str = ra.DEFAULT_ARCHIVE_DIR,
        service_restarter: Callable[[Tuple[str, ...], float], Tuple[bool, str]] = default_service_restarter,
        ack_timeout_s: float = 15.0,
        ack_poll_s: float = 0.25,
        ack_ttl_s: float = 20.0,
        static_root: Path = REPO_ROOT,
    ):
        self.state_dir = Path(state_dir).expanduser()
        self.batch_path = Path(batch_path).expanduser() if batch_path is not None else None
        self.archive_dir = Path(archive_dir).expanduser()
        self.service_restarter = service_restarter
        self.ack_timeout_s = float(ack_timeout_s)
        self.ack_poll_s = float(ack_poll_s)
        self.ack_ttl_s = float(ack_ttl_s)
        self.static_root = Path(static_root)
        self.csrf_token = secrets.token_urlsafe(32)
        self._mutation_lock = threading.Lock()

    def _expected_batch_sha(self) -> Optional[str]:
        if self.batch_path is not None and self.batch_path.is_file():
            return hashlib.sha256(self.batch_path.read_bytes()).hexdigest()
        return None

    def _safe_load_active(self) -> Tuple[Optional[dict], Optional[str], dict, Optional[str]]:
        try:
            cfg, sha, lock = cc.load_active(self.state_dir)
            return cfg, sha, lock, None
        except (ValueError, OSError) as exc:
            lock = {"cycle": None, "frozen_sha": None}
            try:
                lock = cc._read_lock(self.state_dir)
            except Exception:
                pass
            return None, None, lock, str(exc)

    def _worker_verification(
        self,
        cfg: Optional[dict],
        active_sha: Optional[str],
        min_ts: Optional[float] = None,
        now_ts: Optional[float] = None,
    ) -> dict:
        out = {}
        all_ok = bool(cfg is not None and active_sha is not None)
        now = time.time() if now_ts is None else float(now_ts)
        eff_min_ts = min_ts
        meta_invalid_reason = None
        if eff_min_ts is None and active_sha is not None:
            try:
                meta = cc._read_active_meta(self.state_dir)
                act_utc = meta.get("activated_utc") if isinstance(meta, dict) else None
                if not isinstance(act_utc, str) or not act_utc.strip():
                    meta_invalid_reason = "missing active activation timestamp"
                else:
                    from datetime import datetime
                    parsed_ts = datetime.fromisoformat(act_utc).timestamp()
                    if not math.isfinite(parsed_ts):
                        meta_invalid_reason = "invalid active activation timestamp"
                    else:
                        eff_min_ts = parsed_ts - 1.0
            except Exception:
                meta_invalid_reason = "malformed active activation metadata"
        for worker in ("vision", "audio"):
            ack = cc.read_worker_ack(self.state_dir, worker)
            if ack is None:
                out[worker] = {"verified": False, "reason": "no runtime ack yet", "ack": None}
                all_ok = False
                continue
            if meta_invalid_reason is not None:
                out[worker] = {"verified": False, "reason": meta_invalid_reason, "ack": ack}
                all_ok = False
                continue
            ts = ack.get("ts")
            if isinstance(ts, bool) or type(ts) not in (int, float) or not math.isfinite(float(ts)):
                out[worker] = {"verified": False, "reason": "invalid runtime ack timestamp", "ack": ack}
                all_ok = False
                continue
            ts_f = float(ts)
            if ts_f > now + 1.0:
                out[worker] = {"verified": False, "reason": "future runtime ack timestamp", "ack": ack}
                all_ok = False
                continue
            if eff_min_ts is not None and ts_f < float(eff_min_ts):
                out[worker] = {"verified": False, "reason": "stale runtime ack from before activation/restart", "ack": ack}
                all_ok = False
                continue
            if self.ack_ttl_s > 0 and (now - ts_f) > self.ack_ttl_s:
                out[worker] = {"verified": False, "reason": f"expired runtime ack heartbeat (> {int(self.ack_ttl_s)}s old)", "ack": ack}
                all_ok = False
                continue
            if cfg is None or active_sha is None:
                out[worker] = {"verified": False, "reason": "no active config", "ack": ack}
                all_ok = False
                continue
            ok, reason = _effective_matches_config(worker, ack, cfg, active_sha)
            out[worker] = {"verified": ok, "reason": reason, "ack": ack}
            if not ok:
                all_ok = False
        return {"all_verified": all_ok, "workers": out}

    def _wait_for_workers(self, cfg: dict, expected_sha: str, min_ts: float) -> dict:
        deadline = time.monotonic() + max(0.0, self.ack_timeout_s)
        while True:
            ver = self._worker_verification(cfg, expected_sha, min_ts=min_ts)
            if ver["all_verified"]:
                return ver
            if time.monotonic() >= deadline:
                return ver
            time.sleep(min(self.ack_poll_s, max(0.01, deadline - time.monotonic())))

    def get_status(self) -> dict:
        cfg, sha, lock, active_err = self._safe_load_active()
        ver = self._worker_verification(cfg, sha)
        cohort_info = cohort_mod.evaluate_cohort(self.state_dir)
        hist = cc.read_history(self.state_dir)[-10:] if self.state_dir.exists() else []
        return {
            "mode": "local_operator",
            "csrf_token": self.csrf_token,
            "state_dir": str(self.state_dir),
            "active_sha": sha,
            "active_error": active_err,
            "active_config": cfg,
            "active_behavior": cc.get_behavior_settings(cfg) if cfg else None,
            "lock": lock,
            "frozen": bool(lock.get("cycle") is not None and lock.get("cycle") >= 2),
            "batch_sha256": self._expected_batch_sha(),
            "runtime_verification": ver,
            "cohort": cohort_info,
            "archive": ra.read_safe_status(self.archive_dir),
            "history_tail": hist,
        }

    def preview_from_inbox(self, *, expected_sha256: str) -> dict:
        raw_text, pointer = ra.load_staged_inbox_raw(self.archive_dir, expected_sha256=expected_sha256)
        preview = self.validate_and_preview(raw_text)
        if not preview.get("batch_verified"):
            raise ValueError(
                f"cannot preview Drive inbox config without local Cycle 1 batch.json provenance ({self.batch_path})"
            )
        return {
            **preview,
            "raw_json": raw_text,
            "inbox": {
                "remote_name": pointer.get("remote_name"),
                "staged_utc": pointer.get("staged_utc"),
                "sha256": expected_sha256,
            },
        }

    def validate_and_preview(self, raw_text: str) -> dict:
        raw_bytes = cc.normalize_config_text(raw_text)
        obj = cc.loads_strict_json(raw_bytes)
        cc.validate_reviewed_v3(obj)
        sha = hashlib.sha256(raw_bytes).hexdigest()

        cfg, active_sha, lock, active_err = self._safe_load_active()
        if active_err is not None or cfg is None or active_sha is None:
            raise ValueError(f"cannot import before baseline is active: {active_err or 'missing active config'}")
        if lock.get("cycle") is not None and lock["cycle"] >= 2:
            raise ValueError(f"config is frozen for Cycle {lock['cycle']} (sha {lock['frozen_sha']})")
        if sha == active_sha:
            raise ValueError("this calibration config is already active")
        if obj["parent_sha256"] != active_sha:
            raise ValueError(
                f"parent_sha256 mismatch: config expects {obj['parent_sha256'][:12]}, "
                f"but active baseline on Pi is {active_sha[:12]}"
            )
        expected_batch = self._expected_batch_sha()
        if expected_batch is not None and obj["source"]["batch_sha256"] != expected_batch:
            raise ValueError(
                f"source.batch_sha256 mismatch: config has {obj['source']['batch_sha256'][:12]}, "
                f"but local Cycle 1 bundle is {expected_batch[:12]}"
            )
        return {
            "valid": True,
            "sha256": sha,
            "active_sha": active_sha,
            "batch_verified": expected_batch is not None,
            "config": obj,
            "diff": _build_diff(cfg, obj),
        }

    def apply_config(self, *, raw_text: str, by: str, expected_active_sha: str, confirm: bool) -> dict:
        with self._mutation_lock:
            return self._apply_config_locked(
                raw_text=raw_text,
                by=by,
                expected_active_sha=expected_active_sha,
                confirm=confirm,
            )

    def _apply_config_locked(self, *, raw_text: str, by: str, expected_active_sha: str, confirm: bool) -> dict:
        if confirm is not True:
            raise ValueError("explicit confirmation (confirm: true) is required")
        actor = cc._check_nonempty_str(by, "by")
        preview = self.validate_and_preview(raw_text)
        if not preview.get("batch_verified"):
            raise ValueError(
                f"cannot apply without local Cycle 1 batch.json provenance verification ({self.batch_path})"
            )
        if expected_active_sha != preview["active_sha"]:
            raise ValueError("active config changed concurrently; reload status and preview again")

        raw_bytes = cc.normalize_config_text(raw_text)
        staging_dir = self.state_dir / "staging"
        staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, staged_path = tempfile.mkstemp(prefix="import-", suffix=".json", dir=str(staging_dir))
        try:
            with open(fd, "wb") as f:
                f.write(raw_bytes)
                f.flush()
            new_sha = cc.activate(self.state_dir, Path(staged_path), by=actor)
        finally:
            try:
                Path(staged_path).unlink(missing_ok=True)
            except OSError:
                pass

        restart_ts = time.time()
        ok, msg = self.service_restarter(INFERENCE_SERVICES, 20.0)
        new_cfg, _, _ = cc.load_active(self.state_dir)
        ver = self._wait_for_workers(new_cfg, new_sha, min_ts=restart_ts) if ok else {
            "all_verified": False,
            "workers": {w: {"verified": False, "reason": msg, "ack": None} for w in ("vision", "audio")},
        }
        if ok and ver["all_verified"]:
            return {
                "applied": True,
                "verified": True,
                "sha256": new_sha,
                "previous_sha": preview["active_sha"],
                "runtime_verification": ver,
            }

        # Automatic rollback on restart failure or worker verification mismatch
        rollback_ok = False
        rollback_detail = ""
        rollback_ver = None
        try:
            restored_sha = cc.rollback(self.state_dir, by=f"{actor} (auto-rollback)")
            rb_ts = time.time()
            rb_restart_ok, rb_msg = self.service_restarter(INFERENCE_SERVICES, 20.0)
            old_cfg, _, _ = cc.load_active(self.state_dir)
            rollback_ver = self._wait_for_workers(old_cfg, restored_sha, min_ts=rb_ts) if rb_restart_ok else None
            rollback_ok = bool(rb_restart_ok and rollback_ver and rollback_ver["all_verified"])
            rollback_detail = "restored and verified" if rollback_ok else f"disk rolled back to {restored_sha[:12]}, worker verify failed: {rb_msg}"
        except Exception as exc:
            rollback_detail = f"rollback failed: {exc}"

        return {
            "applied": False,
            "verified": False,
            "attempted_sha": new_sha,
            "error": msg if not ok else "workers did not confirm new config SHA and effective settings",
            "runtime_verification": ver,
            "rollback_ok": rollback_ok,
            "rollback_detail": rollback_detail,
            "rollback_verification": rollback_ver,
        }

    def rollback_config(self, *, by: str, expected_active_sha: str, confirm: bool) -> dict:
        with self._mutation_lock:
            return self._rollback_config_locked(
                by=by,
                expected_active_sha=expected_active_sha,
                confirm=confirm,
            )

    def _rollback_config_locked(self, *, by: str, expected_active_sha: str, confirm: bool) -> dict:
        if confirm is not True:
            raise ValueError("explicit confirmation (confirm: true) is required")
        actor = cc._check_nonempty_str(by, "by")
        _, active_sha, _, active_err = self._safe_load_active()
        if active_err is not None or active_sha is None:
            raise ValueError(f"no active config to roll back: {active_err}")
        if expected_active_sha != active_sha:
            raise ValueError("active config changed concurrently; reload status before rollback")
        restored_sha = cc.rollback(self.state_dir, by=actor)
        restart_ts = time.time()
        ok, msg = self.service_restarter(INFERENCE_SERVICES, 20.0)
        restored_cfg, _, _ = cc.load_active(self.state_dir)
        ver = self._wait_for_workers(restored_cfg, restored_sha, min_ts=restart_ts) if ok else {
            "all_verified": False,
            "workers": {w: {"verified": False, "reason": msg, "ack": None} for w in ("vision", "audio")},
        }
        return {
            "rolled_back": True,
            "verified": bool(ok and ver["all_verified"]),
            "sha256": restored_sha,
            "previous_sha": active_sha,
            "restart_message": msg,
            "runtime_verification": ver,
        }

    def start_cohort(self, *, by: str, note: str, confirm: bool) -> dict:
        if confirm is not True:
            raise ValueError("explicit confirmation (confirm: true) is required")
        rec = cohort_mod.start_cohort(self.state_dir, by=by, note=note)
        return {"started": True, "record": rec, "cohort": cohort_mod.evaluate_cohort(self.state_dir)}

    def reset_cohort(self, *, by: str, expected_started_utc: str, note: str, confirm: bool) -> dict:
        if confirm is not True:
            raise ValueError("explicit confirmation (confirm: true) is required")
        rec = cohort_mod.reset_cohort(
            self.state_dir,
            by=by,
            expected_started_utc=expected_started_utc,
            note=note,
        )
        return {"reset": True, "record": rec, "cohort": cohort_mod.evaluate_cohort(self.state_dir)}


def make_handler(service: OperatorService, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    class OperatorHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, status: int, payload: dict):
            body = (json.dumps(payload, allow_nan=False) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid Host header"})
                return False
            return True

        def _check_post_security(self) -> bool:
            if not self._check_host():
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin not in allowed_origins:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid or missing Origin header"})
                return False
            token = self.headers.get("X-Operator-Token") or ""
            if not secrets.compare_digest(token, service.csrf_token):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid or missing operator CSRF token"})
                return False
            return True

        def _read_json_body(self) -> Optional[dict]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return None
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body size out of bounds"})
                return None
            raw = self.rfile.read(length)
            try:
                data = cc.loads_strict_json(raw)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return None
            if not isinstance(data, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"})
                return None
            return data

        def do_GET(self):
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/operator/status":
                self._send_json(HTTPStatus.OK, service.get_status())
                return
            if path.startswith("/api/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown operator endpoint"})
                return
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            if rel not in STATIC_ALLOWLIST:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "file not in static allowlist"})
                return
            target = (service.static_root / rel).resolve()
            if not target.is_file() or service.static_root.resolve() not in target.parents:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "asset not found"})
                return
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if not self._check_post_security():
                return
            parsed = urlparse(self.path)
            body = self._read_json_body()
            if body is None:
                return
            try:
                if parsed.path == "/api/operator/preview":
                    res = service.validate_and_preview(body.get("raw_json", ""))
                    self._send_json(HTTPStatus.OK, res)
                elif parsed.path == "/api/operator/inbox/preview":
                    res = service.preview_from_inbox(expected_sha256=body.get("expected_sha256", ""))
                    self._send_json(HTTPStatus.OK, res)
                elif parsed.path == "/api/operator/apply":
                    res = service.apply_config(
                        raw_text=body.get("raw_json", ""),
                        by=body.get("by", ""),
                        expected_active_sha=body.get("expected_active_sha", ""),
                        confirm=body.get("confirm") is True,
                    )
                    code = HTTPStatus.OK if res.get("verified") else HTTPStatus.CONFLICT
                    self._send_json(code, res)
                elif parsed.path == "/api/operator/rollback":
                    res = service.rollback_config(
                        by=body.get("by", ""),
                        expected_active_sha=body.get("expected_active_sha", ""),
                        confirm=body.get("confirm") is True,
                    )
                    code = HTTPStatus.OK if res.get("verified") else HTTPStatus.CONFLICT
                    self._send_json(code, res)
                elif parsed.path == "/api/operator/cohort/start":
                    res = service.start_cohort(
                        by=body.get("by", ""),
                        note=body.get("note", ""),
                        confirm=body.get("confirm") is True,
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif parsed.path == "/api/operator/cohort/reset":
                    res = service.reset_cohort(
                        by=body.get("by", ""),
                        expected_started_utc=body.get("expected_started_utc", ""),
                        note=body.get("note", ""),
                        confirm=body.get("confirm") is True,
                    )
                    self._send_json(HTTPStatus.OK, res)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown operator endpoint"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except OSError as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return OperatorHandler


def create_server(service: OperatorService, *, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    handler = make_handler(service, port)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    if actual_port != port:
        server.RequestHandlerClass = make_handler(service, actual_port)
    return server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--state-dir", type=Path, default=cc.DEFAULT_STATE_DIR)
    parser.add_argument("--batch-path", type=Path, default=DEFAULT_BATCH_PATH)
    parser.add_argument(
        "--archive-dir",
        type=Path,
        default=Path(os.environ.get("THERMOHUDDLE_ARCHIVE_DIR") or ra.DEFAULT_ARCHIVE_DIR),
    )
    args = parser.parse_args(argv)
    service = OperatorService(
        state_dir=args.state_dir,
        batch_path=args.batch_path,
        archive_dir=args.archive_dir,
    )
    server = create_server(service, port=args.port)
    print(f"ThermoHuddle local operator server listening on http://127.0.0.1:{args.port}/index.html", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
