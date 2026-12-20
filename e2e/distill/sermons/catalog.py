"""A reviewed inventory is the split authority. Never infer a person from ECC tags."""

import argparse
import csv
import hashlib
import re
import sys
from pathlib import Path

ECC = Path("/mnt/moosefs/media/audiobooks/ECC")
FIELDS = ["path", "sha256", "speaker", "sermon", "partition"]
EXT = {".mp3", ".m4a", ".m4b", ".wav", ".ogg", ".flac"}


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def inventory(root):
    if not root.is_dir():
        raise ValueError(f"missing corpus: {root}")
    return {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.suffix.lower() in EXT and p.is_file()
    }


def catalog(root, manifest):
    names = inventory(root)
    paths, hashes, sermons, speakers = set(), set(), {}, {}
    result = []
    with manifest.open(newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        if reader.fieldnames != FIELDS:
            raise ValueError("wrong inventory header")
        for row in reader:
            p, digest, speaker, sermon, part = (row[k] for k in FIELDS)
            if (
                p not in names
                or p in paths
                or not (root / p).resolve().is_relative_to(root.resolve())
                or not re.fullmatch("[0-9a-f]{64}", digest)
                or part not in ("train0", "train1", "holdout", "exclude")
            ):
                raise ValueError(f"invalid inventory row: {p}")
            paths.add(p)
            if part == "exclude":
                continue
            if digest in hashes or not all(
                re.fullmatch("[a-z0-9][a-z0-9_-]*", v) for v in (speaker, sermon)
            ):
                raise ValueError(
                    f"duplicate recording or missing canonical identities: {p}"
                )
            hashes.add(digest)
            if sermons.setdefault(sermon, part) != part or speakers.setdefault(
                speaker, part == "holdout"
            ) != (part == "holdout"):
                raise ValueError(
                    f"sermon crosses partitions or speaker leaks into holdout: {p}"
                )
            result.append(row)
    expected = {"train0", "train1", "holdout"}
    if result and any(r["speaker"] == "untracked" for r in result):
        if len(result) != len(names) or not all(r["speaker"] == "untracked" for r in result):
            raise ValueError("training-only manifests must include every recording with speaker untracked")
        expected = {"train0", "train1"}
    if names != paths or {r["partition"] for r in result} != expected:
        raise ValueError(
            "inventory must cover corpus and both training shards plus holdout"
        )
    return sorted(result, key=lambda r: r["path"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ECC)
    parser.add_argument("--check", type=Path)
    a = parser.parse_args()
    if a.check:
        rows = catalog(a.root, a.check)
        for r in rows:
            if sha(a.root / r["path"]) != r["sha256"]:
                raise ValueError("content changed: " + r["path"])
        print(
            {
                k: sum(r["partition"] == k for r in rows)
                for k in ("train0", "train1", "holdout")
            }
        )
    else:
        w = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
        w.writerow(FIELDS)
        for p in sorted(inventory(a.root)):
            w.writerow([p, sha(a.root / p), "", "", "exclude"])
