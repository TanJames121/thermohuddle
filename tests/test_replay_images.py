import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'pipeline'))

import calibration_bundle
import replay_images


class FakeDetector:
    def __init__(self, counts):
        self._counts = list(counts)

    def predict(self, _frame):
        n = self._counts.pop(0)
        boxes = [[10, 10, 20, 20, 0.9, 0] for _ in range(n)]
        scored_boxes = boxes + [[30, 30, 40, 40, 0.1, 0]]
        return {
            'count': n,
            'boxes': boxes,
            'scored_boxes': scored_boxes,
            'score_floor': 0.05,
            'candidate_scores': None,
            'vision': {
                'available': True,
                'lighting_ok': True,
                'lighting_reason': 'ok',
                'aruco_mapped': False,
                'quality': {
                    'luma_mean': 100.0,
                    'luma_std': 20.0,
                    'blur_var': 50.0,
                },
            },
        }


class TestReplayImages(unittest.TestCase):
    def _make_dataset(self, root: Path):
        images = root / 'images'
        labels = root / 'labels'
        images.mkdir(parents=True)
        labels.mkdir(parents=True)
        for name in ('a.jpg', 'b.jpg', 'c.png'):
            (images / name).write_bytes(b'x')
        (labels / 'a.txt').write_text('0 0.5 0.5 0.1 0.1\n0 0.2 0.2 0.1 0.1\n', encoding='utf-8')
        return images

    def test_replay_writes_schema_v2_and_media_and_mae(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src'
            out = tmp_path / 'out'
            self._make_dataset(src)

            paths = replay_images.list_images(src)
            summary = replay_images.replay(
                paths,
                out,
                FakeDetector([3, 1, 0]),
                lambda _p: object(),
                start_ts=1700000000.0,
            )

            lines = (out / 'vision.jsonl').read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 3)
            for line in lines:
                rec = json.loads(line)
                self.assertEqual(rec['schema_version'], 2)
                self.assertIsNone(rec['cycle'])
                self.assertEqual(rec['config']['origin'], 'practice')
                self.assertIs(rec['prediction']['mapped'], False)
                media_rel = rec['prediction']['media']
                self.assertIsNotNone(media_rel)
                self.assertTrue((out / media_rel).is_file())

            self.assertEqual(summary['images'], 3)
            self.assertEqual(summary['unreadable'], 0)
            self.assertEqual(summary['labeled'], 1)
            self.assertEqual(summary['mae'], 1.0)

    def test_replay_skips_unreadable_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src'
            out = tmp_path / 'out'
            self._make_dataset(src)

            paths = replay_images.list_images(src)
            summary = replay_images.replay(
                paths,
                out,
                FakeDetector([2, 0]),
                lambda p: None if p.name == 'b.jpg' else object(),
                start_ts=1700000000.0,
            )

            lines = (out / 'vision.jsonl').read_text(encoding='utf-8').splitlines()
            self.assertEqual(summary['unreadable'], 1)
            self.assertEqual(summary['images'], 2)
            self.assertEqual(len(lines), 2)

    def test_list_images_prefers_images_subdir_and_ignores_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src'
            (src / 'images').mkdir(parents=True)
            (src / 'top.jpg').write_bytes(b'x')
            (src / 'images' / 'img1.jpg').write_bytes(b'x')
            (src / 'images' / 'notes.txt').write_text('ignore', encoding='utf-8')

            found = replay_images.list_images(src)
            self.assertEqual([p.name for p in found], ['img1.jpg'])

    def test_main_rejects_non_empty_out_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src'
            out = tmp_path / 'out'
            self._make_dataset(src)
            out.mkdir()
            (out / 'existing.txt').write_text('occupied', encoding='utf-8')

            with self.assertRaises(SystemExit):
                replay_images.main([str(src), '--out', str(out)])

    def test_bundle_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src'
            out = tmp_path / 'out'
            bundle_dir = tmp_path / 'bundle'
            self._make_dataset(src)

            paths = replay_images.list_images(src)
            replay_images.replay(
                paths,
                out,
                FakeDetector([3, 1, 0]),
                lambda _p: object(),
                start_ts=1700000000.0,
            )

            res = calibration_bundle.build_bundle(out, bundle_dir)
            self.assertTrue((bundle_dir / 'batch.json').is_file())
            self.assertEqual(res['counts']['vision_total'], 3)
            self.assertEqual(res['counts']['vision_with_media'], 3)
            self.assertEqual(res['counts']['missing_media'], 0)


if __name__ == '__main__':
    unittest.main()
