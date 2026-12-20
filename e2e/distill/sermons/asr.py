"""CPU-only offline ASR worker. stdout is one JSON record per bounded audio window."""

import argparse
import json
import subprocess
from pathlib import Path

WINDOW_MS = 60000


def decode(path, start, length):
    return subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{start / 1000:.3f}",
            "-i",
            path,
            "-t",
            f"{length / 1000:.3f}",
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ]
    )


def blocks(model, path, start, limit):
    import numpy as np

    while limit is None or start < limit:
        length = min(WINDOW_MS, limit - start) if limit is not None else WINDOW_MS
        pcm = decode(path, start, length)
        if not pcm:
            break
        audio = np.frombuffer(pcm, "<i2").astype("float32") / 32768
        segments, info = model.transcribe(
            audio, beam_size=5, vad_filter=True, condition_on_previous_text=False
        )
        rows = []
        if info.language == "en" and info.language_probability >= 0.8:
            end = start
            for s in segments:
                a, b = start + round(1000 * s.start), start + round(1000 * s.end)
                text = " ".join(s.text.split())
                if (
                    end <= a < b <= start + len(pcm) // 32
                    and 1500 <= b - a <= 20000
                    and 4 <= len(text.split()) <= 65
                    and s.avg_logprob >= -1
                    and s.no_speech_prob < 0.6
                    and s.compression_ratio <= 2.4
                ):
                    rows.append(
                        {
                            "start_ms": a,
                            "end_ms": b,
                            "english": text,
                            "logprob": s.avg_logprob,
                            "no_speech": s.no_speech_prob,
                            "compression": s.compression_ratio,
                        }
                    )
                    end = b
        yield {
            "start": start,
            "next": start + length,
            "english_probability": float(info.language_probability)
            if info.language == "en"
            else 0,
            "segments": rows,
        }
        start += length
        if len(pcm) < length * 32:
            break


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("model", type=Path)
    p.add_argument("recording", type=Path)
    p.add_argument("--start", type=int, default=0, help="milliseconds")
    p.add_argument(
        "--limit", type=int, help="exclusive end in milliseconds (smoke test)"
    )
    args = p.parse_args()
    from faster_whisper import WhisperModel

    m = WhisperModel(
        str(args.model.resolve(strict=True)),
        device="cpu",
        compute_type="int8",
        cpu_threads=4,
        local_files_only=True,
    )
    for block in blocks(m, args.recording, args.start, args.limit):
        print(json.dumps(block, allow_nan=False), flush=True)
