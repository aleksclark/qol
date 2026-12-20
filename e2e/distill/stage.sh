#!/usr/bin/env bash
# Emit a reproducible, allowlisted tarball locally; never submit a job.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
out=$(realpath -m -- "${1:?supply a new local tar.gz path}")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp "$root"/e2e/distill/{run.py,teachers.py,corpus.tsv,reference_pb2.py,reference.proto,install.sh,requirements-qwen.txt} "$tmp/"
cp "$root"/deploy/gpu-e2e/{requirements-cosyvoice.txt,build-constraints.txt} "$tmp/"
(set -C; LC_ALL=C tar -C "$tmp" --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --mode=u=rwX,go=rX -czf - . > "$out")
sha256sum "$out"
