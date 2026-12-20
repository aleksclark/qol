"""Build utterance-aligned teacher examples; CPU smoke output is never GPU teacher data."""
import argparse
import array
import csv
import fcntl
import hashlib
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid
import wave

import reference_pb2 as pb
from teachers import InvalidAudio, Teacher

HERE = Path(__file__).resolve().parent
PACES = (1.0, 1.2)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def wire(message):
    return message.SerializeToString(deterministic=True)


def write_pb(path, message):
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(wire(message))
    os.replace(tmp, path)


def speak(path, text, language, speed):
    subprocess.run(['espeak', '-v', language, '-s', str(speed), '-w', path, text], check=True)


class Smoke:
    provenance = {'name': 'cpu-smoke', 'model': 'espeak (fixture only)', 'control': 'words per minute'}

    def render(self, source, english, spanish, pace, seed, destination):
        speak(destination, spanish, 'es', round(160 * pace))


def inspect_audio(path):
    with wave.open(str(path)) as reader:
        if reader.getnchannels() != 1 or reader.getsampwidth() != 2:
            raise ValueError('expected mono PCM16')
        rate, frames = reader.getframerate(), reader.getnframes()
        samples = array.array('h', reader.readframes(frames))
    if sys.byteorder != 'little':
        samples.byteswap()
    if len(samples) != frames or not rate:
        raise ValueError('truncated or invalid WAV')
    return pb.Audio(filename=path.name, sha256=digest(path.read_bytes()), frames=frames, rate_hz=rate,
                    rms=math.sqrt(sum(x*x for x in samples) / max(1, frames)) / 32768,
                    clipped_fraction=sum(abs(x) >= 32767 for x in samples) / max(1, frames))


def qc(audio):
    seconds = audio.frames / audio.rate_hz
    return [reason for bad, reason in [(not 0.35 <= seconds <= 30, 'duration outside pilot bounds'),
                                       (audio.rms < 0.004, 'low RMS'),
                                       (audio.clipped_fraction > 0.01, 'clipping')] if bad]


def reuse(root, key, recipe):
    hits = [d for kind in ('accepted', 'quarantine') if (d := root / kind / key).exists()]
    if not hits:
        return False
    if len(hits) != 1:
        raise ValueError(f'ambiguous receipt: {key}')
    d = hits[0]
    record = pb.Example.FromString((d / 'example.pb').read_bytes())
    if (record.recipe != recipe or record.source != inspect_audio(d / 'source.wav') or
            record.source.sha256 != recipe.source_sha256 or
            bool(record.quarantine_reasons) != (d.parent.name == 'quarantine')):
        raise ValueError(f'inconsistent receipt: {d}')
    if (d / 'target.wav').exists() or record.HasField('target') or not record.quarantine_reasons:
        if record.target != inspect_audio(d / 'target.wav'):
            raise ValueError(f'inconsistent target: {d}')
    return True


def produce(root, source, recipe, teacher, timing):
    key = digest(wire(recipe))
    if reuse(root, key, recipe):
        timing.reused += 1
        return
    first = timing.accepted + timing.quarantined == 0
    with tempfile.TemporaryDirectory(dir=root, prefix='.pending-') as scratch:
        d = Path(scratch) / 'item'
        d.mkdir()
        (d / 'source.wav').write_bytes(source.read_bytes())
        record = pb.Example(recipe=recipe, source=inspect_audio(d / 'source.wav'),
                            first_render=first, run_id=timing.run_id)
        target = d / 'target.wav'
        start = time.monotonic()
        try:
            teacher.render(source, recipe.english, recipe.spanish, recipe.pace, recipe.seed, target)
        except InvalidAudio as exc:
            record.quarantine_reasons.append(str(exc))
        record.render_seconds = time.monotonic() - start
        if target.exists():
            record.target.CopyFrom(inspect_audio(target))
            record.quarantine_reasons.extend(qc(record.target))
        elif not record.quarantine_reasons:
            raise ValueError('teacher returned without a WAV')
        kind = 'quarantine' if record.quarantine_reasons else 'accepted'
        write_pb(d / 'example.pb', record)
        d.rename(root / kind / key)  # atomic publish on the same filesystem
        if first:
            timing.first_render_seconds = record.render_seconds
        else:
            timing.warm_render_seconds += record.render_seconds
        if record.quarantine_reasons:
            timing.quarantined += 1
        else:
            seconds = record.target.frames / record.target.rate_hz
            timing.accepted_audio_seconds += seconds
            timing.accepted += 1
            if not first:
                timing.warm_accepted_audio_seconds += seconds


def generate(root, teacher, timing, rows):
    version = subprocess.check_output(['espeak', '--version'], text=True).strip() + '; -v en-us -s 160'
    files = ['run.py', 'teachers.py', 'reference.proto', 'reference_pb2.py', 'install.sh', 'corpus.tsv']
    lock = 'requirements-' + timing.teacher + '.txt'
    if timing.teacher != 'cpu-smoke':
        files.append(lock)
        if timing.teacher == 'cosyvoice':
            files.append('build-constraints.txt')
    pipeline = digest(''.join(digest((HERE / name).read_bytes()) for name in files).encode())
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        source = Path(tmp) / 'source.wav'
        for row in rows:
            speak(source, row['en'], 'en-us', 160)
            audio = inspect_audio(source)
            if qc(audio):
                raise ValueError(f"source QC failed: {row['id']}")
            for variant in ('full', 'concise'):
                seed = int(digest((row['id'] + ':' + variant).encode())[:8], 16)
                for pace in PACES:
                    recipe = pb.Recipe(source_id=row['id'], english=row['en'], spanish=row[variant],
                                       source_sha256=audio.sha256, source_engine=version, variant=variant,
                                       pace=pace, seed=seed, teacher=teacher.provenance, pipeline_sha256=pipeline)
                    produce(root, source, recipe, teacher, timing)
                    write_pb(root / 'runs' / (timing.run_id + '.pb'), timing)


def report(t):
    def ratio(wall, seconds):
        return f'{t.reserved_gpus * wall / seconds:.4f}' if seconds and t.reserved_gpus else 'n/a'
    print(t, end='')
    print('warm GPU-h/accepted audio-h:', ratio(t.warm_render_seconds, t.warm_accepted_audio_seconds))
    print('task GPU-h/accepted audio-h:', ratio(t.task_seconds, t.accepted_audio_seconds))


def run(root, name):
    root.mkdir(exist_ok=True, parents=True)
    start = time.monotonic()
    bootstrap = max(0, time.time() - float(os.environ.get('DISTILL_START', time.time())))
    with (root / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sub in ['accepted', 'quarantine', 'runs']:
            (root / sub).mkdir(exist_ok=True)
        t = pb.Timing(run_id=uuid.uuid4().hex, teacher=name, bootstrap_seconds=bootstrap,
                      reserved_gpus=int(name != 'cpu-smoke'))
        write_pb(root / 'runs' / (t.run_id + '.pb'), t)
        try:
            loading = time.monotonic()
            teacher = Smoke() if name == 'cpu-smoke' else Teacher(name)
            t.model_load_seconds = time.monotonic() - loading
            with (HERE / 'corpus.tsv').open(encoding='utf-8') as corpus:
                generate(root, teacher, t, csv.DictReader(corpus, delimiter='\t'))
            t.complete = True
        finally:
            t.task_seconds = bootstrap + time.monotonic() - start
            write_pb(root / 'runs' / (t.run_id + '.pb'), t)
            report(t)
    return t


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--out', required=True, type=Path)
    p.add_argument('--teacher', required=True, choices=['qwen', 'cosyvoice', 'cpu-smoke'])
    args = p.parse_args()
    run(args.out, args.teacher)
