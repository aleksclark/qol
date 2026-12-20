"""Replay captured processor inputs on a shared monotonic clock. See README-replay.md."""
import argparse
from array import array
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import struct
import tempfile
import time
import wave

from cosy_replay import Session, boot

NS = 1_000_000_000


def workload(path, seconds, parse):
    rows = []
    previous = -1
    with path.open() as f:
        for line_no, line in enumerate(f, 1):
            try:
                row = json.loads(line)
                at = row['at']
                if type(at) not in (int, float) or not math.isfinite(at) or at < 0 or at < previous:
                    raise ValueError('expected nondecreasing nonnegative finite at seconds')
                previous = at
                if not isinstance(row['request'], dict):
                    raise ValueError('expected a request object')
                if at < seconds:
                    rows.append((at, parse(row['request'])))
            except Exception as exc:
                raise ValueError(f'{path}:{line_no}: {exc}') from exc
    if not rows:
        raise ValueError('no requests in the selected interval')
    return rows


def warm(session, rows):
    # A private voice/stream; do not advance replay reference, leader or continuation state.
    request = next((req for _, req in rows if req.text.strip()), None)
    if request is None:
        raise ValueError('cannot warm TTS: no text in the selected interval')
    probe = type(request)()
    probe.CopyFrom(request)
    probe.text = 'Muy bien, sigamos con la conversación.'
    probe.open = False

    size = 0

    def count(pcm, wire_end=False):
        nonlocal size
        size += len(pcm)

    session.run(probe, count)
    if not size:
        raise RuntimeError('TTS warmup produced no audio')


def await_epoch(ready, marker):
    if marker.exists():
        raise FileExistsError(f'expected a fresh epoch file: {marker}')
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.touch(exist_ok=False)
    while not marker.exists():
        time.sleep(0.005)
    epoch = int(marker.read_text())  # upstream_hook.go atomically publishes CLOCK_MONOTONIC ns
    if epoch <= 0:
        raise ValueError('expected a positive monotonic epoch in nanoseconds')
    return epoch


def measure(rows, session, epoch, now=time.monotonic_ns, sleep=time.sleep):
    requests, chunks = [], []
    phrase = 0
    for idx, (at, req) in enumerate(rows):
        deadline = epoch + round(at * NS)
        delay = deadline - now()
        if delay > 0:
            sleep(delay / NS)
        started = (now() - epoch) / NS

        def emit(pcm, wire_end=False):
            if pcm:
                chunks.append((idx, phrase, (now() - epoch) / NS, pcm, wire_end))

        speed = session.run(req, emit)
        done = (now() - epoch) / NS
        requests.append(dict(index=idx, phrase=phrase, at=at, started=started, done=done,
                             open=req.open, speed=speed, text=req.text,
                             source_pause_s=req.prosody.pause_before_ms / 1000))
        if not req.open:
            phrase += 1
    return requests, chunks


def wav(path, rate):
    writer = wave.open(str(path), 'wb')
    writer.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
    return writer


def silence(writer, frames):
    while frames:
        count = min(frames, 32768)
        writer.writeframesraw(bytes(count * 2))
        frames -= count


def pcm_features(pcm):
    # Quality proxies only. -50 dBFS sample threshold is not a speech recognizer.
    samples = array('h', pcm)
    if sys.byteorder != 'little':
        samples.byteswap()
    threshold = 104
    first = next((i for i, x in enumerate(samples) if abs(x) >= threshold), None)
    last = next((i for i in reversed(range(len(samples))) if abs(samples[i]) >= threshold), None)
    return dict(peak=max(abs(x) for x in samples), clipped=sum(abs(x) >= 32767 for x in samples),
                rms=math.sqrt(sum(x*x for x in samples) / len(samples)) / 32768,
                first_audible_frame=first, last_audible_frame=last)


def report(out, requests, chunks, rate):
    """Immediate FIFO playout. Empty open responses do not break a speaking stream."""
    phrases = {}
    for r in requests:
        phrases.setdefault(r['phrase'], dict(at=r['at'], source_pause_s=r['source_pause_s'],
                                             chunks=0, onset_lag_s=None, first_second_deficit_s=None,
                                             stall_s=0., pause_s=None, pause_lag_s=None))
    cursor = raw_frames = clipped = stalls = 0
    last_phrase = None
    audible_end = None
    with wav(out / 'audio.wav', rate) as raw, wav(out / 'playout.wav', rate) as played, (out / 'chunks.jsonl').open('w') as log:
        for idx, phrase, arrival, pcm, wire_end in chunks:
            n = len(pcm) // 2
            if len(pcm) % 2 or not n:
                raise ValueError('expected nonempty mono S16LE')
            p = phrases[phrase]
            start = max(round(arrival * rate), cursor)
            gap = (start - cursor) / rate
            features = pcm_features(pcm)
            clipped += features['clipped']
            if features['first_audible_frame'] is not None:
                onset = (start + features['first_audible_frame']) / rate
                if 'audible_onset_s' not in p:
                    p.update(audible_onset_s=onset, audible_onset_lag_s=onset - p['at'])
                    if audible_end is not None:
                        pause = onset - audible_end
                        p.update(audible_pause_s=pause, audible_pause_lag_s=pause - p['source_pause_s'])
                audible_end = (start + features['last_audible_frame'] + 1) / rate
            stall = gap if phrase == last_phrase else 0.
            if not p['chunks']:
                p.update(first_arrival_s=arrival, first_audio_s=n / rate,
                         onset_lag_s=start / rate - p['at'])
                if last_phrase is not None:
                    p.update(pause_s=gap, pause_lag_s=gap - p['source_pause_s'])
            elif p['chunks'] == 1:
                # Intrinsic supply deficit can exceed the audible stall if previous
                # speech was already queued at this phrase's first arrival.
                p['first_second_deficit_s'] = max(0., arrival - p['first_arrival_s'] - p['first_audio_s'])
                p['first_second_stall_s'] = stall
            p['chunks'] += 1
            p['stall_s'] += stall
            stalls += int(stall > 0)
            first = requests[idx].setdefault('first_playout_s', start / rate)
            requests[idx]['onset_lag_s'] = first - requests[idx]['at']
            event = dict(wire_end=wire_end, request=idx, phrase=phrase, arrival_s=arrival, frames=n,
                         audio_offset_frames=raw_frames, play_start_frames=start,
                         gap_s=gap, stall_s=stall, **features)
            log.write(json.dumps(event) + '\n')
            silence(played, start - cursor)
            played.writeframesraw(pcm)
            raw.writeframesraw(pcm)
            raw_frames += n
            cursor = start + n
            last_phrase = phrase
    if not raw_frames:
        raise ValueError('no measured audio; refusing a successful result')
    with (out / 'requests.jsonl').open('w') as f:
        for r in requests:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    busy = sum(r['done'] - r['started'] for r in requests)
    return dict(phrases=phrases, stalls=stalls, stall_s=sum(p['stall_s'] for p in phrases.values()),
                audio_s=raw_frames / rate, playout_end_s=cursor / rate, synthesis_rtf=busy / (raw_frames / rate),
                words_per_audio_s=sum(len(r['text'].split()) for r in requests) * rate / raw_frames,
                clipped_sample_fraction=clipped / raw_frames)


def seed_rng():
    import random
    import numpy as np
    import torch
    seed = 20261
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('workload', 'out', 'epoch-file', 'ready-file'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--seconds', type=float, required=True)
    parser.add_argument('--gpu', type=int, choices=[0, 1], required=True)
    parser.add_argument('--hop', type=int, choices=[25, 50], required=True)
    parser.add_argument("--include-drain", action="store_true", help="include all late requests from the complete 600 s source")
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error('--seconds must be finite and positive')
    src = Path(os.environ.get('QOL_FACTORIAL_SRC', Path(__file__).resolve().parents[2])).resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    if (args.out / 'metrics.json').exists():
        parser.error('use a new output directory for each run')
    processor, model = boot(src, args.gpu)
    seed_rng()
    from google.protobuf.json_format import ParseDict
    from qol_processor import processor_pb2
    rows = workload(args.workload, float("inf") if args.include_drain else args.seconds, lambda fields: ParseDict(fields, processor_pb2.SynthesisRequest()))
    digest = hashlib.sha256()
    for at, request in rows:
        data = request.SerializeToString(deterministic=True)
        digest.update(struct.pack('>dI', at, len(data)) + data)
    with tempfile.TemporaryDirectory() as scratch:
        session = Session(processor, model, scratch, args.hop)
        try:
            warm(session, rows)
        finally:
            session.dispose()
        session = Session(processor, model, scratch, args.hop)
        try:
            seed_rng()
            epoch = await_epoch(args.ready_file, args.epoch_file)
            requests, chunks = measure(rows, session, epoch)
        finally:
            session.dispose()
    metrics = report(args.out, requests, chunks, processor.OUTPUT_SAMPLE_RATE)
    metrics.update(epoch_ns=epoch, gpu=args.gpu, initial_hop=25, max_hop=args.hop,
                   seconds=args.seconds, workload_sha256=hashlib.sha256(args.workload.read_bytes()).hexdigest(), timed_protobuf_sha256=digest.hexdigest(), src=str(src), requests=len(rows), chunks=len(chunks))
    partial = args.out / 'metrics.json.tmp'
    partial.write_text(json.dumps(metrics, indent=2, allow_nan=False) + '\n')
    partial.replace(args.out / 'metrics.json')


if __name__ == '__main__':
    main()
