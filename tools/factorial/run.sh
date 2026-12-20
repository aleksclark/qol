#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
root=$PWD
[[ $(id -u) == 0 && $(uname -m) == x86_64 ]] || { echo 'Requires a root Linux x86_64 GPU container' >&2; exit 2; }
[[ ${ARM_SECONDS:-600} =~ ^[0-9]{3}$ ]] && (( ${ARM_SECONDS:-600} >= 120 && ${ARM_SECONDS:-600} <= 600 )) || { echo 'ARM_SECONDS must be 120..600' >&2; exit 2; }
[[ ! -e results && ! -e result.tgz ]] || { echo 'Use a fresh experiment directory' >&2; exit 2; }
sha256sum --quiet -c SHA256SUMS
mkdir -m 700 results
cp SHA256SUMS results/input-files.sha256
nvidia-smi --query-gpu=index,uuid,name,memory.total,driver_version --format=csv > results/gpus.csv
export NOMAD_TASK_DIR="$root" QOL_TRANSLATE_LLM_MODEL=Qwen/Qwen3-4B-Instruct-2507 HF_HUB_ENABLE_HF_TRANSFER=0 OMP_NUM_THREADS=2
# Source the build-time extraction of the staged cold setup (not its graph invocation).
source ./bootstrap.sh > >(tee results/bootstrap.log) 2>&1
for stage in cosy kyutai translate; do
  uv pip freeze --python "/opt/$stage/bin/python" > "results/packages-$stage.txt"
done
git -C "$cosy" rev-parse HEAD > results/cosyvoice-commit.txt
git -C "$cosy" submodule status --recursive >> results/cosyvoice-commit.txt
/opt/translate/bin/python - <<'PY'
import json, os
from pathlib import Path
from huggingface_hub import snapshot_download
refs = {repo: Path(snapshot_download(repo, local_files_only=True)).name for repo in ('kyutai/stt-1b-en_fr', os.environ['QOL_TRANSLATE_LLM_MODEL'])}
model = Path('/root/.cache/qol-src/CosyVoice/pretrained_models/Fun-CosyVoice3-0.5B')
commits = sorted({p.read_text().splitlines()[0] for p in (model/'.cache/huggingface/download').rglob('*.metadata')})
if len(commits) != 1: raise RuntimeError(f'expected one CosyVoice model snapshot, found {commits}')
refs['FunAudioLLM/Fun-CosyVoice3-0.5B-2512'] = commits[0]
Path('results/model-revisions.json').write_text(json.dumps(refs,indent=2)+'\n')
PY
# Resolve Moshi's declared auxiliary HF files before the offline measured processes.
/opt/kyutai/bin/python -c 'from moshi.models.loaders import CheckpointInfo; CheckpointInfo.from_hf_repo("kyutai/stt-1b-en_fr")'
/opt/translate/bin/python factorial/experiment.py
(cd results && find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS)
tar -czf result.tgz.partial results && mv result.tgz.partial result.tgz
printf 'Complete: %s/result.tgz\n' "$root"
