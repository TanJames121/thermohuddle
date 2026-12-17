"""th-audiod 16 kHz I2S audio daemon runner with fan-blanking & chick-presence gating."""
import json
import logging
import time
from typing import Callable

from th_audiod_core import TARGET_SR, analyze_vocalization_window


class AudioDaemon:
    """Captures/analyzes 16 kHz audio windows and publishes chick noise classification."""

    def __init__(self, publish_fn: Callable[[str, dict], None], *, fan_blank_s: float = 600.0):
        self.publish = publish_fn
        self.fan_blank_s = float(fan_blank_s)
        self.fan_on = False
        self.fan_blank_until = 0.0
        self.chicks_present = True

    def on_env(self, payload: dict, *, now: float):
        if not isinstance(payload, dict):
            return
        if "fan_on" in payload:
            self.fan_on = bool(payload["fan_on"])
            if self.fan_on:
                self.fan_blank_until = max(self.fan_blank_until, float(now) + self.fan_blank_s)

    def on_vision(self, payload: dict):
        if not isinstance(payload, dict):
            return
        if "count" in payload and isinstance(payload["count"], int):
            self.chicks_present = payload["count"] > 0
        elif "metrics" in payload and isinstance(payload["metrics"], dict):
            cnt = payload["metrics"].get("count")
            if isinstance(cnt, int):
                self.chicks_present = cnt > 0

    def process_pcm(self, samples, sample_rate: int = TARGET_SR, *, now: float) -> dict:
        res = analyze_vocalization_window(
            samples,
            sample_rate,
            fan_on=self.fan_on,
            now=float(now),
            fan_blank_until=self.fan_blank_until,
            chicks_present=self.chicks_present,
        )
        payload = {"ts": round(float(now), 3), **res}
        self.publish("thermohuddle/telemetry/audio", payload)
        return payload


def main() -> int:
    import argparse
    import numpy as np
    import paho.mqtt.client as mqtt  # type: ignore
    import sounddevice as sd  # type: ignore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--device", default=None)
    parser.add_argument("--window-s", type=float, default=3.0)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = mqtt.Client()
    daemon = AudioDaemon(lambda topic, payload: client.publish(topic, json.dumps(payload)))

    def on_message(_client, _userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if msg.topic == "thermohuddle/telemetry/env":
            daemon.on_env(data, now=time.time())
        elif msg.topic == "thermohuddle/inference/window":
            daemon.on_vision(data)

    client.on_message = on_message
    client.connect(args.mqtt_host, args.mqtt_port, 30)
    client.subscribe("thermohuddle/telemetry/env")
    client.subscribe("thermohuddle/inference/window")
    client.loop_start()
    frames = max(int(0.5 * TARGET_SR), int(round(args.window_s * TARGET_SR)))
    try:
        while True:
            rec = sd.rec(frames, samplerate=TARGET_SR, channels=1, dtype="float32", device=args.device)
            sd.wait()
            daemon.process_pcm(np.asarray(rec[:, 0], dtype=float), TARGET_SR, now=time.time())
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
