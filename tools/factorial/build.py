"""Offline build from a previously staged source tree, its timing overlay and this checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import tempfile

from upstream import HERE, prepare


def build(staged, dest):
    repo = HERE.parents[1]
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        base = Path(tmp) / 'qol-factorial'
        src = base / 'src'
        src.mkdir(parents=True)
        for directory in ('e2e', 'gpu-e2e'):
            shutil.copytree(staged/directory, src/directory, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copy(staged/'sermon_sample.mp3', src)
        overlay = staged.parent/'overlay.json'
        prepare(src, repo, overlay)
        env = dict(os.environ, CGO_ENABLED='0', GOOS='linux', GOARCH='amd64', GOTOOLCHAIN='local', GOPROXY='off')
        sp.run(['go','build','-trimpath','-buildvcs=false','-o',src/'qol-factorial-playout','./cmd/qol-factorial-playout'], cwd=repo, env=env, check=True)
        shutil.copytree(HERE, base/'factorial', ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        shutil.copy(HERE/'run.sh', base)
        shutil.copy(repo/'cmd/qol-factorial-playout/README.md', base/'PLAYOUT.md')
        # Extract verbatim; in particular don't replace Cosy's build constraints or wheel index.
        original = (staged/'run.sh').read_text()
        pre, sep, _ = original.partition('cd "$src/e2e"\n')
        if not sep or 'uv venv' not in pre or 'snapshot_download' not in pre:
            raise ValueError('unrecognized staged bootstrap')
        (base/'bootstrap.sh').write_text(pre[pre.index('set -euo pipefail'):])
        (base/'staged-run.sh.txt').write_text(original)
        timing = Path(next(iter(json.loads(overlay.read_text())['Replace'].values())))
        shutil.copy(timing, base/'timing-graph_test.go.txt')
        (base/'build-info.txt').write_text(sp.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True)+sp.check_output(['go','version'],text=True))
        with (base/'SHA256SUMS').open('w') as manifest:
            for file in sorted(base.rglob('*')):
                if file.is_file() and file.name != 'SHA256SUMS':
                    manifest.write(f'{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.relative_to(base)}\n')
        tmp_tar = Path(tmp)/'archive.tgz'
        sp.run(['tar','--sort=name','--mtime=@0','--owner=0','--group=0','--numeric-owner','-czf',tmp_tar,'-C',tmp,'qol-factorial'], check=True)
        tmp_tar.replace(dest)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('staged',type=Path)
    ap.add_argument('destination',type=Path)
    args = ap.parse_args()
    build(args.staged.resolve(), args.destination.resolve())
