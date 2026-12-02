from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "processors"))

import translate_llm as tl

NATIVE_PROMPTS = {
    "hunyuan": "Translate the following segment into Spanish, without additional explanation.\n\n{text}",
    "seedx": "Translate the following English sentence into Spanish:\n{text} <es>",
}


def timed(call):
    started = time.monotonic()
    result = call()
    return result, time.monotonic() - started


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phrases", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--native", choices=sorted(NATIVE_PROMPTS), help="also (or only) translate with the model's own prompt")
    parser.add_argument("--native-only", action="store_true")
    parser.add_argument("--brevity", type=float, default=0.6)
    parser.add_argument("--condense", type=float, default=0.5)
    parser.add_argument("--min-words", type=int, default=10)
    args = parser.parse_args()
    with open(args.phrases) as source:
        phrases = json.load(source)
    started = time.monotonic()
    translator = tl.Translator()
    result = {"model": os.environ.get("QOL_TRANSLATE_LLM_MODEL", ""), "load_seconds": round(time.monotonic() - started, 1)}
    if not args.native_only:
        translator.turn(tl.Session(), 0, "Good morning, everyone.", False)
    if args.native:
        prompt = NATIVE_PROMPTS[args.native]

        def native_translate(phrase: str) -> str:
            if args.native == "seedx":
                ids = translator.tokenizer(prompt.format(text=phrase)).input_ids
                return tl.clean(translator.generate(ids, None, 160))
            return tl.clean(translator.complete([{"role": "user", "content": prompt.format(text=phrase)}], None, 160))

        native_translate("Good morning, everyone.")
        native = []
        for phrase in phrases:
            text, seconds = timed(lambda phrase=phrase: native_translate(phrase))
            native.append({"source": phrase, "target": text, "seconds": round(seconds, 3)})
        result["native"] = native
    if not args.native_only:
        session = tl.Session()
        full = []
        for index, phrase in enumerate(phrases):
            text, seconds = timed(lambda index=index, phrase=phrase: translator.turn(session, index, phrase, False))
            full.append({"source": phrase, "target": text, "seconds": round(seconds, 3)})
        result["full"] = full
        brief_session = tl.Session()
        brief = []
        for index, phrase in enumerate(phrases):
            ratio = args.brevity if len(phrase.split()) >= args.min_words else 0.0
            text, seconds = timed(lambda index=index, phrase=phrase, ratio=ratio: translator.turn(brief_session, index, phrase, False, ratio))
            brief.append({"source": phrase, "target": text, "ratio": ratio, "seconds": round(seconds, 3)})
        result["brief"] = brief
        condensed = []
        for index, phrase in enumerate(phrases):
            if len(phrase.split()) < args.min_words:
                continue
            draft = next(turn["target"] for turn in session.turns if turn["id"] == index)
            text, seconds = timed(lambda index=index: translator.condense(session, [index], args.condense))
            condensed.append({"source": phrase, "draft": draft, "target": text, "ratio": args.condense, "seconds": round(seconds, 3)})
        result["condensed"] = condensed
        transcript = " ".join(phrases[:40])
        summary, seconds = timed(lambda: tl.clean(translator.complete([{"role": "system", "content": tl.SUMMARIZE}, {"role": "user", "content": transcript}], None, 96)))
        result["summary"] = {"text": summary, "seconds": round(seconds, 3)}
    with open(args.output, "w") as output:
        json.dump(result, output, ensure_ascii=False, indent=1)
    for key in ("native", "full", "brief", "condensed"):
        if key in result:
            values = sorted(item["seconds"] for item in result[key])
            print(f"{result['model']} {key}: {len(values)} items, median {values[len(values) // 2]:.2f}s, p90 {values[len(values) * 9 // 10]:.2f}s", flush=True)


if __name__ == "__main__":
    main()
