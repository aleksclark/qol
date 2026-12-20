#!/usr/bin/env bash
# Render for inspection, or submit only on explicit operator invocation.
set -euo pipefail
set +x
[[ $# == 3 ]] || { echo 'usage: job.sh render|submit bundle.tar.gz qwen|cosyvoice' >&2; exit 2; }
mode=$1
bundle=$(realpath -e "$2")
teacher=$3
[[ $teacher == qwen || $teacher == cosyvoice ]] || exit 2
job=$(git rev-parse --show-toplevel)/deploy/nomad/distill.nomad.hcl
args=(-check-index=0 "-var=bundle=$bundle" "-var=teacher=$teacher" "$job")
case $mode in
  render) exec nomad job run -output "${args[@]}" ;;
  submit)
    # shellcheck disable=SC1091
    source /home/aleks/.config/nomad/env >/dev/null
    id=$(nomad node status -json | jq -er '[.[] | select(.Name=="node-6")] | select(length==1) | .[0].ID')
    nomad node status -json "$id" | jq -e '.Status=="ready" and .SchedulingEligibility=="eligible" and (.Drain|not)' >/dev/null || {
      echo 'node-6 is not ready and eligible; no job submitted' >&2; exit 1;
    }
    exec nomad job run "${args[@]}" ;;
  *) exit 2 ;;
esac
