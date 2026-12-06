#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $(id -u) != 0 ]]; then echo 'Run with sudo bash scripts/prepare.sh [--reuse-v304|--reuse-v15]'; exit 1; fi
umask 077
install -d -m 0700 -o 10001 -g 10001 paper_data control_data telegram_state secrets
if [[ ! -e paper_data/paper.sqlite3 ]]; then
  install -m 0600 -o 10001 -g 10001 /dev/null control_data/PAUSED
fi
if [[ ${1:-} == --reuse-v304 || ${1:-} == --reuse-v15 ]]; then
  if [[ ${1:-} == --reuse-v15 ]]; then
    project=delta-microstructure-v15-ec2; old=/home/ubuntu/delta_market_microstructure_v1_5_ec2/secrets
  else
    project=delta-paper-v304; old=/home/ubuntu/delta_paper_v3_04/secrets
  fi
  if [[ -n $(docker ps -q --filter label=com.docker.compose.project="$project") ]]; then
    echo "Old project is still running. Close positions and stop it before token reuse."; exit 1
  fi
  for f in telegram_bot_token telegram_chat_id; do
    [[ -s "$old/$f" ]] || { echo "Missing old secret file: $f"; exit 1; }
  done
  for f in telegram_bot_token telegram_chat_id; do
    if [[ ! -e secrets/$f ]]; then install -m 0400 -o 10001 -g 10001 "$old/$f" "secrets/$f"; fi
  done
elif [[ $# != 0 ]]; then echo 'Unknown argument'; exit 1
else
  if [[ ! -s secrets/telegram_bot_token ]]; then
    read -r -s -p 'Telegram bot token (hidden): ' token; echo
    [[ $token =~ ^[0-9]{5,20}:[A-Za-z0-9_-]{20,100}$ ]] || { echo 'Invalid token format'; exit 1; }
    printf '%s\n' "$token" > secrets/telegram_bot_token; unset token
  fi
  if [[ ! -s secrets/telegram_chat_id ]]; then
    read -r -p 'Private numeric Telegram chat ID: ' chat
    [[ $chat =~ ^[1-9][0-9]{0,18}$ ]] || { echo 'Private positive numeric ID required'; exit 1; }
    printf '%s\n' "$chat" > secrets/telegram_chat_id; unset chat
  fi
fi
chown 10001:10001 secrets/telegram_bot_token secrets/telegram_chat_id
chmod 0400 secrets/telegram_bot_token secrets/telegram_chat_id
# Keep old secrets untouched; do not print any secret content.
python3 - <<'PY'
from pathlib import Path
import re
for name,pat in [('telegram_bot_token',r'[0-9]{5,20}:[A-Za-z0-9_-]{20,100}'),('telegram_chat_id',r'[1-9][0-9]{0,18}')]:
    if not re.fullmatch(pat,Path('secrets',name).read_text().strip()):raise SystemExit('Invalid format: '+name)
PY
docker compose version
docker compose -f compose.ec2.yaml config --quiet
echo 'Preparation passed. No old bots stopped; no new services started.'
df -h .
