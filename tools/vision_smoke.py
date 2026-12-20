"""Time the actual CPU checkpoint on a synthetic marked floor. Not a rig gate."""
from pathlib import Path
import sys
import time
import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))
from chicken_vision import ChickenVision


def main():
    detector = ChickenVision(Path.home() / 'CameraModel/best.pt')
    frame = np.random.default_rng(8).integers(75, 125, (720, 1280, 3), dtype=np.uint8)
    tags = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    for i, (x, y) in enumerate([(260,80), (960,80), (260,640), (960,640)]):
        frame[y-45:y+45, x-45:x+45] = 255
        frame[y-32:y+32, x-32:x+32] = cv2.aruco.generateImageMarker(tags, i, 64)[:,:,None]
    for size in (320, 384, 640):
        detector.image_size = size
        times = []
        for _ in range(11):
            t = time.monotonic()
            result = detector.predict(frame)
            times.append((time.monotonic()-t)*1000)
            if not np.allclose(result['aruco_detected_pixels'][0], [259.5, 79.5], atol=1):
                raise RuntimeError('incorrect HD marker rescaling')
            if result['count'] or not result['vision']['aruco_mapped'] or not result['vision']['available']:
                raise RuntimeError('invalid synthetic marked-floor prediction')
        print(f'{size}: first={times[0]:.1f} warm median={np.median(times[1:]):.1f} max={max(times[1:]):.1f} ms')


if __name__ == '__main__':
    main()
