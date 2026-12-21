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
            # Crowding must never inhibit sensor-only P1/NH3/ambient fan hazard signal
            self.assertTrue(ev['fan_request'])
            self.assertEqual(ev['trim_c'], 0)
            self.assertFalse(ev['heater_allowed'])

    def test_zero_camera_audio_control_invariant(self):
        # Same thermal inputs must yield identical trim, target, fan_request, heater_allowed,
        # and sensor duty regardless of camera points, audio distress, malicious payloads, or crowding.
        clustered = [[x, y] for x in (-9, -3, 3, 9) for y in (-7, 0, 7)]
        spread = [[-40, -30], [40, -30], [-40, 30], [40, 30], [0, -30], [0, 30],
                  [-40, 0], [40, 0], [-20, -15], [20, -15], [-20, 15], [20, 15]]
        from th_sensord import SensorDaemon

        def run_case(vis_payload, audio_payload, *, nh3=5.0, ambient=26.0, p1=False):
            topics = []
            bd = BrainDaemon(lambda t, p: topics.append((t, p)))
            sd = SensorDaemon(lambda t, p: topics.append((t, p)))
            last_ev = None
            last_env = None
            for i in range(5):
                now = 3000.0 + i * 30.0
                floors = [38.5, 33.5, 33.5, 33.5] if p1 else [33.5, 33.5, 33.5, 33.5]
                env = sd.process_cycle(floors, day=6, now=now, ambient_temp_c=ambient, nh3_rel_ppm=nh3)
                env_latest = dict(env, baseline_c=32.0, pv_c=33.5, available=True, fan_on=False)
                vis = None if vis_payload is None else dict(vis_payload, ts=now if vis_payload.get('ts', 'live') == 'live' else vis_payload['ts'])
                aud = None if audio_payload is None else dict(audio_payload, ts=now)
                last_ev = bd.process_latest({'env': env_latest, 'vision': vis, 'audio': aud}, now=now)
                sd.receive_trim({'ts': now, 'trim_c': 2.0}, now=now)
                last_env = sd.process_cycle(floors, day=6, now=now + 1.0, ambient_temp_c=ambient, nh3_rel_ppm=nh3)
            self.assertFalse(any(t == 'thermohuddle/control/setpoint' for t, _ in topics))
            return (
                last_ev['trim_c'],
                last_ev['target_setpoint_c'],
                last_ev['fan_request'],
                last_ev['heater_allowed'],
                last_env['trim_c'],
                last_env['setpoint_c'],
                last_env['duty_pct'],
                last_env['heater_allowed'],
            )

        base = run_case(None, None)
        self.assertEqual(base[0], 0.0)
        self.assertEqual(base[1], 32.0)
        for vis, aud in (
            ({'available': True, 'aruco_mapped': True, 'count': 12, 'chicks': clustered}, {'available': True, 'audio_valid': True, 'audio_vote': 0, 'distress_score': 0.05}),
            ({'available': True, 'aruco_mapped': True, 'count': 12, 'chicks': clustered}, {'available': True, 'audio_valid': True, 'audio_vote': 1, 'distress_score': 0.95}),
            ({'available': True, 'aruco_mapped': False, 'count': 12, 'chicks': clustered}, {'available': True, 'audio_valid': True, 'audio_vote': 1, 'distress_score': 0.99}),
            ({'available': True, 'aruco_mapped': True, 'count': 12, 'chicks': spread}, {'available': True, 'audio_valid': True, 'audio_vote': -1, 'distress_score': 0.95}),
            ({'available': True, 'aruco_mapped': True, 'count': 12, 'chicks': clustered, 'ts': 100.0}, {'available': True, 'audio_valid': True, 'audio_vote': 1, 'distress_score': 0.95}),
            ({'available': True, 'aruco_mapped': True, 'count': 12, 'chicks': [[0, 0]] * 12}, {'available': True, 'audio_valid': True, 'audio_vote': 1, 'distress_score': 0.99}),
        ):
            self.assertEqual(run_case(vis, aud), base)

        # Sensor-only hazard cases remain identical with or without vision/crowding/distress
        for kwargs in ({'nh3': 30.0}, {'ambient': 32.0}, {'p1': True}):
            no_ai = run_case(None, None, **kwargs)
            crowded_ai = run_case(
                {'available': True, 'aruco_mapped': True, 'count': 12, 'chicks': [[0, 0]] * 12},
                {'available': True, 'audio_valid': True, 'audio_vote': 1, 'distress_score': 0.99},
                **kwargs,
            )
            self.assertEqual(crowded_ai, no_ai)
            self.assertTrue(no_ai[2])  # fan_request true from sensor hazard only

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
