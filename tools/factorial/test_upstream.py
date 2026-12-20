"""Offline: python -m unittest discover -s tools/factorial -p test_upstream.py

Requires the staged processor's protobuf runtime (>=7.36.1,<8), no models.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import time
import sys
import tempfile
import unittest
from unittest.mock import patch

import capture_shim
import upstream

src = Path(os.environ.get('FACTORIAL_TEST_SRC', Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(src / 'e2e/processors'))
import qol_processor as wire
from google.protobuf.json_format import ParseDict


class Capture(unittest.TestCase):
    def test_framed_requests_round_trip_and_clock_origin(self):
        Request = wire.processor_pb2.SynthesisRequest
        first = Request(text='¿Qué tal?', language='es', pace=1.17, open=True)
        first.prosody.reference_audio.format.sample_rate_hz = 24000
        first.prosody.reference_audio.data = bytes(range(256))
        first.prosody.markers.extend(['emphasis', 'pitch'])
        requests = [first, Request(open=False)]  # Empty close must not be dropped.
        frames, output = io.BytesIO(), io.StringIO()
        for request in requests:
            wire.write_frame(frames, request)
        frames.seek(0)
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / 'source'
            marker.write_text('5000000000\n')
            reader = capture_shim.recording(wire.read_synthesis_requests, output, marker)
            with patch('time.monotonic_ns', side_effect=[6_250_000_000, 7_000_000_000]):
                self.assertEqual(list(reader(frames)), requests)
        rows = list(map(json.loads, output.getvalue().splitlines()))
        self.assertEqual([r['at'] for r in rows], [1.25, 2])
        self.assertEqual([r['request']['open'] for r in rows], [True, False])
        self.assertEqual([ParseDict(r['request'], Request()) for r in rows], requests)

    def test_publish_only_on_success(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d)
            processors = src / 'e2e/processors'
            processors.mkdir(parents=True)
            (processors / 'stt_kyutai.py').write_text('open("/tmp/qol-kyutai-warmed", "a").close()')
            dest = src / 'workload.jsonl'
            dest.write_text('previous')
            fail = True

            def graph(binary, cwd, env):
                Path(env['FACTORIAL_START']).write_text('5000000000\n')
                self.assertEqual(binary, src / upstream.GRAPH)
                self.assertEqual(env['QOL_E2E_REALTIME'], '1')
                self.assertEqual(env['QOL_E2E_TRANSLATOR'], 'llm')
                self.assertEqual(env['QOL_E2E_NATS_URL'], '')
                self.assertEqual(env['QOL_TRANSLATE_LLM_API_BASE'], '')
                self.assertNotIn('/tmp/qol-kyutai-warmed', (cwd / 'processors/stt_kyutai.py').read_text())
                if env['FACTORIAL_MODE'] == 'contend':
                    stages = env['QOL_E2E_LOCAL_STAGES'].split(',')
                    self.assertTrue({'capture', 'prosody', 'stt', 'translate', 'conductor'} <= set(stages))
                    self.assertNotIn('tts', stages)
                    self.assertFalse((cwd / 'processors/capture_shim.py').exists())
                    return
                self.assertTrue((cwd / 'processors/capture_shim.py').is_file())
                Path(env['FACTORIAL_PARTIAL']).write_text('{"at":1,"request":{"open":false}}\n')
                Path(env['FACTORIAL_PLAN']).write_text(json.dumps(dict(dispatch_ns=6000000000, text='', open=False))+'\n')
                self.assertEqual(dest.read_text(), 'previous')
                if fail:
                    raise subprocess.CalledProcessError(1, binary)

            with patch.object(upstream, 'launch', graph), patch.dict(os.environ, QOL_TRANSLATE_LLM_API_BASE='unwanted'):
                with self.assertRaises(subprocess.CalledProcessError):
                    upstream.run(src, 'capture', workload=dest)
                self.assertEqual(dest.read_text(), 'previous')
                fail = False
                upstream.run(src, 'capture', workload=dest)
                self.assertEqual(json.loads(dest.read_text())['at'], 1)
                upstream.run(src, 'contend', start_file=src / 'marker')
                with self.assertRaises(FileExistsError):
                    upstream.run(src, 'contend', start_file=dest)


class GraphIntegration(unittest.TestCase):
    @unittest.skipUnless(os.getenv('FACTORIAL_TEST_SRC'), 'set FACTORIAL_TEST_SRC to prepared staged src')
    def test_timed_contention_graph_without_tts(self):
        # Exercise the actual overlay, subscriptions, source clock and final
        # translation drain with local protocol peers instead of GPU models.
        staged = Path(os.environ['FACTORIAL_TEST_SRC']).resolve()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d)
            processors = src / 'e2e/processors'
            processors.mkdir(parents=True)
            for entry in ('qol_processor.py', 'gen'):
                (processors / entry).symlink_to(staged / 'e2e/processors' / entry)
            (src / upstream.GRAPH).symlink_to(staged / upstream.GRAPH)
            (src / 'sermon_sample.mp3').symlink_to(staged / 'sermon_sample.mp3')
            (processors / 'stt_kyutai.py').write_text('''import os, sys
from qol_processor import write_utterance
open("/tmp/qol-kyutai-warmed", "a").close()
if sys.stdin.buffer.read():
    write_utterance(sys.stdout.buffer, 0, 500000000, "Hello there.")
''')
            (processors / 'translate_llm.py').write_text('''import os, sys
from qol_processor import processor_pb2 as pb, read_frame, write_frame
if True:
    print("translate-llm ready", file=sys.stderr)
while req := read_frame(sys.stdin.buffer, pb.TranslatorRequest()):
    write_frame(sys.stdout.buffer, pb.TranslatorResponse(text="Hola." if req.HasField('turn') else ""))
    sys.stdout.buffer.flush()
''')
            marker = src / 'marker'
            before = time.monotonic_ns()
            # Outer timeout detects a missing final event without waiting the
            # production graph's full drain budget.
            proc = subprocess.Popen([sys.executable, upstream.__file__, 'contend', '--src', src,
                                     '--start-file', marker], env=dict(os.environ, QOL_E2E_SECONDS='1',
                                     QOL_E2E_WARMUP='1s', QOL_E2E_STT_PYTHON=sys.executable,
                                     QOL_E2E_TRANSLATE_PYTHON=sys.executable))
            try:
                self.assertEqual(proc.wait(timeout=25), 0)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
            self.assertLess(before, int(marker.read_text()))
            self.assertLess(int(marker.read_text()), time.monotonic_ns())


if __name__ == '__main__':
    unittest.main()
