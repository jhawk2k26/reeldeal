#!/usr/bin/env bash
# One-time setup on a worker machine: asks for the NAS login and keeps it in tools/worker/.env (mode 600,
# git-ignored). Nothing is echoed. Then builds and starts the worker container.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  read -r -p "NAS share [//192.168.0.88/Plex2026]: " share
  read -r -p "NAS user name: " user
  read -r -s -p "NAS password (not shown): " pass; echo
  umask 077
  printf 'REELDEAL_SHARE=%s\nNAS_USER=%s\nNAS_PASS=%s\n' "${share:-//192.168.0.88/Plex2026}" "$user" "$pass" > .env
  echo "Saved tools/worker/.env (only you can read it)."
fi
mkdir -p "$HOME/.reeldeal"
[ -f "$HOME/.reeldeal/worker.json" ] || echo "No token yet: run 'python -m reeldeal.remote add ...' on the hub (see compose.yaml)."
docker compose --env-file .env -f compose.yaml up -d --build
docker compose --env-file .env -f compose.yaml ps
