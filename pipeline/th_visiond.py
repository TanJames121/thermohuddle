"""Read-only NoIR worker. No frames stored; MQTT is opt-in."""
import argparse
import json
import time
from pathlib import Path

TOPIC = 'thermohuddle/telemetry/vision'


def observation(result, ts, latency_ms):
    meta = result['vision']
    points = result.get('chicks')
    valid = (meta.get('aruco_mapped') is True and meta.get('available', True) is True
             and meta.get('lighting_ok', True) is True and isinstance(points, list)
             and all(isinstance(p, (list, tuple)) and len(p) == 2 and
                     all(type(x) in (int, float) and -50 <= x <= 50 for x in p)
                     for p in points))
    count = len(points) if valid else None
    return {'ts': ts, 'available': valid, 'chicks': points if valid else None,
            'count': count, 'raw_count': meta.get('raw_count', result.get('raw_count', count)),
            'latency_ms': latency_ms, 'aruco_mapped': meta.get('aruco_mapped', False),
            'model': meta.get('model'), 'observation_only': True,
            'smoothed_count': meta.get('smoothed_count') if valid else None,
            'track_ids': meta.get('track_ids') if valid else None,
            'possible_pileup': meta.get('possible_pileup') if valid else None}


class EmptyRun:
    """Screening only; cannot certify the scene, lighting, or physical setup."""
    def __init__(self):
        self.frames = self.invalid = self.positive = self.gaps = 0
        self.start = self.last = None
        self.worst = 0.0

    def add(self, msg, now):
        if self.start is None:
            self.start = now
        elif not 0 < now - self.last <= 2:
            self.gaps += 1
        self.last = now
        self.frames += 1
        self.worst = max(self.worst, msg['latency_ms'])
        if not msg['available'] or msg['raw_count'] is None:
            self.invalid += 1
        elif msg['raw_count'] or msg['count']:
            self.positive += 1

    def report(self):
        duration = self.last - self.start if self.frames else 0
        return {'duration_s': duration, 'frames': self.frames, 'invalid': self.invalid,
                'positive_frames': self.positive, 'gaps': self.gaps, 'max_ms': self.worst,
                'empty_candidate': duration >= 600 and not (self.invalid or self.positive or self.gaps),
                'latency_candidate': bool(self.frames and not self.invalid and self.worst <= 150)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--seconds', type=int, default=0, help='0 runs until stopped')
    import calibration_export
    calibration_export.add_options(parser)
    parser.add_argument('--cadence', type=float, default=1., help='minimum seconds per frame')
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error('negative duration')
    from chicken_vision import ChickenVision
    from picamera2 import Picamera2
    cfg = json.loads(args.config.read_text())
    if 'model_dir' in cfg:
        from eyes_backend import load
        detector = load(cfg['model_dir'], **cfg.get('detector', {}))
    else:
        detector = ChickenVision(Path(cfg['checkpoint']).expanduser(), **cfg.get('detector', {}))
    exporter = calibration_export.optional(args, 'vision', {
        'name':'YOLO11n' if 'model_dir' in cfg else 'custom',
        'version':'vision_v1' if 'model_dir' in cfg else None, 'sha256':detector.digest},
        dict(backend=detector.backend, image_size=detector.image_size, confidence=detector.confidence,
             iou=detector.iou, min_area=detector.min_area, day=detector.day,
             agnostic_nms=detector.agnostic_nms, augment=False,
             marker_targets_cm=detector.aruco_mapper.targets, lens=detector.lens is not None))
    controls = {'AeEnable': False, 'AwbEnable': False,
                'ExposureTime': int(cfg['exposure_us']), 'AnalogueGain': float(cfg['gain'])}
    if not 0 < controls['ExposureTime'] <= 33000 or not 1 <= controls['AnalogueGain'] <= 16:
        parser.error('check shutter/gain settings')
    run = EmptyRun()
    client = None
    with Picamera2() as camera:
        # Picamera2 RGB888 yields B,G,R bytes on little-endian Pi.
        camera.configure(camera.create_video_configuration(
            main={'size': (1280, 720), 'format': 'RGB888'}, controls=controls, queue=False))
        camera.start()
        try:
            if args.publish:
                import paho.mqtt.client as mqtt
                client = mqtt.Client()
                client.connect_async('localhost', 1883, 30)
                client.loop_start()
            started = time.monotonic()
            while not args.seconds or time.monotonic() - started < args.seconds:
                before = time.monotonic()
                ts = time.time()
                result = detector.predict(camera.capture_array('main'))
                now = time.monotonic()
                msg = observation(result, ts, (now - before) * 1000)
                run.add(msg, now)
                if exporter:
                    exporter.write(ts, result, msg['latency_ms'])
                if client is not None:
                    client.publish(TOPIC, json.dumps(msg, allow_nan=False), retain=False)
                if run.frames == 1 or run.frames % 100 == 0:
                    print(json.dumps(run.report()), flush=True)
                time.sleep(max(0, args.cadence - (time.monotonic()-before)))
        except KeyboardInterrupt:
            pass
        finally:
            if client is not None:
                client.disconnect()
                client.loop_stop()
            print(json.dumps(run.report()), flush=True)


if __name__ == '__main__':
    main()
