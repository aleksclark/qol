"""CPU-only cross-language smoke test. Never downloads or loads a model."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile
import unittest

import experiment
import replay


class Matrix(unittest.TestCase):
    def test_full_drain_and_short_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root/'input'
            rows = [json.dumps({'at':at})+'\n' for at in (0,119.999,120,601)]
            source.write_text(''.join(rows))
            for cutoff, n in ((120,2),(600,4)):
                dest = root/str(cutoff)
                self.assertEqual(experiment.prefix(source,dest,cutoff), n)
                self.assertEqual(dest.read_text(), ''.join(rows[:n]))

    @unittest.skipUnless(os.getenv('FACTORIAL_TEST_SRC'), 'requires packed binary')
    def test_four_rendered_arms_and_hash_guard(self):
        binary = Path(os.environ['FACTORIAL_TEST_SRC'])/'qol-factorial-playout'
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plan = root/'plan'
            plan.write_text('{"source_start_ns":0,"source_end_ns":500000000,"silence_ns":200000000}\n')
            for gpu,hop in experiment.ORDER:
                arm = root/f'{gpu}-{hop}'
                arm.mkdir()
                req = SimpleNamespace(text='Hola.', open=False, prosody=SimpleNamespace(pause_before_ms=200))
                clock = [0]
                def sleep(s): clock[0] += round(s*1e9)
                def synth(req, emit):
                    sleep(.1); emit(b'\x80\x01'*4410)
                    sleep(.6); emit(b'\x80\x01'*6615, True)
                    return 1.
                requests, chunks = replay.measure([(.3, req)], SimpleNamespace(run=synth), 0, lambda:clock[0], sleep)
                metrics = replay.report(arm, requests, chunks, 22050)
                metrics.update(gpu=gpu, initial_hop=25, max_hop=hop, chunks=len(chunks), requests=len(requests), timed_protobuf_sha256='fixture',workload_sha256='abc')
                experiment.save(arm/'metrics.json', metrics)
                subprocess.run([binary, '--arm', arm, '--plan', plan], check=True)
                row = experiment.arm_summary(arm,'abc',1)
                self.assertAlmostEqual(row['first_second_stall_total_s'],.5)
                self.assertAlmostEqual(row['first_second_deficit_total_s'],.4)
                with self.assertRaisesRegex(ValueError, 'unmatched'):
                    experiment.arm_summary(arm,'wrong',1)
