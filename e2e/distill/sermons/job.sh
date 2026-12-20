#!/usr/bin/env bash
# No registration path. Emit a reviewable local spec only.
set -euo pipefail
umask 077
[[ $# == 2 || $# == 3 ]] || { echo 'usage: job.sh reviewed.tsv NEW-STAGE-DIR [--keep-original]' >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd); repo=$(cd "$here/../../.." && pwd)
manifest=$(realpath -e "$1"); output=$(realpath -m "$2"); keep=false
if [[ $# == 3 ]]; then [[ $3 == --keep-original ]] || exit 2; keep=true; fi
mkdir "$output"; tmp=$(mktemp -d "$output/stage.XXXXXX"); trap 'rm -rf -- "$tmp"' EXIT
mkdir "$tmp/sermons"; cp "$manifest" "$tmp/reviewed.tsv"
python3 "$here/catalog.py" --check "$tmp/reviewed.tsv" --root "${ECC_ROOT:-/mnt/moosefs/media/audiobooks/ECC}"
cp "$here"/{pipeline,asr,catalog,models,verify}.py "$here/bootstrap.sh" "$tmp/sermons/"
cp "$here/../"{teachers.py,run.py,reference_pb2.py,install.sh} "$tmp/"
cp "$repo/deploy/gpu-e2e/"{requirements-cosyvoice.txt,build-constraints.txt} "$tmp/"
tar -C "$tmp" --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 --mode='u=rwX,go=rX' -cf - . | gzip -n > "$output/src.tgz"
hash=$(sha256sum "$output/src.tgz" | cut -d' ' -f1)
nomad job run -output -var="bundle=$output/src.tgz" -var="bundle_sha=$hash" -var="keep_original=$keep" "$repo/deploy/nomad/sermons.nomad.hcl" > "$output/job.tmp"
mv "$output/job.tmp" "$output/job.json"
printf 'Rendered only: %s/job.json (bundle %s)\n' "$output" "$hash"
