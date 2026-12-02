from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

FULL = (
    "Score the following translation from English to Spanish with respect to the source on a continuous scale "
    "from 0 to 100, where 0 means no meaning preserved and 100 means perfect meaning and natural, grammatical "
    "Spanish. The segment comes from a live sermon and was translated phrase by phrase; the earlier source "
    "phrases are given only as context.\nContext: {context}\nEnglish source: {source}\nSpanish translation: "
    "{target}\nReply with the score only."
)
BRIEF = (
    "A live interpreter who had fallen behind deliberately shortened this English-to-Spanish rendering to about "
    "{percent}% of a full translation. Score it from 0 to 100: how well it keeps the source's main point and every "
    "claim, name, number, and scripture reference, in natural, grammatical Spanish. Dropping asides, fillers, and "
    "repetitions is expected and should not be penalized. Deduct heavily for anything added that is not in the "
    "source and for changed meaning.\nContext: {context}\nEnglish source: {source}\nShortened Spanish: {target}\n"
    "Reply with the score only."
)


class Judge:
    def __init__(self) -> None:
        self.url = os.environ["QOL_JUDGE_API_BASE"].rstrip("/") + "/chat/completions"
        self.model = os.environ["QOL_JUDGE_MODEL"]
        self.headers = {"Content-Type": "application/json", "User-Agent": "qol-judge/1.0"}
        if os.environ.get("QOL_JUDGE_API_KEY"):
            self.headers["Authorization"] = "Bearer " + os.environ["QOL_JUDGE_API_KEY"]
        self.headers.update(json.loads(os.environ.get("QOL_JUDGE_API_HEADERS", "{}")))

    def score(self, prompt: str) -> float | None:
        body = json.dumps({"model": self.model, "messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": 1200}).encode()
        for attempt in range(4):
            try:
                with urllib.request.urlopen(urllib.request.Request(self.url, data=body, headers=self.headers), timeout=90) as response:
                    reply = json.load(response)["choices"][0]["message"].get("content") or ""
                numbers = re.findall(r"\d+(?:\.\d+)?", reply)
                return min(100.0, float(numbers[-1])) if numbers else None
            except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as error:
                print(f"judge retry {attempt + 1}: {error}", file=sys.stderr, flush=True)
                time.sleep(2 * (attempt + 1))
        return None


def context_of(items: list[dict], index: int) -> str:
    return " ".join(item["source"] for item in items[max(0, index - 3) : index]) or "(start of the sermon)"


def words(text: str) -> int:
    return len(text.split())


def summarize(values: list[float]) -> str:
    values = sorted(value for value in values if value is not None)
    if not values:
        return "n/a"
    return f"{statistics.mean(values):.1f}"


def latency(items: list[dict]) -> str:
    values = sorted(item["seconds"] for item in items)
    return f"{values[len(values) // 2]:.2f} / {values[len(values) * 9 // 10]:.2f}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("results", nargs="+")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--output", help="write per-item scores as JSON")
    args = parser.parse_args()
    judge = Judge()
    rows, scored = [], {}
    with ThreadPoolExecutor(args.workers) as pool:
        for path in args.results:
            with open(path) as source:
                result = json.load(source)
            name = os.path.splitext(os.path.basename(path))[0]
            jobs = {}
            for key in ("full", "native"):
                for index, item in enumerate(result.get(key, [])):
                    prompt = FULL.format(context=context_of(result[key], index), source=item["source"], target=item["target"] or "(empty)")
                    jobs[(key, index)] = pool.submit(judge.score, prompt)
            for key in ("brief", "condensed"):
                for index, item in enumerate(result.get(key, [])):
                    if key == "brief" and not item.get("ratio"):
                        continue
                    items = result[key]
                    prompt = BRIEF.format(percent=round(item["ratio"] * 100), context=context_of(items, index), source=item["source"], target=item["target"] or "(empty)")
                    jobs[(key, index)] = pool.submit(judge.score, prompt)
            scores = {job: future.result() for job, future in jobs.items()}
            scored[name] = {f"{key}:{index}": value for (key, index), value in scores.items()}
            row = {"name": name, "model": result.get("model", ""), "load": result.get("load_seconds")}
            for key in ("full", "native", "brief", "condensed"):
                if key in result:
                    row[key] = summarize([value for (kind, _), value in scores.items() if kind == key])
                    row[key + "_latency"] = latency(result[key] if key != "brief" else [item for item in result[key] if item.get("ratio")])
            if "brief" in result and "full" in result:
                pairs = [(words(brief["target"]), words(full["target"])) for brief, full in zip(result["brief"], result["full"]) if brief.get("ratio")]
                row["brief_ratio"] = f"{sum(left for left, _ in pairs) / max(1, sum(right for _, right in pairs)):.2f}"
            if "condensed" in result:
                pairs = [(words(item["target"]), words(item["draft"])) for item in result["condensed"]]
                row["condensed_ratio"] = f"{sum(left for left, _ in pairs) / max(1, sum(right for _, right in pairs)):.2f}"
            if "summary" in result:
                row["summary_seconds"] = result["summary"]["seconds"]
            rows.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
    if args.output:
        with open(args.output, "w") as output:
            json.dump({"rows": rows, "scores": scored}, output, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
