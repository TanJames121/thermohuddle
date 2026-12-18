import json
import sys
import tempfile
import unittest
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'pipeline'))
from th_audiod import AudioDaemon
from chick_distress_onnx import Vote


class Stub:
    def __init__(self):
        self.vote = Vote()
        self.seen = []

    def predict(self, samples):
        self.seen.append(round(float(samples[0]), 2))
        return .99


class Observation(unittest.TestCase):
    def test_three_second_and_masks(self):
        d = AudioDaemon(lambda *_: None)
        d.cnn = Stub()
        d.on_env({'fan_on':False,'ts':1},now=1)
        d.on_vision({'count':2,'ts':1},now=1)
        pcm = np.repeat([.01,.02,.03],16000)
        self.assertIsNone(d.process_pcm(pcm, now=4)['cnn_vote'])
        self.assertTrue(d.process_pcm(pcm, now=7)['cnn_vote'])
        self.assertEqual(d.cnn.seen, [.01,.02,.03]*2)
        d.on_env({'fan_on':True,'ts':8},now=8)
        d.on_env({'fan_on':False,'ts':9},now=9)
        masked = d.process_pcm(pcm, now=10)
        self.assertEqual(masked['audio_class'], 'FAN_MASKED')
        self.assertIsNone(masked['cnn_probability'])
        self.assertFalse(d.cnn.vote.history)

    def test_fallback_gap_and_empty(self):
        d = AudioDaemon(lambda *_: None, model_dir='missing-model-dir')
        self.assertFalse(d.process_pcm(np.ones(16000),now=1)['cnn_available'])
        d.cnn = Stub()
        d.on_env({'fan_on':False,'ts':1},now=1)
        d.on_vision({'count':0,'ts':1},now=1)
        d.process_pcm(np.ones(48000),now=4)
        self.assertFalse(d.process_pcm(np.ones(48000),now=7)['cnn_corroborated'])
        self.assertIsNone(d.process_pcm(None,now=8)['audio_class'])
        self.assertFalse(d.cnn.vote.history)
        self.assertIsNone(d.process_pcm(np.ones(16000),now=9)['cnn_vote'])

    def test_unknown_and_empty_reset(self):
        d = AudioDaemon(lambda *_: None)
        d.cnn = Stub()
        d.on_vision({'count':2,'ts':1},now=1)
        d.on_env({'ts':1,'fan_on':False},now=1)
        d.process_pcm(np.ones(48000),now=4)
        d.on_env({'ts':5,'fan_on':None},now=5)
        self.assertFalse(d.cnn.vote.history)
        d.on_env({'ts':6,'fan_on':False},now=6)
        self.assertTrue(d.process_pcm(np.ones(16000),now=7)['fan_blanked'])

    def test_vision_record(self):
        from calibration_export import Exporter
        with tempfile.TemporaryDirectory() as tmp:
            e = Exporter(tmp, 'vision', None, None)
            data = dict(count=0, boxes=[], candidate_scores=[], vision=dict(
                lighting_ok=False, available=False, lighting_reason='dark', aruco_mapped=False))
            e.write(100,data,3)
            record = json.loads((Path(tmp)/'vision.jsonl').read_text())
            self.assertIsNone(record['prediction']['count'])
            self.assertIsNone(record['human_labels'])

    def test_offline_capture_no_mqtt(self):
        from unittest.mock import patch
        import th_audiod
        import importlib.util
        if not all(importlib.util.find_spec(x) for x in ('sounddevice','paho','scipy')):
            self.skipTest('capture dependencies missing')
        samples = np.ones((144000,1), dtype=np.float32)
        with patch.object(sys,'argv',['worker','--offline','--blocks','2','--capture-rate','48000']), \
             patch('sounddevice.InputStream') as stream, patch('paho.mqtt.client.Client') as client, \
             patch.object(AudioDaemon,'process_pcm') as process:
            read = stream.return_value.__enter__.return_value.read
            read.side_effect = [(samples,False),(samples,True)]
            self.assertEqual(th_audiod.main(),0)
            self.assertEqual(process.call_args_list[0].args[0].shape,(48000,))
            self.assertIsNone(process.call_args_list[1].args[0])
            client.return_value.connect_async.assert_not_called()
            client.return_value.publish.assert_not_called()

    def test_fan_missing_within_capture_block(self):
        d = AudioDaemon(lambda *_: None)
        d.cnn = Stub()
        d.on_env({'ts':1,'fan_on':True},now=1)
        d.on_env({'ts':601,'fan_on':False},now=601)
        result = d.process_pcm(np.ones(48000),now=602)
        self.assertTrue(result['fan_blanked'])
        self.assertFalse(d.cnn.vote.history)

    def test_bad_timestamp_recovery(self):
        d = AudioDaemon(lambda *_: None)
        d.cnn = Stub()
        d.on_env({'ts':'invalid','fan_on':True},now=10)
        d.on_env({'ts':11,'fan_on':False},now=11)
        self.assertTrue(d.process_pcm(np.ones(48000),now=12)['fan_blanked'])
        d.on_env({'ts':613,'fan_on':False},now=613)
        self.assertFalse(d.process_pcm(np.ones(48000),now=613)['fan_blanked'])

    def test_invalid_vision_resets(self):
        for payload in ({'available':False}, {'ts':1,'count':1}, None):
            d = AudioDaemon(lambda *_: None)
            d.cnn = Stub()
            d.on_vision({'count':2,'ts':20},now=20)
            d.cnn.vote.add(1,20)
            d.on_vision(payload,now=21)
            self.assertFalse(d.cnn.vote.history)

    def test_optional_io_failure(self):
        from calibration_export import optional
        from types import SimpleNamespace
        args = SimpleNamespace(calibration_dir=Path(__file__), cycle=1, experiment_day=1)
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(optional(args,'audio',None,{}))

    def test_skipped_start(self):
        from tools.summarize_pi import summarize
        row = dict(i=1,count=None,truth=None,elapsed=1.2,process_cpu_s=.2,system_cpu=10,
                   rss_mib=1,peak_mib=1,swap_mib=0,temp=45,flags=0,vision_ms=10,audio_ms=2)
        report = summarize(Path('sample'),[row])
        self.assertIsNone(report['vision_load_ms'])
        self.assertEqual(report['dropped'],1)

    def test_rotating(self):
        from calibration_export import Exporter
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'records'
            e = Exporter(target, 'audio', 1, 2, max_bytes=1024)
            for i in range(20):
                e.write(100+i, {'cnn_probability':.55,'cnn_vote':None,'samples':[1,2]}, 5)
            paths = list(target.glob('*'))
            self.assertLessEqual(len(paths), 4)
            for path in paths:
                self.assertLessEqual(path.stat().st_size,1024)
            last = json.loads((target/'audio.jsonl').read_text().splitlines()[-1])
            self.assertIsNone(last['human_labels'])
            self.assertNotIn('samples', str(last))
            self.assertIsNone(last['prediction']['cnn_vote'])
            self.assertEqual(last['schema_version'],1)
