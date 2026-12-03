"""Timed local graph for the factorial TTS benchmark (Linux).

On the build host with cached Go modules:
  python3 upstream.py prepare --src /tmp/qol-stream.hnfbCHrv/src
Ship src (including factorial-graph.test), this script and capture_shim.py.
With the staged run.sh's venvs and cached model weights, on the measurement host:
  python3 upstream.py capture --src src --workload workload.jsonl
  python3 upstream.py contend --src src --start-file run/source.ns

Start the warmed replay reader before contend. Wait for the NEW start-file,
then schedule against time.monotonic_ns(); check contend's final exit status.
Use a fresh marker path per run, on the same host/clock namespace. The integer
is nanoseconds at source start, not process launch. Workload rows use protobuf
JSON with snake_case names (bytes are base64); replay via ParseDict(row['request'],
SynthesisRequest()). Empty-text close requests are intentional. Capture runs
real CosyVoice; contend runs only the live upstream stages through Qwen drain.
QOL_E2E_* tuning and model/device paths can be set as in the staged run.sh.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
GRAPH = 'factorial-graph.test'


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'unsupported staged graph/processor: expected one {old!r}')
    return text.replace(old, new)


def prepare(src, repo, overlay):
    # Rebase the staged overlay's original checkout path onto this worktree.
    replacements = json.loads(overlay.read_text())['Replace']
    [(old, source)] = replacements.items()
    if not old.endswith('/e2e/graph_test.go'):
        raise ValueError('expected staged e2e/graph_test.go overlay')
    text = Path(source).read_text()
    text = replace_once(text, '"time"', '"time"\n "golang.org/x/sys/unix"')
    text = replace_once(text, 'os.Stat("/tmp/qol-kyutai-warmed")',
                        'os.Stat(os.Getenv("FACTORIAL_WARMED"))')
    text = replace_once(text, 'started := time.Now()\n\tvar sequence uint64',
                        'factorialStart(t)\n\tstarted := time.Now()\n\tvar sequence uint64')
    publish = 'publishSample(t, ctx, bus, sample, session)'
    text = replace_once(text, publish, publish + '\n if os.Getenv("FACTORIAL_MODE") == "contend" { factorialDrain(t, bus); return }')
    with tempfile.TemporaryDirectory(dir=src) as tmp:
        tmp = Path(tmp)
        patched = tmp / 'graph_test.go'
        patched.write_text(text + '\n' + (HERE / 'upstream_hook.go.txt').read_text())
        config = tmp / 'overlay.json'
        config.write_text(json.dumps({'Replace': {str(repo / 'e2e/graph_test.go'): str(patched)}}))
        subprocess.run(['go', 'test', '-c', '-overlay', config, '-o', tmp / GRAPH, './e2e'],
                       cwd=repo, env=dict(os.environ, GOPROXY='off', GOTOOLCHAIN='local',
                                          CGO_ENABLED='0', GOOS='linux', GOARCH='amd64'), check=True)
        (tmp / GRAPH).replace(src / GRAPH)


def environment(src, mode, temp, start):
    env = dict(os.environ)
    defaults = dict(QOL_E2E_STT_PYTHON='/opt/kyutai/bin/python',
                    QOL_E2E_TRANSLATE_PYTHON='/opt/translate/bin/python',
                    QOL_E2E_TTS_PYTHON='/opt/cosy/bin/python',
                    QOL_E2E_SECONDS='600', QOL_E2E_WARMUP='60s',
                    QOL_KYUTAI_STT_DEVICE='cuda:0', QOL_TRANSLATE_LLM_DEVICE='cuda:0',
                    QOL_COSYVOICE_DEVICE='cuda:0', QOL_COSYVOICE_ONESHOT='0',
                    QOL_COSYVOICE_DIR='/root/.cache/qol-src/CosyVoice',
                    QOL_TRANSLATE_LLM_MODEL='Qwen/Qwen3-4B-Instruct-2507',
                    QOL_TRANSLATE_LLM_WINDOW='40', QOL_E2E_SUMMARIZE_TURNS='40',
                    QOL_E2E_COMPLETE_PHRASES='1', QOL_TRANSLATE_GLOSSARY='{"cult":"secta"}',
                    QOL_E2E_SAMPLE=str(src / 'sermon_sample.mp3'), OMP_NUM_THREADS='2')
    for key, value in defaults.items():
        env.setdefault(key, value)
    env.update(QOL_RUN_REAL_GRAPH_E2E='1', QOL_E2E_REALTIME='1', QOL_E2E_ATTACH_REFERENCE='1',
               QOL_E2E_TRANSLATOR='llm', QOL_E2E_STT_PROCESSOR='stt_kyutai.py',
               QOL_E2E_TTS_PROCESSOR='capture_shim.py', QOL_E2E_NATS_URL='',
               QOL_TRANSLATE_LLM_API_BASE='', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
               QOL_E2E_LOCAL_STAGES=('all' if mode == 'capture' else
                                     'capture,stt,prosody,translate,conductor,record-en'),
               FACTORIAL_MODE=mode, FACTORIAL_START=str(start),
               FACTORIAL_WARMED=str(temp / 'warmed'), FACTORIAL_PROCESSORS=str(temp / 'e2e/processors'))
    return env


def launch(binary, cwd, env):
    # Keep ffmpeg and model grandchildren in our group; even a passing Go test
    # exits without joining all stage goroutines. Do not leak into the next cell.
    with subprocess.Popen([binary, '-test.v', '-test.timeout=40m',
                           '-test.run=^TestRealEnglishToSpanishAudioGraph$'],
                          cwd=cwd, env=env, start_new_session=True) as process:
        try:
            status = process.wait()
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if status:
            raise subprocess.CalledProcessError(status, binary)


def run(src, mode, workload=None, start_file=None):
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        start = start_file or temp / 'source.ns'
        start.parent.mkdir(parents=True, exist_ok=True)
        if start.exists():
            raise FileExistsError(f'use a fresh source marker: {start}')
        env = environment(src, mode, temp, start)
        processors = Path(env['FACTORIAL_PROCESSORS'])
        processors.mkdir(parents=True)
        for entry in (src / 'e2e/processors').iterdir():
            if entry.name not in ('stt_kyutai.py', 'capture_shim.py'):
                (processors / entry.name).symlink_to(entry)
        # Per-run warm marker avoids stale global /tmp flags from earlier cells.
        kyutai = (src / 'e2e/processors/stt_kyutai.py').read_text()
        (processors / 'stt_kyutai.py').write_text(replace_once(
            kyutai, '"/tmp/qol-kyutai-warmed"', 'os.environ["FACTORIAL_WARMED"]'))
        binary = src / GRAPH
        if mode == 'contend':
            launch(binary, processors.parent, env)
            if not start.is_file():
                raise RuntimeError('contention graph never signaled source start')
            return
        (processors / 'capture_shim.py').symlink_to(HERE / 'capture_shim.py')
        workload = workload.absolute()
        workload.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=workload.parent) as staging:
            partial = Path(staging) / 'workload.jsonl'
            env['FACTORIAL_PARTIAL'] = str(partial)
            launch(binary, processors.parent, env)
            if Path(str(partial) + '.failed').exists():
                raise RuntimeError('capture processor failed; refusing partial workload')
            if not start.is_file() or not partial.is_file() or not partial.stat().st_size:
                raise RuntimeError('graph completed without any TTS inputs')
            partial.replace(workload)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True, dest='mode')
    for mode in ('prepare', 'capture', 'contend'):
        sub = commands.add_parser(mode)
        sub.add_argument('--src', type=Path, required=True)
        if mode == 'prepare':
            sub.add_argument('--repo', type=Path, default=HERE.parents[1])
            sub.add_argument('--overlay', type=Path, help='default: SRC/../overlay.json')
        else:
            sub.add_argument('--start-file', type=Path, required=mode == 'contend')
        if mode == 'capture':
            sub.add_argument('--workload', type=Path, required=True)
    args = parser.parse_args()
    src = args.src.resolve()
    if args.mode == 'prepare':
        prepare(src, args.repo.resolve(), args.overlay or src.parent / 'overlay.json')
    else:
        # SIGTERM from an orchestrator must run the same cleanup as Ctrl-C.
        def terminate(signum, frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, terminate)
        run(src, args.mode, getattr(args, 'workload', None),
            args.start_file.resolve() if args.start_file else None)


if __name__ == '__main__':
    main()
