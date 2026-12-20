"""Read-only promotion gate. Recompute both totals and every stored WAV hash."""

import argparse
import contextlib
import hashlib
import io
import sqlite3
import wave
from pathlib import Path

from catalog import ECC, catalog, sha
from pipeline import FILES, TARGET, key, unpack


def verify(db, manifest, root, target=TARGET):
    rows = {r["path"]: r for r in catalog(root, manifest)}
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity failure")
    recipe = unpack(db.execute("SELECT data FROM recipe WHERE id=1").fetchone()[0])
    if recipe["manifest"] != sha(manifest) or recipe["target_ms"] != target:
        raise ValueError("unexpected inventory or target")
    totals = {"train0": 0, "train1": 0}
    for ident, shard, ms, meta, *blobs in db.execute("SELECT * FROM pair"):
        r = unpack(meta)
        seg = r["segment"]
        rec = r["recording"]
        if (
            rec != rows.get(rec["path"])
            or rec["partition"] != shard
            or shard not in totals
            or key(seg["english"]) != ident
            or not 1500 <= seg["end_ms"] - seg["start_ms"] <= 20000
            or not 0 < len(r["concise"].split()) < len(r["full"].split())
            or (blobs[0] is not None) != recipe["keep"]
            or r["original_retained"] != recipe["keep"]
        ):
            raise ValueError(f"inconsistent provenance: {ident}")
        duration = 0
        for name, blob in zip(FILES, blobs):
            if name == "source.wav" and not recipe["keep"]:
                continue
            info = r["audio"][name]
            if hashlib.sha256(blob).hexdigest() != info["sha256"]:
                raise ValueError(f"bad {name} hash: {ident}")
            with wave.open(io.BytesIO(blob)) as w:
                n, hz = w.getnframes(), w.getframerate()
                if (
                    (n, hz) != (info["frames"], info["rate"])
                    or w.getnchannels() != 1
                    or w.getsampwidth() != 2
                    or len(w.readframes(n)) != n * 2
                ):
                    raise ValueError(f"bad {name} waveform: {ident}")
                if name in FILES[2:]:
                    duration += n * 1000 // hz
        if ms != duration:
            raise ValueError(f"wrong duration: {ident}")
        totals[shard] += duration
    print(
        "Accepted Spanish milliseconds:",
        totals,
        "QC rejects:",
        dict(db.execute("SELECT * FROM rejected")),
    )
    if min(totals.values()) < target:
        raise ValueError("under target")
    return totals


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("database", type=Path)
    p.add_argument("manifest", type=Path)
    p.add_argument("--root", type=Path, default=ECC)
    a = p.parse_args()
    with contextlib.closing(
        sqlite3.connect(a.database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        verify(conn, a.manifest, a.root)
