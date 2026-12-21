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
        for ts in (1, 102, True, None, 99, 98):
            d.receive_trim({'ts': ts, 'trim_c': 2}, now=100)
        d.on_brain_trim(1.5, now=100)
        self.assertEqual(d.active_trim(100), 0)
        self.assertEqual(d.active_trim(98), 0)
        self.assertEqual(d.active_trim(190), 0)

    def test_nominal_cold_vs_hot_floor_with_valid_dht22(self):
        d = SensorDaemon(lambda *_: None)
        # Nominal cold floor (31.5 C < 34.0 C day-1 target) + valid cool DHT22 (27.0 C) -> heater allowed, positive duty
        cold = d.process_cycle([31.5, 31.6, 31.4, 31.5], day=1, now=10.0, ambient_temp_c=27.0)
        self.assertTrue(cold['observation_only'])
        self.assertTrue(cold['heater_allowed'])
        self.assertFalse(cold['heater_inhibited'])
        self.assertEqual(cold['inhibit_reasons'], [])
        self.assertEqual(cold['floor_nodes_valid'], 4)
        self.assertGreater(cold['duty_pct'], 0.0)

        # Hot floor (35.5 C > 34.0 C target) + valid cool DHT22 -> duty drives down to 0
        for step in range(1, 20):
            hot = d.process_cycle([35.5, 35.6, 35.4, 35.5], day=1, now=10.0 + step * 2.0, ambient_temp_c=27.0)
        self.assertEqual(hot['duty_pct'], 0.0)
        self.assertFalse(hot['p1_tripped'])

    def test_each_floor_node_missing_or_isolated_hot_reading(self):
        # Missing any single node (A, B, C, or D) inhibits heater and resets PID demand
        for idx in range(4):
            d = SensorDaemon(lambda *_: None)
            warm_up = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=1, now=10.0, ambient_temp_c=26.0)
            self.assertGreater(warm_up['duty_pct'], 0.0)
            nodes = [31.0, 31.0, 31.0, 31.0]
            nodes[idx] = None
            out = d.process_cycle(nodes, day=1, now=12.0, ambient_temp_c=26.0)
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0.0)
            self.assertIn('floor_probes_incomplete', out['inhibit_reasons'])
            self.assertEqual(out['floor_nodes_valid'], 3)
            self.assertEqual(d.controller.integral, 0.0)

        # Isolated hot reading (>= 38 C) on each individual node trips P1 even if DHT22 is missing
        for idx in range(4):
            d = SensorDaemon(lambda *_: None)
            nodes = [32.0, 32.0, 32.0, 32.0]
            nodes[idx] = 38.5
            out = d.process_cycle(nodes, day=1, now=20.0, ambient_temp_c=None)
            self.assertTrue(out['p1_tripped'])
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0.0)
            self.assertIn('p1_tripped', out['inhibit_reasons'])
            self.assertIn('dht22_fault', out['inhibit_reasons'])

    def test_dht22_fault_ambient_veto_and_recovery(self):
        d = SensorDaemon(lambda *_: None)
        # Build up PID duty first
        ok1 = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=1, now=10.0, ambient_temp_c=26.0)
        self.assertGreater(ok1['duty_pct'], 0.0)

        # Invalid/missing/bool/NaN/inf/out-of-range DHT22 inhibits heater and resets integral
        for bad_amb in (None, True, False, float('nan'), float('inf'), -50.0, 90.0, "26.0"):
            out = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=1, now=12.0, ambient_temp_c=bad_amb)
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0.0)
            self.assertTrue(out['dht22_fault'])
            self.assertIn('dht22_fault', out['inhibit_reasons'])
            self.assertEqual(d.controller.integral, 0.0)

        # Ambient >= baseline_c - 0.5 (Day 1 baseline=34.0 -> 33.5 C) vetoes heater
        veto = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=1, now=14.0, ambient_temp_c=33.5)
        self.assertFalse(veto['heater_allowed'])
        self.assertEqual(veto['duty_pct'], 0.0)
        self.assertTrue(veto['ambient_cooling_limit'])
        self.assertIn('ambient_cooling_limit', veto['inhibit_reasons'])

        # DHT22 alone being cold never demands heat when floor is already at/above setpoint
        d_cold_air = SensorDaemon(lambda *_: None)
        floor_hot = d_cold_air.process_cycle([34.5, 34.5, 34.5, 34.5], day=1, now=10.0, ambient_temp_c=18.0)
        self.assertEqual(floor_hot['duty_pct'], 0.0)

        # Recovery when DHT22 returns to nominal valid range below cooling limit
        rec = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=1, now=16.0, ambient_temp_c=27.0)
        self.assertTrue(rec['heater_allowed'])
        self.assertFalse(rec['dht22_fault'])
        self.assertFalse(rec['ambient_cooling_limit'])
        self.assertGreater(rec['duty_pct'], 0.0)

    def test_stale_future_malformed_and_missing_age_fail_closed(self):
        d = SensorDaemon(lambda *_: None)
        good_floor = {'A': 31.0, 'B': 31.0, 'C': 31.0, 'D': 31.0}
        # Stale (>10s old) and future timestamps fail closed
        for ts in (89.0, 101.0, float('nan'), True, None):
            out = d.process_sample({'available': True, 'ts': ts, 'floor_c': good_floor, 'ambient_temp_c': 26.0}, day=1, now=100.0)
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0.0)

        # Malformed sample or floor_c shapes fail closed without crashing
        for bad_sample in (None, "bad", {'available': True, 'ts': 100.0, 'floor_c': [31, 31, 31, 31], 'ambient_temp_c': 26.0}):
            out = d.process_sample(bad_sample, day=1, now=100.0)
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0.0)

        # Missing or invalid day fails closed
        for bad_day in (None, 0, 15, True, "1"):
            out = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=bad_day, now=100.0, ambient_temp_c=26.0)
            self.assertFalse(out['heater_allowed'])
            self.assertEqual(out['duty_pct'], 0.0)
            self.assertIn('cohort_age_unavailable', out['inhibit_reasons'])

    def test_brain_daemon_never_contradicts_inhibited_sensor_duty(self):
        from th_brain_daemon import BrainDaemon
        d = SensorDaemon(lambda *_: None)
        published = []
        b = BrainDaemon(lambda topic, payload: published.append((topic, json.dumps(payload))))
        env = d.process_cycle([31.0, 31.0, 31.0, 31.0], day=1, now=200.0, ambient_temp_c=None)
        self.assertFalse(env['heater_allowed'])
        ev = b.process_latest({'env': dict(env, available=True, fan_on=False)}, now=200.0)
        self.assertFalse(ev['heater_allowed'])
        self.assertIn('dht22_fault', ev.get('sensor_inhibit_reasons', []))
        # Verify serialized payload at publish time already contains sensor inhibit state
        ev_msgs = [json.loads(raw) for t, raw in published if t == 'thermohuddle/events']
        self.assertEqual(len(ev_msgs), 1)
        self.assertFalse(ev_msgs[0]['heater_allowed'])
        self.assertIn('dht22_fault', ev_msgs[0].get('sensor_inhibit_reasons', []))

        # Missing or stale env must fail closed at publish time
        published.clear()
        ev_missing = b.process_latest({}, now=250.0)
        self.assertFalse(ev_missing['heater_allowed'])
        self.assertIsNone(ev_missing['brooding_day'])
        self.assertIsNone(ev_missing['target_setpoint_c'])
        ev_missing_pub = json.loads([raw for t, raw in published if t == 'thermohuddle/events'][0])
        self.assertFalse(ev_missing_pub['heater_allowed'])
        self.assertIsNone(ev_missing_pub['advisory']['provisional_floor_target_c'])

        # Invalid day values (None, 0, 15, True) must NOT fabricate Day 1 / 34 C advisory
        for bad_day in (None, 0, 15, True):
            published.clear()
            bad_env = {
                'ts': 300.0, 'available': True, 'fan_on': False,
                'day': bad_day, 'baseline_c': None, 'pv_c': 30.0,
                'floor_c': {'A': 30.0, 'B': 30.0, 'C': 30.0, 'D': 30.0},
                'ambient_temp_c': 28.0, 'heater_allowed': False,
                'inhibit_reasons': ['cohort_age_unavailable'],
            }
            ev_bad = b.process_latest({'env': bad_env}, now=300.0)
            ev_bad_pub = json.loads([raw for t, raw in published if t == 'thermohuddle/events'][0])
            self.assertFalse(ev_bad_pub['heater_allowed'])
            self.assertIsNone(ev_bad_pub['brooding_day'])
            self.assertIsNone(ev_bad_pub['target_setpoint_c'])
            self.assertIsNone(ev_bad_pub['advisory']['day'])
            self.assertIsNone(ev_bad_pub['advisory']['provisional_floor_target_c'])
            self.assertIn('missing_thermal_or_age_reference', ev_bad_pub['advisory']['flags'])

        # Audio distress gating: only strict bool when audio_valid is True; missing/None/string -> None
        pts = [[0, 0], [1, 1], [-1, 1], [1, -1]]
        for audio_in, expected in (
            ({'audio_valid': True}, None),
            ({'audio_valid': True, 'distress': None}, None),
            ({'audio_valid': True, 'distress': 'false'}, None),
            ({'audio_valid': False, 'distress': True}, None),
            ({'audio_valid': True, 'distress': False}, False),
            ({'audio_valid': True, 'distress': True}, True),
        ):
            ev_aud = b.process_window(
                now=400.0, baseline_c=34.0, pv_c=32.0, points_cm=pts,
                audio_info=audio_in, day=1,
                floor_c={'A': 32.0, 'B': 32.0, 'C': 32.0, 'D': 32.0},
            )
            self.assertIs(ev_aud['advisory']['audio_distress'], expected)
