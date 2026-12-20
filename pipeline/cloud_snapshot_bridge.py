#!/usr/bin/env python3
"""Publish allowlisted camera/mic JSON only; credentials stay in runtime env."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import time
import urllib.error
import urllib.request


def number(value, low, high):
    return (type(value) in (int, float) and low <= value <= high
            and math.isfinite(value))


AUDIO_CLASSES = ("Healthy", "Noise", "Unhealthy")
ASSESSMENT_STATES = ("UNKNOWN", "CROWDING", "POSSIBLE_COLD", "POSSIBLE_HOT",
                     "POSSIBLE_DRAFT", "COMFY_CANDIDATE")


def validate_model_sections(source, *, now):
    """Known fields are typed and bounded; unknown fields never become public."""
    if "vision" in source:
        vision = source["vision"]
        if (not isinstance(vision, dict)
                or vision.get("model") not in ("PoultryVision-YOLOv11m", "ChickDetector-YOLOv8n")
                or ((source["cam_ok"] or "inference_ms" in vision)
                    and not number(vision.get("inference_ms"), 0, 3600000))
                or ((source["cam_ok"] or "confidence_min" in vision)
                    and not number(vision.get("confidence_min"), 0, 1))
                or vision.get("coordinate_system") != "uncalibrated_camera"
                or vision.get("calibrated") is not False):
            raise ValueError("invalid vision metadata")
        if "aruco_mapped" in vision and type(vision["aruco_mapped"]) is not bool:
            raise ValueError("invalid aruco_mapped flag")
        if "aruco_markers" in vision:
            markers = vision["aruco_markers"]
            if (not isinstance(markers, list) or len(markers) > 4
                    or any(type(m) is not int or not 0 <= m <= 3 for m in markers)):
                raise ValueError("invalid aruco_markers")
        if "aruco_corners" in vision:
            corners = vision["aruco_corners"]
            if (not isinstance(corners, list) or len(corners) not in (0, 4)
                    or any(not isinstance(pt, list) or len(pt) != 2
                           or not all(number(c, 0.0, 1.0) for c in pt)
                           for pt in corners)):
                raise ValueError("invalid aruco_corners")
    if "assessment" in source:
        assessment = source["assessment"]
        if (not isinstance(assessment, dict)
                or assessment.get("state") not in ASSESSMENT_STATES
                or assessment.get("candidate") not in ASSESSMENT_STATES
                or assessment.get("pattern") not in (
                    "CLUSTERED", "DISPERSED", "ASYMMETRIC", "EVEN",
                    "NO_DETECTIONS", "INSUFFICIENT")
                or assessment.get("status") not in (
                    "uncalibrated", "warming_up", "observation_only")
                or assessment.get("control_allowed") is not False
                or not number(assessment.get("window_s"), 0, 86400)
                or type(assessment.get("samples")) is not int
                or not 0 <= assessment["samples"] <= 1000000
                or assessment.get("audio_support") not in (
                    "abnormal_vocalization", "healthy_vocalization", "noise", "unavailable")
                or not isinstance(assessment.get("reason"), str)
                or len(assessment["reason"]) > 512
                or any(not char.isprintable() for char in assessment["reason"])):
            raise ValueError("invalid assessment")
    if "sensors" in source:
        sensors = source["sensors"]
        if (not isinstance(sensors, dict)
                or type(sensors.get("available")) is not bool
                or sensors.get("status") not in ("ok", "degraded", "error")
                or not number(sensors.get("ts"), 0, now)
                or (sensors.get("ambient_temp_c") is not None
                    and not number(sensors.get("ambient_temp_c"), -40, 85))
                or (sensors.get("humidity_pct") is not None
                    and not number(sensors.get("humidity_pct"), 0, 100))
                or type(sensors.get("mq137_raw")) is not int
                or not -32768 <= sensors["mq137_raw"] <= 32767
                or not number(sensors.get("mq137_volts"), -6.2, 6.2)
                or (not number(sensors.get("nh3_rel_ppm"), 0, 10000)
                    and not (sensors.get("status") != "ok" and sensors.get("nh3_rel_ppm", False) is None))
                or type(sensors.get("mq137_do_alert")) is not bool
                or (type(sensors.get("fan_on")) is not bool and sensors.get("fan_on", 0) is not None)):
            raise ValueError("invalid sensors metadata")
    if "audio" in source:
        audio = source["audio"]  # Legacy audio is checked before this helper.
        if ("model" in audio and audio["model"] != "chicken-vocalization-classifier"
                or "available" in audio and type(audio["available"]) is not bool
                or "inference_ms" in audio and not number(audio["inference_ms"], 0, 3600000)
                or "ts" in audio and not number(audio["ts"], 0, now)):
            raise ValueError("invalid audio metadata")
        if "probabilities" in audio:
            probabilities = audio["probabilities"]
            # Zero scores mean explicitly unavailable, not a distribution or diagnosis.
            unavailable_zeros = (audio.get("available") is False
                                 and audio.get("label") == "Unknown"
                                 and isinstance(probabilities, dict)
                                 and set(probabilities) == set(AUDIO_CLASSES)
                                 and all(number(value, 0, 0) for value in probabilities.values()))
            # Never allow extra nested keys (including credentials) through.
            if (not isinstance(probabilities, dict)
                    or set(probabilities) != set(AUDIO_CLASSES)
                    or not all(number(value, 0, 1) for value in probabilities.values())
                    or not unavailable_zeros and abs(sum(probabilities.values()) - 1) > 0.001):
                raise ValueError("invalid audio probabilities")


def sanitize(source, *, now):
    """Reject malformed/stale samples; never synthesize a measurement or time."""
    if not isinstance(source, dict):
        raise ValueError("invalid snapshot")
    ts = source.get("ts")
    if not number(ts, 1, now) or now - ts >= 30:
        raise ValueError("stale or invalid timestamp")
    chicks = source.get("chicks")
    count = source.get("count")
    if (type(count) is not int or not 0 <= count <= 1000
            or not isinstance(chicks, list) or len(chicks) != count):
        raise ValueError("invalid detections")
    if any(not isinstance(point, list) or len(point) != 2
           or not all(number(n, -10000, 10000) for n in point)
           for point in chicks):
        raise ValueError("invalid positions")
    if type(source.get("cam_ok")) is not bool:
        raise ValueError("invalid camera flag")
    if "seq" in source and (type(source["seq"]) is not int
                             or not 0 <= source["seq"] <= 2**63 - 1):
        raise ValueError("invalid sequence")
    if "boot_id" in source and (not isinstance(source["boot_id"], str)
                               or not re.fullmatch(r"[0-9a-f]{12,32}", source["boot_id"])):
        raise ValueError("invalid boot identifier")
    if "audio" in source:
        audio = source["audio"]
        if not isinstance(audio, dict):
            raise ValueError("invalid audio")
        for key, bounds in (("level_db", (-200, 10)), ("peak_hz", (0, 96000)),
                            ("distress_ratio", (0, 1))):
            if key in audio and not number(audio[key], *bounds):
                raise ValueError("invalid audio measurement")
        if "label" in audio and audio["label"] not in (
                "quiet", "normal", "loud", "distress_like",
                "Healthy", "Noise", "Unhealthy", "Unknown"):
            raise ValueError("invalid audio label")
    validate_model_sections(source, now=now)
    snapshot = {key: source[key] for key in
                ("ts", "seq", "boot_id", "count", "chicks", "cam_ok")
                if key in source}
    if "audio" in source:
        snapshot["audio"] = {key: source["audio"][key] for key in
                             ("level_db", "peak_hz", "label", "distress_ratio",
                              "probabilities", "model", "available", "inference_ms", "ts")
                             if key in source["audio"]}
    for section, fields in (
            ("vision", ("model", "inference_ms", "confidence_min",
                        "coordinate_system", "calibrated",
                        "aruco_mapped", "aruco_markers", "aruco_corners")),
            ("sensors", ("available", "status", "ts", "ambient_temp_c",
                         "humidity_pct", "mq137_raw", "mq137_volts",
                         "nh3_rel_ppm", "mq137_do_alert", "fan_on")),
            ("assessment", ("state", "candidate", "pattern", "status", "reason",
                            "control_allowed", "window_s", "samples", "audio_support"))):
        if section in source:
            snapshot[section] = {key: source[section][key] for key in fields
                                 if key in source[section]}
    z = source.get("zones")
    if isinstance(z, dict):
        labels = {"incomplete count", "camera unavailable", "check count", "mapping unavailable",
                  "cold floor", "sensor fault", "inhibit"} | {"gathering " + k for k in "ABCD"}
        floors, counts = z.get("floors"), z.get("counts")
        if (isinstance(floors, list) and len(floors) == 4
                and all(v is None or number(v, -40, 84.999) for v in floors)
                and type(z.get("flock")) is int and 1 <= z["flock"] <= 1000
                and (z.get("visible") is None or type(z["visible"]) is int and 0 <= z["visible"] <= 1000)
                and (counts is None or isinstance(counts, list) and len(counts) == 4
                     and all(type(v) is int and 0 <= v <= z["flock"] for v in counts)
                     and sum(counts) == z.get("visible"))
                and z.get("heat") in ("unconfigured", "sensor fault", "inhibit", "increase", "hold")
                and all(isinstance(z.get(k), list) and len(z[k]) <= len(labels)
                        and all(isinstance(v, str) and v in labels for v in z[k])
                        for k in ("alerts", "watching"))):
            snapshot["zones"] = {k: z.get(k) for k in ("counts", "floors", "visible", "flock", "heat", "alerts", "watching")}
    return snapshot


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward service credentials to another endpoint.


class Bridge:
    def __init__(self, source, project_ref, key, *, opener=None,
                 clock=time.time):
        self.source = Path(source)
        self.url = (f"https://{project_ref}.supabase.co/storage/v1/object/"
                    "frames/telemetry/latest.json")
        self.key = key
        self.opener = opener or urllib.request.build_opener(NoRedirect()).open
        self.clock = clock
        self.last = None
        self.delay = 2

    def step(self):
        """One poll; mark a sample sent only after a successful upload."""
        try:
            with self.source.open("rb") as stream:
                raw = stream.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError("oversized snapshot")
            snapshot = sanitize(json.loads(raw), now=self.clock())
        except (OSError, ValueError, RecursionError):
            # Includes JSONDecodeError while the producer is writing its file.
            return 2
        if self.last is not None:
            if snapshot["ts"] <= self.last["ts"]:
                return 2
            if (snapshot.get("boot_id") == self.last.get("boot_id")
                    and "seq" in snapshot and "seq" in self.last
                    and snapshot["seq"] <= self.last["seq"]):
                return 2
        request = urllib.request.Request(
            self.url, data=json.dumps(snapshot, allow_nan=False,
                                      separators=(",", ":")).encode(), method="POST",
            headers={"Content-Type": "application/json", "Cache-Control": "max-age=0",
                     "x-upsert": "true", "apikey": self.key,
                     "Authorization": "Bearer " + self.key})
        try:
            with self.opener(request, timeout=10) as response:
                if not 200 <= response.status < 300:
                    raise OSError("upload failed")
        except urllib.error.HTTPError as error:
            # Never log error bodies, headers, URLs or credentials.
            print(f"snapshot upload HTTP {error.code}", flush=True)
            self.delay = min(self.delay * 2, 30)
            return self.delay
        except (OSError, ValueError):
            print("snapshot upload unavailable", flush=True)
            self.delay = min(self.delay * 2, 30)
            return self.delay
        self.last = snapshot
        self.delay = 2
        return 2


def configuration(values):
    project_ref = values.get("SUPABASE_PROJECT_REF", "")
    key = values.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if (not re.fullmatch(r"[a-z]{20}", project_ref) or not key
            or any(c.isspace() for c in key)):
        raise ValueError("invalid runtime configuration")
    return project_ref, key


def prepare_environment(source, target):
    """Normalize private shell-style exports without executing shell or logging."""
    metadata = source.stat()
    if stat.S_IMODE(metadata.st_mode) & 0o077 or metadata.st_uid != os.getuid():
        raise ValueError("configuration must be private")
    values = {}
    for line in source.read_text().splitlines():
        tokens = shlex.split(line, comments=True)
        if tokens and tokens[0] == "export":
            tokens = tokens[1:]
        for token in tokens:
            name, separator, value = token.partition("=")
            if separator and name in ("SUPABASE_PROJECT_REF", "SUPABASE_SERVICE_ROLE_KEY"):
                values[name] = value
    project_ref, key = configuration(values)
    # The user service owns the 0700 runtime directory. Nothing enters the repo.
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(f"SUPABASE_PROJECT_REF={project_ref}\nSUPABASE_SERVICE_ROLE_KEY={key}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", type=Path)
    mode.add_argument("--prepare-env", type=Path, metavar="PRIVATE_RUNTIME_FILE")
    args = parser.parse_args()
    try:
        if args.prepare_env:
            prepare_environment(Path.home() / ".config/thermohuddle/supabase.env",
                                args.prepare_env)
            return
        # systemd EnvironmentFile supplies only the two runtime variables.
        project_ref, key = configuration(os.environ)
    except (OSError, ValueError):
        raise SystemExit("missing or invalid Supabase runtime configuration") from None
    worker = Bridge(args.source, project_ref, key)
    while True:
        time.sleep(worker.step())


if __name__ == "__main__":
    main()
