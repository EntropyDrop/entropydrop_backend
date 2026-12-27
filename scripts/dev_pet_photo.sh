#!/bin/bash
# Reconnect a prepared, loopback-only development worker after logout/reboot.
# Run from the Mac that serves the account API.
set -euo pipefail
host=${1:?Pass the SSH destination of your dedicated development GPU host}
cd "$(dirname "$0")/.."
dir="$PWD/.local/pet-photo-dev"
mkdir -p "$dir"
if ! launchctl list local.entropydrop.pet-photo-redis >/dev/null 2>&1; then
    if redis-cli -p 16379 ping >/dev/null 2>&1; then
        echo "Port 16379 belongs to another Redis instance." >&2
        exit 1
    fi
    launchctl submit -l local.entropydrop.pet-photo-redis -o "$dir/redis.log" -e "$dir/redis.err" -- \
        "$(command -v redis-server)" --bind 127.0.0.1 --port 16379 --dir "$dir" \
        --appendonly no --save "" --maxmemory 128mb --maxmemory-policy noeviction
fi
if ! launchctl list local.entropydrop.pet-photo-tunnel >/dev/null 2>&1; then
    launchctl submit -l local.entropydrop.pet-photo-tunnel -e "$dir/tunnel.log" -- \
        /usr/bin/ssh -NT -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 \
        -o ServerAliveCountMax=3 -R 127.0.0.1:16379:127.0.0.1:16379 "$host"
fi
for _ in {1..15}; do
    if remote=$(ssh -o BatchMode=yes "$host" 'redis-cli -h 127.0.0.1 -p 16379 info server' | grep '^run_id:'); then
        local_id=$(redis-cli -h 127.0.0.1 -p 16379 info server | grep '^run_id:')
        if [[ "$local_id" == "$remote" ]]; then break; fi
        echo "The GPU host is connected to a different Redis server." >&2
        exit 1
    fi
    sleep 1
done
[[ -n "$remote" ]] || exit 1
ssh -o BatchMode=yes "$host" 'bash -se' <<'GPU'
cd "$HOME/llms/pet-photo-dev"
curl --max-time 5 -fsS http://127.0.0.1:8796/health || {
    echo "Start qwen4-35b on the GPU host, wait for /health, and run this command again." >&2
    exit 1
}
if ! systemctl --user is-active --quiet pet-photo-dev; then
    systemd-run --user --unit=pet-photo-dev --collect --property=Restart=on-failure \
        --property=RestartSec=8s --working-directory="$PWD" --setenv="PYTHONPATH=$PWD/offline" \
        --setenv=PET_PHOTO_REDIS_URL=redis://127.0.0.1:16379/0 "$PWD/.venv/bin/python" -u pet_photo_worker.py
fi
systemctl --user is-active qwen4-35b pet-photo-dev
GPU
