"""Audit a returned (or smoke) dataset without importing a teacher model."""
import argparse
import csv
from pathlib import Path

import reference_pb2 as pb
from run import HERE, PACES, digest, qc, report, reuse, wire


def verify(root, name):
    with (HERE / 'corpus.tsv').open(encoding='utf-8') as f:
        expected = {(r['id'], r['en'], variant, r[variant], pace)
                    for r in csv.DictReader(f, delimiter='\t')
                    for variant in ('full', 'concise') for pace in PACES}
    prompts = {}
    accepted_seconds = 0.0
    counts = {'accepted': 0, 'quarantine': 0}
    for kind in counts:
        for directory in sorted((root / kind).iterdir()):
            e = pb.Example.FromString((directory / 'example.pb').read_bytes())
            r = e.recipe
            key = digest(wire(r))
            if (directory.name != key or r.teacher.get('name') != name or not reuse(root, key, r)
                    or not (root / 'runs' / (e.run_id + '.pb')).is_file()):
                raise ValueError(f'invalid record: {directory}')
            if prompts.setdefault(r.source_id, e.source.sha256) != e.source.sha256:
                raise ValueError(f'inconsistent source: {r.source_id}')
            expected.remove((r.source_id, r.english, r.variant, r.spanish, r.pace))
            if kind == 'accepted':
                if qc(e.source) or qc(e.target):
                    raise ValueError(f'QC failed: {directory}')
                accepted_seconds += e.target.frames / e.target.rate_hz
            counts[kind] += 1
    if expected:
        raise ValueError(f'missing {len(expected)} combinations')
    print(f'{name}: {len(prompts)} aligned sources, {counts}, {accepted_seconds:.3f}s accepted')
    for path in sorted((root / 'runs').glob('*.pb')):
        report(pb.Timing.FromString(path.read_bytes()))
    return counts, accepted_seconds


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('directory', type=Path)
    p.add_argument('teacher', choices=['qwen', 'cosyvoice', 'cpu-smoke'])
    args = p.parse_args()
    verify(args.directory, args.teacher)
