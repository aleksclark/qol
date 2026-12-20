"""Adapter for the staged streaming processor (no model imports until boot)."""
import os
import sys
from pathlib import Path


def boot(src, gpu):
    processors = src / 'e2e/processors'
    if not (processors / 'tts_cosyvoice.py').is_file():
        raise ValueError(f'no CosyVoice processor in {processors}; set QOL_FACTORIAL_SRC')
    # Isolate even libraries/LLM threads that allocate on the default CUDA device.
    visible = os.environ.get('CUDA_VISIBLE_DEVICES')
    devices = visible.split(',') if visible is not None else ['0', '1']
    if gpu >= len(devices) or not devices[gpu].strip():
        raise ValueError(f'GPU {gpu} not visible')
    os.environ.update(CUDA_VISIBLE_DEVICES=devices[gpu].strip(), QOL_COSYVOICE_DEVICE='cuda:0',
                      HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
    sys.path.insert(0, str(processors))
    import tts_cosyvoice as processor

    root = Path(os.environ.get('QOL_COSYVOICE_DIR', '/root/.cache/qol-src/CosyVoice')).expanduser()
    model_dir = Path(os.environ.get('QOL_COSYVOICE_MODEL') or root / 'pretrained_models/Fun-CosyVoice3-0.5B')
    if not model_dir.is_dir():
        raise FileNotFoundError(model_dir)
    sys.path[:0] = [str(root / 'third_party/Matcha-TTS'), str(root)]
    sys.modules.setdefault('ttsfrd', None)
    sys.modules.setdefault('wetext', None)
    import torch
    from cosyvoice.cli.cosyvoice import AutoModel

    torch.cuda.set_device(0)
    return processor, AutoModel(model_dir=str(model_dir), fp16=True)


class Session:
    """Mirror the streaming branch of tts_cosyvoice.main, tapping each PCM emit
    before its transport-only 64 KiB split. Do not turn inference errors into EOS.
    """
    def __init__(self, processor, model, scratch, max_hop):
        self.p = processor
        self.model = model
        self.voice = processor.Voice(model, scratch)
        self.max_hop = max_hop
        self.stream = None
        self.base_speed = float(os.environ.get('QOL_COSYVOICE_SPEED', '1.1'))
        self.window = int(os.environ.get('QOL_COSYVOICE_CONTEXT_TOKENS', '50'))
        if self.window < 0 or self.window % 25:
            raise ValueError('context window must be a nonnegative multiple of 25')

    def run(self, request, emit):
        import numpy as np
        p = self.p
        text = request.text.strip()
        prosody = request.prosody if request.HasField('prosody') else None
        if self.stream is None:
            if not text:
                return None
            self.voice.observe_reference(prosody)
            inputs, _ = self.voice.stream_inputs(request.open)
            self.stream = p.Stream(self.model, inputs, 25, self.max_hop, self.window)
            self.resampler = p.Resampler(self.model.sample_rate)
            self.gain = p.loudness_gain(prosody)
        speed = p.clamp(self.base_speed * p.speaking_speed(prosody) * (request.pace or 1), 0.7, p.MAX_SPEED)
        if text:
            self.stream.feed(text)
        if not request.open:
            self.stream.close()
            self.resampler.margin = max(self.resampler.margin, p.TAIL_SAMPLES)
        for audio in self.stream.pump(speed):
            emit(p.to_pcm16(self.resampler.push(audio) * self.gain))
        if self.stream.closed:
            tail = p.soften_ending(self.resampler.push([], final=True))
            emit(p.to_pcm16(tail * self.gain), True)
            history = np.concatenate(self.stream.audio) if self.stream.audio else None
            self.voice.remember(' '.join(self.stream.text), history)
            self.dispose()
        return speed

    def dispose(self):
        if self.stream is not None:
            self.stream.dispose()
            self.stream = None
