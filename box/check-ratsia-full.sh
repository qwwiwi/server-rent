#!/usr/bin/env bash
# Check «ratsia-full»: the full check of «Ратсия» (see ratsia_full.py and ratsia-full.json). Started
# by run.sh as root: check-ratsia-full.sh <run id> <run user>.
set -euo pipefail
exec python3 /opt/buildbox/ratsia_full.py "/work/$1" "$2"
