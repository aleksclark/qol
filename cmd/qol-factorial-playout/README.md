# Reconstruct Go playout for a factorial arm

```sh
go build -o /tmp/qol-factorial-playout ./cmd/qol-factorial-playout
/tmp/qol-factorial-playout --arm run/results --plan capture/plan.jsonl
```

Run **after** `tools/factorial/replay.py`. The source and replay clocks must share the source epoch. No model, service, or playback device is used. The plan is ordered JSONL, one `{ "source_start_ns": 0, "source_end_ns": 750000000, "silence_ns": 1000000000 }` per actual processor request (including empty closes). `silence_ns` is the recorded `slot.silence`, not a timestamp or a prosody estimate. Replay can select a prefix of the capture; only that prefix is joined. A short plan fails.

The arm supplies replay's `requests.jsonl` (`index`, `phrase`, `started`, `done`, `open`), `chunks.jsonl` (`request`, `arrival_s`, `audio_offset_frames`, `frames`, `wire_end`), and canonical Python `wave` mono 22050 Hz PCM16 `audio.wav`. `wire_end` is required on **every** model emit: true only if its final wire block carried EOS. A request without a marked emit gets an empty wire EOS at `done`. An empty open response is not a phrase boundary. A cutoff in an open stream never fabricates a closed-model tail.

Reconstruction splits each emit into 64 KiB blocks at the same measured arrival, then passes them through the live worker conditioner (100 ms hold, default trim and 15 ms fade). Planned silence is emitted at request start; it advances media position, so it can absorb lateness rather than being unconditionally appended after the previous sound. The listener uses the same clock as `evaluation.SimulatePlayback`. This reconstructs stage behavior from the measured emit times; it does not measure bus or subprocess transport latency.

## Outputs in the arm directory

- `go-events.jsonl`: one row per **conditioned stage output** in order. `kind` is `slot`, `pcm`, or `empty_eos`. `model_emission` is the zero-based input chunk that triggered the release (null for slots/empty EOS); held samples can come from earlier chunks. Includes `request`, `phrase`, `arrival_ns`, `media_start_ns`, `frames`, `silent`, `play_start_frames`, `stall_s`, and `pause_added_s`. Silent events advance media only and have no play start.
- `go-playout.wav`: rendered from epoch, with sample-rounded starts and digital silence in unfilled intervals. A non-silent event's PCM is exactly its `frames` starting at `play_start_frames` in this WAV.
- `go-metrics.json`: compact summary, published last. Top-level `requests`, `events`, `stalls`, `stall_s`, `pauses_added_s`, `drift_s`, and `playout_end_s`. `phrases` is an array indexed by replay phrase ID. Timing measures below are seconds; missing observations are `null`, not zero.

Per phrase:

- `onset_lag_s` = first rendered sample at or above 104 absolute PCM16 amplitude (replay's −50 dBFS proxy) minus `source_start_ns` converted to seconds. `audible_end_s` is exclusive. `pause_error_s` = rendered audible pause minus the nonnegative gap between adjacent source spans. Source start is the first request's start, end the maximum end in the phrase. A missing audible neighbor makes pause/error null.
- `first_second_deficit_s` = `max(0, second model arrival − first model arrival − first model PCM duration)`, as in replay. `first_second_conditioned_deficit_s` uses time of first stage release and total conditioned frames released before the second model emit, excluding slot silence (null if nothing was released). `first_second_stall_s` counts actual Go stall time on output triggered by the second emit. Wire splits, slot events, and synthetic empty EOS never count as extra model emits. A nonempty final resampler tail is an emit.
- `stall_s` attributes Go clock stalls to the phrase of the late stage event. Unlike immediate FIFO replay, phrase ID alone does not reset the Go listener's speaking state.

Inputs and existing outputs are never replaced. Remove or move the three `go-*` outputs explicitly to rerun. Test offline with `GOTOOLCHAIN=local GOPROXY=off go test ./cmd/qol-factorial-playout ./internal/worker ./internal/evaluation`.
