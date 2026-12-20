# GPU streaming and reference-generation measurements

The same ten-minute English recording was fed at playback rate. Warmed recognition used real audio before the source clock started. No extra listener buffer was added. These runs exercise the model graph rather than browser upload latency.

| Live configuration | Onset lag median / p90 | Mid-speech stalls | Total stalled time |
|---|---|---:|---:|
| One RTX A6000, cold STT, one-shot speech | 27.48 / 33.89 s | 0 | 0 s |
| One RTX A6000, warmed STT, streaming speech | 6.91 / 9.29 s | 54 | 25.73 s |
| Shared A40, streaming capture for the factorial | 7.25 / 10.66 s | 56 | 26.83 s |
| Two A40s, isolated CosyVoice, fixed 25-token hop | 6.40 / 9.26 s | 40 | 8.12 s |

In the [matched replay experiment](../tools/factorial/README.md), all four arms used the same 191 requests. Shared growing/fixed hops stalled for 5.74/4.21 s, versus 4.29/1.49 s with isolated synthesis. The replay produced about 450 s of synthesized speech against 393 s in capture while retaining the capture's scheduled silence. Replay is useful for comparing configurations, not forecasting live gap totals. Each condition was measured once.

The [reference-data pilot](../e2e/distill/README.md) used synthetic source speech and utterance-aligned full/concise Spanish at two requested paces. On one 16 GB V100 the 12-example pilot produced 63.24 s of target audio. The subsequent 32-source, two-shard batch used one V100 per shard, accepted 128 examples and produced 792.78 s. Warm generation used 1.012 GPU-hours per accepted output hour; including bootstrap and model loading took 2.195. This is teacher synthesis cost, not training cost. Receipts and audio stay out of Git. Passing signal QC does not establish translation fidelity, speaker fidelity, or permissions for external corpus material.
