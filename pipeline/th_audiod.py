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
        self.chicks_present = False
        self.vision_ts = None
        self.env_ts = None

    def on_env(self, payload: dict, *, now: float):
        if not isinstance(payload, dict):
            return
        if "fan_on" in payload:
            self.env_ts = payload.get('ts', now)
            if type(self.env_ts) not in (int,float) or not now-10 <= self.env_ts <= now:
                self.env_ts = None
                return
            self.fan_on = payload['fan_on'] is not False
            if self.fan_on:
                self.fan_blank_until = max(self.fan_blank_until, float(now) + self.fan_blank_s)

    def on_vision(self, payload: dict, *, now=None):
        self.chicks_present = False
        if not isinstance(payload, dict) or payload.get('available', True) is not True:
            return
        ts = payload.get('ts')
        if now is not None and (type(ts) not in (int, float) or not now-10 <= ts <= now):
            return
        self.vision_ts = ts if now is not None else None
        count = payload.get('count')
        self.chicks_present = type(count) is int and 0 < count <= 100

    def process_pcm(self, samples, sample_rate: int = TARGET_SR, *, now: float) -> dict:
        if self.vision_ts is not None and not now-10 <= self.vision_ts <= now:
            self.chicks_present = False
        unknown_fan = self.vision_ts is not None and (self.env_ts is None or not now-10 <= self.env_ts <= now)
        res = analyze_vocalization_window(
            samples,
            sample_rate,
            fan_on=self.fan_on or unknown_fan,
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
        if msg.retain:
            return
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if msg.topic == "thermohuddle/telemetry/env":
            daemon.on_env(data, now=time.time())
        elif msg.topic == "thermohuddle/telemetry/vision":
            daemon.on_vision(data, now=time.time())

    def on_connect(connected, _userdata, _flags, rc, *_):
        if rc == 0:
            for topic in ['env', 'vision']:
                connected.subscribe('thermohuddle/telemetry/' + topic)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(args.mqtt_host, args.mqtt_port, 30)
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
