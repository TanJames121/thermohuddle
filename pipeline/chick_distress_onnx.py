"""Pinned audio_v1 inference. No torch, downloaded modules or audio I/O."""
from collections import deque
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import audio_features as features

SHA = '1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55'
FEATURE_SHA = 'ecdad86bcf8f19f64777b962f33cd5bc5355071d8063f9b6be4ec21d3860b108'
EXPECTED = dict(model_name='chick-distress-onnx', version='audio_v1', sha256=SHA,
                param_count=79090, input_name='logmel', input_shape=['N',1,64,98],
                classes=['not_distress','distress'], feature_spec=features.FEATURE_SPEC,
                threshold=.9059, vote={'k':3,'n':5})


def validate(manifest):
    for key, value in EXPECTED.items():
        if manifest.get(key) != value:
            raise ValueError('audio manifest mismatch: ' + key)
    if manifest.get('output_name', 'logits') != 'logits':
        raise ValueError('audio output mismatch')


def probability(logits):
    x = np.asarray(logits, dtype=np.float64)
    if x.shape != (1, 2) or not np.isfinite(x).all():
        raise ValueError('invalid logits')
    y = np.exp(x - x.max())
    return float(y[0, 1] / y.sum())


class Vote:
    def __init__(self, threshold=.9059, k=3, n=5):
        if not (0 < threshold <= 1) or not (isinstance(k, int) and isinstance(n, int) and 1 <= k <= n <= 10):
            raise ValueError('invalid vote parameters')
        self.threshold = float(threshold)
        self.k = k
        self.n = n
        self.history = deque(maxlen=n)
        self.last = None

    def reset(self):
        self.history.clear()
        self.last = None

    def add(self, p, end):
        if not (0 <= p <= 1 and math.isfinite(end)):
            self.reset()
            raise ValueError('invalid evidence')
        if self.last is not None and abs(end - self.last - 1) > .10:
            self.reset()
        self.last = end
        self.history.append(p >= self.threshold)
        return sum(self.history) >= self.k if len(self.history) == self.n else None


class Distress:
    def __init__(self, directory, *, threshold=None, vote_k=None, vote_n=None):
        root = Path(directory).expanduser()
        manifest = json.loads((root/'model_manifest.json').read_text())
        validate(manifest)
        data = (root/'chick_distress.onnx').read_bytes()
        if len(data) != 318215 or hashlib.sha256(data).hexdigest() != SHA:
            raise ValueError('audio checkpoint mismatch')
        if hashlib.sha256(Path(features.__file__).read_bytes().replace(b'\r\n',b'\n')).hexdigest() != FEATURE_SHA:
            raise ValueError('preprocessing mismatch')
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(data, options, providers=['CPUExecutionProvider'])
        inp, = self.session.get_inputs()
        out, = self.session.get_outputs()
        if (inp.name != 'logmel' or out.name != 'logits' or inp.type != 'tensor(float)'
                or out.type != inp.type or inp.shape != ['batch', 1, 64, 98]
                or out.shape != ['batch', 2]):
            raise ValueError('audio tensor signature mismatch')
        self.digest = SHA
        self.vote = Vote(
            manifest['threshold'] if threshold is None else threshold,
            k=manifest['vote']['k'] if vote_k is None else vote_k,
            n=manifest['vote']['n'] if vote_n is None else vote_n,
        )

    def predict(self, samples):
        x = np.asarray(samples, dtype=np.float32)
        if x.shape != (16000,) or not np.isfinite(x).all():
            raise ValueError('expected one second of finite mono PCM')
        mel = features.logmel_16k(x)[None, None]
        return probability(self.session.run(['logits'], {'logmel':mel})[0])
