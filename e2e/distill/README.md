# Local V100 distillation pilot

**Preparation is not permission to submit.** Run from the repo root. No external staging service, human reference file, built-in speaker, NATS, cloud provider or registry push is needed. The generator has no audio input option. `cpu-smoke` is an explicitly labelled Spanish eSpeak test double, never teacher data. Job variables reject that mode.

## Dataset and reproducibility

`corpus.tsv` is newly authored parallel text: three independent English utterances and two manually written Spanish renderings per utterance. Each English prompt is rendered with `espeak -v en-us -s 160`; both Spanish variants (full/concise) are rendered at nominal 1.0 and 1.2 speed. Per teacher: 3 source WAVs by content, 12 aligned example directories. The English file is repeated within each directory so examples are independently movable. Keep all derivatives of a `source_id` together in any train/test split. This pilot is not a held-out evaluation set.

* **Qwen:** Qwen3-TTS-12Hz-0.6B-Base, synthetic voice-clone ICL, Spanish target language. Pace is pitch-preserving ffmpeg `atempo` on the target, **not learned rate control by Qwen**. Paired paces use the same generation seed. No CustomVoice or licensed-person assumption.
* **CosyVoice:** Fun-CosyVoice3-0.5B-2512, zero-shot synthetic English prompt + transcript, offline native `speed`. Separate Python 3.10/cu121 env, repo commit and matching submodules. Qwen uses Python 3.12/cu126. Both use FP32 (V100 has no native BF16). Either load or generation failure fails that job; no silent substitute. Package resolution and jobspec validation are not GPU inference tests.
* We pin hub snapshots, model code and Python package versions; packaged code/lockfiles and actual prompt bytes are hashed. The GPU, dtype, software and prompt engine versions are recorded. Setup still uses OS packages, a tagged CUDA image, network access for public upstreams and local cache state. Seeds do not promise bitwise reproducibility across drivers, kernels, container updates or machines. No human recording is supplied to either teacher; this does not establish consent for every voice in upstream pretraining.

`reference.proto` defines the persisted records. Every `accepted/<recipe SHA-256>/example.pb` pairs the exact EN and ES text, source/target PCM16 WAVs, hashes, frame counts/rates, variant, requested speed, paired seed, model revision, QC measurements, render latency and run ID. Alignment is utterance-level: **[0, frames/rate)** in each clip, not word times or a claim that both utterances have equal length. End silence is included. `quarantine/` is not training input. Bad finite-audio metrics (under 0.35s/over 30s, RMS under 0.004, over 1% saturated samples), or invalid returned waveform, are excluded. Device/setup/IO exceptions fail the run. Automated signal QC does **not** validate language, content, prosody, compression fidelity or cloning quality. Listen to all pilot pairs against both transcripts, compare achieved durations at matched seed, and review licensing before promotion to a training dataset. Use actual native-rate WAVs, not the requested speed, for downstream timing.

A single-writer OS lock covers each output root. Source/config changes alter recipe IDs. The job namespaces persistent storage by full bundle SHA and teacher. Examples are assembled off to the side, then published by same-filesystem directory rename; uncommitted temporary directories are never consumed. Resumption verifies both WAVs and the recipe before reusing accepted **or quarantined** examples. Hash corruption or conflicting receipts fails closed; inspect and preserve the bad directory before rebuilding. Designed for normal process interruption on local storage, not disk-loss recovery. A killed task can leave incomplete timing checkpoints; do not treat them as completed measurements. `verify.py` checks the whole expected pilot matrix, including source hashes across variants.

## CPU and local staging (no submit)

Requires Bash, Linux, GNU tar, jq, Nomad CLI, Python 3.11+ for the test suite, `espeak`, `protobuf==6.33.2` (runtime). The generated binding is included. Regenerate only this binding with `python3 -m grpc_tools.protoc -Ie2e/distill --python_out=e2e/distill e2e/distill/reference.proto` (`grpcio-tools==1.76.0`). Qwen lock regeneration: `uv pip compile --no-header --no-annotate --python-version 3.12 --index https://download.pytorch.org/whl/cu126 --index-strategy unsafe-best-match -o e2e/distill/requirements-qwen.txt e2e/distill/requirements-qwen.in`.

```bash
export PYTHONDONTWRITEBYTECODE=1
python3 -m unittest discover -v -s e2e/distill
bash e2e/distill/test_job.sh                     # mock registration; real CLI renderer
stage=$(mktemp -d)
bash e2e/distill/stage.sh "$stage/pilot.tar.gz"  # allowlist; refuses to overwrite
for teacher in qwen cosyvoice; do
  bash e2e/distill/job.sh render "$stage/pilot.tar.gz" "$teacher" > "$stage/$teacher.json"
done
(set +x; source /home/aleks/.config/nomad/env >/dev/null
 for teacher in qwen cosyvoice; do nomad job validate -json "$stage/$teacher.json" || exit; done)
mkdir "$stage/src"; tar -xzf "$stage/pilot.tar.gz" -C "$stage/src"
python3 "$stage/src/run.py" --teacher cpu-smoke --out "$stage/smoke"
python3 e2e/distill/verify.py "$stage/smoke" cpu-smoke
```

## Only after explicit go: one pilot at a time

`deploy/nomad/distill.nomad.hcl` constrains the batch to `home/node-6`, one `Tesla V100-SXM2-16GB`, 24 GiB host RAM and no automatic restart/reschedule. Docker pulls a public CUDA base, installs the packed requirements, then downloads the pinned weights. Docker named volumes `qol-distill-pilot-data` and `qol-distill-pilot-cache` remain **local to node-6**; they are not backups. Allow room for model snapshots, build caches and the venv. The submit wrapper checks eligibility, never changes it, and uses create-only registration (`-check-index=0`) so it cannot overwrite an existing job. Recheck eligibility with the node owner; do not enable or drain the node as part of this task. Eligibility is not a reservation or proof a device is free.

```bash
bash e2e/distill/job.sh submit "$stage/pilot.tar.gz" qwen
# After Qwen completes and is collected, if authorized for the second teacher:
bash e2e/distill/job.sh submit "$stage/pilot.tar.gz" cosyvoice
```

For an authorized retry of your own terminal job, inspect its job ID, version and modify index first; use a reviewed plan and `nomad job run -check-index=<reviewed JobModifyIndex> -json "$stage/$teacher.json"` rather than disabling the creation guard. A repeated unchanged terminal batch may need an operator-approved re-run. Do not purge the named data volume to resume. No infrastructure changes are part of preflight.

## Collect, verify and time a real run

Select the exact completed allocation, not a random allocation from an older attempt. `result.tar.gz` is generated only after the runner returns. Collect before Nomad allocation GC; on task failure, use logs and the persistent volume, not missing archives as evidence of success.

```bash
set +x; source /home/aleks/.config/nomad/env >/dev/null
teacher=qwen                             # or cosyvoice
nomad job allocs "qol-distill-$teacher"   # select this run's alloc
read -r -p 'Completed allocation ID: ' alloc
out=$(mktemp -d)
nomad alloc fs "$alloc" generate/local/result.tar.gz > "$out/result.tar.gz" && tar -xzf "$out/result.tar.gz" -C "$out"
python3 e2e/distill/verify.py "$out" "$teacher"
nomad alloc logs -task generate "$alloc" # run_id identifies the matching runs/<run_id>.pb
```

`runs/*.pb` records bootstrap (task shell entry to Python), model load (includes model download if cold), first render, later synchronized render time (includes conditioning, CPU transfer, WAV write, and pace postprocessing), accepted seconds from WAV frame counts, and total task wall through generation/QC. First **new** render is cold, even on resume. New QC failures contribute time but not finished seconds. Reused audio is never counted again. `verify.py` prints both ratios: **1 × warm render wall / newly accepted warm audio seconds**, and **1 × task wall / all newly accepted audio seconds**. Seconds/seconds equals GPU-hours/audio-hour for a one-GPU reservation; not GPU utilization. Zero denominator = n/a. Report accepted/quarantined counts alongside the ratios. Small corpus, short texts, teacher precision, CPU installation, model cache warmth and cache contention materially affect extrapolation. For multiple attempts sum numerator and denominator separately; do not average ratios or omit failed attempts.

Task wall excludes image pull, scheduler queue, archive creation and teardown. For the observed allocation window (pending since allocation creation, including setup/pull, through task finish; not queue time before allocation creation), use the matching completed run:

```bash
read -r -p 'Run ID from this allocation: ' run_id
read -r created ended < <(nomad alloc status -json "$alloc" | jq -r '[((.CreateTime / 1e9) | floor | todateiso8601), .TaskStates.generate.FinishedAt] | @tsv')
python3 e2e/distill/allocation.py "$out/runs/$run_id.pb" "$created" "$ended"
```

Creation timestamp above is rounded down to a second (window can overstate by <1s); Nomad allocation window is an occupancy proxy, not a hardware busy-time measurement. For hard kills or install failures without a finished timing receipt, retain allocation timestamps and count the cost separately. No V100 timing is established until an actual allocation and its validated outputs exist.
