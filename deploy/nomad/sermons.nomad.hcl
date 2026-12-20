variable "bundle" { type = string }
variable "bundle_sha" { type = string }
variable "keep_original" {
  type    = bool
  default = false
}
job "qol-ecc-sermons" {
  type        = "batch"
  datacenters = ["home"]
  constraint {
    attribute = "${node.unique.name}"
    value     = "node-6"
  }
  group "corpus" {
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
          umask 077
          cd "$NOMAD_TASK_DIR"
          base64 -d bundle.b64 > src.tgz
          echo "$SERMON_BUNDLE_SHA  src.tgz" | sha256sum -c -
          mkdir src && tar -xzf src.tgz -C src && cd src
          df -PT /data /ecc
          test "$(df -PT /data | awk 'END {print $2}')" = fuse
          test "$(df -PT /ecc | awk 'END {print $2}')" = fuse
          test -r /ecc
          test -w /data
          # Fixed pre-provisioned quota volume for model downloads / installer cache.
          bash sermons/bootstrap.sh
          set --
          if test "$KEEP_ORIGINAL" = true; then set -- --keep-original; fi
          out=/data/$SERMON_BUNDLE_SHA/$KEEP_ORIGINAL
          /opt/distill/bin/python sermons/pipeline.py --root /ecc --manifest reviewed.tsv --out "$out" "$@"
          exec /opt/distill/bin/python sermons/verify.py "$out/corpus.db" reviewed.tsv --root /ecc
        SH
        ]
        shm_size = 4294967296
        volumes  = ["/mnt/moosefs/media/audiobooks/ECC:/ecc:ro", "/mnt/moosefs/configs/qol/sermons:/data:rw", "qol-ecc-model-cache:/root/.cache"]
      }
      env {
        SERMON_BUNDLE_SHA       = var.bundle_sha
        KEEP_ORIGINAL           = var.keep_original ? "true" : "false"
        PYTHONDONTWRITEBYTECODE = "1"
        OMP_NUM_THREADS         = "2"
        OPENBLAS_NUM_THREADS    = "1"
        UV_NO_CACHE             = "1"
      }
      template {
        destination     = "local/bundle.b64"
        left_delimiter  = "[[["
        right_delimiter = "]]]"
        data            = filebase64(var.bundle)
      }
      resources {
        cpu    = 6000
        memory = 32768
        device "nvidia/gpu" {
          count = 1
          constraint {
            attribute = "$${device.model}"
            value     = "Tesla V100-SXM2-16GB"
          }
        }
      }
      logs {
        max_files     = 3
        max_file_size = 5
      }
    }
  }
}
