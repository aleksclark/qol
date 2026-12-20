#!/usr/bin/env bash
# Offline CLI test: stub node status and intercept registration before any HTTP.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
bash "$root/e2e/distill/stage.sh" "$tmp/bundle" >/dev/null
bash "$root/e2e/distill/stage.sh" "$tmp/again" >/dev/null
cmp "$tmp/bundle" "$tmp/again"
export REAL_NOMAD
REAL_NOMAD=$(command -v nomad)
cat > "$tmp/nomad" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
case "$1 $2" in
  'node status')
    if [[ $# == 3 ]]; then echo '[{"Name":"node-6","ID":"fixture"}]';
    else printf '{"Status":"ready","Drain":false,"SchedulingEligibility":"%s"}\n' "$ELIGIBILITY"; fi ;;
  'job run')
    [[ $3 == -check-index=0 ]]
    # Real parser, forced output-only, cannot register anything.
    exec "$REAL_NOMAD" job run -output "${@:3}" ;;
  *) exit 2 ;;
esac
MOCK
chmod +x "$tmp/nomad"
# Substitute an empty env file in a temporary copy; do not load actual secrets in tests.
sed 's|source /home/aleks/.config/nomad/env|source /dev/null|' "$root/e2e/distill/job.sh" > "$tmp/job.sh"
for teacher in qwen cosyvoice; do
  bash "$root/e2e/distill/job.sh" render "$tmp/bundle" "$teacher" > "$tmp/render"
  PATH="$tmp:$PATH" ELIGIBILITY=eligible bash "$tmp/job.sh" submit "$tmp/bundle" "$teacher" > "$tmp/submit"
  cmp "$tmp/render" "$tmp/submit"
  jq -e --arg name "qol-distill-$teacher" '.Job.ID==$name and .Job.Constraints[0].RTarget=="node-6" and .Job.TaskGroups[0].Tasks[0].Resources.Devices[0].Count==1' "$tmp/render" >/dev/null
done
if PATH="$tmp:$PATH" ELIGIBILITY=ineligible bash "$tmp/job.sh" submit "$tmp/bundle" qwen; then exit 1; fi
echo 'Offline staging, Qwen/CosyVoice submit commands, and eligibility guard passed.'
