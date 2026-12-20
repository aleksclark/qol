"""Offline replay tests; no model, CUDA or network required."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import wave

import replay
from cosy_replay import Session


class ReplayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)

    def test_workload_preserves_fields_flush_and_equal_timestamps(self):
        fields = [{'text': '  uno  ', 'pace': 1.2, 'language': 'es', 'open': True,
                   'prosody': {'reference_audio': {'data': 'AAEC'}}}, {'open': False}, {}]
        path = self.out / 'capture'
        path.write_text('\n'.join(json.dumps(dict(at=t, request=f)) for t, f in zip([0, 0, 2], fields)))
        self.assertEqual(replay.workload(path, 2, lambda f: f), [(0, fields[0]), (0, fields[1])])
        for timestamp in (-1, float('nan'), 0.1):
            with self.subTest(timestamp=timestamp):
                path.write_text('\n'.join(json.dumps(dict(at=t, request={})) for t in [1, timestamp]))
                with self.assertRaisesRegex(ValueError, 'capture:2:'):
                    replay.workload(path, 2, lambda f: f)

    def test_ready_epoch_protocol(self):
        marker = self.out / 'epoch'
        ready = self.out / 'markers/ready'

        def publish(_):
            self.assertTrue(ready.is_file())
            marker.write_text('2345678912345678\n')
        with patch('replay.time.sleep', publish):
            self.assertEqual(replay.await_epoch(ready, marker), 2345678912345678)
        with self.assertRaises(FileExistsError):
            replay.await_epoch(ready, marker)

    def test_fifo_schedule_and_playout(self):
        # First response overruns the second deadline. A no-audio continuation
        # must not end the stream. Third response (empty close) has two emits.
        epoch = 12345 * replay.NS
        clock = epoch
        calls = []

        def advance(seconds):
            nonlocal clock
            clock += round(seconds * replay.NS)

        def synth(req, emit):
            calls.append(req)
            for delay, size in req.script:
                advance(delay)
                emit(b'\x01\x00' * size)
            return 1.25
        def req(text, opened, script):
            return SimpleNamespace(text=text, open=opened, script=script,
                                   prosody=SimpleNamespace(pause_before_ms=500))
        rows = [(1, req('uno', True, [(1, 10)])), (1.5, req('más', True, [(1, 0)])),
                (3, req('', False, [(.5, 20), (0, 5)])), (7, req('dos', False, [(0, 5)]))]
        requests, chunks = replay.measure(rows, SimpleNamespace(run=synth), epoch, lambda: clock, advance)
        self.assertEqual(calls, [r for _, r in rows])
        self.assertEqual([r['started'] for r in requests], [1, 2, 3, 7])
        stats = replay.report(self.out, requests, chunks, 10)
        p, q = stats['phrases'].values()
        self.assertEqual((stats['stalls'], stats['stall_s']), (1, .5))
        self.assertEqual((p['onset_lag_s'], p['first_second_deficit_s']), (1, .5))
        self.assertEqual((q['pause_s'], q['pause_lag_s']), (1, .5))
        with wave.open(str(self.out / 'audio.wav')) as audio:
            self.assertEqual(audio.readframes(100), b'\x01\x00' * 40)
        with wave.open(str(self.out / 'playout.wav')) as audio:
            self.assertEqual(audio.getnframes(), 75)
            self.assertEqual(audio.readframes(20), bytes(40))
        events = [json.loads(line) for line in (self.out / 'chunks.jsonl').read_text().splitlines()]
        self.assertEqual([e['play_start_frames'] for e in events], [20, 35, 55, 70])

    def test_previous_audio_can_cover_second_chunk_deficit(self):
        requests = [dict(phrase=i, at=0, source_pause_s=0, done=1, started=0, text='x') for i in range(2)]
        chunks = [(0, 0, 0, bytes([1, 0]) * 40, False), (1, 1, 1, bytes([1, 0]) * 10, False),
                  (1, 1, 3, bytes([1, 0]) * 5, True)]
        stats = replay.report(self.out, requests, chunks, 10)
        self.assertEqual(stats['stall_s'], 0)
        self.assertEqual(stats['phrases'][1]['first_second_deficit_s'], 1)

    def test_audible_pause_includes_pcm_silence(self):
        requests = [dict(phrase=i, at=i, source_pause_s=.2, done=i+1, started=i, text='x') for i in range(2)]
        pcm = bytes([0, 0, 128, 0, 0, 0])
        stats = replay.report(self.out, requests, [(0, 0, 0, pcm, True), (1, 1, 1, pcm, True)], 10)
        p = stats['phrases'][1]
        self.assertAlmostEqual(p['audible_onset_lag_s'], .1)
        self.assertAlmostEqual(p['audible_pause_s'], .9)
        self.assertAlmostEqual(p['audible_pause_lag_s'], .7)

    def test_staged_session_passes_initial_and_max_hop_and_flushes(self):
        for hop in (25, 50):
            with self.subTest(hop=hop):
                p = Mock(TAIL_SAMPLES=4, MAX_SPEED=1.3)
                model = SimpleNamespace(sample_rate=10)
                voice = p.Voice.return_value
                voice.stream_inputs.return_value = ({'foo': 1}, 'leader')
                stream = p.Stream.return_value
                stream.closed, stream.audio, stream.text = False, [], ['uno']
                stream.pump.return_value = []
                stream.close.side_effect = lambda: setattr(stream, 'closed', True)
                p.Resampler.return_value.margin = 2
                p.speaking_speed.return_value = p.loudness_gain.return_value = 1.
                p.soften_ending.return_value = 1.
                session = Session(p, model, '.', hop)
                request = Mock(text='uno', open=True, pace=1)
                emit = Mock()
                session.run(request, emit)
                p.Stream.assert_called_once_with(model, {'foo': 1}, 25, hop, session.window)
                request.text, request.open = '', False
                session.run(request, emit)
                stream.feed.assert_called_once_with('uno')
                stream.close.assert_called_once()
                stream.dispose.assert_called_once()
                self.assertIsNone(session.stream)
                emit.assert_called_once()

    def test_warm_uses_copy_and_requires_nonempty_pcm(self):
        class Request:
            def CopyFrom(self, other):
                self.__dict__.update(vars(other))
        original = Request()
        original.open, original.text = True, ' capturado '
        observed = []

        def run(probe, emit):
            observed.append(probe)
            emit(b'\0\0')
        replay.warm(SimpleNamespace(run=run), [(0, original)])
        self.assertFalse(observed[0].open)
        self.assertEqual((original.text, original.open), (' capturado ', True))
        with self.assertRaisesRegex(RuntimeError, 'no audio'):
            replay.warm(Mock(), [(0, original)])


if __name__ == '__main__':
    unittest.main()
