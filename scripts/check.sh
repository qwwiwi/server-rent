#!/usr/bin/env bash
# Local check of this repository: shell syntax of the box scripts, then every test.
# Tests use a fake provider and a fake ssh; nothing here orders or reaches a server.
set -euo pipefail
cd "$(dirname "$0")/.."
echo "==> shell syntax"
for script in box/*.sh scripts/*.sh hooks/*.sh; do
  bash -n "$script"
done
echo "==> tests"
python3 -W error::ResourceWarning -m unittest discover -s tests
echo "OK: все проверки пройдены"
