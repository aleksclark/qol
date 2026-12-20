import contextlib
import fcntl
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

import reference_pb2 as pb
import run
import verify


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def pilot(self):
        return run.run(self.root, 'cpu-smoke')

    def test_alignment_resume_and_corruption(self):
        t = self.pilot()
        counts, seconds = verify.verify(self.root, 'cpu-smoke')
        self.assertEqual(counts, {'accepted': 12, 'quarantine': 0})
        self.assertAlmostEqual(seconds, t.accepted_audio_seconds)
        records = [pb.Example.FromString(p.read_bytes()) for p in self.root.glob('accepted/*/example.pb')]
        self.assertEqual(sum(r.first_render for r in records), 1)
        self.assertAlmostEqual(t.warm_render_seconds, sum(r.render_seconds for r in records if not r.first_render))
        for r in records:
            if r.recipe.pace == 1:
                fast = next(f for f in records if f.recipe.variant == r.recipe.variant and
                            f.recipe.source_id == r.recipe.source_id and f.recipe.pace > 1)
                self.assertEqual(r.recipe.seed, fast.recipe.seed)
                self.assertLess(fast.target.frames, r.target.frames)
        again = self.pilot()
        self.assertEqual((again.reused, again.accepted_audio_seconds), (12, 0))
        path = next(self.root.glob('accepted/*/target.wav'))
        b = path.read_bytes()
        path.write_bytes(b[:-1] + bytes([b[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, 'inconsistent target'):
            self.pilot()

    def test_quarantine_not_counted_or_retried(self):
        def silent(self, source, english, spanish, pace, seed, path):
            with wave.open(str(path), 'wb') as w:
                w.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                w.writeframes(b'\0' * 32000)
        with patch.object(run.Smoke, 'render', silent):
            t = self.pilot()
        self.assertEqual((t.quarantined, t.accepted_audio_seconds), (12, 0))
        self.assertEqual(self.pilot().reused, 12)
        self.assertEqual(verify.verify(self.root, 'cpu-smoke')[0]['accepted'], 0)

    def test_exception_then_resume(self):
        original = run.Smoke.render
        attempts = 0

        def interrupted(*args):
            nonlocal attempts
            attempts += 1
            if attempts == 3:
                raise RuntimeError('simulated interruption')
            original(*args)

        with patch.object(run.Smoke, 'render', interrupted), self.assertRaises(RuntimeError):
            self.pilot()
        failed = pb.Timing.FromString(next(self.root.glob('runs/*.pb')).read_bytes())
        self.assertFalse(failed.complete)
        self.assertEqual(len(list(self.root.glob('accepted/*'))), 2)
        t = self.pilot()
        self.assertEqual((t.reused, t.accepted), (2, 10))
        self.assertEqual(verify.verify(self.root, 'cpu-smoke')[0]['accepted'], 12)

    def test_single_writer(self):
        with (self.root / '.lock').open('a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.pilot()


class TimingTests(unittest.TestCase):
    def test_cost_denominator(self):
        from allocation import allocated_cost
        times = ('2026-01-01T23:59:59.750Z', '2026-01-02T00:00:09.750Z')
        t = pb.Timing(complete=True, accepted_audio_seconds=4, reserved_gpus=1)
        self.assertEqual(allocated_cost(t, *times), (10, 2.5))
        t.accepted_audio_seconds = 0
        with self.assertRaises(ValueError):
            allocated_cost(t, *times)
