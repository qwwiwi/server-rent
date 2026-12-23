#!/usr/bin/env bash
# Check «backend-full»: steps, the suite in parts, repeats, speed tests (see backend_full.py).
# Started by run.sh as root: check-backend-full.sh <run id> <run user>.
# One backend check per server at a time: the parts use fixed database slots, so a second one
# waits for the lock instead of sharing databases. While it holds the lock, the user of this
# run (and nobody else but root) may reach the Postgres and Redis ports of the parts.
set -euo pipefail
run=$1
user=$2
exec 9>/work/backend-full.lock
flock 9
uid=$(id -u "$user")
nft add element inet bbdb allowed "{ $uid }"
trap 'nft delete element inet bbdb allowed "{ $uid }" 2>/dev/null || true' EXIT
python3 /opt/buildbox/backend_full.py "/work/$run/src" "/work/$run/logs" "$user"
