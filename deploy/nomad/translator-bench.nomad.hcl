variable "source_url" {
  type        = string
  description = "HTTP(S) URL of a tar.gz of the repository, with bench-data/sermon_phrases.json, that node-6 can fetch"
}

variable "models" {
  type        = string
  description = "One model per line: name|hf-id|device|dtype|native prompt|native-only"
  default     = <<-EOT
    qwen3-4b|Qwen/Qwen3-4B-Instruct-2507|cuda:0|float16||
    tower-plus-2b|Unbabel/Tower-Plus-2B|cuda:0|float32||
    hunyuan-mt-7b|tencent/Hunyuan-MT-7B|auto|float16|hunyuan|
    seed-x-ppo-7b|ByteDance-Seed/Seed-X-PPO-7B|auto|float16|seedx|1
    qwen3-8b|Qwen/Qwen3-8B|auto|float16||
    tower-plus-9b|Unbabel/Tower-Plus-9B|auto|float16||
  EOT
}

job "qol-translator-bench" {
  type        = "batch"
  datacenters = ["home"]

  group "bench" {
    restart {
      attempts = 0
      mode     = "fail"
    }

    reschedule {
      attempts  = 0
      unlimited = false
    }

    task "bench" {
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

      env = {
        QOL_TRANSLATE_GLOSSARY = "{\"cult\": \"secta\"}"
      }

      template {
        destination = "local/models.txt"
        data        = var.models
      }

      template {
        destination = "local/run.sh"
        perms       = "0755"
        data        = <<-EOT
          set -euo pipefail
          export DEBIAN_FRONTEND=noninteractive HOME=/root
          export UV_CACHE_DIR=/root/.cache/uv HF_HOME=/root/.cache/huggingface UV_PYTHON_INSTALL_DIR=/root/.cache/uv-python UV_PYTHON_PREFERENCE=only-managed
          tools=/root/.cache/qol-tools
          mkdir -p "$tools/bin"
          export PATH="$tools/bin:$PATH"
          apt-get update -qq
          apt-get install -y -qq curl ca-certificates >/dev/null
          command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$tools/bin" INSTALLER_NO_MODIFY_PATH=1 sh
          src="$NOMAD_TASK_DIR/src"
          out="$NOMAD_TASK_DIR/out"
          mkdir -p "$out"
          df -h /root/.cache | tail -1
          uv venv -q --python 3.12 /opt/translate
          uv pip install -q --python /opt/translate/bin/python --index-url https://download.pytorch.org/whl/cu126 torch==2.8.0
          uv pip install -q --python /opt/translate/bin/python -r "$src/deploy/gpu-e2e/requirements-translate.txt"
          while IFS='|' read -r name model device dtype native nativeonly; do
            [ -n "$name" ] || continue
            echo "=== $name ($model on $device, $dtype)"
            /opt/translate/bin/python -c "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1])" "$model" >/dev/null 2>&1 || { echo "download failed for $model"; continue; }
            flags=()
            [ -n "$native" ] && flags+=(--native "$native")
            [ -n "$nativeonly" ] && flags+=(--native-only)
            QOL_TRANSLATE_LLM_MODEL="$model" QOL_TRANSLATE_LLM_DEVICE="$device" QOL_TRANSLATE_LLM_DTYPE="$dtype" \
              /opt/translate/bin/python "$src/e2e/bench/live_translate_bench.py" --phrases "$src/bench-data/sermon_phrases.json" --output "$out/$name.json" "$${flags[@]}" 2>"$out/$name.err" || { echo "bench failed for $name"; tail -5 "$out/$name.err"; }
            nvidia-smi --query-gpu=index,memory.used --format=csv,noheader
          done < "$NOMAD_TASK_DIR/models.txt"
          ls -la "$out"
        EOT
      }

      resources {
        cpu    = 8000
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
