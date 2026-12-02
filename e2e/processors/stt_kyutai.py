from __future__ import annotations

import math
import os
import subprocess
import sys

from qol_processor import claim_stdout, write_utterance

SENTENCE_END = ".?!"
CLAUSE_END = ",;:"


class Committer:
    def __init__(self, frames) -> None:
        self.frames = frames
        self.commit_words = int(os.environ.get("QOL_STT_COMMIT_WORDS", "5"))
        self.max_commit = float(os.environ.get("QOL_STT_MAX_COMMIT_SECONDS", "3.5"))
        self.flush_silence = float(os.environ.get("QOL_STT_FLUSH_SILENCE", "0.8"))
        self.words: list[tuple[str, float]] = []
        self.start = 0.0
        self.last_text = 0.0

    def add_piece(self, piece: str, at: float) -> None:
        self.last_text = at
        if piece.startswith(" ") or not self.words:
            self.words.append((piece.strip(), at))
        else:
            word, stamp = self.words[-1]
            self.words[-1] = (word + piece, stamp)
        complete = self.words[:-1]
        boundary = -1
        for index in range(len(complete) - 1, -1, -1):
            mark = complete[index][0][-1:]
            if (mark in SENTENCE_END and index + 1 >= 2) or (mark in CLAUSE_END and index + 1 >= self.commit_words):
                boundary = index
                break
        if boundary < 0 and complete and at - self.start >= self.max_commit:
            boundary = len(complete) - 1
        if boundary >= 0:
            self.commit(boundary + 1, self.words[boundary + 1][1])

    def tick(self, at: float) -> None:
        if self.words and at - self.last_text >= self.flush_silence:
            self.commit(len(self.words), at)

    def commit(self, count: int, end: float) -> None:
        text = " ".join(word for word, _ in self.words[:count]).strip()
        end = max(end, self.start)
        if text:
            write_utterance(self.frames, round(self.start * 1e9), round(end * 1e9), text)
        self.words = self.words[count:]
        self.start = end


def main() -> None:
    frames = claim_stdout()
    import moshi.models
    import numpy as np
    import torch

    repo = os.environ.get("QOL_KYUTAI_STT_MODEL", "kyutai/stt-1b-en_fr")
    device = os.environ.get("QOL_KYUTAI_STT_DEVICE", "cuda")
    info = moshi.models.loaders.CheckpointInfo.from_hf_repo(repo)
    mimi = info.get_mimi(device=device)
    tokenizer = info.get_text_tokenizer()
    dtypes = {"bfloat16": torch.bfloat16, "float16": torch.float16, "float32": torch.float32}
    native_bf16 = device.startswith("cuda") and torch.cuda.get_device_capability(torch.device(device))[0] >= 8
    dtype = dtypes[os.environ.get("QOL_KYUTAI_STT_DTYPE", "bfloat16" if native_bf16 else "float32")]
    lm = info.get_moshi(device=device, dtype=dtype)
    generator = moshi.models.LMGen(lm, temp=0, temp_text=0.0)
    delay = info.stt_config.get("audio_delay_seconds", 0.5)
    prefix = info.stt_config.get("audio_silence_prefix_seconds", 1.0)
    padding = info.raw_config.get("text_padding_token_id", 3)
    frame_size = mimi.frame_size
    frame_seconds = 1.0 / mimi.frame_rate
    print(f"kyutai stt ready model={repo} delay={delay}s", file=sys.stderr, flush=True)
    decoder = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "+nobuffer", "-probesize", "32768", "-analyzeduration", "0",
         "-i", "pipe:0", "-f", "f32le", "-ar", str(mimi.sample_rate), "-ac", "1", "pipe:1"],
        stdin=sys.stdin.buffer, stdout=subprocess.PIPE,
    )
    assert decoder.stdout is not None
    committer = Committer(frames)
    silence = torch.zeros((1, 1, frame_size), device=device)
    prefix_frames = math.ceil(prefix * mimi.frame_rate)
    fed = 0

    def step(chunk) -> None:
        nonlocal fed
        tokens = generator.step(mimi.encode(chunk))
        fed += 1
        at = (fed - prefix_frames) * frame_seconds - delay
        token = tokens[0, 0, 0].item()
        if token not in (0, padding):
            committer.add_piece(tokenizer.id_to_piece(token).replace("▁", " "), max(at, 0.0))
        else:
            committer.tick(max(at, 0.0))

    try:
        with mimi.streaming(1), generator.streaming(1), torch.no_grad():
            for _ in range(prefix_frames):
                step(silence)
            while True:
                data = decoder.stdout.read(frame_size * 4)
                if not data:
                    break
                samples = np.frombuffer(data, dtype="<f4")
                if len(samples) < frame_size:
                    samples = np.pad(samples, (0, frame_size - len(samples)))
                step(torch.from_numpy(samples.copy()).to(device).view(1, 1, -1))
            for _ in range(math.ceil((delay + 1.0) * mimi.frame_rate)):
                step(silence)
        committer.commit(len(committer.words), committer.last_text + frame_seconds)
    finally:
        if decoder.poll() is None:
            decoder.terminate()
        decoder.wait()


if __name__ == "__main__":
    main()
