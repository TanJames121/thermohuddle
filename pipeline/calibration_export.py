"""Optional local metadata only. One writer per stream and directory."""
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path


def add_options(parser):
    parser.add_argument('--calibration-dir', type=Path)
    parser.add_argument('--cycle', type=int, choices=(1, 2, 3, 4))
    parser.add_argument('--experiment-day', type=int)
    parser.add_argument('--calibration-max-mb', type=float, default=2.0)
    parser.add_argument('--calibration-backups', type=int, default=3)


def optional(args, stream, model, config, *, config_sha256=None):
    if args.calibration_dir is None:
        return None
    max_mb = getattr(args, 'calibration_max_mb', 2.0)
    backups = getattr(args, 'calibration_backups', 3)
    try:
        return Exporter(
            args.calibration_dir,
            stream,
            args.cycle,
            args.experiment_day,
            model=model,
            config=config,
            config_sha256=config_sha256,
            max_bytes=int(max_mb * 1024 * 1024),
            backups=int(backups),
        )
    except (OSError, ValueError) as exc:
        logging.warning('Calibration export disabled: %s', exc)
        return None


class Exporter:
    def __init__(
        self,
        folder,
        stream,
        cycle,
        day,
        *,
        model=None,
        config=None,
        config_sha256=None,
        max_bytes=2097152,
        backups=3,
    ):
        if stream not in ('vision', 'audio') or cycle not in (None, 1, 2, 3, 4) or (day is not None and day < 1):
            raise ValueError('invalid experiment identifiers')
        if max_bytes < 256 or backups < 1:
            raise ValueError('invalid rotation settings')
        folder = Path(folder).expanduser()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.folder = folder
        self.path = folder / (stream + '.jsonl')
        self.max_bytes = int(max_bytes)
        self.backups = int(backups)
        self.base = dict(
            schema_version=2,
            stream=stream,
            cycle=cycle,
            experiment_day=day,
            config_sha256=config_sha256,
            model=model,
            config=config,
            human_labels=None,
        )

    def write(self, ts, data, latency_ms, env=None, *, media=None, experiment_day=None):
        if self.base['stream'] == 'vision':
            meta = data['vision']
            valid = meta['available']
            mapped = bool(meta['aruco_mapped'])
            pred = dict(
                count=data['count'] if valid else None,
                boxes=data['boxes'] if valid else None,
                scored_boxes=data.get('scored_boxes') if valid else None,
                scored_points_cm=data.get('scored_points_cm') if (valid and mapped) else None,
                score_floor=data.get('score_floor'),
                candidate_scores=data.get('candidate_scores') if valid else None,
                lighting_ok=meta['lighting_ok'],
                lighting_reason=meta['lighting_reason'],
                mapped=mapped,
                quality=meta.get('quality'),
                media=media,
            )
        else:
            pred = {
                k: data.get(k)
                for k in (
                    'audio_class',
                    'audio_valid',
                    'fan_blanked',
                    'chick_voice',
                    'cnn_available',
                    'cnn_probability',
                    'cnn_vote',
                    'cnn_corroborated',
                    'cnn_windows',
                    'level_db',
                    'peak_hz',
                    'distress_ratio',
                )
            }
            pred['media'] = media
        sensors = None
        if env is not None:
            sensors = {'available': env.get('available'), 'fan_on': env.get('fan_on')}
            for k in ('ambient_temp_c', 'pv_c'):
                v = env.get(k)
                sensors[k] = v if type(v) in (int, float) and -40 < v < 85 else None
        base_fields = dict(self.base)
        if experiment_day is not None:
            base_fields['experiment_day'] = int(experiment_day)
        record = dict(
            base_fields,
            utc=datetime.fromtimestamp(ts, timezone.utc).isoformat(),
            prediction=pred,
            sensors=sensors,
            latency_ms=latency_ms,
        )
        try:
            blob = (json.dumps(record, allow_nan=False, separators=(',', ':')) + '\n').encode()
            if len(blob) > self.max_bytes:
                raise ValueError('record exceeds limit')
            if self.path.exists() and self.path.stat().st_size + len(blob) > self.max_bytes:
                for i in range(self.backups, 0, -1):
                    src = Path(str(self.path) + '.' + str(i - 1)) if i > 1 else self.path
                    if src.exists():
                        src.replace(str(self.path) + '.' + str(i))
            flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
            with os.fdopen(os.open(self.path, flags, 0o600), 'ab') as f:
                f.write(blob)
        except (OSError, ValueError, TypeError):
            logging.exception('calibration record skipped')
