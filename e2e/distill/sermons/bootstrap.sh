#!/usr/bin/env bash
# Allocation-only bootstrap. No corpus inputs are opened during dependency setup.
set -euo pipefail
bash install.sh cosyvoice
uv=/opt/bootstrap/bin/uv
"$uv" pip install --python /opt/distill/bin/python --no-deps langid==1.1.6
"$uv" venv --python /usr/bin/python3 /opt/asr
"$uv" pip install --python /opt/asr/bin/python faster-whisper==1.2.1 ctranslate2==4.6.3 av==16.1.0 onnxruntime==1.23.2 numpy==1.26.4 huggingface-hub==0.35.1
/opt/distill/bin/python - <<'PY'
import sys
sys.path.insert(0,'sermons')
from huggingface_hub import snapshot_download
from models import ASR, ASR_REV, LLM, LLM_REV
from teachers import MODELS
snapshot_download(ASR, revision=ASR_REV, allow_patterns=['*.json','*.txt','model.bin'])
snapshot_download(LLM, revision=LLM_REV, allow_patterns=['*.json','*.safetensors','*.txt'])
model, revision = MODELS['cosyvoice']
snapshot_download(model, revision=revision)
PY
