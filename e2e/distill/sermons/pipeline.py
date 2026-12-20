"""Single writer, both shards. SQLite commits clips, provenance and cursor together."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
import wave
from pathlib import Path

from asr import decode
from catalog import ECC, catalog, sha
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from models import HERE, Models, Reject
from run import inspect_audio, qc

TARGET = 50 * 3600 * 1000  # accepted Spanish PCM milliseconds, per shard
GIB = 1 << 30
FILES = ("source.wav", "synthetic.wav", "full.wav", "concise.wav")
SCHEMA = """
CREATE TABLE IF NOT EXISTS recipe(id INTEGER PRIMARY KEY CHECK(id=1), data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS cursor(recording TEXT PRIMARY KEY, next_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rejected(reason TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pair(id TEXT PRIMARY KEY, shard TEXT NOT NULL, ms INTEGER NOT NULL,
 receipt BLOB NOT NULL, source BLOB, synthetic BLOB NOT NULL, full BLOB NOT NULL, concise BLOB NOT NULL);
"""


def pack(data):
    msg = Struct()
    msg.update(data)
    return msg.SerializeToString(deterministic=True)


def unpack(data):
    return MessageToDict(Struct.FromString(data))


def key(text):
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    return hashlib.sha256(" ".join(words).encode()).hexdigest()


def initialize(db, config, cap=48 * GIB):
    db.execute("PRAGMA journal_mode=DELETE")
    size = db.execute("PRAGMA page_size").fetchone()[0]
    if db.execute(f"PRAGMA max_page_count={cap // size}").fetchone()[0] > cap // size:
        raise RuntimeError("existing database exceeds disk budget")
    db.executescript(SCHEMA)
    data = pack(config)
    with db:
        db.execute("INSERT OR IGNORE INTO recipe VALUES(1,?)", (data,))
        if db.execute("SELECT data FROM recipe").fetchone()[0] != data:
            raise ValueError("recipe changed; do not mix runs")


def total(db, shard):
    return db.execute(
        "SELECT coalesce(sum(ms),0) FROM pair WHERE shard=?", (shard,)
    ).fetchone()[0]


def audio_info(path):
    a = inspect_audio(path)
    failures = qc(a)
    if failures:
        raise Reject(path.stem + ": " + ", ".join(failures))
    return {
        "sha256": a.sha256,
        "frames": a.frames,
        "rate": a.rate_hz,
        "rms": a.rms,
        "clipped": a.clipped_fraction,
    }


def build(models, d, path, row, seg, probability, keep):
    start, end = seg["start_ms"], seg["end_ms"]
    pcm = decode(path, start, end - start)
    if len(pcm) != (end - start) * 32:
        raise Reject("short-source")
    with wave.open(str(d / FILES[0]), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        f.writeframes(pcm)
    audio = {FILES[0]: audio_info(d / FILES[0])}
    text = seg["english"]
    full, concise = models.translate(text)
    seed = int(key(text)[:8], 16)
    models.render(d, text, (full, concise), seed)
    for name in FILES[1:]:
        audio[name] = audio_info(d / name)
    receipt = pack(
        {
            "recording": row,
            "segment": seg,
            "language_probability": probability,
            "full": full,
            "concise": concise,
            "seed": seed,
            "audio": audio,
            "original_retained": keep,
        }
    )
    ms = sum(int(audio[n]["frames"] * 1000 // audio[n]["rate"]) for n in FILES[2:])
    return (
        key(text),
        row["partition"],
        ms,
        receipt,
        *((d / n).read_bytes() if keep or n != FILES[0] else None for n in FILES),
    )


def consume(db, root, row, blocks, models, scratch, target, keep):
    shard = row["partition"]
    elapsed = total(db, shard)
    for block in blocks:
        if shutil.disk_usage(scratch).free < 256 * (1 << 20):
            raise RuntimeError("insufficient transaction headroom")
        with db:
            for seg in block["segments"]:
                if db.execute(
                    "SELECT 1 FROM pair WHERE id=?", (key(seg["english"]),)
                ).fetchone():
                    continue
                try:
                    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
                        pair = build(
                            models,
                            Path(tmp),
                            root / row["path"],
                            row,
                            seg,
                            block["english_probability"],
                            keep,
                        )
                except Reject as e:
                    db.execute(
                        "INSERT INTO rejected VALUES(?,1) ON CONFLICT(reason) DO UPDATE SET n=n+1",
                        (str(e),),
                    )
                    continue
                db.execute("INSERT INTO pair VALUES(?,?,?,?,?,?,?,?)", pair)
                elapsed += pair[2]
                if elapsed >= target:
                    break
            db.execute(
                "INSERT OR REPLACE INTO cursor VALUES(?,?)",
                (row["sha256"], block["next"]),
            )
        if elapsed >= target:
            return
    with db:
        db.execute("INSERT OR REPLACE INTO cursor VALUES(?,-1)", (row["sha256"],))


@contextlib.contextmanager
def worker(python, model, path, start):
    proc = subprocess.Popen(
        [python, HERE / "asr.py", model, path, "--start", str(start)],
        stdout=subprocess.PIPE,
        text=True,
    )

    def read():
        for line in proc.stdout:
            yield json.loads(line)
        if proc.wait():
            raise RuntimeError("ASR worker failed")

    try:
        yield read()
    finally:
        proc.stdout.close()
        proc.terminate()
        proc.wait()


def run(args):
    root, out = args.root.resolve(), args.out.resolve()
    if out.is_relative_to(root) or root.is_relative_to(out):
        raise ValueError("input and output must be separate")
    rows = catalog(root, args.manifest)
    out.mkdir(parents=True, exist_ok=True)
    with (
        (out / "writer.lock").open("a") as lock,
        contextlib.closing(sqlite3.connect(out / "corpus.db")) as db,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        models = Models()
        code = {
            p.name: sha(p)
            for p in [
                *sorted(HERE.glob("*.py")),
                HERE.parent / "run.py",
                HERE.parent / "teachers.py",
            ]
        }
        initialize(
            db,
            {
                "manifest": sha(args.manifest),
                "models": models.provenance,
                "code": code,
                "bundle": os.environ.get("SERMON_BUNDLE_SHA", ""),
                "target_ms": TARGET,
                "keep": args.keep_original,
            },
        )
        scratch = out / "scratch"
        if scratch.exists():
            shutil.rmtree(scratch)  # reserved private workspace under writer lock
        scratch.mkdir()
        for row in rows:
            shard = row["partition"]
            if shard == "holdout" or total(db, shard) >= TARGET:
                continue
            c = db.execute(
                "SELECT next_ms FROM cursor WHERE recording=?", (row["sha256"],)
            ).fetchone()
            start = c[0] if c else 0
            if start == -1:
                continue
            if sha(root / row["path"]) != row["sha256"]:
                raise ValueError("recording changed: " + row["path"])
            if shutil.disk_usage(out).free < 2 * GIB:
                raise RuntimeError("less than 2 GiB headroom")
            with worker(
                args.asr_python, models.asr, root / row["path"], start
            ) as blocks:
                consume(
                    db, root, row, blocks, models, scratch, TARGET, args.keep_original
                )
            print(shard, "accepted Spanish ms", total(db, shard), flush=True)
        if min(total(db, s) for s in ("train0", "train1")) < TARGET:
            raise RuntimeError(
                "inventory exhausted below accepted target; do not promote"
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--root", type=Path, default=ECC)
    p.add_argument("--asr-python", default="/opt/asr/bin/python")
    p.add_argument("--keep-original", action="store_true")
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    run(p.parse_args())
