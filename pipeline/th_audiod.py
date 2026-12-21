"""th-audiod 16 kHz I2S audio daemon runner with fan-blanking & chick-presence gating."""
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from threading import RLock
from functools import wraps
import time
from typing import Callable
import wave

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


def _save_pcm_wav(cal_dir: Path, pcm: np.ndarray, sample_rate: int, ts: float) -> str:
    utc_compact = datetime.fromtimestamp(ts, timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
    rel = Path('media') / 'audio' / f'{utc_compact}.wav'
    target = cal_dir / rel
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    clipped = np.clip(np.asarray(pcm, dtype=np.float32), -1.0, 1.0)
    int16 = (clipped * 32767.0).astype('<i2')
    with wave.open(str(target), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(int16.tobytes())
    return rel.as_posix()


class AudioDaemon:
    """Captures/analyzes 16 kHz audio windows and publishes chick noise classification."""

    def __init__(
        self,
        publish_fn: Callable[[str, dict], None],
        *,
        fan_blank_s: float = 600.0,
        quiet_floor_db: float = -55.0,
        voice_ratio_min: float = 0.20,
        model_dir=None,
        cnn_threshold=None,
        vote_k=None,
        vote_n=None,
        exporter=None,
        config_sha256=None,
        state_dir=None,
        media_dir=None,
        audio_media: bool = False,
        audio_sample_every: float = 300.0,
    ):
        self.lock = RLock()
        self.cnn = None
        self.exporter = exporter
        self.config_sha256 = config_sha256
        self.state_dir = Path(state_dir).expanduser() if state_dir is not None else None
        self.media_dir = Path(media_dir).expanduser() if media_dir is not None else None
        self.audio_media = bool(audio_media and self.media_dir is not None)
        self.audio_sample_every = float(audio_sample_every)
        self._last_media_ts = None
        self._last_ack_ts = None
        self.env = None
        if model_dir:
            try:
                self.cnn = Distress(
                    model_dir,
                    threshold=cnn_threshold,
                    vote_k=vote_k,
                    vote_n=vote_n,
                )
            except Exception as exc:
                logging.warning('CNN unavailable (%s); retaining MFCC', type(exc).__name__)
        self.publish = publish_fn
        self.fan_blank_s = float(fan_blank_s)
        self.quiet_floor_db = float(quiet_floor_db)
        self.voice_ratio_min = float(voice_ratio_min)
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
            self.fan_blank_until = max(self.fan_blank_until, now + self.fan_blank_s)
            return
        if "fan_on" in payload:
            self.env_ts = payload.get('ts', now)
            if type(self.env_ts) not in (int, float) or not now - 10 <= self.env_ts <= now:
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
            if now is None or (type(ts) in (int, float) and now - 10 <= ts <= now):
                self.vision_ts = ts if now is not None else None
                count = payload.get('count')
                self.chicks_present = type(count) is int and 0 < count <= 100
        if self.cnn is not None and (not self.chicks_present or not previous):
            self.cnn.vote.reset()

    @synchronized
    def process_pcm(self, samples, sample_rate: int = TARGET_SR, *, now: float) -> dict:
        started = time.monotonic()
        if self.vision_ts is not None and not now - 10 <= self.vision_ts <= now:
            self.chicks_present = False
            if self.cnn is not None:
                self.cnn.vote.reset()
        fresh = self.env_ts is not None and now - 10 <= self.env_ts <= now
        # Only the legacy untimestamped test/adapter interface lacks env feedback.
        unknown = not fresh and not (self.chicks_present and self.vision_ts is None and self.cnn is None)
        pcm = np.asarray(samples, dtype=np.float32)
        overlaps_blank = self.fan_blank_until > 0 and now - pcm.size / sample_rate < self.fan_blank_until
        masked = self.fan_on or unknown or overlaps_blank
        valid = pcm.ndim == 1 and pcm.size >= sample_rate / 2 and np.isfinite(pcm).all()
        if valid:
            res = analyze_vocalization_window(
                pcm,
                sample_rate,
                fan_on=masked,
                now=now,
                fan_blank_until=self.fan_blank_until,
                chicks_present=self.chicks_present,
                quiet_floor_db=self.quiet_floor_db,
                voice_ratio_min=self.voice_ratio_min,
            )
        else:
            res = dict(audio_valid=False, audio_class=None, chick_voice=None, distress=None, fan_blanked=masked,
                       distress_score=None, audio_vote=None)
        windows = []
        if self.cnn is not None:
            if masked or not valid or sample_rate != TARGET_SR or pcm.size % TARGET_SR:
                self.cnn.vote.reset()
            else:
                try:
                    for i, clip in enumerate(pcm.reshape(-1, TARGET_SR)):
                        end = now - pcm.size // TARGET_SR + i + 1
                        if np.max(np.abs(clip)) <= 1e-8:
                            self.cnn.vote.reset()
                            windows.append(dict(ts=end, probability=None, vote=None))
                            continue
                        p = self.cnn.predict(clip)
                        windows.append(dict(ts=end, probability=p, vote=self.cnn.vote.add(p, end)))
                except Exception as exc:
                    logging.warning('CNN inference unavailable: %s', type(exc).__name__)
                    windows.clear()
                    self.cnn.vote.reset()
        last = windows[-1] if windows else {}
        voice_ok = bool(res.get('chick_voice'))
        # CNN primary distress decision uses calibrated CNN vote + chick_voice gate (not MFCC distress)
        if last.get('vote') is not None and res.get('audio_valid') and not masked:
            cnn_distress = bool(last['vote'] and voice_ok)
            res['distress'] = cnn_distress
            res['audio_vote'] = 1 if cnn_distress else 0
            if cnn_distress:
                res['audio_class'] = 'DISTRESS_CHIRPING'
                res['distress_score'] = round(float(last['probability']), 4)
            elif voice_ok and res.get('audio_class') == 'DISTRESS_CHIRPING':
                res['audio_class'] = 'CALM_CHIRPING'
        corroborated = None if last.get('vote') is None else bool(
            last['vote'] and self.chicks_present and res['audio_valid'] and voice_ok)
        payload = dict(res, ts=round(float(now), 3), cnn_available=last.get('probability') is not None,
                       cnn_probability=last.get('probability'), cnn_vote=last.get('vote'),
                       cnn_corroborated=corroborated, cnn_windows=windows,
                       config_sha256=self.config_sha256)
        if self.state_dir is not None and (self._last_ack_ts is None or now - self._last_ack_ts >= 5.0):
            import calibration_config
            try:
                calibration_config.write_worker_ack(
                    self.state_dir,
                    'audio',
                    config_sha256=self.config_sha256,
                    model_sha256=self.cnn.digest if self.cnn is not None else '',
                    effective={
                        'threshold': self.cnn.vote.threshold if self.cnn is not None else None,
                        'vote_k': self.cnn.vote.k if self.cnn is not None else None,
                        'vote_n': self.cnn.vote.n if self.cnn is not None else None,
                        'fan_blank_s': self.fan_blank_s,
                        'quiet_floor_db': self.quiet_floor_db,
                        'voice_ratio_min': self.voice_ratio_min,
                    },
                    ts=now,
                )
                self._last_ack_ts = now
            except OSError:
                logging.exception('audio runtime ack write failed')
        media_rel = None
        if self.exporter and self.audio_media and valid:
            any_high = any((w.get('probability') or 0.0) >= 0.50 for w in windows)
            periodic = self.audio_sample_every > 0 and (
                self._last_media_ts is None or (now - self._last_media_ts) >= self.audio_sample_every
            )
            if any_high or periodic:
                try:
                    media_rel = _save_pcm_wav(self.media_dir, pcm, sample_rate, now)
                    self._last_media_ts = now
                except Exception:
                    logging.exception('audio media save failed')
        if self.exporter:
            active_day = None
            if self.state_dir is not None:
                import cohort as cohort_mod
                cinfo = cohort_mod.evaluate_cohort(self.state_dir)
                if cinfo['eligible_for_target'] and cinfo['day'] is not None:
                    active_day = int(cinfo['day'])
            self.exporter.write(
                now,
                payload,
                (time.monotonic() - started) * 1000,
                self.env if fresh else None,
                media=media_rel,
                experiment_day=active_day,
            )
        self.publish("thermohuddle/telemetry/audio", payload)
        return payload


def main() -> int:
    import argparse
    import paho.mqtt.client as mqtt  # type: ignore
    import sounddevice as sd  # type: ignore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--device", default=None)
    parser.add_argument("--window-s", type=float, default=3.0)
    parser.add_argument('--model-dir')
    parser.add_argument('--capture-rate', type=int, choices=(16000, 48000), default=16000)
    parser.add_argument('--offline', action='store_true', help='no MQTT; fan unknown, evidence masked')
    parser.add_argument('--blocks', type=int, default=0)
    calibration_export.add_options(parser)
    parser.add_argument('--approved-config', type=Path, default=None,
                        help='State dir for thermohuddle.config.v2')
    parser.add_argument('--audio-media', action='store_true',
                        help='Save 16-bit WAV clips into <calibration-dir>/media/audio')
    parser.add_argument('--audio-sample-every', type=float, default=300.0,
                        help='Periodic WAV save interval in seconds when --audio-media is set')
    args = parser.parse_args()
    if not 1 <= args.window_s <= 10 or not args.window_s.is_integer() or args.blocks < 0:
        parser.error('use whole 1-10 second blocks and nonnegative block count')

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.audio_media and args.calibration_dir is None:
        logging.warning('--audio-media ignored without --calibration-dir')
        args.audio_media = False

    approved_cfg = None
    config_sha256 = None
    fan_blank_s = 600.0
    quiet_floor_db = -55.0
    voice_ratio_min = 0.20
    cnn_threshold = None
    vote_k = None
    vote_n = None
    if args.approved_config is not None:
        import calibration_config
        try:
            approved_cfg, config_sha256, lock = calibration_config.load_active(args.approved_config)
        except (ValueError, OSError) as exc:
            parser.error(f'invalid --approved-config: {exc}')
        if args.cycle is not None and lock['cycle'] is not None and args.cycle != lock['cycle']:
            parser.error(f'--cycle {args.cycle} does not match active lock cycle {lock["cycle"]}')
        ears_cfg = approved_cfg['ears']
        fan_blank_s = float(ears_cfg['fan_blank_s'])
        quiet_floor_db = float(ears_cfg['quiet_floor_db'])
        cnn_threshold = float(ears_cfg['threshold'])
        vote_k = int(ears_cfg['vote_k'])
        vote_n = int(ears_cfg['vote_n'])
        behavior_cfg = calibration_config.get_behavior_settings(approved_cfg)
        voice_ratio_min = float(behavior_cfg['voice_ratio_min'])

    client = mqtt.Client()

    def publish(topic, payload):
        if args.offline:
            print(json.dumps({k: payload[k] for k in ('ts', 'audio_class', 'cnn_available', 'cnn_vote')}), flush=True)
        else:
            client.publish(topic, json.dumps(payload, allow_nan=False))

    daemon = AudioDaemon(
        publish,
        fan_blank_s=fan_blank_s,
        quiet_floor_db=quiet_floor_db,
        voice_ratio_min=voice_ratio_min,
        model_dir=args.model_dir,
        cnn_threshold=cnn_threshold,
        vote_k=vote_k,
        vote_n=vote_n,
        config_sha256=config_sha256,
        state_dir=args.approved_config,
        media_dir=args.calibration_dir,
        audio_media=args.audio_media,
        audio_sample_every=args.audio_sample_every,
    )
    if approved_cfg is not None:
        if daemon.cnn is None:
            parser.error('--approved-config requires a loaded audio model (--model-dir)')
        if daemon.cnn.digest != approved_cfg['models']['ears_sha256']:
            parser.error(
                f'loaded audio model digest {daemon.cnn.digest} != approved config '
                f'{approved_cfg["models"]["ears_sha256"]}'
            )

    active_threshold = daemon.cnn.vote.threshold if daemon.cnn else None
    active_vote = [daemon.cnn.vote.k, daemon.cnn.vote.n] if daemon.cnn else None
    daemon.exporter = calibration_export.optional(
        args,
        'audio',
        dict(name='TinyDistressCNN', version='audio_v1', sha256=SHA) if daemon.cnn else None,
        dict(
            sample_rate=TARGET_SR,
            capture_rate=args.capture_rate,
            window_s=args.window_s,
            threshold=active_threshold,
            vote=active_vote,
            fan_blank_s=fan_blank_s,
            quiet_floor_db=quiet_floor_db,
            voice_ratio_min=voice_ratio_min,
        ),
        config_sha256=config_sha256,
    )

    def on_message(_client, _userdata, msg):
        if msg.retain:
            return
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if msg.topic == "thermohuddle/telemetry/env":
            if not isinstance(data, dict) or 'ts' not in data:
                data = {'fan_on': None}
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
                pcm = None if overflow else rec[:, 0]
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
