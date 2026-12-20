import unittest
from pipeline.th_visiond import observation, EmptyRun


class VisionRuntime(unittest.TestCase):
    def test_bad_mapping_not_empty(self):
        for meta in ({}, {'aruco_mapped': True, 'available': False}):
            result = observation({'vision': meta, 'chicks': []}, 1, 50)
            self.assertIsNone(result['chicks'])
            self.assertFalse(result['available'])

    def test_empty_run_needs_continuous_good_frames(self):
        good = observation({'vision': {'aruco_mapped': True, 'available': True}, 'chicks': []}, 1, 100)
        run = EmptyRun()
        for t in range(601):
            run.add(good, t)
        self.assertTrue(run.report()['empty_candidate'])
        run.add(dict(good, raw_count=1), 601)
        self.assertFalse(run.report()['empty_candidate'])
        run = EmptyRun()
        run.add(good, 1)
        run.add(good, 605)
        self.assertFalse(run.report()['empty_candidate'])

    def test_normalized_points(self):
        for point, ok in (([1, 2], True), ([0, 55], False), ([0, float('nan')], False)):
            msg = observation({'vision': {'aruco_mapped': True, 'available': True}, 'chicks': [point]}, 3, 151)
            self.assertEqual(msg['available'], ok)
            self.assertEqual(msg['count'], 1 if ok else None)
