import json
import sys
import unittest
from pathlib import Path
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))
from esp32_sensor_bridge import parse_esp32_line
from th_audiod import AudioDaemon
from th_sensord import SensorDaemon
from th_brain_daemon import BrainDaemon


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        self.sample = parse_esp32_line(json.dumps(dict(status='degraded', observation_only=True,
            fan_on=False, mq137_raw=100, mq137_volts=.1, mq137_do_alert=False,
            nh3_rel_ppm=None, floor_c=dict.fromkeys('ABCD', 31))), now=100)
        self.sensor = SensorDaemon(lambda *_: None)

    def test_snapshot_accepts_unknown_measurements(self):
        from cloud_snapshot_bridge import validate_model_sections
        validate_model_sections({'sensors': self.sample}, now=101)

    def test_unknown_gas(self):
        brain = BrainDaemon(lambda *_: None)
        for value in (None, 0, 50):
            ev = brain.process_latest({'env':dict(self.sample,nh3_rel_ppm=value)},now=101)
            self.assertEqual(ev['nh3_ppm'],value)
            self.assertEqual('NH3_UNAVAILABLE' in ev['alerts'],value is None)
            self.assertEqual('NH3_ELEVATED' in ev['alerts'],value == 50)

    def test_cached_reading_expires(self):
        env = self.sensor.process_sample(self.sample, day=1, now=109)
        self.assertEqual(env['ts'],100)
        self.assertEqual(env['pv_c'],31)
        env = self.sensor.process_sample(self.sample, day=1, now=111)
        self.assertIsNone(env['pv_c'])
        self.assertFalse(env['heater_allowed'])

    def test_unmeasured_fan_masks_audio(self):
        self.assertIsNone(self.sample['fan_on'])
        d = AudioDaemon(lambda *_: None)
        d.on_vision({'count':2,'ts':100},now=101)
        d.on_env(self.sensor.process_sample(self.sample,day=1,now=101),now=101)
        self.assertEqual(d.process_pcm(np.zeros(16000),now=101)['audio_class'],'FAN_MASKED')
