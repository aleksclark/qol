"""Offline adapters. No speaker presets, user-supplied audio, or CPU fallback."""
import importlib.metadata as metadata
import platform
import random
import subprocess
import sys
from pathlib import Path

MODELS = {
    'qwen': ('Qwen/Qwen3-TTS-12Hz-0.6B-Base', '5d83992436eae1d760afd27aff78a71d676296fc'),
    'cosyvoice': ('FunAudioLLM/Fun-CosyVoice3-0.5B-2512', '29e01c4e8d000f4bcd70751be16fa94bf3d85a18'),
}
COSY_COMMIT = '074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc'


class InvalidAudio(ValueError):
    """Teacher returned no usable waveform; quarantine rather than silently normalize."""


class Teacher:
    def __init__(self, name):
        import torch
        from huggingface_hub import snapshot_download

        if torch.cuda.device_count() != 1 or torch.cuda.get_device_capability(0) != (7, 0):
            raise RuntimeError('expected exactly one allocated Volta GPU')
        self.name = name
        model, revision = MODELS[name]
        path = snapshot_download(model, revision=revision)
        if name == 'qwen':
            from qwen_tts import Qwen3TTSModel
            self.model = Qwen3TTSModel.from_pretrained(path, device_map='cuda:0', dtype=torch.float32,
                                                       attn_implementation='sdpa')
            control = 'synthetic reference ICL; ffmpeg atempo after inference'
            code = metadata.version('qwen-tts')
        else:
            root = Path('/opt/CosyVoice')
            code = subprocess.check_output(['git', '-C', root, 'rev-parse', 'HEAD'], text=True).strip()
            if code != COSY_COMMIT:
                raise RuntimeError('CosyVoice code revision mismatch')
            sys.path[:0] = [str(root), str(root / 'third_party/Matcha-TTS')]
            sys.modules.setdefault('ttsfrd', None)
            sys.modules.setdefault('wetext', None)
            from cosyvoice.cli.cosyvoice import AutoModel
            self.model = AutoModel(model_dir=path, fp16=False)
            control = 'zero-shot synthetic reference; native offline speed'
        torch.cuda.synchronize()
        self.provenance = dict(name=name, model=model, revision=revision, code=code, control=control,
                               python=platform.python_version(), torch=str(torch.__version__), dtype='float32',
                               cuda=torch.version.cuda, gpu=torch.cuda.get_device_name(0),
                               ffmpeg=subprocess.check_output(['ffmpeg', '-version'], text=True).splitlines()[0])

    def render(self, source, english, spanish, pace, seed, destination):
        import numpy as np
        import soundfile as sf
        import torch

        random.seed(seed)
        np.random.seed(seed)
        torch.manual_seed(seed)
        with torch.inference_mode():
            if self.name == 'qwen':
                waves, rate = self.model.generate_voice_clone(text=spanish, language='Spanish',
                                                              ref_audio=str(source), ref_text=english)
                audio = waves[0]
            else:
                chunks = [x['tts_speech'] for x in self.model.inference_zero_shot(
                    spanish, 'You are a helpful assistant.<|endofprompt|>' + english, str(source),
                    stream=False, speed=pace, text_frontend=False)]
                if not chunks:
                    raise InvalidAudio('empty waveform')
                audio = torch.cat(chunks, dim=1).squeeze(0).float().cpu().numpy()
                rate = self.model.sample_rate
        torch.cuda.synchronize()
        audio = np.asarray(audio)
        if audio.ndim != 1 or not audio.size or not np.isfinite(audio).all():
            raise InvalidAudio('empty, nonfinite or non-mono waveform')
        sf.write(destination, audio, rate, subtype='PCM_16')
        if self.name == 'qwen' and pace != 1:
            paced = destination.with_suffix('.paced.wav')
            subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-i', destination,
                            '-af', f'atempo={pace}', '-c:a', 'pcm_s16le', paced], check=True)
            paced.replace(destination)
