variable "source_url" {
  type        = string
  description = "HTTP(S) URL of a tar.gz of the repository (plus sermon_sample.mp3 at its root) that node-6 can fetch"
}

variable "seconds" {
  type    = string
  default = "180"
}

variable "translator_model" {
  type    = string
  default = "Qwen/Qwen3-4B-Instruct-2507"
}

variable "environment" {
  type    = map(string)
  default = {}
}

job "qol-graph-e2e-gpu" {
  type        = "batch"
  datacenters = ["home"]

  group "e2e" {
    restart {
      attempts = 0
      mode     = "fail"
    }

    reschedule {
      attempts  = 0
      unlimited = false
    }

    task "e2e" {
      driver = "docker"

      config {
        image      = "docker.io/nvidia/cuda:12.8.1-base-ubuntu24.04"
        entrypoint = ["/bin/bash", "-lc"]
        args       = ["$${NOMAD_TASK_DIR}/run.sh"]
        shm_size   = 8589934592
        volumes    = ["qol-python-cache:/root/.cache"]
      }

      artifact {
        source      = var.source_url
        destination = "local/src"
      }

      env = merge({
        QOL_E2E_SECONDS         = var.seconds
        QOL_TRANSLATE_LLM_MODEL = var.translator_model
      }, var.environment)

      template {
        destination = "local/run.sh"
        perms       = "0755"
        data        = <<-EOT
          set -euo pipefail
          export DEBIAN_FRONTEND=noninteractive HOME=/root
          export UV_CACHE_DIR=/root/.cache/uv HF_HOME=/root/.cache/huggingface UV_PYTHON_INSTALL_DIR=/root/.cache/uv-python UV_PYTHON_PREFERENCE=only-managed
          export GOMODCACHE=/root/.cache/gomod GOCACHE=/root/.cache/gobuild GOTOOLCHAIN=local
          tools=/root/.cache/qol-tools
          mkdir -p "$tools/bin"
          export PATH="$tools/go/bin:$tools/bin:$PATH"
          apt-get update -qq
          apt-get install -y -qq ffmpeg git curl ca-certificates build-essential >/dev/null
          [ -x "$tools/go/bin/go" ] || curl -fsSL https://go.dev/dl/go1.26.6.linux-amd64.tar.gz | tar -C "$tools" -xz
          command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$tools/bin" INSTALLER_NO_MODIFY_PATH=1 sh

          src="$NOMAD_TASK_DIR/src"
          req="$src/deploy/gpu-e2e"
          out="$NOMAD_TASK_DIR/out"
          mkdir -p "$out"
          started=$(date +%s)

          uv venv -q --python 3.12 /opt/kyutai
          uv pip install -q --python /opt/kyutai/bin/python --index-url https://download.pytorch.org/whl/cu126 torch==2.8.0
          uv pip install -q --python /opt/kyutai/bin/python -r "$req/requirements-kyutai.txt"
          uv venv -q --python 3.10 /opt/cosy
          uv pip install -q --python /opt/cosy/bin/python --extra-index-url https://download.pytorch.org/whl/cu121 --index-strategy unsafe-best-match --build-constraints "$req/build-constraints.txt" -r "$req/requirements-cosyvoice.txt"
          uv venv -q --python 3.12 /opt/translate
          uv pip install -q --python /opt/translate/bin/python --index-url https://download.pytorch.org/whl/cu126 torch==2.8.0
          uv pip install -q --python /opt/translate/bin/python -r "$req/requirements-translate.txt"

          cosy=/root/.cache/qol-src/CosyVoice
          if [ ! -d "$cosy/.git" ]; then
            git clone -q --recursive https://github.com/FunAudioLLM/CosyVoice "$cosy"
          fi
          git -C "$cosy" checkout -q 074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc
          git -C "$cosy" submodule update -q --init --recursive
          /opt/translate/bin/python - <<'PY'
          import os
          from huggingface_hub import snapshot_download
          snapshot_download("FunAudioLLM/Fun-CosyVoice3-0.5B-2512", local_dir="/root/.cache/qol-src/CosyVoice/pretrained_models/Fun-CosyVoice3-0.5B")
          snapshot_download("kyutai/stt-1b-en_fr")
          snapshot_download(os.environ["QOL_TRANSLATE_LLM_MODEL"])
          PY
          echo "setup seconds: $(( $(date +%s) - started ))"
          nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv,noheader

          cd "$src"
          set +e
          env QOL_RUN_REAL_GRAPH_E2E=1 QOL_E2E_REALTIME=1 QOL_E2E_WARMUP="$${QOL_E2E_WARMUP:-60s}" \
            QOL_E2E_SAMPLE="$src/sermon_sample.mp3" \
            QOL_E2E_STT_PYTHON=/opt/kyutai/bin/python QOL_E2E_STT_PROCESSOR=stt_kyutai.py QOL_KYUTAI_STT_DEVICE=cuda:0 \
            QOL_E2E_TRANSLATOR=llm QOL_E2E_TRANSLATE_PYTHON=/opt/translate/bin/python QOL_TRANSLATE_LLM_DEVICE=cuda:1 \
            QOL_E2E_TTS_PYTHON=/opt/cosy/bin/python QOL_E2E_TTS_PROCESSOR=tts_cosyvoice.py QOL_COSYVOICE_DIR="$cosy" \
            QOL_COSYVOICE_DEVICE="$${QOL_COSYVOICE_DEVICE:-cuda:1}" QOL_TRANSLATE_LLM_WINDOW="$${QOL_TRANSLATE_LLM_WINDOW:-40}" \
            QOL_E2E_SUMMARIZE_TURNS="$${QOL_E2E_SUMMARIZE_TURNS:-40}" \
            QOL_E2E_COMPLETE_PHRASES="$${QOL_E2E_COMPLETE_PHRASES:-1}" QOL_TRANSLATE_GLOSSARY="$${QOL_TRANSLATE_GLOSSARY:-{\"cult\": \"secta\"}}" \
            QOL_E2E_ATTACH_REFERENCE=1 QOL_E2E_DUMP_PCM="$out/spanish.pcm" \
            go test -count=1 -v -timeout 60m -run TestRealEnglishToSpanishAudioGraph ./e2e/ 2>&1 | tee "$out/e2e.log"
          status=$${PIPESTATUS[0]}
          set -e
          cp e2e-artifacts/*.ogg "$out/" 2>/dev/null || true
          nvidia-smi --query-gpu=index,memory.used --format=csv,noheader
          exit "$status"
        EOT
      }

      resources {
        cpu    = 16000
        memory = 32768

        device "nvidia/gpu" {
          count = 2

          constraint {
            attribute = "$${device.model}"
            value     = "Tesla V100-SXM2-16GB"
          }
        }
      }
    }
  }
}
