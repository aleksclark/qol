variable "bundle" { type = string }
variable "teacher" {
  type    = string
  default = "qwen"
  validation {
    condition     = contains(["qwen", "cosyvoice"], var.teacher)
    error_message = "Select qwen or cosyvoice."
  }
}
job "qol-distill-pilot" {
  id          = "qol-distill-${var.teacher}"
  name        = "qol-distill-${var.teacher}"
  type        = "batch"
  datacenters = ["home"]
  constraint {
    attribute = "${node.unique.name}"
    value     = "node-6"
  }
  group "pilot" {
    restart {
      attempts = 0
      mode     = "fail"
    }
    reschedule {
      attempts  = 0
      unlimited = false
    }
    task "generate" {
      driver = "docker"
      config {
        image      = "docker.io/nvidia/cuda:12.8.1-base-ubuntu24.04"
        entrypoint = ["/bin/bash", "-ec"]
        args = [<<-SH
          set -uo pipefail
          export DISTILL_START=$(date +%s.%N)
          cd "$NOMAD_TASK_DIR"
          base64 -d pilot.b64 > pilot.tar.gz
          bundle_sha=$(sha256sum pilot.tar.gz | cut -d' ' -f1)
          mkdir src && tar -xzf pilot.tar.gz -C src
          cd src
          bash install.sh "$TEACHER"
          out=/data/$bundle_sha/$TEACHER
          /opt/distill/bin/python run.py --teacher "$TEACHER" --out "$out"
          tar -C "$out" -czf "$NOMAD_TASK_DIR/result.tar.gz" accepted quarantine runs
        SH
        ]
        shm_size = 4294967296
        volumes  = ["qol-distill-pilot-data:/data", "qol-distill-pilot-cache:/root/.cache"]
      }
      env { TEACHER = var.teacher }
      template {
        destination     = "local/pilot.b64"
        left_delimiter  = "[[["
        right_delimiter = "]]]"
        data            = filebase64(var.bundle)
      }
      resources {
        cpu    = 4000
        memory = 24576
        device "nvidia/gpu" {
          count = 1
          constraint {
            attribute = "$${device.model}"
            value     = "Tesla V100-SXM2-16GB"
          }
        }
      }
    }
  }
}
