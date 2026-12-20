# ECC → paired Spanish teacher corpus (local Nomad, batch)

**Operator gate: merge first.** Nothing in `job.sh` submits, plans, stages remotely, changes eligibility or overwrites a job. Run commands below from the merged checkout root. Keep the private inventory, rendered spec (contains inventory), DB and any extracts outside Git. No third-party inference API, uploaded sermons, human voice prompts, or production fake-model switch.

## What counts

One writer targets **180,000,000 accepted Spanish milliseconds per training shard**, `train0` and `train1`. Count *both* full and concise native-rate WAVs by frames (round down each to ms); never count English, rejected audio, retries or raw recording duration. Finish the last pair, then stop that shard. This is **not** 100 hours of unique English, or 100 hours per variant. Inventory exhaustion is a failure even if the other shard is full. Single GPU runs both shards, not two competing writers. Source/sermon and normalized English text are disjoint between shards; train speakers can appear in both. The evaluation holdout shares **neither speakers nor sermons** with training; holdout rows are never sent to ASR, translation or synthesis.

1. `catalog.py` inventories audio and hashes files. A human supplies canonical speaker/sermon IDs (including aliases and re-encodings). One speaker per included recording; exclude mixed, uncertain, music-heavy or unsuitable recordings. Never use series name, `ECC`, date, or a guessed identity as a speaker. Split by speaker into train vs untouched holdout first; then distribute *whole training sermons* across the two shards with adequate surplus duration. Duplicate included file hashes, shared holdout IDs, crossed sermon IDs, incomplete inventories and missing partitions fail closed. This is metadata enforcement, **not** acoustic speaker identification or near-duplicate detection.
2. CPU INT8 faster-whisper, pinned multilingual base model, VAD and English detection, timed segments in fixed nonoverlapping 60s decode windows. Filter language probability, no-speech probability, log probability, compression ratio, duration and word count. Absolute source start/end are milliseconds, `[start,end)`. Window boundaries can cut phrases; timestamps are ASR estimates. There is no whole-sermon WAV intermediate. Normalized text SHA (Unicode NFKC, casefold, punctuation/space stripped into words) is a DB-wide unique key.
3. Local greedy Qwen2.5-1.5B-Instruct translates each utterance in full, then rewrites from English + full Spanish with a brevity instruction. Reject non-Spanish (`langid`), malformed/truncated outputs and non-shorter concise text. No fallback to English or truncating the full translation. Short Spanish phrases may be falsely rejected.
4. `espeak -v en-us -s 160` speaks the English segment; **only this newly synthesized WAV** and its transcript enter the existing pinned distill `Teacher('cosyvoice')`. Both Spanish WAVs use its zero-shot, native-speed path and a deterministic per-text seed. Original decoded mono PCM16 is level/duration/clipping-checked and normally discarded. `--keep-original` retains that source cut as a *separate input* for downstream models, never as a voice prompt. QC does not separate speakers, remove music or establish cleanliness. Never repurpose the original BLOB for speaker conditioning.
5. Both Spanish WAVs and the synthetic prompt must pass the existing pilot signal QC. Only complete pairs commit. A SQLite rollback-journal transaction covers one ASR window's accepted WAV BLOBs, protobuf `Struct` receipts, QC rejection counts and resume cursor. Model, decode, IO and storage errors stop the job rather than being silently counted as quality rejects. The unique key spans both shards. `verify.py` checks DB integrity, inventory binding, split identity, text key, retention policy, waveform hashes/headers and duration totals. It runs at the end of the batch. No corpus-sized tarball or export copy is generated.

## Offline checks and real input probe

Python 3.10+, protobuf compatible with `e2e/distill/reference_pb2.py` (tested 6.33.2), ffmpeg, eSpeak, Bash/GNU tar and Nomad CLI. For the real ASR probe also install the separate ASR dependencies in `bootstrap.sh` and supply an already cached snapshot. No downloads needed for the following tests:

```bash
s=e2e/distill/sermons
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v -s "$s"
model="$HOME/.cache/sermon-translate/models/custom/whisper-listen/models--Systran--faster-whisper-base/snapshots/ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"
file='/mnt/moosefs/media/audiobooks/ECC/Resurrection Weekend (2026)/Resurrection Weekend (2026) 2026-04-06/Resurrection Weekend - 2026.mp3'
HF_HUB_OFFLINE=1 python3 "$s/asr.py" "$model" "$file" --start 120000 --limit 180000
```

Local read: 278 MP3 + 5 M4A, **241.95 raw hours** by ffprobe before exclusion, holdout or QC. The excerpt produced seven English candidates, first 140880–145720 ms, last 177940–179940 ms; English probability 0.9925. This is evidence for decode/ASR only. Unit tests use temporary synthetic English audio, a translation fixture and eSpeak as a test double for target generation. They exercise persistence, deduplication, split leakage, resume/config mismatch, corruption, original retention, rejection, and real Nomad offline rendering, **not** Spanish teacher quality or GPU fit.

## Prepare locally; review before create

```bash
s=e2e/distill/sermons
private=$(mktemp -d); umask 077
python3 "$s/catalog.py" > "$private/reviewed.tsv"
# Edit reviewed.tsv off-repo. Initially EVERY file is excluded.
# Set speaker, sermon (stable lowercase ASCII slugs) and partition per included row.
python3 "$s/catalog.py" --check "$private/reviewed.tsv"
bash "$s/job.sh" "$private/reviewed.tsv" "$private/staged"  # optional final flag --keep-original
```

The renderer repeats the inventory/hash check, copies an allowlist from the checkout, creates a deterministic archive and embeds it in `job.json`. It uses `nomad job run -output` (local conversion only). Retain the exact manifest, `src.tgz` and spec together. Do not render against unreviewed worktree changes. `ECC_ROOT` is only for offline fixture inventory checks; the job always mounts the fixed ECC path read-only.

**After merge and explicit operator authorization**, confirm the intended local cluster/namespace and `home/node-6` with the node owner. Check ready, eligible, not draining, one free V100 16 GiB, 6000 CPU and 32 GiB host memory. Do not change eligibility. Verify Docker bind mounts are permitted, ECC is mounted and immutable during the run, and the separate private `/mnt/moosefs/configs/qol/sermons` output directory exists with correct permissions. Confirm working MooseFS POSIX `flock`, SQLite byte-range locks, atomic writes and fsync on this mount: **do not run on a no-lock mount**. Use one node/writer; never use SQLite WAL across this filesystem. Reserve up to 48 GiB for `corpus.db`, plus transaction journal, scratch and filesystem overhead (use a project quota with headroom, e.g. 55 GiB per bundle). Check space before authorizing; enabling originals increases storage and may hit the DB cap before target. A full DB stops cleanly, not partial acceptance. Use a dedicated quota-backed `qol-ecc-model-cache` Docker volume and reserve local Docker layer space for CUDA, Python envs/builds. A named volume alone does **not** enforce a quota. Changed bundles start new roots; cap total storage/retention separately. Do not auto-delete old results.

Review `nomad job validate -json "$private/staged/job.json"` and `nomad job plan -json "$private/staged/job.json"` against the intended local cluster; ensure the plan is a **create**, not an update. Nomad plan exit 1 can mean a diff; inspect its output. With a separately authorized create only:

```bash
nomad job run -check-index=0 -json "$private/staged/job.json"
```

Never bypass the index guard to resolve an existing ID. No automatic restart/reschedule. For an authorized resume of *your own* failed batch, retain storage and bundle, confirm no active writer and have the operator review the terminal job's exact version/index and re-run procedure. Same bundle + retention policy uses the same output root. Last uncommitted ASR window is recomputed. Do not delete a live journal or edit cursors. Preserve corrupt artifacts for investigation. These checkpoints are for interruption, not filesystem loss; use normal backups.

## Dependencies, collection and promotion

Task bootstrap uses the pilot's `install.sh`, CosyVoice dependency lock, code/submodule revision, Volta FP32 adapter and model revision. It adds a separate CPU ASR venv, `langid`, and pinned ASR and LLM snapshots; bootstrap needs public dependency/model download access on cold cache. Only setup needs network; inference uses local models with HF offline flags. Docker image tag, OS packages and ASR transitive packages are not a hermetic image lock; preserve actual environment for reruns. Seeds alone do not establish bitwise GPU reproducibility. GPU compatibility, memory headroom, throughput and accepted yield must be measured; raw source hours do not guarantee 100 accepted hours.

After the batch ends, inspect allocation exit status and verification output. Inspect the exact merged bundle's persistent `/mnt/moosefs/configs/qol/sermons/<bundle SHA>/<true|false>/corpus.db`. Verify with the writer stopped:

```bash
python3 "$s/verify.py" "$db" "$private/reviewed.tsv"
```

Use SQLite read-only, stream `SELECT id,shard,receipt,source,synthetic,full,concise FROM pair` one row at a time. `pipeline.unpack(receipt)` gives the recording hash/path, speaker, sermon, partition, absolute times, ASR confidence, exact three texts, seed, per-WAV hashes/frames/rates/QC. `recipe.data` is also a protobuf `Struct`, with model/code revisions, prompt engine, GPU/software provenance and manifest/bundle hashes. `source` is NULL unless explicitly enabled; the other audio columns are self-contained PCM16 WAV bytes. Use `id` to keep the two variants together. Never consume scratch or count a failed run as complete. Listen to stratified samples from both shards against the source, inspect timing, language, names, meaning preservation and brevity; review data/model terms and holdout identities before releasing the data for training.
