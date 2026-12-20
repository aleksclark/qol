# Timed CosyVoice replay

Use the Cosy Python environment and cached model weights. `QOL_FACTORIAL_SRC` is the **source root** that contains `e2e/processors/tts_cosyvoice.py` and its matching `gen/` bindings, not the model checkout. Default: the repository containing `replay.py`. Keep `cosy_replay.py` next to `replay.py`. For the staged measurement host:

```sh
QOL_FACTORIAL_SRC=/path/to/staged/src /opt/cosy/bin/python tools/factorial/replay.py \
  --workload workload.jsonl --seconds 600 --gpu 1 --hop 25 \
  --out run/results --ready-file run/tts.ready --epoch-file run/source.ns
```

`--gpu` indexes the visible device list. `QOL_COSYVOICE_DIR` defaults to `/root/.cache/qol-src/CosyVoice`; `QOL_COSYVOICE_MODEL` can override the weights directory. `--hop` is the **maximum** hop: both cells start at 25 tokens. Speed, continuation, voice prompt and context settings come from the processor environment. One-shot mode is never used.

Use fresh marker paths for each run. The launcher waits for `tts.ready` (and monitors replay's exit status), then starts `upstream.py contend --src "$QOL_FACTORIAL_SRC" --start-file run/source.ns`, or locally publishes an integer `time.monotonic_ns()` via atomic rename on the same host. This is not a Unix timestamp. Ready means that a closed warm-up request produced PCM on the resident model; the measured session starts with fresh voice/stream state. Warm-up needs a fixed prompt WAV or reference audio in the first text request, just as capture does.

Each JSONL `request` is protobuf JSON, as recorded by upstream's capture shim. `at` is seconds from source start. Replay takes rows in `[0, seconds)`, dispatches in capture order when due, and drains their real responses even if late. It neither fabricates a close at the cutoff nor repeats the workload to fill time. Open requests, empty closes, reference bytes, pace and prosody are passed to the processor without reconstruction from text. Like the processor, an empty close after an open request can produce audio. Audio is held in memory during measurement; scoring and disk writes are outside the timed section.

## Outputs

- `audio.wav`: concatenated mono S16LE processor output. `playout.wav`: what an immediate FIFO listener would play from epoch through the last sample, including starvation gaps. No startup cushion, pause injection, trim or time stretching.
- `chunks.jsonl`: processor emit time (before transport framing), frame count, raw and playout positions, gap and stall seconds, PCM peak, normalized RMS, near-clipped count and first/last sample at or above −50 dBFS. A final resampler tail is a real emit; a wire EOS with no samples isn't. Streams span open requests until closed.
- `requests.jsonl`: scheduled, actual start and completion times, text, open flag, applied speed, first attributed playout and its lag. Join by zero-based index to the original workload for the complete input. Continuing responses can contain audio for earlier text.
- `metrics.json` (published last): per-phrase first-to-second supply deficit `max(0, arrival2 - arrival1 - first_audio_duration)` vs. the **actual** second-emit stall after consuming queued audio; null deficit if there's no second emit. Total stall time sums only underruns within a phrase. Startup and between-phrase waits are not stalls. PCM onset lag is relative to request availability, **not** source speech onset (no source span in this format). Pause lag compares the between-phrase gap to captured `pause_before_ms`; the `audible_` variants use threshold crossings, including rendered silence. RTF is busy synthesis time / emitted duration. Word rate, clipping and RMS are delivery/signal proxies, not intelligibility or subjective quality scores.

Offline checks: `python3 -m unittest discover -s tools/factorial -p test_replay.py -v`.
