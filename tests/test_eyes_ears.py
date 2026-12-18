import ast
import json
from pathlib import Path
import sys
import tempfile
import unittest
import numpy as np

PIPE = Path(__file__).resolve().parents[1] / 'pipeline'
sys.path.insert(0, str(PIPE))
import chick_distress_onnx as ears
from chicken_vision import ChickenVision

ROOT = Path.home() / 'thermohuddle-models'


class Contracts(unittest.TestCase):
    def test_probabilities(self):
        self.assertAlmostEqual(ears.probability([[10000, 10000]]), .5)
        self.assertEqual(ears.probability([[-1000, 1000]]), 1)
        for bad in ([[1, np.nan]], [0, 1], [[1, 2, 3]]):
            with self.assertRaises(ValueError):
                ears.probability(bad)

    def test_vote(self):
        v = ears.Vote()
        self.assertEqual([v.add(p, i) for i, p in enumerate([1, 0, .9059, 0, 1, 0])],
                         [None, None, None, None, True, False])
        self.assertIsNone(v.add(1, 9))
        self.assertIsNone(v.add(1, 9))
        self.assertEqual(len(v.history), 1)

    def test_manifest(self):
        for key, bad in [('classes', ['distress', 'not_distress']), ('threshold', .4),
                         ('feature_spec', {}), ('sha256', '0'*64), ('input_shape', [1,2])]:
            with self.assertRaises(ValueError):
                ears.validate(dict(ears.EXPECTED, **{key: bad}))

    def test_sensor_isolation(self):
        for file in ('th_sensord.py', 'th_sensord_core.py'):
            for node in ast.walk(ast.parse((PIPE/file).read_text())):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for name in ([node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]):
                        self.assertNotIn(name.split('.')[0], {'torch','onnxruntime','ultralytics','ncnn','chick_distress_onnx','chicken_vision','numpy','cv2','librosa'})

    @unittest.skipUnless((ROOT/'audio_v1/chick_distress.onnx').exists(), 'external audio bundle')
    def test_real_onnx(self):
        net = ears.Distress(ROOT/'audio_v1')
        p = net.predict(np.zeros(16000))
        self.assertTrue(0 <= p <= 1)
        with self.assertRaises(ValueError):
            net.predict(np.zeros(15999))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/'model_manifest.json').write_text(json.dumps(ears.EXPECTED))
            (Path(tmp)/'chick_distress.onnx').write_bytes(bytes(318215))
            with self.assertRaises(ValueError):
                ears.Distress(tmp)

    @unittest.skipUnless((ROOT/'vision_v1/best.onnx').exists(), 'external vision bundle')
    def test_real_eyes(self):
        import eyes_backend as eyes
        for backend in ('onnx', 'ncnn', 'pt'):
            with self.subTest(backend=backend):
                detector = eyes.load(ROOT/'vision_v1', backend, 640)
                self.assertEqual(detector.model.names, {0:'chick'})
                result = detector.predict(np.random.default_rng(1).integers(40,190,(320,320,3),dtype=np.uint8))
                self.assertIsNone(result['vision']['lame_ratio'])
                self.assertEqual(result['vision']['confidence_min'], .4)
        with self.assertRaises(ValueError):
            eyes.load(ROOT/'vision_v1', 'onnx', 320)
        with self.assertRaises(ValueError):
            ChickenVision(ROOT/'vision_v1/best.pt', expected_sha256='0'*64, single_class=True)
