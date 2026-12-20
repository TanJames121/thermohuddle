"""Section 4.3: offline preparation from local images only."""
import argparse
import hashlib
import json
import tempfile
from pathlib import Path

import cv2
import numpy as np

ORIGINS = ("real", "synthetic")


def images(folder):
    paths = sorted(p for p in folder.iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg"})
    if not paths:
        raise ValueError(f"no PNG/JPEG images in {folder}")
    return paths


def decode(path):
    frame = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if frame is None or frame.dtype != np.uint8:
        raise ValueError(f"expected readable 8-bit image: {path}")
    return frame


def gray(frame):
    return frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def calibrate(src, out, board, square_mm, origin):
    if origin not in ORIGINS or out.suffix != ".npz":
        raise ValueError("declare origin and use a new .npz file")
    if len(board) != 2 or min(board) < 3 or max(board) > 100:
        raise ValueError("expected 3–100 inner corners per axis")
    if not np.isfinite(square_mm) or not 0 < square_mm <= 1000:
        raise ValueError("square size must be in (0, 1000] mm")
    grid = np.zeros((board[0] * board[1], 3), np.float32)
    grid[:, :2] = np.mgrid[:board[0], :board[1]].T.reshape(-1, 2) * square_mm
    size = None
    views, used, rejected = [], [], []
    for path in images(src):
        frame = gray(decode(path))
        size = size or frame.shape[::-1]
        if size != frame.shape[::-1]:
            raise ValueError(f"mixed image sizes: {path}")
        found, points = cv2.findChessboardCorners(frame, tuple(board))
        if not found:
            rejected.append(path.name)
            continue
        points = cv2.cornerSubPix(frame, points, (5, 5), (-1, -1),
                                  (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, .001))
        if any(np.max(np.abs(points - prev)) < 1 for prev in views):
            rejected.append(path.name)
            continue
        views.append(points)
        used.append(path.name)
    if len(views) < 15:
        raise ValueError(f"need 15 distinct usable views; found {len(views)}, rejected {rejected}")
    rms, matrix, dist, _, _ = cv2.calibrateCamera([grid] * len(views), views, size, None, None)
    if (not all(np.isfinite(a).all() for a in (matrix, dist, rms))
            or min(matrix[0, 0], matrix[1, 1]) <= 0 or rms > 2):
        raise ValueError(f"invalid fit or RMS > 2 px: {rms}")
    with out.open("xb") as stream:
        np.savez(stream, camera_matrix=matrix, dist_coeffs=dist, image_size=size,
                 origin=origin, rms_px=rms, board=board, square_mm=square_mm,
                 used=used, rejected=np.asarray(rejected, dtype=str))
    return dict(origin=origin, image_size=size, rms_px=rms, used=len(used), rejected=rejected)


def collapse_labels(path):
    rows = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        cls, *coords = line.split()
        x, y, w, h = map(float, coords)
        if (cls not in {"0", "1", "2"} or not 0 < w <= 1 or not 0 < h <= 1
                or not w/2 <= x <= 1-w/2 or not h/2 <= y <= 1-h/2):
            raise ValueError(f"invalid chick box: {path}: {line}")
        rows.append("0 " + " ".join(coords) + "\n")
    if not rows:
        raise ValueError(f"no positive labels: {path}")
    return "".join(rows)


def simulate(frame, rng):
    mono = gray(frame).astype(np.float32)
    if frame.ndim == 3:
        mono = (mono + frame[:, :, 2]) / 2
    noisy = (mono - 128) * 1.1 + 128 + rng.normal(0, 3, mono.shape)
    return np.clip(noisy, 0, 255).astype(np.uint8)


def paste(frame, bird, rng):
    floor = gray(frame)
    height, width = floor.shape
    if bird.ndim != 3 or bird.shape[2] != 4 or not bird[:, :, 3].any():
        raise ValueError("need a visible RGBA cutout")
    left, top, w, h = cv2.boundingRect(bird[:, :, 3])
    bird = bird[top:top+h, left:left+w]
    if w > width or h > height:
        raise ValueError("cutout larger than background")
    x, y = rng.integers([width-w+1, height-h+1])
    alpha = bird[:, :, 3] / 255.0
    region = floor[y:y+h, x:x+w]
    region[:] = region * (1-alpha) + simulate(bird, rng) * alpha
    return floor, f"0 {(x+w/2)/width} {(y+h/2)/height} {w/width} {h/height}\n"


def prepare(src, out, origin, *, confirmed_empty=False, mode="negatives", cutout=None, seed=0):
    if out.exists():
        raise FileExistsError(str(out))
    if origin not in ORIGINS or (mode != "simulate" and not confirmed_empty):
        raise ValueError("declare origin and manually confirm empty backgrounds")
    if mode not in ("negatives", "simulate", "paste") or (mode == "paste") != (cutout is not None):
        raise ValueError("only paste requires a cutout")
    bird = decode(cutout) if cutout else None
    if cutout and cutout.resolve().parent == src.resolve():
        raise ValueError("keep cutout outside backgrounds")
    rng = np.random.default_rng(seed)
    result_origin = origin if mode == "negatives" else "synthetic"
    samples = []
    seen = set()
    paths = images(src)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        stage = Path(temp) / "dataset"
        (stage / "images").mkdir(parents=True)
        (stage / "labels").mkdir()
        for path in paths:
            frame = decode(path)
            sidecar = path.with_suffix(".txt")
            labels = ""
            if mode == "simulate":
                labels = collapse_labels(sidecar)
            elif sidecar.exists() and sidecar.read_text().strip():
                raise ValueError(f"nonempty negative annotation: {sidecar}")
            digest = hashlib.sha256(str(frame.shape).encode() + frame.tobytes()).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            stem = f"{result_origin}_{mode}_{digest}"
            if mode == "simulate":
                frame = simulate(frame, rng)
            elif mode == "paste":
                frame, labels = paste(frame, bird, rng)
            if not cv2.imwrite(str(stage / "images" / (stem + ".png")), frame):
                raise OSError(f"failed to write {stem}")
            (stage / "labels" / (stem + ".txt")).write_text(labels)
            samples.append(dict(stem=stem, source=path.name))
        report = dict(origin=result_origin, source_origin=origin, mode=mode, seed=seed,
                      cutout=cutout.name if cutout else None, classes=["chick"], unique=len(samples),
                      duplicates=len(paths)-len(samples),
                      real_negatives=len(samples) if result_origin == "real" else 0)
        (stage / "manifest.json").write_text(json.dumps(dict(report, samples=samples), indent=2))
        stage.rename(out)
    return report


def markers(out):
    if not hasattr(getattr(cv2, "aruco", None), "generateImageMarker"):
        raise ValueError("requires OpenCV with aruco.generateImageMarker")
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    out.mkdir()
    for i in range(4):
        tag = cv2.aruco.generateImageMarker(dictionary, i, 600)
        padded = np.pad(tag, 100, constant_values=255)
        if not cv2.imwrite(str(out / f"tag_{i}.png"), padded):
            raise OSError(f"failed to write marker {i}")
    return dict(dictionary="DICT_4X4_50", ids=list(range(4)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("markers").add_argument("out", type=Path)
    for name in ("calibrate", "negatives", "simulate", "paste"):
        cmd = modes.add_parser(name)
        cmd.add_argument("src", type=Path)
        cmd.add_argument("out", type=Path)
        cmd.add_argument("--origin", choices=ORIGINS, required=True)
        if name == "calibrate":
            cmd.add_argument("--board", nargs=2, type=int, required=True, metavar=("COLS", "ROWS"))
            cmd.add_argument("--square-mm", type=float, required=True)
        if name in ("negatives", "paste"):
            cmd.add_argument("--confirmed-empty", required=True, action="store_true")
        if name in ("simulate", "paste"):
            cmd.add_argument("--seed", type=int, default=0)
        if name == "paste":
            cmd.add_argument("--cutout", type=Path, required=True)
    args = vars(parser.parse_args())
    try:
        if args["mode"] == "markers":
            result = markers(args["out"])
        elif args["mode"] == "calibrate":
            del args["mode"]
            result = calibrate(**args)
        else:
            result = prepare(**args)
    except (OSError, ValueError, cv2.error) as exc:
        parser.error(str(exc))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
