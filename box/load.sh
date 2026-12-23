#!/usr/bin/env bash
# Load sampler of the build server, started once at first boot (setup.sh) as the unit
# buildbox-load; it lives as long as the server. The host reads the file over ssh.
# One line every 5 seconds:
#   <epoch> <CPU busy %> <memory used MB> <memory total MB> <CPU pressure> <memory pressure>
# CPU is over the seconds since the line before; pressure is «some avg10» of /proc/pressure,
# or «-» where the kernel has none.
# Usage: load.sh [file] [seconds between lines] [number of lines, 0 = no end]
set -euo pipefail
out=${1:-/run/buildbox-load}
every=${2:-5}
count=${3:-0}

read_cpu() {
  local user nice system idle iowait irq softirq steal
  # guest time is already inside user and nice.
  read -r _ user nice system idle iowait irq softirq steal _ < /proc/stat
  total=$((user + nice + system + idle + iowait + irq + softirq + steal))
  rest=$((idle + iowait))
}

pressure() {
  local value=""
  [[ -r /proc/pressure/$1 ]] && value=$(sed -n 's/^some avg10=\([0-9.]*\).*/\1/p' "/proc/pressure/$1")
  echo "${value:--}"
}

read_cpu
for ((line = 1; count == 0 || line <= count; line++)); do
  before_total=$total before_rest=$rest
  sleep "$every"
  read_cpu
  span=$((total - before_total))
  cpu=0
  if ((span > 0)); then cpu=$(((100 * (span - (rest - before_rest)) + span / 2) / span)); fi
  memory=$(awk '/^MemTotal:/ {t = $2} /^MemAvailable:/ {a = $2} END {printf "%d %d", t / 1024 - int(a / 1024), t / 1024}' /proc/meminfo)
  echo "$(date +%s) $cpu $memory $(pressure cpu) $(pressure memory)" >> "$out"
done
