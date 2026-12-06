#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $(id -u) == 0 ]] || { echo 'Use sudo bash scripts/deploy.sh [--reuse-v304|--reuse-v15]'; exit 1; }
for project in delta-paper-v304 delta-paper-v305 delta-microstructure-v15-ec2 delta-paper-v304-ec2 delta-paper-v305-ec2; do
  if [[ -n $(docker ps -q --filter "label=com.docker.compose.project=$project") ]]; then
    echo "STOP: $project is running. Pause, close PAPER positions, export and stop it first."; exit 1
  fi
done
if [[ -n $(docker ps -q --filter label=com.docker.compose.project=delta-microstructure-v16-ec2) ]]; then
  echo 'v1.6 is already running. Use the documented maintenance procedure, not deploy again.'; exit 1
fi
sha256sum -c SHA256SUMS.txt
bash scripts/prepare.sh "$@"
# Always pause before deployment. Never remove persistent data or old projects.
install -m 0600 -o 10001 -g 10001 /dev/null control_data/PAUSED
c=(docker compose -f compose.ec2.yaml)
"${c[@]}" build
"${c[@]}" run --rm observer selftest
"${c[@]}" run --rm observer stream-probe
"${c[@]}" run --rm observer probe
"${c[@]}" run --rm telegram probe
"${c[@]}" up -d
"${c[@]}" ps
echo 'Deployment started manually PAUSED. Check /health, /latency, /readiness and /status, then /resume once if healthy; future transient recovery is automatic.'
