"""th-brain supervisory daemon runner bridging vision, audio, and env topics."""
import json
import logging
import time
from typing import Callable, Optional, Sequence

import spatial_metrics
from th_brain import BrainConfig, SupervisoryBrain


class BrainDaemon:
    """Orchestrates 30-second cross-modal fusion and publishes bounded setpoint trims."""

    def __init__(
        self,
        publish_fn: Callable[[str, dict], None],
        *,
        cfg: Optional[BrainConfig] = None,
    ):
        self.publish = publish_fn
        self.brain = SupervisoryBrain(cfg)

    def process_window(
        self,
        *,
        now: float,
        baseline_c: float,
        pv_c: Optional[float],
        points_cm: Optional[Sequence[Sequence[float]]],
        points_are_normalized_square: bool = False,
        audio_info: Optional[dict] = None,
        nh3_ppm: float = 0.0,
        p0_tripped: bool = False,
        p1_tripped: bool = False,
        day: int = 1,
        resource_zones: Sequence[Sequence[float]] = (),
        ambient_temp_c: Optional[float] = None,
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

        if pv_c is not None:
            valid_modalities.add("thermal")
            diff = pv_c - baseline_c
            supports["thermal"] = min(1.0, abs(diff) / 2.0) if abs(diff) > 0.5 else 0.8
            votes["thermal"] = -1 if diff > 0.5 else (1 if diff < -0.5 else 0)

        if points_cm is not None and len(points_cm) >= 3:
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
            valid_modalities.add("vision")
            max_cell_frac = metrics["max_cell_fraction"]
            feeding_bias_detected = bool(metrics.get("feeding_bias_detected", False))
            comfort_score = metrics.get("comfort_score")
            cold_clustered = (metrics["clark_evans_r"] < 0.75 or metrics.get("nnd_normalized", 99.0) < 1.0)
            if metrics["centroid_offset_cm"] > 18.0 and metrics["shannon_evenness"] < 0.75:
                candidate_state = "DRAFT"
                supports["vision"] = 0.75
                votes["vision"] = 0
            elif cold_clustered and metrics["ripleys"][10.0]["L_minus_r"] > 2.0:
                candidate_state = "COLD"
                supports["vision"] = 0.85
                votes["vision"] = 1
            elif metrics["clark_evans_r"] > 1.15 and metrics["shannon_evenness"] >= 0.75 and pv_c is not None and pv_c >= baseline_c + 1.0:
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
        self.publish("thermohuddle/control/setpoint", {
            "ts": now,
            "trim_c": ev["trim_c"],
            "target_setpoint_c": ev["target_setpoint_c"],
            "rule": ev["rule"],
        })
        self.publish("thermohuddle/events", ev)
        if metrics is not None:
            self.publish("thermohuddle/inference/window", {
                "ts": now,
                "metrics": metrics,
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
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = mqtt.Client()
    daemon = BrainDaemon(lambda topic, payload: client.publish(topic, json.dumps(payload)))
    latest = {"env": None, "vision": None, "audio": None}

    def on_message(_client, _userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if msg.topic == "thermohuddle/telemetry/env":
            latest["env"] = data
        elif msg.topic == "thermohuddle/inference/window":
            latest["vision"] = data
        elif msg.topic == "thermohuddle/telemetry/audio":
            latest["audio"] = data

    client.on_message = on_message
    client.connect(args.mqtt_host, args.mqtt_port, 30)
    for t in ("thermohuddle/telemetry/env", "thermohuddle/inference/window", "thermohuddle/telemetry/audio"):
        client.subscribe(t)
    client.loop_start()
    try:
        while True:
            time.sleep(30.0)
            env = latest["env"] or {}
            vis = latest["vision"] or {}
            daemon.process_window(
                now=time.time(),
                baseline_c=float(env.get("baseline_c", 34.0)),
                pv_c=env.get("pv_c"),
                points_cm=vis.get("chicks"),
                points_are_normalized_square=True,
                audio_info=latest["audio"],
                nh3_ppm=float(env.get("nh3_rel_ppm") or 0.0),
                p0_tripped=bool(env.get("p0_tripped", False)),
                p1_tripped=bool(env.get("p1_tripped", False)),
            )
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
