#!/usr/bin/env bash
# First boot of the build server, run as root on the box. Only public packages, no secrets.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
t0=$(date +%s)
# First of all, so that samples exist by the time the first run arrives. A unit of the server
# itself: it needs nothing from the host and dies with the box.
systemd-run --quiet --collect --unit=buildbox-load -p Restart=always -p RestartSec=5 \
  /bin/bash /opt/buildbox/load.sh
cloud-init status --wait >/dev/null 2>&1 || true
# A mirror near the default location (ds1, Moscow). Renting elsewhere: change or drop this line.
sed -i "s#http://archive.ubuntu.com/ubuntu#http://mirror.yandex.ru/ubuntu#; s#http://security.ubuntu.com/ubuntu#http://mirror.yandex.ru/ubuntu#" /etc/apt/sources.list.d/ubuntu.sources
apt-get -o DPkg::Lock::Timeout=180 update -qq
apt-get -o DPkg::Lock::Timeout=180 install -y -qq git curl xz-utils build-essential python3 ffmpeg postgresql ripgrep jq rsync >/dev/null
echo "apt $(( $(date +%s)-t0 ))s"
V=v22.23.4
cd /tmp && curl -fsSLO "https://nodejs.org/dist/$V/node-$V-linux-x64.tar.xz" && curl -fsSL "https://nodejs.org/dist/$V/SHASUMS256.txt" | grep "node-$V-linux-x64.tar.xz" | sha256sum -c - && tar -xJf "node-$V-linux-x64.tar.xz" -C /usr/local --strip-components=1
node -v
# No shared user for the code under test: run.sh makes one unix user per run and removes it.
# /work belongs to root: code of a run can write only below its own /work/<run id>.
install -d -o root -g root /work /opt/buildbox
install -d -m 700 -o root -g root /work/in
# System libraries and fonts of the headless browser. The browser itself comes from the host
# cache (its CDN did not answer from the default location). A missing package name is reported, not fatal.
for p in libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 \
  libdrm2 libgbm1 libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 \
  libxext6 libxfixes3 libxkbcommon0 libxrandr2 libfontconfig1 libfreetype6 fonts-liberation fonts-noto-color-emoji \
  fonts-unifont fonts-freefont-ttf; do
  apt-get -o DPkg::Lock::Timeout=180 install -y -qq "$p" >/dev/null 2>&1 || echo "browser library not installed: $p"
done
echo "browser-libs $(( $(date +%s)-t0 ))s"
# Last cost limiter: the server powers itself off half an hour after the 6 hour age cap,
# also when the host that should delete it is dead.
shutdown -P +390 >/dev/null 2>&1 || true
echo "ready $(( $(date +%s)-t0 ))s"
