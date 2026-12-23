#!/usr/bin/env bash
# One part of the backend suite with its own database, Redis and tmp folder.
# Run as the user of the run: part.sh <tree> <slot> <label> -- <arguments of npm test>.
# The Postgres cluster and the Redis of the slot were created by setup-be.sh.
#
# A throwaway database, filled by `prepare_command` of backend-full.json (migrations and seed;
# DATABASE_URL points at it), no .env file, Redis database 15, a fake AUTH_SECRET; then
# `npm test`, which has to be vitest: it gets --shard and --exclude.
set -euo pipefail
D=$1 slot=$2 label=$3
shift 4
[[ $slot =~ ^[0-9]{1,2}$ && $label =~ ^[a-z0-9]{1,16}$ ]] || { echo "part.sh: bad slot or label"; exit 64; }
pg=$((5440 + slot)) redis=$((6400 + slot))
export TMPDIR=$D/../tmp/$label
mkdir -p "$TMPDIR"
# The runner writes what this part came to here; backend_full.py reads it. No --bail: a part
# that is cut short is red.
export BUILDBOX_REPORT_DIR=$D/../report/$label BUILDBOX_NO_BAIL=1
export NODE_OPTIONS="--require /opt/buildbox/max-failures.cjs"
mkdir -p "$BUILDBOX_REPORT_DIR"
export DOTENV_CONFIG_PATH=/dev/null REDIS_URL=redis://127.0.0.1:$redis/15 AUTH_SECRET=test-fake-not-a-real-auth-secret
A=postgresql://postgres@127.0.0.1:$pg
cd "$D"
# Nothing of an earlier run is left in this slot's Redis.
redis-cli -p "$redis" flushall >/dev/null
psql "$A/postgres" -v ON_ERROR_STOP=1 -qc 'DROP DATABASE IF EXISTS shard WITH (FORCE)'
psql "$A/postgres" -v ON_ERROR_STOP=1 -qc 'CREATE DATABASE shard'
export DATABASE_URL=$A/shard
prepare=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("prepare_command", ""))' \
  "$(dirname "$0")/backend-full.json")
[[ -z $prepare ]] || bash -euo pipefail -c "$prepare" >/dev/null
exec npm test -- "$@"
