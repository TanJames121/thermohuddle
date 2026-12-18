"""th-audiod 16 kHz I2S audio daemon runner with fan-blanking & chick-presence gating."""
import json
import logging
from threading import RLock
from functools import wraps
import time
from typing import Callable

import numpy as np
from th_audiod_core import TARGET_SR, analyze_vocalization_window
from chick_distress_onnx import Distress, SHA
import calibration_export


def synchronized(fn):
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return fn(self, *args, **kwargs)
    return wrapper


class AudioDaemon:
    """Captures/analyzes 16 kHz audio windows and publishes chick noise classification."""

    def __init__(self, publish_fn: Callable[[str, dict], None], *, fan_blank_s: float = 600.0, model_dir=None, exporter=None):
        self.lock = RLock()
        self.cnn = None
        self.exporter = exporter
        self.env = None
        if model_dir:
            try:
                self.cnn = Distress(model_dir)
            except Exception as exc:
                logging.warning('CNN unavailable (%s); retaining MFCC', type(exc).__name__)
        self.publish = publish_fn
        self.fan_blank_s = float(fan_blank_s)
        self.fan_on = False
        self.fan_blank_until = 0.0
        self.chicks_present = False
        self.vision_ts = None
        self.env_ts = None

    @synchronized
    def on_env(self, payload: dict, *, now: float):
        if not isinstance(payload, dict):
            payload = {}
        self.env = None
        if self.cnn is not None and (payload.get('fan_on') is not False
                                     or payload.get('available', True) is not True):
            self.cnn.vote.reset()
        if 'fan_on' not in payload or payload.get('available', True) is not True:
            self.env_ts = None
            self.fan_on = True
            self.fan_blank_until = max(self.fan_blank_until, now+self.fan_blank_s)
            return
        if "fan_on" in payload:
            self.env_ts = payload.get('ts', now)
            if type(self.env_ts) not in (int,float) or not now-10 <= self.env_ts <= now:
                self.env_ts = None
                self.fan_on = True
                self.fan_blank_until = max(self.fan_blank_until, now + self.fan_blank_s)
                if self.cnn is not None:
                    self.cnn.vote.reset()
                return
            self.env = dict(payload)
            if 'available' not in payload and type(payload.get('probe_fault')) is bool:
                self.env['available'] = not payload['probe_fault']
            self.fan_on = payload['fan_on'] is not False
            if self.fan_on:
                self.fan_blank_until = max(self.fan_blank_until, float(now) + self.fan_blank_s)

    @synchronized
    def on_vision(self, payload: dict, *, now=None):
        previous = self.chicks_present
        self.chicks_present = False
        self.vision_ts = None
        if isinstance(payload, dict) and payload.get('available', True) is True:
            ts = payload.get('ts')
            if now is None or (type(ts) in (int, float) and now-10 <= ts <= now):
                self.vision_ts = ts if now is not None else None
                count = payload.get('count')
                self.chicks_present = type(count) is int and 0 < count <= 100
        if self.cnn is not None and (not self.chicks_present or not previous):
            self.cnn.vote.reset()

    @synchronized
    def process_pcm(self, samples, sample_rate: int = TARGET_SR, *, now: float) -> dict:
        started = time.monotonic()
        if self.vision_ts is not None and not now-10 <= self.vision_ts <= now:
            self.chicks_present = False
            if self.cnn is not None:
                self.cnn.vote.reset()
        fresh = self.env_ts is not None and now-10 <= self.env_ts <= now
        # Only the legacy untimestamped test/adapter interface lacks env feedback.
        unknown = not fresh and not (self.chicks_present and self.vision_ts is None and self.cnn is None)
        pcm = np.asarray(samples, dtype=np.float32)
        overlaps_blank = self.fan_blank_until > 0 and now - pcm.size/sample_rate < self.fan_blank_until
        masked = self.fan_on or unknown or overlaps_blank
        valid = pcm.ndim == 1 and pcm.size >= sample_rate/2 and np.isfinite(pcm).all()
        if valid:
            res = analyze_vocalization_window(pcm, sample_rate, fan_on=masked,
                now=now, fan_blank_until=self.fan_blank_until, chicks_present=self.chicks_present)
        else:
            res = dict(audio_valid=False, audio_class=None, distress=None, fan_blanked=masked,
                       distress_score=None, audio_vote=None)
        windows = []
        if self.cnn is not None:
            if masked or not valid or sample_rate != TARGET_SR or pcm.size % TARGET_SR:
                self.cnn.vote.reset()
            else:
                try:
                    for i, clip in enumerate(pcm.reshape(-1,TARGET_SR)):
                        end = now - pcm.size//TARGET_SR + i + 1
                        if np.max(np.abs(clip)) <= 1e-8:
                            self.cnn.vote.reset()
                            windows.append(dict(ts=end, probability=None, vote=None))
                            continue
                        p = self.cnn.predict(clip)
                        windows.append(dict(ts=end, probability=p, vote=self.cnn.vote.add(p,end)))
                except Exception as exc:
                    logging.warning('CNN inference unavailable: %s', type(exc).__name__)
                    windows.clear()
                    self.cnn.vote.reset()
        last = windows[-1] if windows else {}
        corroborated = None if last.get('vote') is None else bool(
            last['vote'] and self.chicks_present and res['audio_valid'] and res['distress'])
        payload = dict(res, ts=round(float(now),3), cnn_available=last.get('probability') is not None,
                       cnn_probability=last.get('probability'), cnn_vote=last.get('vote'),
                       cnn_corroborated=corroborated, cnn_windows=windows)
        if self.exporter:
            self.exporter.write(now,payload,(time.monotonic()-started)*1000,self.env if fresh else None)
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
    parser.add_argument('--model-dir')
    parser.add_argument('--capture-rate', type=int, choices=(16000,48000), default=16000)
    parser.add_argument('--offline', action='store_true', help='no MQTT; fan unknown, evidence masked')
    parser.add_argument('--blocks', type=int, default=0)
    calibration_export.add_options(parser)
    args = parser.parse_args()
    if not 1 <= args.window_s <= 10 or not args.window_s.is_integer() or args.blocks < 0:
        parser.error('use whole 1-10 second blocks and nonnegative block count')

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = mqtt.Client()
    def publish(topic, payload):
        if args.offline:
            print(json.dumps({k:payload[k] for k in ('ts','audio_class','cnn_available','cnn_vote')}),flush=True)
        else:
            client.publish(topic, json.dumps(payload, allow_nan=False))

    daemon = AudioDaemon(publish, model_dir=args.model_dir)
    daemon.exporter = calibration_export.optional(args,'audio',
        dict(name='TinyDistressCNN',version='audio_v1',sha256=SHA) if daemon.cnn else None,
        dict(sample_rate=TARGET_SR,capture_rate=args.capture_rate,window_s=args.window_s,
             threshold=.9059 if daemon.cnn else None, vote=[3,5] if daemon.cnn else None))

    def on_message(_client, _userdata, msg):
        if msg.retain:
            return
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if msg.topic == "thermohuddle/telemetry/env":
            if not isinstance(data, dict) or 'ts' not in data:
                data = {'fan_on':None}
            daemon.on_env(data, now=time.time())
        elif msg.topic == "thermohuddle/telemetry/vision":
            daemon.on_vision(data, now=time.time())

    def on_connect(connected, _userdata, _flags, rc, *_):
        if rc == 0:
            for topic in ['env', 'vision']:
                connected.subscribe('thermohuddle/telemetry/' + topic)

    client.on_connect = on_connect
    client.on_message = on_message
    if not args.offline:
        client.connect_async(args.mqtt_host, args.mqtt_port, 30)
        client.loop_start()
    frames = int(args.window_s * args.capture_rate)
    device = int(args.device) if args.device and args.device.isdecimal() else args.device
    if args.capture_rate == 48000:
        from scipy.signal import resample_poly
    try:
        with sd.InputStream(samplerate=args.capture_rate, channels=1, dtype='float32', device=device) as stream:
            blocks = 0
            while not args.blocks or blocks < args.blocks:
                rec, overflow = stream.read(frames)
                end = time.time()
                pcm = None if overflow else rec[:,0]
                if pcm is not None and args.capture_rate == 48000:
                    pcm = resample_poly(pcm, 1, 3)
                daemon.process_pcm(pcm, TARGET_SR, now=end)
                blocks += 1
    except KeyboardInterrupt:
        pass
    except sd.PortAudioError:
        daemon.process_pcm(None, now=time.time())
        raise
    finally:
        if not args.offline:
            client.disconnect()
            client.loop_stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
