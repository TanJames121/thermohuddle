import sys
from pathlib import Path
import unittest
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))
from th_brain_daemon import BrainDaemon
from th_audiod import AudioDaemon


class RuntimeTests(unittest.TestCase):
    def test_idle_and_no_feedback(self):
        events = {}
        b = BrainDaemon(events.__setitem__)
        b.brain.trim_c = 1
        e = b.process_window(now=1, baseline_c=34, pv_c=30, points_cm=[])
        self.assertEqual((e['rule'], e['trim_c']), ('IDLE', 0))
        b.process_window(now=2, baseline_c=34, pv_c=30, points_cm=[[1,2],[3,4],[5,6]])
        self.assertNotIn('thermohuddle/telemetry/vision', events)
        self.assertIn('thermohuddle/inference/window', events)

    def test_conflicts(self):
        brain = BrainDaemon(lambda *_: None).brain
        for state in ('HOT', 'DRAFT'):
            brain.trim_c = 1
            ev = brain.evaluate_window(now=1, baseline_c=34, candidate_state=state,
                supports={}, direction_votes={}, valid_modalities={'vision'},
                max_cell_frac=.55, ambient_temp_c=36, nh3_ppm=50, p1_tripped=True)
            self.assertFalse(ev['fan_request'])
            self.assertEqual(ev['trim_c'], 0)
            self.assertFalse(ev['heater_allowed'])

    def test_missing_or_stale_vision(self):
        d = AudioDaemon(lambda *_: None)
        self.assertFalse(d.chicks_present)
        d.on_vision({'ts':1, 'count':1}, now=1)
        self.assertTrue(d.chicks_present)
        d.process_pcm(np.zeros(16000), now=20)
        self.assertFalse(d.chicks_present)
        d.on_vision({'ts':21, 'count':True}, now=21)
        self.assertFalse(d.chicks_present)

    def test_stale_frames_do_not_heat(self):
        b = BrainDaemon(lambda *_: None)
        b.brain.trim_c = 1
        e = b.process_latest({'env':{'ts':100,'pv_c':30,'baseline_c':34},
            'vision':{'ts':50,'chicks':[[1,2]]*6,'count':6}}, now=100)
        self.assertEqual(e['trim_c'], 0)
