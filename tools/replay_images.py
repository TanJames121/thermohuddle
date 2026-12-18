"""Practice/rehearsal only: replay still images through the pinned Eyes model.

Runs the pinned Eyes model over a folder of still images and writes schema-v2
vision records plus copied media so the bundle tool and dashboard review flow
can be rehearsed without a live brooder, chicks, or ArUco markers.

Results from practice images must NEVER be used to pick real brooder thresholds.
"""
import argparse
import json
from pathlib import Path
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))
import calibration_export

EXTS = {'.jpg', '.jpeg', '.png'}


def list_images(src) -> list[Path]:
    root = Path(src).expanduser()
    img_dir = root / 'images'
    target = img_dir if img_dir.is_dir() else root
    if not target.is_dir():
        return []
    return sorted(
        p for p in target.iterdir()
        if p.is_file() and p.suffix.lower() in EXTS
    )


def truth_count(path: Path):
    label = path.parent.parent / 'labels' / f'{path.stem}.txt'
    if not label.is_file():
        return None
    lines = [line for line in label.read_text(encoding='utf-8', errors='replace').splitlines() if line.strip()]
    return len(lines)


def replay(
    paths,
    out_dir,
    detector,
    read,
    *,
    start_ts=None,
    model=None,
    config=None,
    config_sha256=None,
    max_mb: float = 64.0,
    backups: int = 50,
    copy_media: bool = True,
) -> dict:
    out = Path(out_dir).expanduser()
    exporter = calibration_export.Exporter(
        out,
        'vision',
        None,
        None,
        model=model,
        config=dict(config or {}, origin='practice'),
        config_sha256=config_sha256,
        max_bytes=int(max_mb * 1024 * 1024),
        backups=backups,
    )
    base = time.time() if start_ts is None else float(start_ts)
    images = 0
    unreadable = 0
    invalid = 0
    labeled = 0
    err_sum = 0.0

    for i, path in enumerate(paths):
        path = Path(path)
        frame = read(path)
        if frame is None:
            unreadable += 1
            continue
        t0 = time.monotonic()
        result = detector.predict(frame)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)

        media = None
        if copy_media:
            rel = Path('media') / 'vision' / f'{i:05d}_{path.stem}{path.suffix.lower()}'
            dst = out / rel
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(path, dst)
            media = rel.as_posix()

        exporter.write(base + i, result, latency_ms, media=media)
        images += 1
        valid = bool(result['vision']['available'])
        if not valid:
            invalid += 1
        truth = truth_count(path)
        if truth is not None and valid:
            labeled += 1
            err_sum += abs(result['count'] - truth)

    return {
        'images': images,
        'unreadable': unreadable,
        'invalid': invalid,
        'labeled': labeled,
        'mae': round(err_sum / labeled, 4) if labeled else None,
        'out': str(out),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('src', type=Path, help='Folder of still images (or dataset split with images/ and labels/)')
    parser.add_argument('--out', type=Path, required=True, help='Empty or new output directory for vision.jsonl and media/')
    parser.add_argument('--models', type=Path, default=Path.home() / 'thermohuddle-models' / 'vision_v1',
                        help='Pinned vision_v1 model directory')
    parser.add_argument('--backend', choices=('onnx', 'ncnn', 'pt'), default='onnx')
    parser.add_argument('--confidence', type=float, default=0.40)
    parser.add_argument('--score-floor', type=float, default=0.05)
    parser.add_argument('--approved-config', type=Path, default=None,
                        help='Optional calibration_config state dir (thermohuddle.config.v2)')
    parser.add_argument('--limit', type=int, default=0, help='Max images to process (0 = all)')
    parser.add_argument('--no-media', action='store_true', help='Skip copying media files into out/media/vision/')
    args = parser.parse_args(argv)

    if args.limit < 0:
        parser.error('--limit must be >= 0')
    out = args.out.expanduser()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        parser.error(f'--out already exists and is non-empty: {out}')
    paths = list_images(args.src)
    if not paths:
        parser.error(f'no images found under {args.src}')
    if args.limit > 0:
        paths = paths[:args.limit]

    confidence = args.confidence
    extra = {}
    config_sha256 = None
    if args.approved_config is not None:
        import calibration_config
        try:
            approved_cfg, config_sha256, _lock = calibration_config.load_active(args.approved_config)
        except (ValueError, OSError) as exc:
            parser.error(f'invalid --approved-config: {exc}')
        confidence = approved_cfg['eyes']['counting_threshold']
        extra['iou'] = approved_cfg['eyes']['iou']
        extra['lighting_gates'] = approved_cfg['eyes']['lighting']

    import cv2
    from eyes_backend import load

    detector = load(
        args.models,
        args.backend,
        640,
        confidence=confidence,
        score_floor=args.score_floor,
        **extra,
    )
    model = {'name': 'YOLO11n', 'version': 'vision_v1', 'sha256': detector.digest}
    config = {
        'source': str(args.src),
        'backend': args.backend,
        'confidence': confidence,
        'score_floor': args.score_floor,
    }
    summary = replay(
        paths,
        out,
        detector,
        lambda p: cv2.imread(str(p), cv2.IMREAD_COLOR),
        model=model,
        config=config,
        config_sha256=config_sha256,
        copy_media=not args.no_media,
    )
    print(json.dumps(summary, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
