variable "source_url" {
  type        = string
  description = "HTTP(S) URL of a tar.gz of the repository that node-6 can fetch"
}

variable "prefix" {
  type        = string
  default     = "qol.e2e."
  description = "NATS subject namespace, kept apart from the qol-graph job's qol.graph.* subjects"
}

variable "translator_model" {
  type    = string
  default = "Qwen/Qwen3-4B-Instruct-2507"
}

variable "environment" {
  type    = map(string)
  default = {}
}

job "qol-graph-split" {
  type        = "batch"
  datacenters = ["home"]

  group "upstream" {
    restart {
      attempts = 0
      mode     = "fail"
    }

    reschedule {
      attempts  = 0
      unlimited = false
    }

    task "workers" {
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
        QOL_NATS_PREFIX         = var.prefix
        QOL_TRANSLATE_LLM_MODEL = var.translator_model
      }, var.environment)

      template {
        destination = "secrets/nats.env"
        env         = true
        change_mode = "noop"
        data        = <<-EOT
          QOL_NATS_URL={{ range $index, $service := nomadService "nats" }}{{ if $index }},{{ end }}nats://{{ $service.Address }}:{{ $service.Port }}{{ end }}
          QOL_NATS_USER=qol
          QOL_NATS_PASSWORD={{ with nomadVar "nomad/jobs/qol-graph-split" }}{{ .nats_password }}{{ end }}
        EOT
      }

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
          processors="$src/e2e/processors"
          mkdir -p "$out"

          uv venv -q --python 3.12 /opt/kyutai
          uv pip install -q --python /opt/kyutai/bin/python --index-url https://download.pytorch.org/whl/cu126 torch==2.8.0
          uv pip install -q --python /opt/kyutai/bin/python -r "$req/requirements-kyutai.txt"
          uv venv -q --python 3.12 /opt/translate
          uv pip install -q --python /opt/translate/bin/python --index-url https://download.pytorch.org/whl/cu126 torch==2.8.0
          uv pip install -q --python /opt/translate/bin/python -r "$req/requirements-translate.txt"
          /opt/translate/bin/python -c 'import os; from huggingface_hub import snapshot_download; snapshot_download("kyutai/stt-1b-en_fr"); snapshot_download(os.environ["QOL_TRANSLATE_LLM_MODEL"])'
          (cd "$src" && go build -o /opt/qol-worker ./cmd/qol-worker)

          export QOL_KYUTAI_STT_DEVICE=cuda:0 QOL_TRANSLATE_LLM_DEVICE="$${QOL_TRANSLATE_LLM_DEVICE:-cuda:1}"
          export QOL_TRANSLATE_LLM_WINDOW="$${QOL_TRANSLATE_LLM_WINDOW:-20}" QOL_TRANSLATE_GLOSSARY="$${QOL_TRANSLATE_GLOSSARY:-{\"cult\": \"secta\"}}"
          pids=()
          worker() {
            /opt/qol-worker run "$@" > >(sed -u "s/^/[$2] /") 2>&1 &
            pids+=("$!")
          }
          worker --type capture
          worker --type stt-whisper --spare-processor --processor /opt/kyutai/bin/python --processor-arg "$processors/stt_kyutai.py"
          worker --type prosody --attach-reference-audio
          worker --type translate --translator llm --complete-phrases --processor /opt/translate/bin/python --processor-arg "$processors/translate_llm.py"
          worker --type conductor --summarize-turns "$${QOL_SUMMARIZE_TURNS:-16}"
          worker --type record --name record-en --input graph.record-en.input --output graph.record-en.completed --output-dir "$out"
          echo "upstream workers started on prefix $QOL_NATS_PREFIX"
          trap 'kill "$${pids[@]}" 2>/dev/null' EXIT
          wait -n "$${pids[@]}"
          echo "a worker exited; stopping"
          exit 1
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
