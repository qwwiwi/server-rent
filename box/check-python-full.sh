#!/usr/bin/env bash
# Check «python-full»: uv sync, then scripts/check.sh of the repository, then one more command of
# python-full.json, with a PostgreSQL of its own (see python_full.py). Started by run.sh as root:
# check-python-full.sh <run id> <run user>.
set -euo pipefail
exec python3 /opt/buildbox/python_full.py "/work/$1" "$2"
