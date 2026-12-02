from __future__ import annotations

import os
import queue
import re
import sys
import tempfile
import threading
import time
import uuid
import wave

from qol_processor import (
    MAX_SPEED,
    OUTPUT_SAMPLE_RATE,
    claim_stdout,
    clamp,
    loudness_gain,
    read_synthesis_requests,
    speaking_speed,
    to_pcm16,
    write_pcm,
)

SYSTEM = "You are a helpful assistant.<|endofprompt|>"
LEADER = "Muy bien, sigamos."
SENTENCE_END = (".", "?", "!", "…")
PAUSES = (*SENTENCE_END, ",", ";", ":")
STALL_SECONDS = 60.0
TAIL_SAMPLES = int(0.1 * OUTPUT_SAMPLE_RATE)


NUMBER = re.compile(r"(?<![\w])(\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,](\d+))?(\s*%)?")


def spell_numbers(text: str) -> str:
    from num2words import num2words

    def spoken(match: re.Match) -> str:
        whole, fraction, percent = match.group(1), match.group(2), match.group(3)
        words = num2words(int(re.sub(r"[.,]", "", whole)), lang="es")
        if fraction:
            digits = " ".join(num2words(int(digit), lang="es") for digit in fraction) if fraction.startswith("0") else num2words(int(fraction), lang="es")
            words += " coma " + digits
        if percent:
            words += " por ciento"
        return words

    text = re.sub(r"(\d+)\s*[-–]\s*(\d+)", r"\1 a \2", re.sub(r"(\d+):(\d+)", r"\1, \2", text))
    return NUMBER.sub(spoken, text)


def soften_ending(audio):
    import numpy as np

    length = min(len(audio), int(0.06 * OUTPUT_SAMPLE_RATE))
    if length == 0 or np.sqrt(np.mean(np.square(audio[-length // 3 :]))) < 0.02:
        return audio
    audio = np.array(audio, dtype=np.float32)
    audio[-length:] *= 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, length)))
    return audio


def ends_sentence(text: str) -> bool:
    return text.rstrip(" \"'»”)").endswith(SENTENCE_END)


def write_wav(path: str, samples, sample_rate: int) -> None:
    import numpy as np

    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).round().astype("<i2").tobytes()
    with wave.open(path, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)


class Voice:
    def __init__(self, cosyvoice, scratch: str) -> None:
        self.cosyvoice = cosyvoice
        self.frontend = cosyvoice.frontend
        self.scratch = scratch
        self.base: dict | None = None
        self.leader: dict | None = None
        self.fixed = False
        self.reference = bytearray()
        self.reference_rate = 0
        self.reference_limit = float(os.environ.get("QOL_COSYVOICE_REFERENCE_SECONDS", "8"))
        self.reference_full = False
        self.leader_text = os.environ.get("QOL_COSYVOICE_LEADER_TEXT", LEADER)
        self.flow_prompt = int(os.environ.get("QOL_COSYVOICE_FLOW_PROMPT_TOKENS", "100"))
        self.leader_speed = float(os.environ.get("QOL_COSYVOICE_LEADER_SPEED", "1.25"))
        self.continuation = os.environ.get("QOL_COSYVOICE_CONTINUE", "1") == "1"
        self.previous_text = ""
        self.previous_audio = None
        wav = os.environ.get("QOL_COSYVOICE_PROMPT_WAV", "")
        if wav:
            self.base = self.prompt(wav, "")
            self.fixed = True

    def prompt(self, path: str, transcript: str, embedding=None) -> dict:
        frontend = self.frontend
        feat, feat_len = frontend._extract_speech_feat(path)
        tokens, tokens_len = frontend._extract_speech_token(path)
        count = min(feat.shape[1] // 2, tokens.shape[1])
        feat, feat_len[:] = feat[:, : 2 * count], 2 * count
        tokens, tokens_len[:] = tokens[:, :count], count
        if embedding is None:
            embedding = frontend._extract_spk_embedding(path)
        result = {
            "flow_prompt_speech_token": tokens,
            "flow_prompt_speech_token_len": tokens_len,
            "prompt_speech_feat": feat,
            "prompt_speech_feat_len": feat_len,
            "llm_embedding": embedding,
            "flow_embedding": embedding,
        }
        if transcript:
            text, text_len = frontend._extract_text_token(SYSTEM + transcript)
            result.update(prompt_text=text, prompt_text_len=text_len, llm_prompt_speech_token=tokens, llm_prompt_speech_token_len=tokens_len)
        return result

    def observe_reference(self, prosody) -> None:
        if self.fixed or self.reference_full:
            return
        if prosody is None or not prosody.HasField("reference_audio"):
            return
        audio = prosody.reference_audio
        if audio.format.channel_count != 1 or audio.format.sample_rate_hz < 16000 or not audio.data:
            return
        if self.reference_rate and audio.format.sample_rate_hz != self.reference_rate:
            return
        self.reference_rate = audio.format.sample_rate_hz
        limit = int(self.reference_limit * self.reference_rate) * 2
        self.reference.extend(audio.data[: limit - len(self.reference)])
        self.reference_full = len(self.reference) >= limit
        if self.base is not None and not self.reference_full:
            return
        path = os.path.join(self.scratch, "reference.wav")
        with wave.open(path, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(self.reference_rate)
            writer.writeframes(bytes(self.reference))
        self.base, self.leader = self.prompt(path, ""), None
        print(f"cosyvoice voice from source reference {len(self.reference) / 2 / self.reference_rate:.1f}s", file=sys.stderr, flush=True)

    def stream_inputs(self, open_stream: bool) -> tuple[dict, str]:
        if self.base is None:
            raise RuntimeError("CosyVoice needs QOL_COSYVOICE_PROMPT_WAV or source reference audio (QOL_E2E_ATTACH_REFERENCE=1)")
        previous = self.previous_audio
        resumable = previous is not None and 1.0 <= len(previous) / self.cosyvoice.sample_rate <= 12.0
        if self.continuation and not open_stream and resumable and self.previous_text and not ends_sentence(self.previous_text):
            path = os.path.join(self.scratch, "previous.wav")
            write_wav(path, previous, self.cosyvoice.sample_rate)
            return self.trimmed(self.prompt(path, self.previous_text, self.base["llm_embedding"])), "continue"
        if self.leader is None:
            self.leader = self.make_leader()
        keys = ("prompt_text", "prompt_text_len", "llm_prompt_speech_token", "llm_prompt_speech_token_len")
        return self.trimmed({**self.base, **{key: self.leader[key] for key in keys}}), "leader"

    def trimmed(self, inputs: dict) -> dict:
        count = min(inputs["flow_prompt_speech_token"].shape[1], self.flow_prompt)
        inputs["flow_prompt_speech_token"] = inputs["flow_prompt_speech_token"][:, inputs["flow_prompt_speech_token"].shape[1] - count :]
        inputs["prompt_speech_feat"] = inputs["prompt_speech_feat"][:, inputs["prompt_speech_feat"].shape[1] - 2 * count :]
        return inputs

    def remember(self, text: str, audio) -> None:
        self.previous_text = text
        self.previous_audio = audio

    def make_leader(self) -> dict:
        import torch

        started = time.monotonic()
        tokens, tokens_len = self.frontend._extract_text_token(SYSTEM + self.leader_text)
        with torch.inference_mode():
            pieces = [item["tts_speech"] for item in self.cosyvoice.model.tts(**self.base, text=tokens, text_len=tokens_len, stream=False, speed=self.leader_speed)]
        audio = torch.cat(pieces, dim=1).squeeze(0).float().cpu().numpy()
        path = os.path.join(self.scratch, "leader.wav")
        write_wav(path, audio, self.cosyvoice.sample_rate)
        leader = self.prompt(path, self.leader_text, self.base["llm_embedding"])
        print(
            f"cosyvoice language-model prompt {len(audio) / self.cosyvoice.sample_rate:.1f}s, "
            f"{leader['llm_prompt_speech_token'].shape[1]} speech and {leader['prompt_text'].shape[1]} text tokens, "
            f"in {time.monotonic() - started:.2f}s",
            file=sys.stderr,
            flush=True,
        )
        return leader


class Stream:
    def __init__(self, cosyvoice, inputs: dict, hop: int, max_hop: int, window: int) -> None:
        import torch

        self.torch = torch
        self.model = cosyvoice.model
        self.frontend = cosyvoice.frontend
        self.inputs = inputs
        self.id = str(uuid.uuid1())
        self.texts: queue.Queue = queue.Queue()
        self.fed = 0
        self.consumed = 0
        self.blocked = False
        self.closed = False
        self.error: BaseException | None = None
        self.hop = hop
        self.max_hop = max_hop
        prompt = inputs["flow_prompt_speech_token"].shape[1]
        self.pad = -(-prompt // hop) * hop - prompt
        self.offset = 0
        self.mel = None
        self.speech_offset = 0
        self.window = window
        self.history: list[int] = []
        self.history_mel = None
        self.text: list[str] = []
        self.audio: list = []
        self.model.tts_speech_token_dict[self.id] = []
        self.model.llm_end_dict[self.id] = False
        self.thread = threading.Thread(target=self.generate, daemon=True)
        self.thread.start()

    def text_tokens(self):
        while True:
            self.blocked = True
            item = self.texts.get()
            self.blocked = False
            if item is None:
                return
            self.consumed += 1
            yield item

    def generate(self) -> None:
        try:
            self.model.llm_job(self.text_tokens(), self.inputs["prompt_text"], self.inputs["llm_prompt_speech_token"], self.inputs["llm_embedding"], self.id)
        except (RuntimeError, ValueError, AssertionError, KeyError) as error:
            self.error = error
            self.model.llm_end_dict[self.id] = True

    def feed(self, text: str) -> None:
        text = spell_numbers(text)
        tokens, _ = self.frontend._extract_text_token(text if not self.text else " " + text)
        self.text.append(text)
        for index in range(tokens.shape[1]):
            self.fed += 1
            self.texts.put(tokens[:, index : index + 1])

    def close(self) -> None:
        if self.closed:
            return
        if self.text and not self.text[-1].rstrip(" \"'»”)").endswith(PAUSES):
            tokens, _ = self.frontend._extract_text_token(",")
            self.text[-1] += ","
            for index in range(tokens.shape[1]):
                self.fed += 1
                self.texts.put(tokens[:, index : index + 1])
        self.closed = True
        self.texts.put(None)

    def idle(self) -> bool:
        return self.blocked and self.texts.empty() and self.consumed == self.fed

    def pump(self, speed: float):
        lookahead = self.model.flow.pre_lookahead_len
        progress = time.monotonic()
        while True:
            if self.error is not None:
                raise RuntimeError(f"CosyVoice stream failed: {self.error}") from self.error
            tokens = self.model.tts_speech_token_dict[self.id]
            need = self.hop + (self.pad if self.offset == 0 else 0)
            if len(tokens) - self.offset >= need + lookahead:
                yield self.vocode(tokens[: self.offset + need + lookahead], speed, need)
                progress = time.monotonic()
                continue
            if self.model.llm_end_dict[self.id]:
                if self.error is None and self.closed:
                    self.thread.join()
                    yield self.vocode(list(self.model.tts_speech_token_dict[self.id]), speed, 0)
                    return
            elif not self.closed and self.idle():
                if len(self.model.tts_speech_token_dict[self.id]) - self.offset < need + lookahead:
                    return
                continue
            if time.monotonic() - progress > STALL_SECONDS:
                raise TimeoutError("CosyVoice stream made no progress")
            time.sleep(0.005)

    def vocode(self, tokens: list[int], speed: float, advance: int):
        torch = self.torch
        model = self.model
        device = model.device
        finalize = advance == 0
        lookahead = model.flow.pre_lookahead_len
        new = tokens[self.offset :] if finalize else tokens[self.offset : self.offset + advance + lookahead]
        context = len(self.history)
        while context > self.window:
            context -= 25
        prompt_token = torch.concat([self.inputs["flow_prompt_speech_token"].to(device), torch.tensor([self.history[len(self.history) - context :]], dtype=torch.int32).to(device)], dim=1)
        prompt_feat = self.inputs["prompt_speech_feat"].to(device)
        if context:
            prompt_feat = torch.concat([prompt_feat, self.history_mel[:, self.history_mel.shape[1] - 2 * context :].to(prompt_feat)], dim=1)
        token = torch.tensor([new], dtype=torch.int32).to(device)
        with torch.inference_mode(), torch.cuda.amp.autocast(model.fp16):
            mel, _ = model.flow.inference(
                token=token,
                token_len=torch.tensor([token.shape[1]], dtype=torch.int32).to(device),
                prompt_token=prompt_token,
                prompt_token_len=torch.tensor([prompt_token.shape[1]], dtype=torch.int32).to(device),
                prompt_feat=prompt_feat,
                prompt_feat_len=torch.tensor([prompt_feat.shape[1]], dtype=torch.int32).to(device),
                embedding=self.inputs["flow_embedding"].to(device),
                streaming=not finalize,
                finalize=finalize,
            )
            self.history.extend(new if finalize else new[:advance])
            frames = mel.transpose(1, 2)
            self.history_mel = frames if self.history_mel is None else torch.concat([self.history_mel, frames], dim=1)
            if speed != 1.0 and mel.shape[2] > 1:
                mel = torch.nn.functional.interpolate(mel, size=max(1, round(mel.shape[2] / speed)), mode="linear")
            self.mel = mel if self.mel is None else torch.concat([self.mel, mel], dim=2)
            speech, _ = model.hift.inference(speech_feat=self.mel, finalize=finalize)
        speech = speech[:, self.speech_offset :]
        self.speech_offset += speech.shape[1]
        self.offset += advance
        if advance:
            self.hop = min(self.max_hop, self.hop * 2)
        audio = speech.squeeze(0).float().cpu().numpy()
        self.audio.append(audio)
        return audio

    def dispose(self) -> None:
        self.close()
        self.thread.join(timeout=STALL_SECONDS)
        self.model.tts_speech_token_dict.pop(self.id, None)
        self.model.llm_end_dict.pop(self.id, None)


class Resampler:
    def __init__(self, source_rate: int) -> None:
        import numpy as np
        from scipy.signal import resample_poly

        self.np = np
        self.resample_poly = resample_poly
        divisor = int(np.gcd(OUTPUT_SAMPLE_RATE, source_rate))
        self.up, self.down = OUTPUT_SAMPLE_RATE // divisor, source_rate // divisor
        self.source: list = []
        self.emitted = 0
        self.margin = 256

    def push(self, audio, final: bool = False):
        if len(audio):
            self.source.append(audio)
        if not self.source:
            return self.np.zeros(0, dtype=self.np.float32)
        resampled = self.resample_poly(self.np.concatenate(self.source), self.up, self.down)
        end = len(resampled) if final else max(self.emitted, len(resampled) - self.margin)
        chunk = resampled[self.emitted : end]
        self.emitted = end
        return chunk


def main() -> None:
    output = claim_stdout()
    root = os.path.expanduser(os.environ.get("QOL_COSYVOICE_DIR", "~/.cache/qol/src/CosyVoice"))
    sys.path.insert(0, root)
    sys.path.insert(0, os.path.join(root, "third_party", "Matcha-TTS"))
    sys.modules.setdefault("ttsfrd", None)
    sys.modules.setdefault("wetext", None)
    import numpy as np
    import torch
    from cosyvoice.cli.cosyvoice import AutoModel
    from num2words import num2words

    num2words(1, lang="es")
    device = os.environ.get("QOL_COSYVOICE_DEVICE", "")
    if device:
        torch.cuda.set_device(torch.device(device))
    model_dir = os.environ.get("QOL_COSYVOICE_MODEL") or os.path.join(root, "pretrained_models", "Fun-CosyVoice3-0.5B")
    started = time.monotonic()
    cosyvoice = AutoModel(model_dir=model_dir, fp16=torch.cuda.is_available())
    voice = Voice(cosyvoice, tempfile.mkdtemp(prefix="qol-cosyvoice-"))
    base_speed = float(os.environ.get("QOL_COSYVOICE_SPEED", "1.1"))
    hop = int(os.environ.get("QOL_COSYVOICE_HOP", "25"))
    oneshot = os.environ.get("QOL_COSYVOICE_ONESHOT", "0") == "1"
    max_hop = int(os.environ.get("QOL_COSYVOICE_MAX_HOP", "50"))
    window = int(os.environ.get("QOL_COSYVOICE_CONTEXT_TOKENS", "50"))
    if min(hop, max_hop) <= 0 or hop % 25 or max_hop % 25 or window < 0 or window % 25:
        raise RuntimeError("QOL_COSYVOICE_HOP, _MAX_HOP and _CONTEXT_TOKENS must be multiples of 25 speech tokens")
    print(f"cosyvoice ready sr={cosyvoice.sample_rate} load={time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)

    def emit(audio, gain: float, end: bool) -> int:
        pcm = to_pcm16(audio * gain)
        write_pcm(output, pcm, end=end)
        return len(pcm) // 2

    stream: Stream | None = None
    mode = ""
    resampler: Resampler | None = None
    gain = 1.0
    for request in read_synthesis_requests(sys.stdin.buffer):
        text = request.text.strip()
        prosody = request.prosody if request.HasField("prosody") else None
        if stream is None and not text:
            write_pcm(output, b"")
            continue
        started = time.monotonic()
        try:
            if stream is None and not request.open and oneshot:
                voice.observe_reference(prosody)
                inputs, mode = voice.stream_inputs(False)
                speed = clamp(base_speed * speaking_speed(prosody) * (request.pace or 1.0), 0.7, MAX_SPEED)
                spoken = spell_numbers(text)
                tokens, tokens_len = cosyvoice.frontend._extract_text_token(spoken)
                with torch.inference_mode():
                    pieces = [item["tts_speech"] for item in cosyvoice.model.tts(**inputs, text=tokens, text_len=tokens_len, stream=False, speed=speed)]
                audio = torch.cat(pieces, dim=1).squeeze(0).float().cpu().numpy()
                first = time.monotonic() - started
                samples = emit(soften_ending(Resampler(cosyvoice.sample_rate).push(audio, final=True)), loudness_gain(prosody), True)
                voice.remember(spoken, audio)
                mode += "/oneshot"
                print(f"cosyvoice streamed {samples / OUTPUT_SAMPLE_RATE:.2f}s in {time.monotonic() - started:.2f}s first={first:.2f}s mode={mode} open=False speed={speed:.2f}", file=sys.stderr, flush=True)
                continue
            if stream is None:
                voice.observe_reference(prosody)
                inputs, mode = voice.stream_inputs(request.open)
                stream, resampler, gain = Stream(cosyvoice, inputs, hop, max_hop, window), Resampler(cosyvoice.sample_rate), loudness_gain(prosody)
            speed = clamp(base_speed * speaking_speed(prosody) * (request.pace or 1.0), 0.7, MAX_SPEED)
            if text:
                stream.feed(text)
            if not request.open:
                stream.close()
                resampler.margin = max(resampler.margin, TAIL_SAMPLES)
            samples = 0
            first = None
            for audio in stream.pump(speed):
                first = first if first is not None else time.monotonic() - started
                samples += emit(resampler.push(audio), gain, False)
            if stream.closed:
                samples += emit(soften_ending(resampler.push([], final=True)), gain, True)
                voice.remember(" ".join(stream.text), np.concatenate(stream.audio) if stream.audio else None)
                stream.dispose()
                stream = None
            else:
                write_pcm(output, b"")
        except (RuntimeError, ValueError, TimeoutError) as error:
            print(f"cosyvoice stream failed, starting over: {error}", file=sys.stderr, flush=True)
            voice.remember("", None)
            if stream is not None:
                stream.dispose()
            stream = None
            write_pcm(output, b"")
            continue
        print(
            f"cosyvoice streamed {samples / OUTPUT_SAMPLE_RATE:.2f}s in {time.monotonic() - started:.2f}s "
            f"first={first if first is not None else -1:.2f}s mode={mode} open={request.open} speed={speed:.2f}",
            file=sys.stderr,
            flush=True,
        )


if __name__ == "__main__":
    main()
