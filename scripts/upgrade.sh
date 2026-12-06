#!/usr/bin/env bash
# Upgrade existing v1.6.2 in place; preserve all runtime directories and Telegram identity.
set -euo pipefail
umask 077
src=$(cd "$(dirname "$0")/.." && pwd)
target=${1:-/home/ubuntu/delta_market_microstructure_v1_6_ec2}
[[ $(id -u) == 0 ]] || { echo 'Use sudo bash scripts/upgrade.sh [existing-project-directory]'; exit 1; }
[[ $# -le 1 ]] || exit 1
[[ -d "$target" ]] || { echo 'Existing v1.6.2 directory not found'; exit 1; }
target=$(realpath "$target")
[[ "$src" != "$target" ]] || { echo 'Extract release separately from running project'; exit 1; }
for f in compose.ec2.yaml micro.py control.py micro_seeds.json paper_data/paper.sqlite3 secrets/telegram_bot_token secrets/telegram_chat_id; do
  [[ -f "$target/$f" ]] || { echo "Missing existing file: $f"; exit 1; }
done
for d in paper_data control_data telegram_state; do [[ -d "$target/$d" ]] || exit 1; done
(cd "$src" && sha256sum -c SHA256SUMS.txt)
cmp -s "$src/micro_seeds.json" "$target/micro_seeds.json" || { echo 'Frozen strategy mismatch; upgrade refused'; exit 1; }
grep -q "version='1.6.2'" "$target/micro.py" || { echo 'Expected v1.6.2 source; upgrade refused'; exit 1; }
# Build and offline-test first; old services remain running during this step.
docker build -t delta-microstructure-v163-ec2:local "$src"
docker run --rm --network none --read-only --tmpfs /tmp:rw,size=128m,mode=1777 --cap-drop ALL --security-opt no-new-privileges delta-microstructure-v163-ec2:local selftest
cd "$target"
c=(docker compose -f compose.ec2.yaml)
"${c[@]}" config --quiet
# Disable Telegram commands before capturing the old pause state.
"${c[@]}" stop telegram
legacy_paused=0
if [[ -e control_data/PAUSED || -e control_data/CLOSE ]]; then legacy_paused=1; fi
"${c[@]}" stop observer
backup=$(mktemp -d /home/ubuntu/delta_v162_backup_XXXXXXXX)
chmod 700 "$backup"
echo "Stopped services; backup: $backup"
# Full stopped journal backup including WAL; never copy or print secrets.
tar --exclude='./secrets' --exclude='./__pycache__' --exclude='*/__pycache__' -czf "$backup/project_without_secrets.tar.gz" .
# Verify archive before replacing any code.
tar -tzf "$backup/project_without_secrets.tar.gz" >/dev/null
for f in .dockerignore Dockerfile README.md RELEASE_TESTS.txt SHA256SUMS.txt compose.ec2.yaml requirements.txt micro.py control.py session_safety.py telegram_service.py stream.py discovery.py edge.py lab.py minute_data.py evolution.py micro_seeds.json; do
  cp -a "$src/$f" "$target/$f"
done
for d in tests scripts strategy_d; do cp -a "$src/$d/." "$target/$d/"; done
sha256sum -c SHA256SUMS.txt
# v1.6.2 already separates manual and safety gates. Preserve every manual,
# close and hard-fault flag exactly as found; arm startup transient gates.
install -o 10001 -g 10001 -m 0600 /dev/null control_data/AUTO_OBSERVER
install -o 10001 -g 10001 -m 0600 /dev/null control_data/AUTO_WATCHDOG
"${c[@]}" config --quiet
"${c[@]}" up -d --no-build --force-recreate
"${c[@]}" ps
echo "Upgrade complete; backup: $backup"
if [[ $legacy_paused == 1 ]]; then echo 'Legacy PAUSED/CLOSE preserved. After health verification, /resume once if intended; do not resume an emergency close.'; else echo 'Automatic startup recovery armed. No daily /resume needed.'; fi
echo 'Telegram: /diagnostics /session /rejections /filters /errors /status. No LIVE route.'
