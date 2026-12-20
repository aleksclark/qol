"""Fixed local model stack; no reference-audio or endpoint argument."""

import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(1, str(HERE.parent))
from teachers import InvalidAudio, Teacher

ASR = "Systran/faster-whisper-base"
ASR_REV = "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"
LLM = "Qwen/Qwen2.5-1.5B-Instruct"
LLM_REV = "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"


class Reject(ValueError):
    """A content QC failure, not a runtime or model-loading failure."""


class Models:
    def __init__(self):
        import torch
        from huggingface_hub import snapshot_download
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.teacher = Teacher("cosyvoice")
        self.asr = snapshot_download(ASR, revision=ASR_REV, local_files_only=True)
        model = snapshot_download(LLM, revision=LLM_REV, local_files_only=True)
        self.tok = AutoTokenizer.from_pretrained(model, local_files_only=True)
        self.llm = (
            AutoModelForCausalLM.from_pretrained(
                model, local_files_only=True, torch_dtype=torch.float16
            )
            .eval()
            .to("cuda:0")
        )
        self.provenance = {
            "teacher": self.teacher.provenance,
            "asr": ASR,
            "asr_revision": ASR_REV,
            "translator": LLM,
            "translator_revision": LLM_REV,
            "espeak": subprocess.check_output(
                ["espeak", "--version"], text=True
            ).strip(),
        }

    def translate(self, english):
        import langid
        import torch

        answers = []
        for directive in (
            "Translate faithfully into Spanish. Preserve every detail.",
            "Restate the English meaning in much fewer Spanish words than the full translation.",
        ):
            context = (
                english
                if not answers
                else f"English: {english}\nFull Spanish: {answers[0]}"
            )
            prompt = self.tok.apply_chat_template(
                [
                    {
                        "role": "system",
                        "content": directive
                        + " Return only one Spanish rendering, without labels or notes.",
                    },
                    {"role": "user", "content": context},
                ],
                tokenize=True,
                add_generation_prompt=True,
                return_tensors="pt",
            ).to("cuda:0")
            with torch.inference_mode():
                ids = self.llm.generate(prompt, do_sample=False, max_new_tokens=160)[
                    0, prompt.shape[1] :
                ]
            text = self.tok.decode(ids, skip_special_tokens=True).strip()
            if (
                not text
                or len(ids) == 160
                or "\n" in text
                or len(text) > 600
                or re.match(
                    r"^(español|traducción|spanish|full spanish|concise)\s*:",
                    text,
                    re.IGNORECASE,
                )
                or langid.classify(text)[0] != "es"
                or text.casefold() == english.casefold()
            ):
                raise Reject("translation-language-or-format")
            answers.append(text)
        if len(answers[1].split()) >= len(answers[0].split()):
            raise Reject("not-concise")
        return answers

    def render(self, directory, english, texts, seed):
        # No original audio path enters this method. Generate a fresh prompt in scratch.
        prompt = directory / "synthetic.wav"
        subprocess.run(
            ["espeak", "-v", "en-us", "-s", "160", "-w", prompt, "--stdin"],
            input=english.encode(),
            check=True,
        )
        try:
            for name, text in zip(("full", "concise"), texts):
                self.teacher.render(
                    prompt, english, text, 1.0, seed, directory / (name + ".wav")
                )
        except InvalidAudio as exc:
            raise Reject("invalid-waveform") from exc
