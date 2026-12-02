# Streaming architecture proposal

Status: phases P0, P1, and part of P3 are implemented (see "Implementation status" at the end). Decisions: the translator reads committed words only; Seed-X and Nemotron licenses are acceptable; there is no human reference translation yet.

## Why change

Today every stage works on whole utterances. The recognizer cuts the English into pieces (at clause boundaries, or hard at 4 s). Each piece is translated alone, synthesized alone, and butted against its neighbours. That produces the defects heard in the Spanish track:

- **Mid-word cuts:** for example "Y el resto de AP" followed by "Ostles poner…".
- **Fragments translated without context:** for example "Así que aquí está el" followed by "Cosa".
- **Resets at every boundary:** intonation, speed, pitch, and loudness all start over.
- **Hard joins:** 7 abrupt onsets and 7 click candidates, every one at a piece boundary.

Lag is bounded below by the piece length, so it cannot fall much under the current 5 s median.

The goal is a fully streamed graph:
- every stage consumes and produces continuous streams;
- every stage keeps the context it needs;
- every stage accepts control inputs as well as data, so a coordinator can steer it, for example "condense what you have not said yet; we are 6 s behind".

## Principles

1. **Streams, not utterances.** Data flows as deltas on a session timeline. A delta is either *tentative* (it may be replaced) or *committed* (immutable). Every delta carries the source media span it covers.
2. **Three planes per stage.** Each stage has *data* in and out, *control* in (typed directives), and *telemetry* out (watermarks and backlog). The current `qol.Stage` ports gain a control port and a telemetry port.
3. **Stateful, session-affine stages.** The translator keeps dialogue context and the synthesizer keeps acoustic context, so each session is pinned to one worker instance per stage. Assignment is explicit. It is not the result of a NATS queue group.
4. **Closed loop.** A `conductor` stage reads telemetry and prosody and issues control: speed nudges, condensing, glossary updates, skips. Policies live there, not inside the model workers.
5. **Speak only what is committed.** The synthesizer voices committed target text. Text it has accepted but not yet spoken stays revisable, which is what makes "condense the backlog" possible.

## Graph

```text
mic/WebTransport ─► capture ─► asr ─(words: tentative|committed + times)─► translator ─(es text deltas)─► tts ─(PCM)─► playout ─► listeners / record-es
                      │          │                                          ▲      │                    ▲   │            │
                      │          └─► prosody ─(word/frame features, emotion, reference audio)──────────┼───┼────────────┘
                      │                                                     │      │                    │   │
                      └─► record-en                     conductor ◄── telemetry (watermarks, backlog, lag) from every stage
                                                            │
                                                            └── control ──► asr / translator / tts / playout
```

## Contracts (protobuf sketch)

```proto
message StreamDelta {
  string stream = 1;            // "asr.words", "translation.es", "tts.audio"
  uint64 revision = 2;          // increases on every replace
  uint64 committed_through = 3; // position (word or token index) that is now immutable
  repeated Token tokens = 4;    // replacement tail starting at tokens[0].index
  MediaSpan span = 5;           // source media covered
  ProsodyPayload prosody = 6;   // optional, aligned to the tokens
}

message Token { uint64 index = 1; string text = 2; MediaSpan span = 3; float confidence = 4; }

message Control {
  string stage = 1;
  oneof directive {
    Condense condense = 2;        // scope = unspoken backlog; target_ratio, deadline
    SetPace set_pace = 3;         // tts: continuous speed multiplier, ramp time
    SetStyle set_style = 4;       // tts: emotion/instruction or reference-audio id
    GlossaryUpdate glossary = 5;  // translator: term pairs, names
    Summarize summarize = 6;      // translator: fold old context into a running summary
    Flush flush = 7;              // finish and commit what is pending (end of speech)
    Skip skip = 8;                // drop unspoken material up to a position
    Resync resync = 9;            // re-send from a sequence after a detected gap
  }
}

message Telemetry {
  string stage = 1;
  MediaTime consumed_through = 2;  // source time fully consumed
  MediaTime committed_through = 3; // source time whose output is committed
  double backlog_seconds = 4;      // work accepted but not yet emitted or spoken
  double processing_ms = 5;
  uint64 spoken_token_index = 6;   // tts/playout: last target token actually voiced
}
```

**Transport.** Core NATS still fits, with no JetStream:
- Subjects are per session: `qol.s.<session>.<stage>.data`, `.control`, `.telemetry`.
- Positions are cumulative, so a receiver detects a gap and sends `Resync`. Senders keep a short in-memory replay buffer (a few seconds) to answer it.
- The conductor assigns sessions to stage instances on `qol.assign.<stage>`, which replaces queue groups for stateful stages.

## Stages and model candidates

Licenses and capabilities were checked against model cards on 2026-11-20. "Volta" means the fleet V100s: sm_70, no bf16, no FlashAttention 2, and no vLLM ≥ 0.20.

### ASR: words with tentative tail and committed prefix

| Candidate | Why | Concerns |
| --- | --- | --- |
| sherpa-onnx streaming Zipformer (current) | Greedy transducer output is append-only, so a committed prefix is free; runs on CPU | No punctuation (the online punctuation model covers it); lower accuracy |
| Kyutai STT 1B en/fr (CC-BY-4.0) | True streaming with a 0.5 s delay; native punctuation and word timestamps; semantic end-of-turn signal; append-only | Semantic VAD only in the Rust server; Volta untested |
| NVIDIA Nemotron speech streaming en 0.6B (NVIDIA Open Model License) | Cache-aware, with latency selectable from 80 ms to 1.1 s; punctuation; word timestamps; Volta listed as supported | Partials are revisable; license review needed |

Proposal: keep Zipformer for the first phase and emit word deltas instead of utterances. Then evaluate Kyutai STT 1B on the 3060 and Nemotron on a V100 for accuracy, commit delay, and end-of-turn quality.

### Prosody

Keep the pure-Go DSP, but emit per-word and per-frame features along the word stream instead of per utterance. Emotion (emotion2vec+) runs over sliding 2–3 s windows. A rolling reference-audio window (the last N seconds of speech) is exposed for synthesizer style conditioning.

### Translator: the stateful core

| Candidate | License | Notes |
| --- | --- | --- |
| Qwen3-4B-Instruct-2507 | Apache-2.0 | Spike below: fluent continuation across fragments; follows condense instructions on a backlog |
| Seed-X-PPO-7B | OpenMDW | Translation-specialized and RL-tuned; strong reported en→es; instruction following to be tested |
| TranslateGemma 4B/12B | Gemma terms, gated | Translation-specialized; 2k context limits rolling context |
| Hunyuan-MT-7B | Tencent Hunyuan Community License; excludes EU/UK/South Korea | WMT25 results are strong, but the license is territorial |
| Tower+ 9B | CC-BY-NC-SA | Strong instruction-following MT; non-commercial only |
| opus-mt-tc-big (current) | CC-BY | No context and no instructions; fallback only |

**Method: conversational simultaneous MT.**
- Each committed source span (a clause, or every k committed words under a wait-k or LocalAgreement policy) becomes a user turn.
- The model answers with the Spanish that *continues* its previous output.
- The dialogue grows append-only, so the KV cache is reused (prompt caching in llama.cpp or vLLM).

**Context management:**
- a fixed system prompt with role, register, and glossary;
- a running summary of older material, rewritten on `Summarize`;
- the last N turns verbatim;
- the current turn.

**Controls:**
- `Condense(target_ratio, scope=unspoken)` re-renders the not-yet-spoken target backlog more briefly.
- `GlossaryUpdate` adds names and terms such as scripture books or speaker names.
- `Summarize` folds old turns into the summary.
- `Flush` commits the rest at end of speech.
- `SetRegister` changes formality or style.

**Serving:**
- Local 3060: vLLM or llama.cpp with prompt caching.
- V100: llama.cpp (sm_70 supported) or vLLM 0.18.x, in fp16.

### TTS: streaming text in, continuous audio out

| Candidate | Text-in streaming | Spanish | Controls | License | Notes |
| --- | --- | --- | --- | --- | --- |
| Fun-CosyVoice3 0.5B | Yes (generator input, "bi-streaming") | Yes | Instruct (emotion, speed, volume) and zero-shot reference audio | Apache-2.0 | Best fit: continuity plus controls plus emotion by reference. Claims 150 ms first audio; vLLM/TensorRT-LLM serving. Defaults to bf16, so test fp16 on Volta |
| Kokoro-82M (current) | No | Yes | Speed, F0 shift/range (ours), gain | Apache-2.0 | Fast fallback. Needs crossfades and smoothed controls at segment joins |
| Kyutai Pocket TTS 100M | To verify | Yes (2026 multilingual) | Voice cloning | CC-BY-4.0, gated | CPU; worth a spike |
| Kyutai TTS 1.6B | Yes | No (en/fr) | Voice cloning | CC-BY-4.0 | Architecture reference only |
| VibeVoice-Realtime 0.5B | Yes | Preset voices only | No cloning or emotion | MIT | Not controllable enough |
| Chatterbox Multilingual | No (forks chunk only) | Yes | Exaggeration, reference audio | MIT | Reference conditioning moved emotion (round 3), but RTF is 0.55 on the 3060 and it has no text streaming |
| Qwen3-TTS | Sentence-level only in released code | Yes | Instruct | Apache-2.0 | Slow here; bf16 only |

**Controls:**
- `SetPace` ramps over hundreds of milliseconds, never stepping.
- `SetStyle` takes an instruction or a reference-audio window.
- `Skip` and `Flush` drop or finish pending material.

**Telemetry:** `spoken_token_index`, buffered seconds, and first-audio latency.

### Playout

The playout stage keeps one continuous output clock per session. It crossfades segment joins, enforces a minimum inter-phrase gap, and applies pace changes as ramps. It reports which target tokens have actually been voiced, which is what lets the translator safely rewrite the unspoken backlog.

### Conductor

The conductor is a small deterministic policy service, with no model. Inputs:
- telemetry from every stage;
- the prosody stream.

Outputs:
- **Lag control.** Lag is the gap between the output clock and source time for the aligned content, with thresholds L1 < L2 < L3:
  - over L1, raise TTS pace slowly, capped at about 1.25×;
  - over L2, `Condense(0.7, scope=unspoken)` to the translator;
  - over L3, `Skip` to the next sentence boundary and resume.
- **Style.** Map smoothed prosody and emotion to `SetStyle` and `SetPace`, with hysteresis so delivery does not flap.
- **Context hygiene.** `Summarize` every N minutes or when the context passes a token budget, and seed the session glossary.
- **Recovery.** Watch for gaps and stalls; issue `Resync` or reassign the stage.

## Spike results (this round)

`e2e/bench/llm_streaming_translate.py`: Qwen3-4B-Instruct-2507 on the RTX 3060 in bf16 (Hugging Face `generate`, no serving optimizations), fed the 39 ASR fragments from the 90 s clip as conversational turns.

- **Continuity:** fragments that were split mid-thought come out as fluent continuations. "así que aquí está el" + "asunto"; "es por eso que nosotros" + "nos llamamos hermanos y hermanas en la fe"; mid-word "AP"/"Ostles" becomes "los apóst…". Compare opus-mt's "Así que aquí está el" + "Cosa" and "AP" + "Ostles poner el dinero".
- **Latency:** median 395 ms per fragment, p90 626 ms. KV-cache reuse saved only about 30 ms at this context size, because decoding dominates. An optimized server (llama.cpp or vLLM) should cut this substantially.
- **Condense per fragment does not work:** tagging each fragment `[CONDENSE]` produced *more* Spanish (467 vs 453 syllables). Fragments are already minimal.
- **Condense on a backlog works:** asking for "at most 60%" over four-fragment backlogs gave a median syllable ratio of 0.77 (range 0.73–0.92) in about 1.0 s per call. The main point survived and asides were dropped. Example: "…vendían bienes, vendían casas, vendían activos y traían el dinero a los líderes de esta comunidad" became "…vendían bienes, casas y activos, y entregaban el dinero a los líderes."

**Design consequence.** Condensing must act on the unspoken backlog, so the synthesizer must report what it has spoken and accept replacement of what it has not. That is the reason for the spoken watermark and the "speak only committed" rule.

## Latency budget (target)

| Step | Target |
| --- | --- |
| ASR commit after word end | 0.3–0.6 s (Zipformer partials or Kyutai 0.5 s) |
| Translator read policy (wait for enough source) | 0.8–1.5 s (clause or wait-k) |
| Translator decode | 0.1–0.3 s with a serving engine |
| TTS first audio | 0.15–0.3 s (CosyVoice 3 bi-streaming) |
| **Ear-to-voice span** | **~2–3 s**, versus 5–6 s today |

## Hardware placement

| Hardware | Role |
| --- | --- |
| RTX 3060 (bf16) | Translator LLM and CosyVoice 3 for the first phases. vLLM works, and both models fit in about 10 GB |
| V100 ×2 (fleet) | ASR (Nemotron lists Volta); LLM via llama.cpp in fp16; CosyVoice 3 only if fp16 holds up. Shared with audiobook jobs, so one long-lived reservation at most |
| Fleet CPU (node-1 and others) | Capture, prosody DSP, emotion2vec, conductor, playout, records, Zipformer ASR, Kokoro fallback |

## Migration plan

Every phase is gated by the existing real-graph evaluation. That evaluation gains a translation reference set and a discontinuity metric (abrupt onsets and clicks per minute).

| Phase | Work | Gate |
| --- | --- | --- |
| P0 | Add `Control` and `Telemetry` ports and contracts; conductor skeleton that only observes; playout with crossfades and ramps; ASR emits word deltas | No regressions; discontinuities drop to near zero |
| P1 | Streaming translator (Qwen3-4B via vLLM or llama.cpp) consuming committed words; glossary and summarize controls | Better translation on a referenced sermon set than opus-mt; translator latency p90 < 0.5 s |
| P2 | CosyVoice 3 bi-streaming TTS with spoken watermark, pace ramps, and style by instruction or reference audio; Kokoro remains a fallback stage | First-audio p90 < 0.4 s; carry-through at or above Kokoro's; emotion agreement above round 3 |
| P3 | Conductor policies: pace, condense-backlog, skip; summarize cadence | p90 ear-to-voice span < 3.5 s on the sermon with bounded drift over 30 minutes |
| P4 | ASR upgrade (Kyutai STT 1B or Nemotron) with end-of-turn signals | Lower WER and commit delay than Zipformer |

The direct-model track (Hibiki-style fine-tune) stays separate. Its natural place is as a single stage that consumes audio plus control and emits audio plus telemetry under the same contracts.

## Open questions

- Translation quality reference: a human Spanish rendering of a few sermon minutes would let us score context-aware vs fragment translation directly.
- Whether tentative ASR words should drive speculative translation (lower lag, more retraction) or only committed words (simpler; this proposal's default).
- CosyVoice 3 on Volta in fp16, and its real first-audio latency with incremental text on the 3060.
- License review for Nemotron (NVIDIA Open Model License) and Seed-X (OpenMDW) before adoption.

## Implementation status

**Implemented:**
- **Contracts:** `ControlPayload` (condense, summarize, glossary), `TelemetryPayload`, `TranslationPayload.replaces`, and the translator processor protocol (`TranslatorRequest` / `TranslatorResponse`).
- **Channels:** `graph.translate.control` and `graph.telemetry`.
- **ASR:** commits only whole words, at clause boundaries or once a phrase reaches 3.5 s (everything but the last two words). Punctuation uses the previous six committed words as context, so continuations keep lower case. The recognizer's hard cut is now only a 15 s safety net. Mid-word splits such as "AP"/"Ostles" and "univer"/"Sal" are gone; one remains at a silence endpoint ("distribut"/"E").
- **Prosody:** publishes the decoded source clock every 250 ms.
- **Streaming translator:** `--translator=llm`, running Qwen3-4B-Instruct on the RTX 3060.
  - It keeps a conversation, a running summary, and a glossary per session.
  - Each committed fragment gets the Spanish that continues the previous output; a fragment may be held until more arrives.
  - It accepts condense, summarize, and glossary controls and reports context size.
- **TTS:**
  - Phrases are held until their slot is within 2 s of the source clock; held phrases are revisable through `replaces`, and stale replacements are dropped.
  - Speed, pitch, level, range, and arousal are smoothed between phrases.
  - Phrase edges get 30 ms fades, with at least 120 ms between phrases.
  - Kokoro resamples each phrase in one piece.
  - Telemetry reports the queue, backlog, and projected lag.
- **Conductor:**
  - It asks for condensing of the queued backlog beyond the next two phrases when projected lag exceeds 6 s, with a 1.5 s cooldown.
  - It asks for a context summary when the translator holds 16 turns.
- **Evaluation:** `qol-eval continuity`; the real graph test reports phrase joins and onsets, and can stream the input in real time (`QOL_E2E_REALTIME=1`) so the clock and backlog behave as live.

Results on the 90 s sermon clip, Kokoro on CPU:

| Configuration | Rate r | Level r | Pitch r | Range r | Onset lag median / p90 | Shortest phrase gap | Controls |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Line translator, no min gap | 0.72 | 0.87 | 0.80 | 0.73 | 5.08 s / 6.13 s | 199 ms | none |
| Line translator, defaults | 0.68 | 0.86 | 0.81 | 0.70 | 5.51 s / 6.61 s | 314 ms | none |
| LLM translator plus conductor, real-time input | 0.66 | 0.90 | 0.81 | 0.74 | 5.12 s / 6.30 s | 319 ms | 3 summarize |
| LLM translator plus conductor, real-time input, earlier tuning (protect 1 phrase) | 0.72 | 0.88 | 0.81 | 0.79 | 5.10 s / 6.34 s | n/a | 2 condense (1 applied, 1 too late), 7 summarize |

Observations:
- **Translation:** the translator continues across fragments faithfully once told never to finish the speaker's sentence; an earlier prompt invented clauses. Per-fragment latency is 0.2–0.8 s on the 3060 with Hugging Face `generate`.
- **Condensing:** it fires rarely on this clip, because lag stays near 5–6 s. Condensing a held backlog produced fluent but only modestly shorter Spanish in the probe (about 0.9 of the original), against 0.77 in the standalone spike.
- **Phrase joins:** gaps between phrases were never under 80 ms, even without the minimum gap, because Kokoro pads each phrase.
- **What remains audible:** Kokoro starts each phrase from digital silence (5–8 onsets per minute by `qol-eval continuity`, against 0 for natural English). Each phrase still gets its own intonation contour. Round 5 addresses this within the limits of a per-phrase synthesizer; the full fix needs a TTS that streams text across phrases (P2).

### Phrase flow (round 5)

Listening to the streamed output still revealed cuts inside sentences, so I measured them. Kokoro synthesizes each request separately with its own intonation and padding, and about half the spoken phrases ended mid-clause: 18 of 37 ended without `.?!,;:`.

**Changes:**
- **Clause merging:** TTS merges consecutive fragments (up to three) until one ends a clause. It waits up to `--clause-hold` on the source clock for the continuation.
- **Padding:** it trims Kokoro's own leading and trailing padding.
- **Gaps:** it pauses by punctuation: 350 ms after a sentence, 180 ms after a clause, 60 ms inside an unfinished one.
- **Continuation mark:** a phrase it must speak while its clause is still open is sent with a trailing comma, so Kokoro uses a continuation contour instead of a final fall.

Line translator, Kokoro on CPU, live-paced 90 s clip:

| Clause hold | Spoken phrases | Phrases ending mid-clause | Onset lag median / p90 | Rate r | Pitch r |
| --- | --- | --- | --- | --- | --- |
| No merging (before) | 37 | 18 | 5.51 s / 6.61 s | 0.68 | 0.81 |
| 1.0 s | 31 | 12 | 4.61 s / 6.18 s | 0.78 | 0.83 |
| 1.5 s | 30 | 11 | 4.68 s / 6.81 s | 0.74 | 0.84 |
| 2.5 s (default) | 25 | 6 | 5.34 s / 7.86 s | 0.74 | 0.68 |

Trimming Kokoro's padding gives back more time than the shorter holds cost. A longer hold buys flow at roughly 1 s of p90 lag. With the LLM translator, a 2.5 s hold and up to six merged fragments reached 5 of 24, but p90 lag rose to 10 s and the conductor had to condense three times. That is why merging is capped at three fragments.

### Better models (round 6)

Listening still found poor audio and translation errors that started in recognition. At 0:17, Zipformer heard "um" as "I'm", and the Spanish became "yo soy dios no pretende…". This round replaces the recognizer, the translator backend, and the synthesizer.

**Recognizer:** `stt_kyutai.py` runs Kyutai STT 1B (`kyutai/stt-1b-en_fr`) as a streaming processor.
- Its output is append-only, with native punctuation and casing.
- It commits at a sentence end, at a clause end after 5 words, after 3.5 s, or after 0.8 s of silence.
- WER on the first 300 s of the sermon, scored against Whisper large-v3:

| Recognizer | WER | GPU memory | Speed | Delay |
| --- | --- | --- | --- | --- |
| Zipformer (before) | 11.5% | CPU | | |
| Kyutai STT 1B | 2.7% | 2.6 GB | RTF 0.15 | 0.5 s |
| Kyutai STT 2.6B | 2.6% | 5.9 GB | RTF 0.3 | 2.5 s |

Kyutai 1B gives "So here's the thing. God does not intend for the church to be a cult, or to be legalistic."

**Translator:** `translate_llm.py` can call any OpenAI-compatible endpoint.
- Settings: `QOL_TRANSLATE_LLM_API_BASE`, `_API_KEY`, `_API_HEADERS` (JSON), `QOL_TRANSLATE_LLM_MODEL`, `_TIMEOUT`.
- It retries transient failures twice.
- `QOL_TRANSLATE_GLOSSARY` (a JSON object, or a path to one) seeds every session's glossary. Without it, Llama renders "cult" as "culto", which means a worship service in Spanish.
- The proof of concept uses `@cf/meta/llama-3.3-70b-instruct-fp8-fast` through Cloudflare AI Gateway, at 0.2–0.8 s per fragment. Qwen3-30B-A3B returned 410 and Gemma 4 returned empty content.
- Kyutai and CosyVoice together leave no room on the 3060 for a local Qwen3-4B.

**Synthesizer:** `tts_cosyvoice.py` runs Fun-CosyVoice3-0.5B in fp16 on the 3060: 3.4 GB, 5.3 GB peak.
- **Voice:** a cross-lingual clone, from `QOL_COSYVOICE_PROMPT_WAV` or from the first 8 s of source reference audio.
- **Continuity:** a phrase that continues an open sentence is prompted with the previous Spanish phrase's audio and text, so intonation carries across the join. The speaker embedding stays fixed.
- **Speed:** the speed is `QOL_COSYVOICE_SPEED` (default 1.1) × prosody rate × pace. The cloned preacher's deliberate tempo otherwise produced about 2 words/s.
- **Streaming:** round 7 below replaces this round's per-phrase synthesis with live text streaming.
- **Startup:** the processor blocks CosyVoice's `wetext` normalizer, which otherwise downloads from modelscope.cn with retries (load went from 47 s to 8 s). Text goes straight to the tokenizer, so Spanish is never normalized with English rules.

**Startup:** translator, TTS, and emotion processes now start when their stage starts, not on the first request. `QOL_E2E_WARMUP` lets the graph test wait for model loads before streaming.

Real-time 180 s sermon clip, defaults:
- **Pipeline:** Kyutai 1B, then Llama 3.3 70B through Cloudflare with `{"cult": "secta"}`, then CosyVoice3 on the 3060.
- **Intelligibility:** Whisper large-v3 transcribing the Spanish output and scored against the translated text.

| Configuration | Onset lag median / p90 / max | Mid-clause endings | Condensed | Intelligibility WER |
| --- | --- | --- | --- | --- |
| Round 5: Zipformer, line translator, Kokoro (90 s) | 5.34 s / 7.86 s / n/a | 6 of 25 | 0 | 17.5% |
| Round 6, CosyVoice speed 1.0 | 6.59 s / 8.30 s / 14.5 s | 4 of 58 | 2 | 10.1% |
| Round 6, CosyVoice speed 1.1 (default) | 5.16 s / 7.43 s / 8.92 s | 3 of 57 | 0 | 8.7% |

Other observations:
- **Shorter commits:** a 2.5 s commit cap with 4-word clauses did not lower lag. It made the translator repeat itself ("vendrían venderían").
- **Rate tracking:** rate correlation fell to about 0.4, from 0.7 with Kokoro, because the clone carries its own tempo.
- **Cold start:** loading CosyVoice inside the first session pushed the first minute's lag to 10–14 s.

### Live text streaming and a 1.3x speed cap (round 7)

Listening found sped-up speech too fast, so synthesis speed is now capped at 1.3x. Two caps apply: `QOL_TTS_MAX_SPEED` (default 1.3) in every Python synthesizer, and `--max-pace` (default now 1.3) in the TTS stage.

**Protocol:** `SynthesisRequest.open` keeps a sentence open in a text-streaming synthesizer.
- For an open request, the processor streams whatever audio it can, then sends `end_of_utterance` once it needs more text. The rest of the sentence's audio comes with later requests.
- An empty request with `open` unset closes the sentence and returns what remains.

**TTS stage:** `--stream-text` (`QOL_E2E_TTS_STREAM=1` in the graph test) changes how fragments are spoken.
- **Feeding:** each translated fragment goes to the synthesizer as soon as it arrives while its sentence is open. Only a sentence's first fragment waits for its slot. The stage adds no gap, trim, or fade inside the sentence.
- **Closing:** a sentence closes at `.?!…`, at end of stream, or once open audio exceeds 20 s at a clause end. It also closes when buffered speech ahead of the source clock drops to `--stream-flush` (default 1.2 s).

**CosyVoice engine:** `tts_cosyvoice.py` drives CosyVoice3's bi-streaming language model directly, instead of through `inference_zero_shot`.
- **Text schedule:** the model consumes text in a fixed 5 text : 15 speech token schedule, but only after it has worked through its prompt.
  - With a 4.7 s prompt, about 20 new text tokens disappeared into the prompt before any new audio appeared.
  - The language model therefore gets a short prompt instead: "Muy bien, sigamos.", synthesized once in the cloned voice at `QOL_COSYVOICE_LEADER_SPEED` (1.25), so its delivery is brisk.
  - The flow model keeps the source voice for timbre.
- **Vocoding:** the flow model (80% of the cost) conditions on the last 4 s of the reference plus the last 2 s of speech already generated. Each chunk then costs about the same instead of growing with the sentence.
  - With a fixed 1 s hop, a 12 s sentence went from RTF 0.86 to 0.53.
  - Growing the hop to 2 s after the first chunk brought it to 0.41. Chunk joins show no discontinuity.
- **Speed:** applied per chunk by stretching that chunk's mel, so it works while streaming.
- **Closed requests:** a closed request that continues an unfinished sentence still uses the previous phrase's audio and text as its prompt.
- **Resampling:** the 24 kHz output is resampled to 22050 Hz over the whole sentence, holding back the last 256 samples.

**Why open sentences emit little:** the 5:15 schedule yields about 0.6 s of speech per 5 text tokens. Spanish needs about 6 speech tokens per text token, so an open sentence emits only about half its audio until it closes. In practice an open fragment emits 0–0.9 s, and the remainder arrives when the sentence closes.

**Playback measurement:** the graph test now simulates a live listener in real time (`evaluation.SimulatePlayback`). It counts mid-speech stalls (speech that runs dry before its next chunk) and pauses that had to be lengthened. It also logs the Spanish actually spoken, so condensed backlog no longer inflates the intelligibility score.

Three paired real-time runs on the 180 s clip. All use Kyutai, Llama 3.3 70B through Cloudflare with `{"cult": "secta"}`, and CosyVoice3 capped at 1.3x:

| Mode | Onset lag median | p90 | Condensed | Mid-speech stalls | Intelligibility WER (last pair) |
| --- | --- | --- | --- | --- | --- |
| Per phrase | 7.4 / 7.2 / 9.0 s | 12.8 / 13.8 / 11.6 s | 10 / 9 / 8 | 0 | 3.7% |
| Live text streaming | 7.0 / 5.8 / 6.1 s | 12.1 / 11.3 / 9.3 s | 4 / 5 / 1 | 0 | 3.6% |

- **Comparison:** streaming lowers lag and condensing in every pair, with no stalls.
- **Lag attribution:** onset lag for a continuing fragment is measured from the first audio of its response. That audio may still be the previous fragment's tail, so streaming lag is slightly optimistic.
- **Cost of the cap:** both modes now generate about 170 s of Spanish for 180 s of English, against 150 s when speed reached about 1.5x. Median lag was 5.2 s before the cap, and the conductor condenses more. Shorter Spanish (concise translation) or a higher cap would recover it.

**Clicks and cut-offs between phrases:** listening found popping between phrases. The real-time graph test can now dump the Spanish track (`QOL_E2E_DUMP_PCM`, with a `.chunks` sidecar listing event boundaries). On a 90 s streaming run it showed four faults:

| Fault | Cause | Fix | Before | After |
| --- | --- | --- | --- | --- |
| Speech starting from digital silence at about 2500/32767 | A sentence's first audible audio often arrives in a later response than the one that opened it, and the stage faded only a unit's first chunk | Fade and trim apply to the first audible audio of the stream, wherever it arrives. Quiet chunks are held until sound follows, so the trailing trim sees the real end | 8 | 0 |
| Clipped samples | Speaker loudness gain (up to +8 dB) on CosyVoice output that already peaks near full scale | A shared soft limiter (`to_pcm16`, knee at 0.8) in the CosyVoice, Kokoro, and Chatterbox processors | 5 | 0 |
| Noise burst on "28%" | Digits reach CosyVoice unnormalized | Numbers, percentages, thousands, decimals, verse references (3:16), and ranges are spelled out in Spanish with `num2words` | 1 | 0 |
| Loud cut-offs at phrase ends | A sentence closed early by a flush ends mid-word, and the language model stops without a decay | Closing a stream whose text lacks final punctuation adds a comma first. A closed stream that still ends loudly gets a 60 ms cosine fade | 3–5 | 0 |

Each fix was checked against the dumped track: zero abrupt onsets, zero clipped samples, zero loud phrase ends, and no join that stands out from its neighbourhood. The test for stage fades fails on the old logic. Intelligibility on the run was 5.5% WER.

**Concise translation:** the translator's system prompt now asks for interpreter-style Spanish (`QOL_TRANSLATE_CONCISE`, default on).
- **What it asks:**
  - Render meaning in the shortest natural Spanish, aiming for no more syllables than the English.
  - Use short idiomatic phrasing, with three examples.
  - Omit unneeded subject pronouns, and drop fillers, false starts, and repeats.
  - Never drop a point, claim, name, number, or quotation.
- **Offline effect:** on the 90 s fragments, the Spanish shrank from 537 to 492 vowels (8%). For example, "Así que aquí está la cosa" became "Miren:", and "Y eso es lo que la iglesia debería estar haciendo" became "Eso es lo que la iglesia debe hacer".
- **Live effect:** two streaming runs on the 180 s clip.

| Streaming runs | Onset lag median | p90 | Condensed | Stalls | Intelligibility WER |
| --- | --- | --- | --- | --- | --- |
| Without the concise prompt (3 runs) | 7.0 / 5.8 / 6.1 s | 12.1 / 11.3 / 9.3 s | 4 / 5 / 1 | 0 | 8.3% / 2.3% / 3.6% |
| With the concise prompt (2 runs) | 6.2 / 6.2 s | 9.1 / 9.9 s | 1 / 2 | 0 | 6.7% / 6.9% |

The live gain is small and partly within run-to-run noise: the median holds and the tail tightens a little. Total Spanish audio fell only 2% (168 s to 165 s) because pace self-regulates: with less backlog, the stage asks for less speed-up. Getting back to a 5 s median would need stronger compression, at more risk to content, or a higher speed cap.

### Complete phrases with aggressive summarization (round 8)

Listening preferred whole Spanish phrases over fragments cut mid-clause. The goal is to wait for a complete phrase and stay caught up by summarizing harder.

**Translator, `--complete-phrases`:** the stage collects committed English fragments until the text ends in `.?!…,;:`, or until `--phrase-wait` (default 4 s of source) has passed. It then translates the phrase in a single turn.
- **One call per phrase:** a whole phrase also fixes the continuation slips seen with fragments, such as "como una / Eso es por qué", where "familia" was dropped.
- **Phrase endings:** if the reply lost the phrase's final punctuation, the stage restores it, so TTS pauses and intonation see a finished phrase.

**Summarization, conductor brevity:** the conductor sends a brevity directive. The ratio falls in 0.1 steps from 1 at 3.5 s projected lag to 0.6 at 7 s, and relaxes at most every 5 s.
- **How it applies:** while brevity is below 1, a phrase of 10 or more English words gets a word budget (ratio × English words) in the same translation call. There is no extra round trip.
- **Backlog condensing:** this is more aggressive too: it starts at 4.5 s instead of 6 s, uses ratio 0.5 instead of 0.65, and protects only the next phrase. Summarized phrases and condensed renderings are never condensed again.
- **Condense prompt:** it now gets the Spanish draft and a concrete word budget. A percentage was ignored: output stayed at 0.95 of the original. It also gets only the glossary entries relevant to the excerpt; the full glossary made it turn "movimiento" into "secta".

Offline, the same 90 s of sermon fragments came out as follows:

| Rendering | Spanish words per English word | Notes |
| --- | --- | --- |
| Fragment by fragment | 0.92 | Continuation slips ("como una Eso es por qué") |
| Whole phrases, brevity 1 | 0.92 | Clean, nothing dropped |
| Whole phrases, brevity 0.6 | 0.61 | Mostly faithful; at full pressure it can drop a minor clause ("ni legalista", "vendían casas") |
| Per-fragment brevity instruction (rejected) | 1.03 | Recaps earlier content and repeats itself |

**Honest timing:** the stage now plans each phrase from the live prosody clock (`FollowClock`). A phrase starts no earlier than the clock plus a running estimate of time to first audio, so reported lag is what a live listener gets.
- **Before:** plans assumed the audio was ready by `span.End + 1 s`, which understated lag by 5–20 s per run when the translator or synthesizer was late.
- **Measurement:**
  - The graph test now reports end lag (Spanish phrase end minus source phrase end) and translation readiness (time from a phrase's source end to its translation).
  - The simulated live player skips silence to catch up and counts underruns inside speech.
  - Summary text excludes renderings that were replaced or dropped. Earlier reports counted them, which looked like duplicated speech.

Two paired real-time runs on the 180 s clip, with Kyutai, Llama 3.3 70B through Cloudflare, and CosyVoice3 capped at 1.3x. The second pair also had a 0.5 s start buffer; it barely reduced underruns and was removed.

| Mode | Onset lag median / p90 | End lag median / p90 | Phrases ending mid-clause | Spanish words per English word | Condensed / summarized | Intelligibility WER |
| --- | --- | --- | --- | --- | --- | --- |
| Complete phrases + summarization | 6.3 / 8.7 s; 7.1 / 11.1 s | 5.7 / 7.6 s; 5.9 / 9.4 s | 0 of 55; 0 of 50 | 0.81; 0.79 | 3 / 23; 8 / 23 | 3.5%; 2.6% |
| Streaming fragments, no summarization | 6.6 / 9.6 s; 6.7 / 8.5 s | 6.4 / 9.2 s; 6.2 / 8.0 s | 13 of 63; 12 of 64 | 0.99; 1.02 | 11 / 0; 6 / 0 | 7.4%; 4.0% |

- **Same lag, different content:** complete phrases plus summarization keep lag on par with streaming while every spoken phrase is whole, and they speak about 20% fewer words.
- **What gets cut:** summarization fires on about half the phrases, so most of the cut is wordiness. At full pressure it can drop a minor clause.
- **The translator's speed matters most:** an earlier pair in the same configuration had API latency spikes up to 22 s per call, and the phrase run reached a 30 s maximum lag. A per-phrase pipeline depends heavily on translator latency. The API timeout is now 8 s with retries.
- **Live underruns, newly visible:** the corrected player model shows 20–35 underruns inside speech per 180 s in both modes (6–11 s in total). CosyVoice's second streaming chunk (2 s) sometimes takes longer than the first chunk (about 1 s) takes to play, especially while sharing the 3060 with Kyutai. Recorded files are unaffected. A live player needs a larger playout buffer, or the synthesizer needs a steady 1 s hop on a faster GPU.

### Whole graph on the V100s (round 8)

`deploy/nomad/graph-e2e-gpu.nomad.hcl` runs the real-time graph test on node-6 with both V100s. Kyutai is on GPU 0; the translator and CosyVoice share GPU 1.
- **Translator:** Qwen3-4B-Instruct-2507 in fp16 through Hugging Face with prefix KV reuse.
- **Pinned environments:** in `deploy/gpu-e2e/`, as uv-managed Pythons, with a cu126 torch for Kyutai and the translator.
- **Source:** the job fetches a tarball of the working tree plus `sermon_sample.mp3` from `source_url`, e.g. a temporary `python3 -m http.server` on the workstation. It writes the log, Ogg files, and the PCM dump to `local/out`.
- **Setup time:** about 6 minutes per run with the shared `qol-python-cache` volume warm.

180 s real-time runs on node-6, complete phrases with summarization:

| CosyVoice mode | Onset lag median | Translation ready median / p90 | Translator per phrase | CosyVoice RTF in the graph | Condensed / summarized |
| --- | --- | --- | --- | --- | --- |
| Streaming chunks | 33.6 s | 3.4 / 8.0 s | 0.76 s | 1.49 | 26 / 22 |
| One shot per phrase (`QOL_COSYVOICE_ONESHOT=1`) | 60.6 s | 3.5 / 8.0 s | 0.80 s | 1.26 (first audio 3.5 s) | 25 / 22 |

- **What keeps up:** recognition and translation. Kyutai in fp32 (no native bf16 on Volta) and Qwen3-4B deliver translations as fast as on the workstation.
- **What doesn't:** speech. CosyVoice runs slower than real time, so the backlog grows to 30–60 s.
- **The bottleneck is the CPU, not the V100s:**
  - GPU utilization stayed near 25%, while the CosyVoice process sat at about 90% of one core.
  - Node-6 has a 4-core Xeon E5-1620 v4 (2016). CosyVoice's language model decodes one token at a time, and each step costs about 20 ms of kernel launches and Python on this CPU: about 50 tokens/s for speech at 25 tokens/s.
  - Standalone on node-6, non-streaming CosyVoice reached RTF 0.73 and the streaming engine 0.88–0.90, against about 0.4 on the workstation. Inside the graph, sharing four cores with Kyutai and the translator, it fell to RTF 1.26–1.49.
- **Translation quality:** Qwen3-4B under heavy summarization made more errors than Llama 3.3 70B: "nos llamo" for "nos llamamos", "No estamos ordenados para hacerlo", and an added "y los compartían". Intelligibility WER was 8–15%.
- **Options:**
  - Split the graph across hosts over NATS: recognition and translation on node-6, CosyVoice on the 3060.
  - Make CosyVoice's decode GPU-bound on node-6 with CUDA graphs or vLLM (Volta support unverified).
  - Use a lighter synthesizer there.

### Graph split across machines (round 8)

Recognition and translation run on node-6, where the V100s keep up. Speech synthesis runs on the workstation's 3060, where CosyVoice is fast. The two halves talk over the fleet NATS cluster.

- **Upstream on node-6:** `deploy/nomad/graph-split-upstream.nomad.hcl` builds `qol-worker` from the source tarball. It runs six workers in one task: capture, STT (Kyutai, GPU 0), prosody (`--attach-reference-audio`), translate (Qwen3-4B, GPU 1, `--complete-phrases`), conductor, and record-en.
  - NATS credentials come from the Nomad variable `nomad/jobs/qol-graph-split` (a copy of `qol-graph`'s `nats_password`).
  - Server addresses come from the `nats` service.
- **Isolation:** `--nats-prefix` / `QOL_NATS_PREFIX` (default `qol.`) namespaces subjects. The split graph uses `qol.e2e.`, so it shares servers with the production `qol-graph` job without either seeing the other's events.
- **Downstream on the workstation:** the graph test runs only `QOL_E2E_LOCAL_STAGES=tts,record-es` on a NATS bus (`QOL_E2E_NATS_URL`, `_USER`, `_PASSWORD`, `_PREFIX`).
  - It publishes the sample in real time under a unique `QOL_E2E_SESSION`.
  - It records the text, translation, control, and audio channels from NATS, so all the usual metrics still apply.
- **Spare STT:** `--spare-processor` keeps one STT processor loaded and warmed, since Kyutai's first frames trigger `torch.compile`. A new stream does not wait for model load, and a replacement starts as soon as it is taken. Without it the first phrase arrived about 21 s late; with it, about 13 s.

180 s real-time runs: complete phrases, summarization, Qwen3-4B on V100, CosyVoice on the 3060.

| Run | Onset lag median / p90 | End lag median / p90 | Translation ready median / p90 | Mid-clause | Spanish words per English word | Intelligibility WER |
| --- | --- | --- | --- | --- | --- | --- |
| No spare STT | 7.4 / 15.8 s | 6.1 / 12.2 s | 3.1 / 5.2 s | 0 of 53 | 0.80 | n/a |
| Spare STT (a) | 6.8 / 10.5 s | 6.0 / 8.1 s | 2.9 / 3.8 s | 0 of 55 | 0.80 | 2.0% |
| Spare STT (b) | 6.8 / 9.5 s | 6.1 / 7.3 s | 2.9 / 3.7 s | 0 of 55 | 0.80 | n/a |

- **Comparison:** the split graph matches the all-workstation pipeline on lag and beats it on translation readiness, with the translator off the paid API.
- **Component timings:** Qwen3-4B takes 0.71 s per phrase turn and 0.56 s per condense. CosyVoice on the 3060 runs at RTF 0.61, with 0.72 s to first audio. The two runs are nearly identical because the local translator decodes at temperature 0.
- **Remaining cold start:** the first phrase still lands about 13 s late, and lag settles to 5–7 s after about 40 s. The first English text needs about 4.7 s instead of about 3 s (ffmpeg probing the MP3 stream, then the first Kyutai frames). CosyVoice also builds the cloned voice twice on the critical path: from the first 1.8 s of reference, and again at 8 s (leader synthesis plus prompt extraction, about 3 s each).
- **Run it:**

```sh
nomad var put nomad/jobs/qol-graph-split nats_password="$(nomad var get -item=nats_password nomad/jobs/qol-graph)"
nomad job run -var source_url=http://<workstation>:8765/qol.tar.gz deploy/nomad/graph-split-upstream.nomad.hcl
# wait for "kyutai stt ready" and "translate-llm ready" in the task log, then on the workstation:
QOL_E2E_NATS_URL=<nats urls> QOL_E2E_NATS_USER=qol QOL_E2E_NATS_PASSWORD=... QOL_E2E_NATS_PREFIX=qol.e2e. \
  QOL_E2E_SESSION=split-$(date +%s) QOL_E2E_LOCAL_STAGES=tts,record-es QOL_RUN_REAL_GRAPH_E2E=1 QOL_E2E_REALTIME=1 \
  QOL_E2E_TTS_PYTHON=$HOME/.cache/qol/cosy-venv/bin/python QOL_E2E_TTS_PROCESSOR=tts_cosyvoice.py \
  QOL_E2E_SAMPLE=/path/to/english.mp3 QOL_E2E_SECONDS=180 go test -count=1 -v -run TestRealEnglishToSpanishAudioGraph ./e2e/
nomad job stop qol-graph-split
```

### Out-of-band context summaries and translator models (round 8)

**Summaries no longer block translation.** A summarize request now returns at once. The processor writes the summary on a background thread, then applies it before the next request. The summarized turns leave the context and the KV prefix cache is reset.
- **Probe, Qwen3-4B on the 3060:**
  - The summarize request returned in under 1 ms.
  - The eight turns translated meanwhile took 0.5–1.2 s each, against 0.5 s idle.
  - The 5.9 s summary then landed, and context fell from 20 turns to 13.
- **Split job:** it returns to the default 16-turn summary threshold.

**Model survey.** `e2e/bench/live_translate_bench.py` runs a model through the live translator processor, with the same prompts, context, and KV reuse. Tasks:
- **Full:** 76 sermon phrases (Whisper transcript, 300 s) translated with full context.
- **Brevity:** a 0.6 budget on the 32 phrases of 10+ words.
- **Condense:** a rewrite to 0.5.
- **Summary:** one context summary.

`deploy/nomad/translator-bench.nomad.hcl` runs the local models on node-6 (fp16 on V100; Gemma 2 Tower-Plus-2B in fp32). `e2e/bench/judge_translations.py` scores each output 0–100, GEMBA-style, with gpt-oss-120b through Cloudflare. That judge is independent of every candidate. Standard error is about ±2 for full translation and ±5–7 for the shortened tasks.

| Model (license) | Full | Native prompt | Brevity: score / words vs full | Condense: score / words vs draft | Phrase latency median / p90 | Summary |
| --- | --- | --- | --- | --- | --- | --- |
| Qwen3-4B-Instruct-2507 (Apache-2.0), current | 80.8 | | 77.1 / 0.60 | 84.7 / 0.84 | 0.75 / 1.40 s | 5.2 s |
| Qwen3-8B, no thinking (Apache-2.0) | 75.7 | | 71.3 / 0.99 | 61.8 / 0.75 | 0.97 / 1.73 s | 6.3 s |
| Tower-Plus-2B (CC-BY-NC-SA-4.0) | 87.3 | | 75.5 / 2.30, echoes the instruction | 71.7 / 1.28 | 0.66 / 1.01 s | 3.6 s |
| **Tower-Plus-9B** (CC-BY-NC-SA-4.0) | **87.9** | | **79.7 / 0.77** | **92.0 / 0.73** | 1.07 / 2.09 s | 8.0 s |
| Hunyuan-MT-7B (Tencent community license, excludes EU/UK/KR) | 87.0 | 87.3 | 77.2 / 1.12, does not shorten | 73.1 / 1.46 | 0.89 / 1.75 s | 5.7 s, in English |
| Seed-X-PPO-7B (OpenMDW, permissive) | | **89.8** | translation only | translation only | 0.85 / 1.55 s | |
| Llama 3.3 70B, Cloudflare API | 84.3 | | 67.2 / 0.56 | 81.8 / 0.58 | 0.95 / 4.25 s | 1.9 s |
| Mistral Small 3.1 24B, Cloudflare API | 81.0 | | 78.0 / 0.60 | 67.6 / 0.65 | 0.68 / 1.02 s | 2.1 s |

- **Translation:** specialized models (Tower-Plus, Hunyuan-MT, Seed-X) beat general models by 3–9 points, including Llama 3.3 70B.
- **Shortening:** only the instruction-following ones shorten reliably.
- **Best single model:** Tower-Plus-9B is best at translation among drop-in models and best at condensing by a wide margin. Under a brevity budget it shortens less (0.77) than asked. It needs both V100s in fp16 (about 18.5 GB), and its license is non-commercial.
- **Seed-X:** it translates best, but only through its own plain prompt. Using it for translation and Qwen3-4B for shortening would need two models in the processor.

**Live, split graph with Tower-Plus-9B:** placed with `QOL_TRANSLATE_LLM_DEVICE=auto` and `QOL_TRANSLATE_LLM_MAX_MEMORY={"0": "4GiB", "1": "15GiB"}`, which leaves room beside Kyutai.
- **Results, two runs:**
  - Median lag 11.4 and 8.7 s (Qwen3-4B: 6.8 s). Translation ready 3.4 s, with 1.1 s per phrase.
  - Spanish words per English word 0.89–0.94 (Qwen3-4B: 0.80).
  - Intelligibility WER 2.2%.
- **Quality and its cost:** translation quality improves, but Tower's milder shortening and slower turns add 2–4 s of lag. Background summaries took 4–11 s each, overlapping translation without blocking it.
- **Next steps:**
  - Lower `--min-brevity` for Tower (it lands at about 0.77 when asked for 0.6).
  - Or pair a permissive translation specialist with Qwen3-4B for shortening.

**Full 10-minute test.** The whole 600 s sermon ran in real time through the split graph, with complete phrases, summarization, and CosyVoice on the 3060. Same day, same upstream build. `QOL_E2E_DUMP_PAIRS` writes each translation with its English source for judging.

| Translator on the V100s | Onset lag median / p90 / max | Lag by minute (0 → 9) | Spanish words per English word | Spanish audio for 600 s | Summarized / condensed | Judge: complete / faithful | Intelligibility WER |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Tower-Plus-9B | 25.0 / 37.4 / 49.5 s | 15, 9, 9, 18, 19, 32, 37, 31, 32, 40 s | 1.01 | 570 s | 71 / 94 | 76.5 / 76.4 | 8.7% |
| Qwen3-4B-Instruct-2507 | 6.4 / 9.0 / 15.8 s | 10, 6, 6, 7, 7, 7, 6, 7, 7, 7 s | 0.86 | 429 s | 70 / 24 | 74.4 / 77.4 | 4.4% |

- **Tower-Plus-9B does not keep up over a long session.**
  - Even with brevity at 0.6 most of the time and 94 condensed renderings, its Spanish stays as long as the English. The speech plus pauses then exceeds the source's duration at the 1.3x speed cap.
  - Its per-phrase translation takes 1.13 s on average, against 0.69 s for Qwen3-4B.
  - Lag therefore grows by about 3–4 s per minute.
- **Qwen3-4B holds steady at 6–7 s.**
- **Quality:** once summarization and condensing are active, Tower's offline translation lead (87.9 vs 80.8) disappears. The judge rates the spoken phrases the same within error. That judgement relies on matching each phrase to its English by time span, so a few low scores are alignment artifacts.
- **Clock caveat:** "translation ready" timings in split runs use the node-6 clock against the workstation clock, so they are only approximate.

**Not yet implemented:**
- **Pause-triggered flush:** an incomplete phrase is released only when the next fragment arrives (or the wait expires). A wall-clock idle timer would release it during speaker pauses.
- **Serving engine:** a local translator on the V100s, or vLLM, to replace the Cloudflare proof of concept.
- **Conductor:** skip and pace policies.
- **STT warm start:** the STT process still starts per session (Kyutai loads in a few seconds, then catches up at RTF 0.15).
- **Fleet:** `qol-graph` still runs the earlier images with the line translator. There are no Kyutai or CosyVoice images yet.
