"""Optional local metadata only. One writer per stream and directory."""
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path


def add_options(parser):
    parser.add_argument('--calibration-dir', type=Path)
    parser.add_argument('--cycle', type=int, choices=(1,2,3))
    parser.add_argument('--experiment-day', type=int)


def optional(args, stream, model, config):
    if args.calibration_dir is None:
        return None
    try:
        return Exporter(args.calibration_dir, stream, args.cycle, args.experiment_day,
                        model=model, config=config)
    except OSError as exc:
        logging.warning('Calibration export disabled: %s', exc)
        return None


class Exporter:
    def __init__(self, folder, stream, cycle, day, *, model=None, config=None, max_bytes=2097152):
        if stream not in ('vision','audio') or cycle not in (None,1,2,3) or (day is not None and day < 1):
            raise ValueError('invalid experiment identifiers')
        folder = Path(folder).expanduser()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = folder/(stream+'.jsonl')
        self.max_bytes = max_bytes
        self.base = dict(schema_version=1, stream=stream, cycle=cycle, experiment_day=day,
                         model=model, config=config, human_labels=None)

    def write(self, ts, data, latency_ms, env=None):
        if self.base['stream'] == 'vision':
            meta = data['vision']
            valid = meta['available']
            pred = dict(count=data['count'] if valid else None, boxes=data['boxes'] if valid else None,
                        candidate_scores=data.get('candidate_scores') if valid else None,
                        lighting_ok=meta['lighting_ok'], lighting_reason=meta['lighting_reason'],
                        mapped=meta['aruco_mapped'])
        else:
            pred = {k:data.get(k) for k in ('audio_class','audio_valid','fan_blanked','cnn_available',
                    'cnn_probability','cnn_vote','cnn_corroborated','cnn_windows')}
        sensors = None
        if env is not None:
            sensors = {'available':env.get('available'), 'fan_on':env.get('fan_on')}
            for k in ('ambient_temp_c','pv_c'):
                v = env.get(k)
                sensors[k] = v if type(v) in (int,float) and -40 < v < 85 else None
        record = dict(self.base, utc=datetime.fromtimestamp(ts,timezone.utc).isoformat(),
                      prediction=pred, sensors=sensors, latency_ms=latency_ms)
        try:
            blob = (json.dumps(record,allow_nan=False,separators=(',',':'))+'\n').encode()
            if len(blob) > self.max_bytes:
                raise ValueError('record exceeds limit')
            if self.path.exists() and self.path.stat().st_size+len(blob)>self.max_bytes:
                for i in (3,2,1):
                    src = Path(str(self.path)+'.'+str(i-1)) if i>1 else self.path
                    if src.exists():
                        src.replace(str(self.path)+'.'+str(i))
            flags = os.O_CREAT|os.O_WRONLY|os.O_APPEND|getattr(os,'O_NOFOLLOW',0)
            with os.fdopen(os.open(self.path,flags,0o600),'ab') as f:
                f.write(blob)
        except (OSError,ValueError,TypeError):
            logging.exception('calibration record skipped')
