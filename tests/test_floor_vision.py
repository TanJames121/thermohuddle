import unittest
from unittest.mock import patch
import importlib.util
import numpy as np
from pipeline import chicken_vision as cv


class FloorVision(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'needs OpenCV')
    def test_inset_and_cache_expiry(self):
        mapper = cv.ArucoBoxMapper((90, 70))
        frame = np.zeros((400, 500, 3), np.uint8)
        marks = {0:(25,25), 1:(475,25), 2:(25,375), 3:(475,375)}
        with patch.object(cv, 'detect_aruco_markers', return_value=marks):
            h = mapper.update(frame)['homography']
            self.assertEqual(cv.map_point_homography(25, 25, h), (-45, -35))
            self.assertEqual(cv.positions_from_boxes([[20,20,30,30,.9,0]],500,400,h), [[-45,-43.75]])
        with patch.object(cv, 'detect_aruco_markers', return_value={}):
            for _ in range(6):
                state = mapper.update(frame)
            self.assertFalse(state['mapped'])

    def test_association_and_zero(self):
        tracker = cv.BoxTracks()
        a = [0,0,20,20,.9,0]
        b = [30,30,50,50,.8,0]
        ids, _ = tracker.step([a,b])
        self.assertEqual(tracker.step([b,a])[0], ids[::-1])
        self.assertEqual(tracker.step([a])[1], 2)
        self.assertEqual(tracker.step([]), ([],0))

    @unittest.skipUnless(importlib.util.find_spec('ultralytics'), 'needs YOLO')
    def test_roi_and_lighting(self):
        import tempfile
        import hashlib
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td, patch('ultralytics.YOLO') as model:
            weights = Path(td)/'fixture.pt'
            weights.write_bytes(b'fixture')
            model.return_value.names = {0: 'chick'}
            detector = cv.ChickenVision(weights, single_class=True,
                expected_sha256=hashlib.sha256(b'fixture').hexdigest())
            blank = np.zeros((400,500,3),np.uint8)
            self.assertFalse(detector.predict(blank)['vision']['available'])
            model.return_value.predict.assert_not_called()
            model.return_value.predict.return_value[0].boxes.data.cpu.return_value.tolist.return_value = [[90,70,110,90,.8,0]]
            marks = {0:(150,120), 1:(350,120), 2:(150,280), 3:(350,280)}
            with patch.object(cv,'detect_aruco_markers',return_value=marks):
                result = detector.predict(np.random.default_rng(4).integers(30,180,blank.shape,dtype=np.uint8))
            self.assertEqual(result['chicks'], [[0,0]])
            call = model.return_value.predict.call_args
            self.assertFalse(call.kwargs['augment'])
            self.assertEqual(call.args[0].shape, (160,200,3))

    def test_noise_floor(self):
        self.assertEqual(cv.filter_detections([[1,1,2,2,.9,0]],640,480,min_area=10), ([],[]))
