#!/usr/bin/env bash
# Tools of the check «ratsia-full» (root, on the box), after setup-py.sh: what its tests and walks
# call, Python 3.12 and the Playwright library of Node. Node comes from setup.sh, uv from
# setup-py.sh, the headless shell from the browser cache of the host.
# A failure here does not break the server: the other checks do not need these tools, and
# «ratsia-full» then says it is not configured, so its jobs run locally (exit 75).
set -euo pipefail
PYTHON=3.12            # Keep in sync with ratsia_full.py.
PLAYWRIGHT=1.58.2      # The version walk.mjs runs with on the computer of the owner.
READY=/opt/buildbox-ratsia.ready

if [[ ${1:-} == install ]]; then
  export DEBIAN_FRONTEND=noninteractive
  # Caddy 2.6.2 of Ubuntu 24.04 is what «Ратсия» runs on; the walks and test_caddy.py start it.
  apt-get -o DPkg::Lock::Timeout=180 install -y -qq tmux nftables git openssl caddy >/dev/null
  # The package starts a web server of its own: nothing here may listen to the outside.
  systemctl disable --now caddy >/dev/null 2>&1
  UV_PYTHON_INSTALL_DIR=/opt/python uv python install --no-bin "$PYTHON"
  chown -R root:root /opt/python
  chmod -R a+rX,go-w /opt/python
  PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 npm install -g --no-audit --no-fund "playwright@$PLAYWRIGHT" >/dev/null
  exit
fi

t0=$(date +%s)
rm -f "$READY"
if [[ -e /opt/buildbox-python.ready ]] && timeout 180 bash "$0" install; then
  touch "$READY"
  echo "ratsia tools $(( $(date +%s) - t0 ))s"
else
  echo "ratsia tools not installed: ratsia-full will answer «not configured»"
fi
