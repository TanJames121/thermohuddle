"""Read-only NoIR worker. No frames stored unless --media-every with --calibration-dir; MQTT is opt-in."""
import argparse
from datetime import datetime, timezone
import json
import logging
import time
from pathlib import Path

TOPIC = 'thermohuddle/telemetry/vision'


def observation(result, ts, latency_ms, *, config_sha256=None, clumping_r_max=0.75, dispersion_r_min=1.15):
    meta = result['vision']
    points = result.get('chicks')
    valid = (meta.get('aruco_mapped') is True and meta.get('available', True) is True
             and meta.get('lighting_ok', True) is True and isinstance(points, list)
             and all(isinstance(p, (list, tuple)) and len(p) == 2 and
                     all(type(x) in (int, float) and -50 <= x <= 50 for x in p)
                     for p in points))
    count = len(points) if valid else None
    spatial = None
    if valid:
        import spatial_metrics
        pts_cm = spatial_metrics.from_normalized_square(points)
        spatial = spatial_metrics.classify_spatial_state(
            pts_cm,
            clumping_r_max=clumping_r_max,
            dispersion_r_min=dispersion_r_min,
        )
    return {'ts': ts, 'available': valid, 'chicks': points if valid else None,
            'count': count, 'raw_count': meta.get('raw_count', result.get('raw_count', count)),
            'latency_ms': latency_ms, 'aruco_mapped': meta.get('aruco_mapped', False),
            'model': meta.get('model'), 'observation_only': True,
            'smoothed_count': meta.get('smoothed_count') if valid else None,
            'track_ids': meta.get('track_ids') if valid else None,
            'possible_pileup': meta.get('possible_pileup') if valid else None,
            'spatial': spatial,
            'config_sha256': config_sha256}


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


def _save_frame_jpeg(cal_dir: Path, frame, ts: float):
    import cv2
    utc_compact = datetime.fromtimestamp(ts, timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
    rel = Path('media') / 'vision' / f'{utc_compact}.jpg'
    target = cal_dir / rel
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ok = cv2.imwrite(str(target), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return rel.as_posix() if ok else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--seconds', type=int, default=0, help='0 runs until stopped')
    import calibration_export
    calibration_export.add_options(parser)
    parser.add_argument('--approved-config', type=Path, default=None,
                        help='State dir for thermohuddle.config.v2')
    parser.add_argument('--score-floor', type=float, default=None,
                        help='Capture post-NMS boxes down to this score floor')
    parser.add_argument('--media-every', type=float, default=0.0,
                        help='Save JPEG to <calibration-dir>/media/vision every S seconds (0=off)')
    parser.add_argument('--cadence', type=float, default=1., help='minimum seconds per frame')
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error('negative duration')
    if args.media_every < 0:
        parser.error('negative --media-every')
    if args.media_every > 0 and args.calibration_dir is None:
        logging.warning('--media-every ignored without --calibration-dir')
        args.media_every = 0.0

    approved_cfg = None
    config_sha256 = None
    behavior_cfg = {'clumping_r_max': 0.75, 'dispersion_r_min': 1.15, 'voice_ratio_min': 0.20}
    if args.approved_config is not None:
        import calibration_config
        try:
            approved_cfg, config_sha256, lock = calibration_config.load_active(args.approved_config)
        except (ValueError, OSError) as exc:
            parser.error(f'invalid --approved-config: {exc}')
        if args.cycle is not None and lock['cycle'] is not None and args.cycle != lock['cycle']:
            parser.error(f'--cycle {args.cycle} does not match active lock cycle {lock["cycle"]}')
        behavior_cfg = calibration_config.get_behavior_settings(approved_cfg)

    from chicken_vision import ChickenVision
    from picamera2 import Picamera2
    import cohort as cohort_mod
    cfg = json.loads(args.config.read_text())
    det_opts = dict(cfg.get('detector', {}))
    if approved_cfg is not None:
        det_opts['confidence'] = approved_cfg['eyes']['counting_threshold']
        det_opts['iou'] = approved_cfg['eyes']['iou']
        det_opts['lighting_gates'] = approved_cfg['eyes']['lighting']
    if args.score_floor is not None:
        det_opts['score_floor'] = args.score_floor

    if 'model_dir' in cfg:
        from eyes_backend import load
        detector = load(cfg['model_dir'], **det_opts)
    else:
        detector = ChickenVision(Path(cfg['checkpoint']).expanduser(), **det_opts)

    if approved_cfg is not None and detector.digest != approved_cfg['models']['eyes_sha256']:
        parser.error(
            f'loaded vision model digest {detector.digest} != approved config '
            f'{approved_cfg["models"]["eyes_sha256"]}'
        )

    exporter = calibration_export.optional(args, 'vision', {
        'name': 'YOLO11n' if 'model_dir' in cfg else 'custom',
        'version': 'vision_v1' if 'model_dir' in cfg else None, 'sha256': detector.digest},
        dict(backend=detector.backend, image_size=detector.image_size, confidence=detector.confidence,
             iou=detector.iou, min_area=detector.min_area, day=detector.day,
             agnostic_nms=detector.agnostic_nms, augment=False,
             marker_targets_cm=detector.aruco_mapper.targets, lens=detector.lens is not None,
             clumping_r_max=behavior_cfg['clumping_r_max'],
             dispersion_r_min=behavior_cfg['dispersion_r_min']),
        config_sha256=config_sha256)
    controls = {'AeEnable': False, 'AwbEnable': False,
                'ExposureTime': int(cfg['exposure_us']), 'AnalogueGain': float(cfg['gain'])}
    if not 0 < controls['ExposureTime'] <= 33000 or not 1 <= controls['AnalogueGain'] <= 16:
        parser.error('check shutter/gain settings')
    run = EmptyRun()
    client = None
    last_media_at = None
    last_ack_at = None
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
                active_day = args.experiment_day
                if args.approved_config is not None:
                    cinfo = cohort_mod.evaluate_cohort(args.approved_config)
                    if cinfo['eligible_for_target'] and cinfo['day'] is not None:
                        detector.day = int(cinfo['day'])
                        if active_day is None:
                            active_day = int(cinfo['day'])
                frame = camera.capture_array('main')
                result = detector.predict(frame)
                now = time.monotonic()
                msg = observation(
                    result,
                    ts,
                    (now - before) * 1000,
                    config_sha256=config_sha256,
                    clumping_r_max=behavior_cfg['clumping_r_max'],
                    dispersion_r_min=behavior_cfg['dispersion_r_min'],
                )
                run.add(msg, now)
                if args.approved_config is not None and (last_ack_at is None or now - last_ack_at >= 5.0):
                    import calibration_config
                    try:
                        calibration_config.write_worker_ack(
                            args.approved_config,
                            'vision',
                            config_sha256=config_sha256,
                            model_sha256=detector.digest,
                            effective={
                                'counting_threshold': detector.confidence,
                                'iou': detector.iou,
                                'lighting': detector.lighting_gates,
                                'clumping_r_max': behavior_cfg['clumping_r_max'],
                                'dispersion_r_min': behavior_cfg['dispersion_r_min'],
                                'day': detector.day,
                            },
                            ts=ts,
                        )
                        last_ack_at = now
                    except OSError:
                        logging.exception('vision runtime ack write failed')
                if exporter:
                    media_rel = None
                    if args.media_every > 0 and (last_media_at is None or now - last_media_at >= args.media_every):
                        try:
                            media_rel = _save_frame_jpeg(exporter.folder, frame, ts)
                            if media_rel:
                                last_media_at = now
                        except Exception:
                            logging.exception('vision media save failed')
                    exporter.write(ts, result, msg['latency_ms'], media=media_rel, experiment_day=active_day)
                if client is not None:
                    client.publish(TOPIC, json.dumps(msg, allow_nan=False), retain=False)
                if run.frames == 1 or run.frames % 100 == 0:
                    print(json.dumps(run.report()), flush=True)
                time.sleep(max(0, args.cadence - (time.monotonic() - before)))
        except KeyboardInterrupt:
            pass
        finally:
            if client is not None:
                client.disconnect()
                client.loop_stop()
            print(json.dumps(run.report()), flush=True)


if __name__ == '__main__':
    main()
