#!/usr/bin/env bash
# Tools of the check «python-full» (root, on the box): uv and one read-only Python for all runs.
# PostgreSQL 16 and the browser libraries come from setup.sh and setup-be.sh.
# A failure here does not break the server: the Node checks do not need these tools, and
# «python-full» then says it is not configured, so its jobs run locally (exit 75). For the same
# reason all of it together gets four minutes: the first boot has a limit of its own.
set -euo pipefail
UV=0.10.8
SHA256=f0c566b55683395a62fefb9261a060fa09824914b5682c3b9629fa154762ae2f
PYTHON=3.13  # Keep in sync with python_full.py.
READY=/opt/buildbox-python.ready

if [[ ${1:-} == install ]]; then
  cd "$2"
  name=uv-x86_64-unknown-linux-gnu
  curl -fsSL --retry 2 -o uv.tar.gz "https://github.com/astral-sh/uv/releases/download/$UV/$name.tar.gz"
  echo "$SHA256  uv.tar.gz" | sha256sum -c -
  tar -xzf uv.tar.gz --no-same-owner
  install -m 755 "$name/uv" "$name/uvx" /usr/local/bin/
  UV_PYTHON_INSTALL_DIR=/opt/python uv python install --no-bin "$PYTHON"
  chown -R root:root /opt/python
  chmod -R a+rX,go-w /opt/python
  [[ -x /usr/lib/postgresql/16/bin/initdb ]]
  exit
fi

t0=$(date +%s)
work=$(mktemp -d)
rm -f "$READY"
if timeout 240 bash "$0" install "$work"; then
  touch "$READY"
  echo "python tools $(( $(date +%s) - t0 ))s"
else
  echo "python tools not installed: python-full will answer «not configured»"
fi
rm -rf "$work"
