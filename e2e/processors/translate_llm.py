from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

from qol_processor import claim_stdout, processor_pb2, read_frame, write_frame

SYSTEM = (
    "You are a live English-to-Spanish interpreter. English arrives in fragments from speech "
    "recognition; fragments may stop mid-sentence. For each fragment, reply with only the Spanish that "
    "continues your previous output so the concatenation reads as fluent Spanish. Translate only what the "
    "fragment says: never add ideas, never finish a sentence the speaker has not finished, and if the "
    "fragment ends mid-sentence, end your Spanish mid-sentence too. Do not repeat earlier Spanish. If a "
    "fragment cannot be rendered yet, reply with an empty line. Keep names and terms consistent with "
    "earlier turns and the glossary."
)
CONCISE = (
    "Your Spanish is spoken aloud and must keep pace with the speaker, but Spanish usually runs longer than "
    "English. Interpret like a good simultaneous interpreter: render the meaning, not the words, in the "
    "shortest natural Spanish, aiming for no more syllables than the English. Prefer short idiomatic "
    "phrasing (\"so here's the thing\" -> \"miren:\"; \"we should be able to\" -> \"debemos\"; "
    "\"that's what the church should be doing\" -> \"eso debe hacer la iglesia\"), omit subject pronouns "
    "Spanish does not need, and drop fillers (um, uh, you know, like, I mean), false starts, and repeated "
    "words. Never drop a point, claim, name, number, or quotation the speaker made."
)
BRIEF = (
    "\n[You are behind the speaker: interpret this in about {budget} words. Keep every claim with its verb, "
    "plus names, numbers, and scripture references; drop asides, repetitions, fillers, and hedges.]"
)
FINAL = (
    "[END] The speaker has stopped. If some English above has not been rendered in Spanish yet, reply "
    "with only that missing Spanish. Otherwise reply with an empty line."
)
CONDENSE = (
    "You are a live interpreter who has fallen behind the speaker. Rewrite the Spanish draft of the English "
    "excerpt in about {budget} words. It must still read as complete, grammatical Spanish that keeps every "
    "claim with its verb, plus names, numbers, and scripture references. Shorten by dropping asides, "
    "repetitions, fillers, hedges, and wordy phrasing. Never add words, examples, or ideas that are not in "
    "the excerpt, but restore anything the draft dropped by mistake. The preceding Spanish is given only so "
    "your text continues it smoothly: never include or repeat it. Reply with Spanish only."
)
SUMMARIZE = (
    "Summarize, in at most three short Spanish sentences, what the speaker has said so far, for an "
    "interpreter who needs the context. Include names and key terms. Reply with the summary only."
)


def default_glossary() -> dict[str, str]:
    value = os.environ.get("QOL_TRANSLATE_GLOSSARY", "").strip()
    if not value:
        return {}
    if not value.startswith("{"):
        with open(value, encoding="utf-8") as source:
            value = source.read()
    entries = json.loads(value)
    return {str(source): str(target) for source, target in entries.items()}


DEFAULT_GLOSSARY = default_glossary()
CONCISE_OUTPUT = os.environ.get("QOL_TRANSLATE_CONCISE", "1") == "1"


class Session:
    def __init__(self) -> None:
        self.turns: list[dict] = []
        self.summary = ""
        self.glossary: dict[str, str] = dict(DEFAULT_GLOSSARY)
        self.cache = None
        self.cached: list[int] = []
        self.summarizing = False
        self.pending_summary: tuple[str, set[int]] | None = None

    def system(self) -> str:
        parts = [SYSTEM, CONCISE] if CONCISE_OUTPUT else [SYSTEM]
        if self.glossary:
            parts.append("Glossary: " + "; ".join(f"{source} = {target}" for source, target in self.glossary.items()))
        if self.summary:
            parts.append("Context so far: " + self.summary)
        return "\n".join(parts)


class ApiBackend:
    def __init__(self, base: str) -> None:
        self.url = base.rstrip("/") + "/chat/completions"
        self.model = os.environ.get("QOL_TRANSLATE_LLM_MODEL", "")
        if not self.model:
            raise RuntimeError("QOL_TRANSLATE_LLM_MODEL is required with QOL_TRANSLATE_LLM_API_BASE")
        self.headers = {"Content-Type": "application/json", "User-Agent": "qol-translate/1.0"}
        key = os.environ.get("QOL_TRANSLATE_LLM_API_KEY", "")
        if key:
            self.headers["Authorization"] = f"Bearer {key}"
        self.headers.update(json.loads(os.environ.get("QOL_TRANSLATE_LLM_API_HEADERS", "{}")))

    def complete(self, messages: list[dict], session, max_tokens: int) -> str:
        body = json.dumps({"model": self.model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}).encode()
        request = urllib.request.Request(self.url, data=body, headers=self.headers)
        timeout = float(os.environ.get("QOL_TRANSLATE_LLM_TIMEOUT", "8"))
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    reply = json.load(response)
                break
            except urllib.error.HTTPError as error:
                if error.code < 500 and error.code != 429 or attempt == 2:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 2:
                    raise
            print(f"translate-llm api retry {attempt + 1}", file=sys.stderr, flush=True)
            time.sleep(0.2 * (attempt + 1))
        return (reply["choices"][0]["message"].get("content") or "").strip()


class Translator:
    def __init__(self) -> None:
        self.window = int(os.environ.get("QOL_TRANSLATE_LLM_WINDOW", "20"))
        self.keep = int(os.environ.get("QOL_TRANSLATE_LLM_KEEP", "6"))
        self.sessions: dict[str, Session] = {}
        self.api = None
        if os.environ.get("QOL_TRANSLATE_LLM_API_BASE"):
            self.api = ApiBackend(os.environ["QOL_TRANSLATE_LLM_API_BASE"])
            return
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        model_id = os.environ.get("QOL_TRANSLATE_LLM_MODEL", "Qwen/Qwen3-4B-Instruct-2507")
        device = os.environ.get("QOL_TRANSLATE_LLM_DEVICE", "cuda:0")
        if device.startswith("cuda") or device == "auto":
            dtype = torch.bfloat16 if torch.cuda.get_device_capability()[0] >= 8 else torch.float16
        else:
            dtype = torch.float32
        dtype = getattr(torch, os.environ.get("QOL_TRANSLATE_LLM_DTYPE", "")) if os.environ.get("QOL_TRANSLATE_LLM_DTYPE") else dtype
        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        limits = json.loads(os.environ.get("QOL_TRANSLATE_LLM_MAX_MEMORY", "{}"))
        max_memory = {int(key) if key.isdigit() else key: value for key, value in limits.items()} or None
        self.model = AutoModelForCausalLM.from_pretrained(model_id, dtype=dtype, device_map=device, max_memory=max_memory)
        self.device = str(self.model.device) if device == "auto" else device

    def complete(self, messages: list[dict], session: Session | None, max_tokens: int) -> str:
        if self.api is not None:
            return self.api.complete(messages, session, max_tokens)
        return self.generate(self.chat_ids(messages), session, max_tokens)

    def generate(self, ids: list[int], session: Session | None, max_new_tokens: int) -> str:
        cache = None
        if session is not None and session.cache is not None:
            common = 0
            for left, right in zip(session.cached, ids):
                if left != right:
                    break
                common += 1
            common = min(common, len(ids) - 1)
            if common > 0:
                session.cache.crop(common)
                cache = session.cache
        inputs = self.torch.tensor([ids], device=self.device)
        output = self.model.generate(
            input_ids=inputs,
            attention_mask=self.torch.ones_like(inputs),
            past_key_values=cache,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            return_dict_in_generate=True,
            pad_token_id=self.tokenizer.eos_token_id,
        )
        sequence = output.sequences[0].tolist()
        if session is not None:
            session.cache = output.past_key_values
            session.cached = sequence[:-1]
        return self.tokenizer.decode(sequence[len(ids) :], skip_special_tokens=True).strip()

    def chat_ids(self, messages: list[dict]) -> list[int]:
        from jinja2.exceptions import TemplateError

        try:
            text = self.tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, enable_thinking=False)
        except TemplateError as error:
            if messages[0]["role"] != "system":
                raise
            first = dict(messages[1])
            first["content"] = messages[0]["content"] + "\n\n" + first["content"]
            text = self.tokenizer.apply_chat_template([first, *messages[2:]], tokenize=False, add_generation_prompt=True, enable_thinking=False)
            if not getattr(self, "folded_system", False):
                print(f"translate-llm: chat template has no system role ({error}); folding it into the first user turn", file=sys.stderr, flush=True)
                self.folded_system = True
        return self.tokenizer(text, add_special_tokens=False).input_ids

    def conversation(self, session: Session) -> list[dict]:
        messages = [{"role": "system", "content": session.system()}]
        for turn in session.turns[-self.window :]:
            messages.append({"role": "user", "content": turn["source"]})
            messages.append({"role": "assistant", "content": turn["target"]})
        return messages

    def turn(self, session: Session, turn_id: int, text: str, final: bool, ratio: float = 0.0) -> str:
        source = text if not final else (FINAL + (" " + text if text else ""))
        if text and 0 < ratio < 1:
            source += BRIEF.format(budget=max(4, round(ratio * len(text.split()))))
        messages = self.conversation(session) + [{"role": "user", "content": source}]
        spanish = clean(self.complete(messages, session, 96))
        previous = next((turn["target"] for turn in reversed(session.turns) if turn["target"]), "")
        if final and previous and spanish.rstrip(".,;") in previous:
            spanish = ""
        session.turns.append({"id": turn_id, "source": text or "[END]", "target": spanish})
        return spanish

    def condense(self, session: Session, turn_ids: list[int], ratio: float) -> str:
        wanted = set(turn_ids)
        selected = [turn for turn in session.turns if turn["id"] in wanted]
        if not selected:
            return ""
        first = session.turns.index(selected[0])
        before = " ".join(turn["target"] for turn in session.turns[max(0, first - 3) : first] if turn["target"])
        english = " ".join(turn["source"] for turn in selected)
        draft = " ".join(turn["target"] for turn in selected if turn["target"])
        budget = max(6, round(ratio * len((draft or english).split())))
        prompt = CONDENSE.format(budget=budget)
        relevant = {source: target for source, target in session.glossary.items() if source.lower() in english.lower()}
        if relevant:
            prompt += "\nGlossary: " + "; ".join(f"{source} = {target}" for source, target in relevant.items())
        user = f"Preceding Spanish (do not repeat): «{before[-300:]}»\nEnglish excerpt: «{english}»\nSpanish draft ({len(draft.split())} words): «{draft}»"
        spanish = clean(self.complete([{"role": "system", "content": prompt}, {"role": "user", "content": user}], None, 128)).strip("«»")
        selected[0]["target"] = spanish
        for turn in selected[1:]:
            turn["target"] = ""
        return spanish

    def summarize(self, session: Session) -> None:
        if session.summarizing or len(session.turns) <= self.keep:
            return
        older = session.turns[: -self.keep]
        covered = {turn["id"] for turn in older}
        transcript = " ".join(turn["source"] for turn in older)
        previous = f"Earlier summary: {session.summary}\n" if session.summary else ""
        messages = [{"role": "system", "content": SUMMARIZE}, {"role": "user", "content": previous + transcript}]
        session.summarizing = True

        def work() -> None:
            started = time.monotonic()
            summary = ""
            try:
                summary = clean(self.complete(messages, None, 96))
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                print(f"translate-llm summary failed: {error}", file=sys.stderr, flush=True)
            print(f"translate-llm summarize -> {summary[:80]!r} in {time.monotonic() - started:.3f}s (in the background)", file=sys.stderr, flush=True)
            session.pending_summary = (summary, covered)

        threading.Thread(target=work, daemon=True).start()

    def apply_summary(self, session: Session) -> None:
        pending = session.pending_summary
        if pending is None:
            return
        session.pending_summary, session.summarizing = None, False
        summary, covered = pending
        if summary:
            session.summary = summary
            session.turns = [turn for turn in session.turns if turn["id"] not in covered]
            session.cache, session.cached = None, []

    def handle(self, request) -> tuple[str, int]:
        session = self.sessions.setdefault(request.session_id, Session())
        self.apply_summary(session)
        kind = request.WhichOneof("request")
        text = ""
        if kind == "turn":
            text = self.turn(session, request.turn.turn_id, request.turn.text.strip(), request.turn.final, request.turn.target_ratio)
        elif kind == "condense":
            text = self.condense(session, list(request.condense.turn_ids), request.condense.target_ratio)
        elif kind == "summarize":
            self.summarize(session)
        elif kind == "glossary":
            for entry in request.glossary.entries:
                session.glossary[entry.source] = entry.target
            session.cache, session.cached = None, []
        elif kind == "end":
            self.sessions.pop(request.session_id, None)
            return "", 0
        return text, len(session.turns)


def clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return "" if text.lower() in {"nothing", "nada", "(nada)", "[nada]", '""'} else text.strip('"')


def main() -> None:
    output = claim_stdout()
    translator = Translator()
    print("translate-llm ready", file=sys.stderr, flush=True)
    while True:
        request = read_frame(sys.stdin.buffer, processor_pb2.TranslatorRequest())
        if request is None:
            return
        started = time.monotonic()
        text, turns = translator.handle(request)
        write_frame(output, processor_pb2.TranslatorResponse(text=text, context_turns=turns))
        output.flush()
        print(
            f"translate-llm {request.WhichOneof('request')} -> {text!r} in {time.monotonic() - started:.3f}s",
            file=sys.stderr,
            flush=True,
        )


if __name__ == "__main__":
    main()
