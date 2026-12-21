"""th-brain supervisory daemon runner bridging vision, audio, and env topics."""
import json
import logging
from pathlib import Path
import time
from typing import Callable, Optional, Sequence

import cohort as cohort_mod
import spatial_metrics
from th_brain import BrainConfig, SupervisoryBrain


class BrainDaemon:
    """Orchestrates 30-second cross-modal advisory fusion (zero actuator authority)."""

    def __init__(
        self,
        publish_fn: Callable[[str, dict], None],
        *,
        cfg: Optional[BrainConfig] = None,
        clumping_r_max: float = 0.75,
        dispersion_r_min: float = 1.15,
        approved_config_dir: Optional[Path | str] = None,
    ):
        self.publish = publish_fn
        self.brain = SupervisoryBrain(cfg)
        self.clumping_r_max = float(clumping_r_max)
        self.dispersion_r_min = float(dispersion_r_min)
        self.approved_config_dir = Path(approved_config_dir).expanduser() if approved_config_dir is not None else None
        self._active_config_sha: Optional[str] = None
        self._config_valid: bool = True
        if self.approved_config_dir is not None:
            self._refresh_approved_config()

    def _refresh_approved_config(self) -> bool:
        if self.approved_config_dir is None:
            return True
        import calibration_config
        try:
            approved_cfg, sha, _ = calibration_config.load_active(self.approved_config_dir)
            beh = calibration_config.get_behavior_settings(approved_cfg)
        except (ValueError, OSError):
            if self._active_config_sha is not None:
                self.brain.history.clear()
            self._active_config_sha = None
            self._config_valid = False
            return False
        if sha != self._active_config_sha:
            self.brain.history.clear()
            self._active_config_sha = sha
        self.clumping_r_max = float(beh["clumping_r_max"])
        self.dispersion_r_min = float(beh["dispersion_r_min"])
        self._config_valid = True
        return True

    def process_latest(self, latest, *, now, resource_zones=()):
        def fresh(key):
            data = latest.get(key)
            if not isinstance(data, dict) or data.get('available', True) is not True:
                return {}
            ts = data.get('ts')
            return data if type(ts) in (int, float) and now-10 <= ts <= now else {}

        def number(x, lo, hi, default=None):
            return x if type(x) in (int, float) and lo <= x <= hi else default

        config_ok = self._refresh_approved_config()
        env, vis, audio = fresh('env'), fresh('vision'), fresh('audio')
        points = vis.get('chicks')
        if not (isinstance(points, list) and len(points) <= 100 and
                type(vis.get('count')) is int and vis['count'] == len(points) and
                vis.get('aruco_mapped') is True and all(
                    isinstance(p, list) and len(p) == 2 and
                    all(number(x,-50,50) is not None for x in p) for p in points)):
            points = None
        if self.approved_config_dir is not None:
            if not config_ok or vis.get('config_sha256') != self._active_config_sha:
                points = None
        if (not points or audio.get('audio_valid') is not True or env.get('fan_on') is not False
                or number(audio.get('distress_score'), 0, 1) is None
                or number(audio.get('audio_vote'), -1, 1) is None):
            audio = {}
        day_raw = env.get('day')
        valid_day = day_raw if type(day_raw) is int and 1 <= day_raw <= 14 else None
        pv = number(env.get('pv_c'), -40, 85)
        baseline = number(env.get('baseline_c'), 29, 34) if valid_day is not None else None
        if pv is None or baseline is None or valid_day is None or env.get('probe_fault'):
            points = None
        sensor_heater_allowed = bool(
            env
            and env.get('heater_allowed') is True
            and valid_day is not None
            and pv is not None
            and baseline is not None
            and not env.get('probe_fault')
        )
        inhibit_reasons = list(env['inhibit_reasons']) if isinstance(env.get('inhibit_reasons'), list) else None
        return self.process_window(
            now=now,
            baseline_c=baseline,
            pv_c=pv,
            points_cm=points,
            points_are_normalized_square=True,
            audio_info=audio,
            nh3_ppm=number(env.get('nh3_rel_ppm'), 0, 10000),
            p0_tripped=bool(env.get('p0_tripped')),
            p1_tripped=bool(env.get('p1_tripped')),
            ambient_temp_c=number(env.get('ambient_temp_c'), -40, 85),
            humidity_pct=number(env.get('humidity_pct'), 0, 100),
            floor_c=env.get('floor_c') if isinstance(env.get('floor_c'), dict) else None,
            resource_zones=resource_zones,
            day=valid_day,
            sensor_heater_allowed=sensor_heater_allowed,
            sensor_inhibit_reasons=inhibit_reasons,
        )

    def process_window(
        self,
        *,
        now: float,
        baseline_c: Optional[float],
        pv_c: Optional[float],
        points_cm: Optional[Sequence[Sequence[float]]],
        points_are_normalized_square: bool = False,
        audio_info: Optional[dict] = None,
        nh3_ppm: Optional[float] = None,
        p0_tripped: bool = False,
        p1_tripped: bool = False,
        day: Optional[int] = 1,
        resource_zones: Sequence[Sequence[float]] = (),
        ambient_temp_c: Optional[float] = None,
        humidity_pct: Optional[float] = None,
        floor_c: Optional[dict] = None,
        sensor_heater_allowed: Optional[bool] = None,
        sensor_inhibit_reasons: Optional[Sequence[str]] = None,
    ) -> dict:
        valid_modalities = set()
        supports = {}
        votes = {}
        candidate_state = "COMFY"
        max_cell_frac = 0.0
        feeding_bias_detected = False
        comfort_score = None
        audio_class = (audio_info or {}).get("audio_class", "QUIET")
        metrics = None
        spatial_eval = None

        if pv_c is not None and baseline_c is not None:
            valid_modalities.add("thermal")
            diff = pv_c - baseline_c
            supports["thermal"] = min(1.0, abs(diff) / 2.0) if abs(diff) > 0.5 else 0.8
            votes["thermal"] = -1 if diff > 0.5 else (1 if diff < -0.5 else 0)

        if points_cm is not None and len(points_cm) >= 3 and day is not None and baseline_c is not None:
            pts = (
                spatial_metrics.from_normalized_square(points_cm)
                if points_are_normalized_square
                else points_cm
            )
            metrics = spatial_metrics.compute_all_metrics(
                pts,
                day=day,
                resource_zones=resource_zones,
                audio_class=audio_class,
            )
            spatial_eval = spatial_metrics.classify_spatial_state(
                pts,
                clumping_r_max=self.clumping_r_max,
                dispersion_r_min=self.dispersion_r_min,
            )
            valid_modalities.add("vision")
            max_cell_frac = metrics["max_cell_fraction"]
            feeding_bias_detected = bool(metrics.get("feeding_bias_detected", False))
            comfort_score = metrics.get("comfort_score")
            if metrics["centroid_offset_cm"] > 18.0 and metrics["shannon_evenness"] < 0.75:
                candidate_state = "DRAFT"
                supports["vision"] = 0.75
                votes["vision"] = 0
            elif spatial_eval["clumped"] is True:
                candidate_state = "COLD"
                supports["vision"] = 0.85
                votes["vision"] = 1
            elif spatial_eval["dispersed"] is True and pv_c is not None and pv_c >= baseline_c + 1.0:
                candidate_state = "HOT"
                supports["vision"] = 0.80
                votes["vision"] = -1
            else:
                candidate_state = "COMFY"
                supports["vision"] = 0.80
                votes["vision"] = 0

        if audio_info and audio_info.get("audio_valid"):
            valid_modalities.add("audio")
            supports["audio"] = float(audio_info.get("distress_score", 0.0))
            votes["audio"] = int(audio_info.get("audio_vote", 0))

        idle = points_cm is None or len(points_cm) < 3 or day is None or baseline_c is None
        if idle:
            self.brain.trim_c = self.brain.trim_at_cam_loss = 0.0
            self.brain.history.clear()
        ev = self.brain.evaluate_window(
            now=now,
            baseline_c=baseline_c,
            candidate_state=candidate_state,
            supports=supports,
            direction_votes=votes,
            valid_modalities=valid_modalities,
            max_cell_frac=max_cell_frac,
            nh3_ppm=nh3_ppm,
            p0_tripped=p0_tripped,
            p1_tripped=p1_tripped,
            feeding_bias_detected=feeding_bias_detected,
            ambient_temp_c=ambient_temp_c,
            comfort_score=comfort_score,
            audio_class=audio_class,
            brooding_day=day,
        )
        if idle and not (p0_tripped or p1_tripped or ev['fan_request']):
            ev['rule'] = 'IDLE' if points_cm is not None and not len(points_cm) else 'INSUFFICIENT_DATA'
            ev['confirmed_state'] = ev['rule']
        if sensor_heater_allowed is False:
            ev['heater_allowed'] = False
        if sensor_inhibit_reasons is not None:
            ev['sensor_inhibit_reasons'] = list(sensor_inhibit_reasons)
        audio_distress = (
            audio_info.get("distress")
            if isinstance(audio_info, dict)
            and audio_info.get("audio_valid") is True
            and type(audio_info.get("distress")) is bool
            else None
        )
        ev['advisory'] = cohort_mod.corroborate_advisory(
            floor_c=floor_c,
            ambient_temp_c=ambient_temp_c,
            humidity_pct=humidity_pct,
            day=day,
            provisional_floor_target_c=baseline_c,
            spatial_state=spatial_eval["state"] if spatial_eval else None,
            mapped=spatial_eval is not None and bool(spatial_eval["available"]),
            feeding_bias_detected=feeding_bias_detected,
            audio_distress=audio_distress,
        )
        self.publish("thermohuddle/events", ev)
        if metrics is not None:
            self.publish("thermohuddle/inference/window", {
                "ts": now,
                "metrics": metrics,
                "spatial": spatial_eval,
                "candidate": candidate_state,
                "confidence": ev["confidence"],
            })
        return ev


def main() -> int:
    import argparse
    import paho.mqtt.client as mqtt  # type: ignore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--approved-config", type=Path, default=None,
                        help="State dir for calibrated behavior thresholds")
    parser.add_argument('--zones', default='[]', help='JSON list of measured [name,x_cm,z_cm,radius_cm]')
    args = parser.parse_args()
    zones = json.loads(args.zones)
    if not isinstance(zones, list) or not all(isinstance(z, list) and len(z) == 4 and isinstance(z[0], str) and
            all(type(n) in (int,float) for n in z[1:]) and abs(z[1]) <= 50 and abs(z[2]) <= 40
            and 0 < z[3] <= 100 for z in zones):
        parser.error('invalid resource zones')

    clumping_r_max, dispersion_r_min = 0.75, 1.15
    if args.approved_config is not None:
        import calibration_config
        try:
            approved_cfg, _, _ = calibration_config.load_active(args.approved_config)
            beh = calibration_config.get_behavior_settings(approved_cfg)
            clumping_r_max = beh["clumping_r_max"]
            dispersion_r_min = beh["dispersion_r_min"]
        except (ValueError, OSError) as exc:
            parser.error(f"invalid --approved-config: {exc}")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = mqtt.Client()
    daemon = BrainDaemon(
        lambda topic, payload: client.publish(topic, json.dumps(payload)),
        clumping_r_max=clumping_r_max,
        dispersion_r_min=dispersion_r_min,
        approved_config_dir=args.approved_config,
    )
    latest = {"env": None, "vision": None, "audio": None}

    def on_message(_client, _userdata, msg):
        if msg.retain:
            return
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if msg.topic == "thermohuddle/telemetry/env":
            latest["env"] = data
        elif msg.topic == "thermohuddle/telemetry/vision":
            latest["vision"] = data
        elif msg.topic == "thermohuddle/telemetry/audio":
            latest["audio"] = data

    def on_connect(connected, _userdata, _flags, rc, *_):
        if rc == 0:
            for topic in ['env', 'vision', 'audio']:
                connected.subscribe('thermohuddle/telemetry/' + topic)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(args.mqtt_host, args.mqtt_port, 30)
    client.loop_start()
    try:
        while True:
            time.sleep(30.0)
            daemon.process_latest(latest.copy(), now=time.time(), resource_zones=zones)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
