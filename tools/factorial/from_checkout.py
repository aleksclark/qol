"""Build the experiment archive from this checkout and a user-supplied 600 s MP3."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap

from build import build
from upstream import HERE, replace_once


def bundle(sample, destination):
    repo = HERE.parents[1]
    duration = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', sample]))
    if abs(duration - 600) > 0.05:
        raise ValueError('expected a ten-minute source MP3')
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        src = root/'src'
        shutil.copytree(repo/'e2e/processors', src/'e2e/processors', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(repo/'deploy/gpu-e2e', src/'gpu-e2e')
        shutil.copyfile(sample, src/'sermon_sample.mp3')
        graph = repo/'e2e/graph_test.go'
        text = replace_once(graph.read_text(), 'worker.NewSTT(worker.NewCommandProcessor(sttPython, filepath.Join(processors, sttProcessor)))', 'worker.NewSTT(worker.NewSpareProcessor(worker.NewCommandProcessor(sttPython, filepath.Join(processors, sttProcessor))))')
        text = replace_once(text, '\tstarted := time.Now()\n\tpublishSample', '\tif _, err := os.Stat("/tmp/qol-kyutai-warmed"); err != nil { t.Fatal("recognizer did not finish warmup", err) }\n\tstarted := time.Now()\n\tpublishSample')
        local = root/'graph_test.go'
        local.write_text(text)
        (root/'overlay.json').write_text(json.dumps({'Replace':{str(graph):str(local)}}))
        stt = src/'e2e/processors/stt_kyutai.py'
        anchor = '    try:\n        with mimi.streaming(1), generator.streaming(1), torch.no_grad():'
        warm = '''    warm_audio = subprocess.check_output(["ffmpeg", "-v", "error", "-i", os.environ["QOL_E2E_SAMPLE"], "-t", "2", "-ar", str(mimi.sample_rate), "-ac", "1", "-f", "f32le", "-"])
    warm_samples = np.frombuffer(warm_audio, dtype="<f4")
    with mimi.streaming(1), generator.streaming(1), torch.no_grad():
        for start in range(0, len(warm_samples) - frame_size + 1, frame_size):
            warm_chunk = torch.from_numpy(warm_samples[start:start+frame_size].copy()).to(device).view(1, 1, -1)
            generator.step(mimi.encode(warm_chunk))
    torch.cuda.synchronize(device)
    open("/tmp/qol-kyutai-warmed", "a").close()
'''
        stt.write_text(replace_once(stt.read_text(), anchor, warm + anchor))
        job = (repo/'deploy/nomad/graph-e2e-gpu.nomad.hcl').read_text()
        shell = textwrap.dedent(job.split('data        = <<-EOT\n', 1)[1].split('        EOT', 1)[0]).replace('$${', '${')
        shell = replace_once(shell, 'req="$src/deploy/gpu-e2e"', 'req="$src/gpu-e2e"')
        shell = replace_once(shell, 'cd "$src"', 'cd "$src/e2e"')
        (src/'run.sh').write_text('\n'.join(line for line in shell.splitlines() if 'https://go.dev/dl/' not in line) + '\n')
        build(src, destination)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sample', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    bundle(args.sample.resolve(strict=True), args.destination.resolve())
