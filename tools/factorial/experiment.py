"""Run the matched experiment on the local host only, after staged bootstrap."""
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / 'src'
OUT = ROOT / 'results'
COSY = '/opt/cosy/bin/python'
ORDER = [(0, 25), (1, 50), (1, 25), (0, 50)]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + '\n')


def prefix(source, target, seconds):
    count = 0
    with source.open('rb') as src, target.open('xb') as dst:
        for line in src:
            if seconds == 600 or json.loads(line)['at'] < seconds:
                dst.write(line)
                count += 1
    if not count:
        raise ValueError('empty timed workload')
    return count


def upstream_cmd(mode, marker):
    return [sys.executable, HERE/'upstream.py', mode, '--src', SRC, '--start-file', marker]


def stop(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()  # upstream.py propagates termination to its graph process group
        try:
            proc.wait(timeout=10)
        except sp.TimeoutExpired:
            proc.kill(); proc.wait()


def check_log(path):
    for line in path.open(errors='replace'):
        if any(x in line for x in ('synthesis failed', 'stream failed, starting over', 'handler for ', 'Traceback (most recent call last)', 'CUDA out of memory')):
            raise RuntimeError(f'model/graph failure in {path}: {line.rstrip()}')


def arm(gpu, hop, seconds, workload, env, upstream_env):
    path = OUT / f'gpu{gpu}-25to{hop}'
    path.mkdir()
    marker, ready = path/'source.ns', path/'tts.ready'
    cmd = [COSY, HERE/'replay.py', '--workload', workload, '--gpu', str(gpu), '--hop', str(hop), '--seconds', str(seconds), '--epoch-file', marker, '--ready-file', ready, '--out', path]
    if seconds == 600:
        cmd.append('--include-drain')
    live = replay = None
    with (path/'tts.log').open('w') as tlog, (path/'upstream.log').open('w') as ulog:
        try:
            deadline = time.monotonic() + 2400
            replay = sp.Popen(cmd, env=env, stdout=tlog, stderr=sp.STDOUT)
            while not ready.exists():
                if replay.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f'TTS did not warm; inspect {path}/tts.log')
                time.sleep(.2)
            live = sp.Popen(upstream_cmd('contend', marker), env=dict(upstream_env, QOL_E2E_SECONDS=str(seconds), FACTORIAL_EVENTS=str(path/"upstream-events.jsonl")), stdout=ulog, stderr=sp.STDOUT)
            while True:
                status = (replay.poll(), live.poll())
                if any(v not in (None, 0) for v in status) or time.monotonic() > deadline:
                    raise RuntimeError(f'arm failed or timed out, replay/upstream={status}; inspect {path}')
                if status == (0, 0):
                    break
                time.sleep(.2)
        finally:
            stop(live); stop(replay)
    check_log(path/'upstream.log')
    sp.run([SRC/'qol-factorial-playout', '--arm', path, '--plan', OUT/'plan.jsonl'], check=True)
    return path


def dist(values):
    values = sorted(x for x in values if x is not None)
    return {k: values[math.ceil(len(values)*p)-1] if values else None for k, p in [('p50', .5), ('p90', .9)]} | {'n':len(values)}


def arm_summary(path, expected_hash, count):
    model = json.loads((path/'metrics.json').read_text())
    go = json.loads((path/'go-metrics.json').read_text())
    if model['workload_sha256'] != expected_hash or model['requests'] != count or go['requests'] != count:
        raise ValueError('unmatched workload')
    phrases = go['phrases']
    row = {k: model[k] for k in ('gpu','initial_hop','max_hop','requests','chunks','audio_s','synthesis_rtf','clipped_sample_fraction','words_per_audio_s','workload_sha256','timed_protobuf_sha256')}
    row.update({k: go[k] for k in ('stalls','stall_s','pauses_added_s','drift_s','playout_end_s')})
    for key in ('onset_lag_s','pause_error_s','first_second_deficit_s','first_second_conditioned_deficit_s','first_second_stall_s'):
        row[key] = dist(p[key] for p in phrases)
    row['first_second_stall_total_s'] = sum(p['first_second_stall_s'] or 0 for p in phrases)
    row['first_second_deficit_total_s'] = sum(p['first_second_deficit_s'] or 0 for p in phrases)
    requests = [json.loads(x) for x in (path/'requests.jsonl').read_text().splitlines()]
    if (path/'upstream-events.jsonl').exists():
        upstream_end = max(json.loads(line)['at_s'] for line in (path/'upstream-events.jsonl').read_text().splitlines())
        row['last_upstream_event_s'] = upstream_end
        row['tts_drain_after_upstream_s'] = max(0, requests[-1]['done'] - upstream_end)
    row['dispatch_lateness_s'] = dist(r['started']-r['at'] for r in requests)
    row['first_response_s'] = dist(p['first_arrival_s']-p['at'] for p in model['phrases'].values() if p['chunks'])
    row['first_audio_supply_s'] = dist(p.get('first_audio_s') for p in model['phrases'].values())
    return row


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    seconds = int(os.environ.get('ARM_SECONDS', '600'))
    if not 120 <= seconds <= 600:
        raise ValueError('ARM_SECONDS must be 120..600')
    # Do not inherit graph overrides, remote translators or optional prompt paths.
    env = {k:v for k,v in os.environ.items() if not k.startswith(('QOL_', 'FACTORIAL_'))}
    env.update(QOL_FACTORIAL_SRC=str(SRC), QOL_E2E_SECONDS='600', PYTHONHASHSEED='20261', OMP_NUM_THREADS='2', MKL_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2', NUMEXPR_NUM_THREADS='2', TOKENIZERS_PARALLELISM='false', QOL_COSYVOICE_DIR='/root/.cache/qol-src/CosyVoice', QOL_E2E_PLAYOUT_DELAY='0s')
    devices = env.get('CUDA_VISIBLE_DEVICES', '0,1').split(',')
    if len(devices) != 2 or len(set(devices)) != 2:
        raise ValueError('exactly two visible GPUs required')
    upstream_env = dict(env, CUDA_VISIBLE_DEVICES=devices[0])
    inventory = json.loads(sp.check_output([COSY, '-c', '''import torch,json
assert torch.cuda.device_count()==2, 'two visible CUDA devices required'
print(json.dumps([[p.name,p.total_memory,p.major,p.minor,p.multi_processor_count] for p in map(torch.cuda.get_device_properties,range(2))]))'''], env=env))
    if inventory[0] != inventory[1]:
        raise ValueError(f'GPUs not matched: {inventory}')
    affinity = sorted(os.sched_getaffinity(0))
    meta = dict(visible_devices=devices, gpu_properties=inventory, cpu_affinity=affinity, thread_limits={k:env[k] for k in ('OMP_NUM_THREADS','MKL_NUM_THREADS','OPENBLAS_NUM_THREADS','NUMEXPR_NUM_THREADS')}, seed=20261, source_seconds=600, arm_seconds=seconds, source_sha256=sha(SRC/'sermon_sample.mp3'), order=ORDER)
    save(OUT/'design.json', meta)
    revision = json.loads((OUT/'model-revisions.json').read_text())['Qwen/Qwen3-4B-Instruct-2507']
    cache = Path(env.get('HF_HOME', '/root/.cache/huggingface')) / 'hub'
    model = cache / 'models--Qwen--Qwen3-4B-Instruct-2507' / 'snapshots' / revision
    upstream_env['QOL_TRANSLATE_LLM_MODEL'] = str(model.resolve(strict=True))
    source = OUT/'workload.jsonl'
    workload = OUT/'selected.jsonl'
    print('Capture: 600 seconds of source, plus model warmup and drain', flush=True)
    with (OUT/'capture.log').open('w') as log:
        sp.run(upstream_cmd('capture', OUT/'capture.ns') + ['--workload', source], env=upstream_env, stdout=log, stderr=sp.STDOUT, check=True)
    check_log(OUT/'capture.log')
    count = prefix(source, workload, seconds)
    expected = sha(workload)
    rows = []
    for gpu, hop in ORDER:
        print(f'Replay {len(rows)+1}/4: CUDA:{gpu}, hop 25→{hop}, {count} requests', flush=True)
        path = arm(gpu, hop, seconds, workload, env, upstream_env)
        rows.append(arm_summary(path, expected, count))
    if len({r['timed_protobuf_sha256'] for r in rows}) != 1:
        raise ValueError('timed protobuf sequences differ')
    cells = {(r['gpu'],r['max_hop']):r for r in rows}
    effects = {}
    for metric in ('stall_s','first_second_stall_total_s','first_second_deficit_total_s','synthesis_rtf'):
        shared, separate = [cells[g,50][metric]-cells[g,25][metric] for g in (0,1)]
        effects[metric] = dict(hop50_minus_25_shared=shared, hop50_minus_25_separate=separate, separate_minus_shared_at25=cells[1,25][metric]-cells[0,25][metric], separate_minus_shared_at50=cells[1,50][metric]-cells[0,50][metric], interaction=separate-shared)
    save(OUT/'summary.json', dict(design=meta, capture_sha256=sha(source), plan_sha256=sha(OUT/'plan.jsonl'), selected_sha256=expected, arms=rows, descriptive_contrasts=effects))


if __name__ == '__main__':
    main()
