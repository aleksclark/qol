# Matched GPU contention × CosyVoice hop experiment

**On an existing, clean Linux x86-64 pod:** place `experiment.tgz` at `/workspace/experiment.tgz`. Run as root in a Debian/Ubuntu CUDA container with two otherwise idle, identical GPUs exposed to CUDA, a driver compatible with the staged cu126/cu121 wheels, enough VRAM on GPU0 to hold the original shared graph (including its spare Kyutai process), and disk/network for the cold model and wheel installs. No cloud API, CLI login, or pod lifecycle operations are involved.

```sh
tar -xzf /workspace/experiment.tgz -C /workspace && bash /workspace/qol-factorial/run.sh
```

The single success artifact is **`/workspace/qol-factorial/result.tgz`**. To use two-minute arms, change `bash` to `ARM_SECONDS=120 bash` in that command. Capture still uses the whole 600 s recording. For a clean rerun use a fresh extraction/output directory; existing measurements are never silently reused. If a step fails, inspect `results/bootstrap.log`, `results/capture.log`, or the arm's `tts.log` / `upstream.log`. An incomplete matrix does not produce a success tar.

## What is matched

1. Run the staged, timed English→Spanish graph once (Kyutai + local Qwen3-4B + streaming CosyVoice on GPU0). Record every actual synthesis request with its Go dispatch timestamp (not process-start time), the processor-read timestamp, source span and Go slot silence. Protobuf JSON retains all known fields, in particular reference PCM, pace, prosody and open/empty-close messages. Both clocks use Linux CLOCK_MONOTONIC relative to the first source packet. `workload.jsonl` is checked against `plan.jsonl` before publication.
2. Select one immutable sequence. Full runs include **all** requests from the ten-minute source, even dispatches after 600 s during drain. Short runs use the half-open prefix `[0, ARM_SECONDS)` without manufacturing a close. Each cell starts a new, warmed CosyVoice process, then a fresh copy of the real time-paced upstream graph on GPU0; a per-cell atomic source-clock marker releases the replay. Live translations consume GPU resources but do not change the matched requests. Upstream runs the same length of audio as the chosen window and drains the final Qwen turn. Any TTS overhang after upstream finishes is a drain, not continued synthetic load.
3. Cross TTS placement (GPU0 shared vs GPU1 separate) with initial→maximum speech-token hop (25→25 vs 25→50). All four run sequentially with the same inherited CPU affinity, thread limits, staged source/model snapshots, reference material, seed, fixed order, and no added listener delay. Cosy's initial prompt alignment/lookahead still applies. TTS inference is serial FIFO: the deadline is fixed; when busy it starts late, it never shifts subsequent deadlines or drops work. Warm-up uses a private voice/stream; fresh measured sessions start with the same RNG seed. GPU kernels, thread scheduling and live upstream decisions are not guaranteed bitwise deterministic.

## What to inspect

`results/summary.json` has the 2×2 table and signed descriptive differences; lower is better for deficit, stall and lag. One cell per condition is not a confidence interval. The runner rejects unequal counts, selected-file hashes or timed-protobuf hashes. The latter hashes repeated `[big-endian float64 deadline seconds, uint32 protobuf length, deterministic protobuf bytes]`. `summary.json` also identifies the full capture, source and slot-plan SHA-256. `design.json`, GPU inventory, package freezes, model revisions, input and output file manifests accompany the raw data. Logs and workload contain transcript and reference audio; handle the tar accordingly.

**Use `go-metrics.json`, `go-events.jsonl`, and `go-playout.wav` in each arm for listener results.** These use the real worker's PCM conditioner and the real Go evaluation clock, not raw vocoder inter-arrival gaps. Captured slot silence is held fixed between arms; PCM trim/fade/100 ms stage hold are original worker behavior, not an added listener buffer. The reconstruction does not include pipe or bus transport overhead. It reports source-relative audible onset and pause error, mid-speech stall seconds, intrinsic first→second supply deficit and actual second-emission stall. `null` means unobservable, e.g. only one model emit. `metrics.json` and `playout.wav` are separate, immediate-FIFO diagnostics. `requests.jsonl`, `chunks.jsonl`, `audio.wav` preserve deadlines, starts/completions, chunk arrivals, speed and raw PCM. RTF = busy synthesis seconds / raw audio seconds; clipping, RMS and words per second are proxies, not ASR accuracy or MOS. See `README-replay.md` and the Go CLI README (`PLAYOUT.md` in the archive).

## Offline build / tests

From the checkout, with a populated Go module cache, ffprobe, and a 600-second English MP3 you have permission to benchmark:

```sh
python3 tools/factorial/from_checkout.py /path/to/english.mp3 /tmp/experiment.tgz
GOPROXY=off GOTOOLCHAIN=local go test ./cmd/qol-factorial-playout ./internal/worker ./internal/evaluation
# Extract somewhere fresh. Use a Python >=3.10 with staged protobuf (>=7.36.1,<8) and numpy.
FACTORIAL_TEST_SRC=/path/to/extracted/qol-factorial/src python3 -m unittest discover -s tools/factorial -v
```

Build compiles two static Linux/amd64 binaries with network module lookup disabled, carries the actual staged processors/bindings, sample and requirements, and extracts the install section of the known-good staged `run.sh` verbatim. Go isn't needed on the pod. Cold installs **do** download dependencies and weights; bootstrap resolves the same upstream defaults as the original, and records the installed versions/revisions rather than claiming floating model refs are permanent pins. Verification without GPUs uses protocol stand-ins and known PCM timing; it does not validate driver/VRAM compatibility or measure actual speech quality.
