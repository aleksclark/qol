#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates git ffmpeg espeak sox libsox-fmt-all build-essential python3-venv >/dev/null
python3 -m venv /opt/bootstrap
/opt/bootstrap/bin/pip -q install uv==0.11.3
uv=/opt/bootstrap/bin/uv
if [[ $1 == qwen ]]; then
  "$uv" venv --python /usr/bin/python3 /opt/distill
  "$uv" pip install --python /opt/distill/bin/python --index https://download.pytorch.org/whl/cu126 --index-strategy unsafe-best-match -r requirements-qwen.txt
elif [[ $1 == cosyvoice ]]; then
  "$uv" venv --python 3.10 --managed-python /opt/distill
  "$uv" pip install --python /opt/distill/bin/python --index https://download.pytorch.org/whl/cu121 --index-strategy unsafe-best-match --build-constraints build-constraints.txt -r requirements-cosyvoice.txt
  git clone -q --no-checkout https://github.com/FunAudioLLM/CosyVoice /opt/CosyVoice
  git -C /opt/CosyVoice checkout -q 074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc
  git -C /opt/CosyVoice submodule update -q --init --recursive
else
  exit 2
fi
