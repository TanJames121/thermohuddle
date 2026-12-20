import json
import tempfile
import unittest
from pathlib import Path

try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = None


@unittest.skipUnless(cv2, "needs OpenCV and NumPy")
class PreBuyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / "inputs"
        self.src.mkdir()
        self.out = self.root / "result"

    def test_chessboards(self):
        from tools.prebuy import calibrate
        y, x = np.indices((240, 320))
        board = (((x // 40 + y // 40) % 2) * 255).astype(np.uint8)
        rect = np.float32([[0, 0, 0], [320, 0, 0], [320, 240, 0], [0, 240, 0]])
        k = np.array([[580., 0, 320], [0, 580., 240], [0, 0, 1]])
        for i in range(15):
            pose = np.array([.12 * (i % 5 - 2), .21 * (i // 5 - 1), .02 * i])
            pts, _ = cv2.projectPoints(rect, pose, np.array([-140., -125., 580.]), k, None)
            warp = cv2.getPerspectiveTransform(rect[:, :2].copy(), pts.reshape(4, 2))
            frame = cv2.warpPerspective(board, warp, (640, 480), borderValue=175)
            cv2.imwrite(str(self.src / f"{i}.png"), frame)
        path = self.root / "synthetic.npz"
        calibrate(self.src, path, (7, 5), 20, "synthetic")
        with np.load(path, allow_pickle=False) as data:
            np.testing.assert_array_equal(data["image_size"], [640, 480])
            self.assertAlmostEqual(data["camera_matrix"][0, 0], 580, delta=20)
            self.assertEqual(data["dist_coeffs"].size, 5)
            self.assertEqual(data["origin"], "synthetic")
            self.assertLess(data["rms_px"], 1)

    def test_invalid_calibration(self):
        from tools.prebuy import calibrate
        path = self.root / "bad.npz"
        for i in range(2):
            cv2.imwrite(str(self.src / f"{i}.png"), np.zeros((100+i, 100), np.uint8))
            with self.assertRaisesRegex(ValueError, "15|size"):
                calibrate(self.src, path, (7, 5), 20, "real")
        with self.assertRaises(ValueError):
            calibrate(self.src, path, (7, 5), float("nan"), "real")
        self.assertFalse(path.exists())

    def test_negatives(self):
        from tools.prebuy import prepare
        for name in ("floor", "duplicate"):
            cv2.imwrite(str(self.src / f"{name}.png"), np.full((40, 60), 33, np.uint8))
        prepare(self.src, self.out, "synthetic", confirmed_empty=True)
        meta = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(meta["real_negatives"], 0)
        self.assertEqual(len(meta["samples"]), 1)
        self.assertEqual(next((self.out / "labels").glob("*.txt")).read_bytes(), b"")
        with self.assertRaises(FileExistsError):
            prepare(self.src, self.out, "synthetic", confirmed_empty=True)

    def test_bad_negative(self):
        from tools.prebuy import prepare
        cv2.imwrite(str(self.src / "x.png"), np.zeros((25, 25), np.uint8))
        with self.assertRaises(ValueError):
            prepare(self.src, self.out, "real")
        (self.src / "x.txt").write_text("1 .5 .5 .1 .2")
        with self.assertRaises(ValueError):
            prepare(self.src, self.out, "real", confirmed_empty=True)
        (self.src / "x.txt").unlink()
        (self.src / "z.png").write_bytes(b"broken")
        with self.assertRaises(ValueError):
            prepare(self.src, self.out, "real", confirmed_empty=True)
        self.assertFalse(self.out.exists())

    def test_simulation(self):
        from tools.prebuy import prepare
        cv2.imwrite(str(self.src / "bird.png"), np.full((40, 60, 3), 100, np.uint8))
        label = self.src / "bird.txt"
        for row in ("", "1 nan .5 .5 .5", "1 .1 .5 .5 .5", "3 .5 .5 .5 .5"):
            label.write_text(row)
            with self.assertRaises(ValueError):
                prepare(self.src, self.out, "real", mode="simulate")
        label.write_text("2 .5 .5 .5 .5")
        report = prepare(self.src, self.out, "real", mode="simulate")
        self.assertEqual(report["origin"], "synthetic")
        self.assertEqual(next((self.out / "labels").glob("*")).read_text().split()[0], "0")
        frame = cv2.imread(str(next((self.out / "images").glob("*"))), -1)
        self.assertEqual(frame.shape, (40, 60))
        self.assertGreater(frame.std(), 0)

    def test_paste(self):
        from tools.prebuy import prepare
        cv2.imwrite(str(self.src / "floor.png"), np.zeros((40, 60), np.uint8))
        cut = self.root / "cut.png"
        bird = np.full((12, 16, 4), 255, np.uint8)
        bird[:, :4, 3] = 0
        cv2.imwrite(str(cut), bird)
        report = prepare(self.src, self.out, "real", mode="paste", cutout=cut, confirmed_empty=True)
        self.assertEqual(report["real_negatives"], 0)
        frame = cv2.imread(str(next((self.out / "images").glob("*"))), -1)
        x, y, w, h = cv2.boundingRect(frame)
        self.assertEqual((w, h), (12, 12))
        row = next((self.out / "labels").glob("*")).read_text()
        np.testing.assert_allclose(np.fromstring(row, sep=" "),
                                   [0, (x+6)/60, (y+6)/40, w/60, h/40])

    @unittest.skipUnless(hasattr(getattr(cv2, "aruco", None), "ArucoDetector"), "needs ArUco")
    def test_marker_ids(self):
        from tools.prebuy import markers
        markers(self.out)
        detector = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50))
        for i in range(4):
            frame = cv2.imread(str(self.out / f"tag_{i}.png"), 0)
            _, ids, _ = detector.detectMarkers(frame)
            self.assertEqual(ids.flatten().tolist(), [i])
