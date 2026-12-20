import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))
from th_sensord import SensorDaemon
from th_sensord_core import SensorDaemonController


class SensorInterlocks(unittest.TestCase):
    def test_hot_probe_disappears(self):
        ctrl = SensorDaemonController()
        ctrl.step([32, 32, 32, 40], 34, 1)
        for t, probes in enumerate(([None]*4, [32, 32, 32, None]), 2):
            out = ctrl.step(probes, 34, t)
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0)
            self.assertTrue(out['p1_tripped'])
        self.assertFalse(ctrl.step([32]*4, 34, 4)['p1_tripped'])

    def test_simultaneous_cutoffs_and_status(self):
        msgs = {}
        daemon = SensorDaemon(msgs.__setitem__)
        daemon.process_cycle([32, 32, 32, 39], day=1, now=1, p0_ksd301_tripped=True)
        self.assertTrue(msgs['thermohuddle/status']['p1_tripped'])
        self.assertTrue(msgs['thermohuddle/status']['p0_tripped'])

    def test_runtime_no_heat_on_lost_telemetry(self):
        d = SensorDaemon(lambda *_: None)
        out = d.process_cycle([None]*4, day=1, now=1)
        self.assertFalse(out['heater_allowed'])
        self.assertEqual(out['duty_pct'], 0)

    def test_stale_and_replayed_trim(self):
        d = SensorDaemon(lambda *_: None)
        for ts in (1, 102, True, None):
            d.receive_trim({'ts': ts, 'trim_c': 2}, now=100)
        self.assertEqual(d.active_trim(100), 0)
        d.receive_trim({'ts': 99, 'trim_c': 1}, now=100)
        d.receive_trim({'ts': 98, 'trim_c': -1}, now=100)
        self.assertEqual(d.active_trim(100), 1)
        self.assertEqual(d.active_trim(98), 0)
        self.assertEqual(d.active_trim(190), 0)
