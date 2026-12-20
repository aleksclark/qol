"""Read only driver-event timestamps (RFC3339 UTC), never the allocation environment."""
import argparse
from datetime import datetime
from pathlib import Path

import reference_pb2 as pb


def allocated_cost(t, started, ended):
    seconds = (datetime.fromisoformat(ended.replace('Z', '+00:00')) -
               datetime.fromisoformat(started.replace('Z', '+00:00'))).total_seconds()
    if seconds <= 0 or not t.complete or t.reserved_gpus != 1 or not t.accepted_audio_seconds:
        raise ValueError('need a finished single-GPU attempt with newly accepted audio')
    return seconds, seconds * t.reserved_gpus / t.accepted_audio_seconds


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('timing', type=Path)
    p.add_argument('started')
    p.add_argument('ended')
    args = p.parse_args()
    seconds, ratio = allocated_cost(pb.Timing.FromString(args.timing.read_bytes()), args.started, args.ended)
    print(f'allocation window: {seconds:.3f}s; {ratio:.4f} GPU-h/accepted audio-h')
