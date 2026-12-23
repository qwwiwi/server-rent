#!/usr/bin/env bash
# Fast node_modules for a job worktree: hard links to a ready copy instead of npm ci.
# One copy per package-lock.json + patches. No copy yet: one npm ci at a time makes it.
set -euo pipefail
[[ -f package-lock.json ]] || { echo "no package-lock.json here" >&2; exit 1; }
name=${1:?usage: job-node-modules.sh NAME}
# Portable parts (Linux keeps its own tools; macOS has no sha256sum, `sort -z`, flock or `cp -al`).
if command -v sha256sum >/dev/null 2>&1; then sha256() { sha256sum; }; else sha256() { shasum -a 256; }; fi
patch_files() { # NUL-separated, sorted
  if printf '' | sort -z >/dev/null 2>&1; then find patches -type f -print0 | sort -z
  else find patches -type f | LC_ALL=C sort | tr '\n' '\0'; fi
}
copy_tree() { # a copy that costs no disk: hard links, or clones on APFS
  if [[ $(uname -s) == Darwin ]]; then cp -Rc "$1" "$2"; else cp -al "$1" "$2"; fi
}
# Without flock the lock is a folder holding the owner's pid. Its owner must not outlive it:
# a signal ends the run through `exit` (so the EXIT trap runs; Bash 3.2 skips it on a bare signal),
# and a folder whose owner is dead is taken over.
lock_held=0
release_lock() {
  if [[ $lock_held == 1 ]]; then
    lock_held=0
    rm -f "$seeds/.lockdir/pid"
    rmdir "$seeds/.lockdir" 2>/dev/null || true
  fi
}
lock_owner_alive() { # 0 = alive or not known yet; 1 = dead
  local pid
  pid=$(cat "$seeds/.lockdir/pid" 2>/dev/null) || pid=""
  if [[ $pid =~ ^[0-9]+$ ]]; then kill -0 "$pid" 2>/dev/null; else return 0; fi
}
take_over_lock() { # $1 = the pid judged dead ("" = no pid file). One atomic rename, then a check of what we got.
  local grave="$seeds/.lockdir.stale.$$" got
  rm -rf "$grave"
  mv "$seeds/.lockdir" "$grave" 2>/dev/null || return 0 # somebody else was first
  got=$(cat "$grave/pid" 2>/dev/null) || got=""
  if [[ $got != "$1" ]]; then # a new owner slipped in between the check and the rename: give it back
    mv "$grave" "$seeds/.lockdir" 2>/dev/null || echo "job-node-modules: lock of pid $got displaced" >&2
    return 0
  fi
  rm -rf "$grave"
}
lock() { # exclusive lock on the file open as fd 9
  if command -v flock >/dev/null 2>&1; then flock 9
  else
    local grace=${JOB_NODE_MODULES_LOCK_GRACE:-10} nopid=0 pid
    trap release_lock EXIT # a failed npm ci must not leave the lock
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    until mkdir "$seeds/.lockdir" 2>/dev/null; do
      pid=$(cat "$seeds/.lockdir/pid" 2>/dev/null) || pid=""
      if ! lock_owner_alive; then take_over_lock "$pid"; continue; fi
      if [[ -z $pid ]]; then # a lock of an older script (no pid file), or its owner is between mkdir and the write
        nopid=$((nopid + 1))
        if [[ $nopid -ge $grace ]]; then take_over_lock ""; nopid=0; continue; fi
      else nopid=0; fi
      sleep 1
    done
    lock_held=1
    echo "$$" > "$seeds/.lockdir/pid"
  fi
}
unlock() {
  if command -v flock >/dev/null 2>&1; then flock -u 9; else release_lock; trap - EXIT INT TERM HUP; fi
}
key=$( { cat package-lock.json; if [[ -d patches ]]; then patch_files | xargs -0 cat; fi; node --version; } | sha256 | cut -c1-16)
seeds="$HOME/.cache/job-seeds/$name"; seed="$seeds/$key"
mkdir -p "$seeds"
private() { # generated or rewritten in place: every job needs its own
  rm -rf node_modules/.cache node_modules/.vite node_modules/.vite-temp node_modules/.vitest node_modules/.prisma
  if [[ -f prisma/schema.prisma ]]; then node node_modules/prisma/build/index.js generate >/dev/null; fi
}
exec 9>"$seeds/.lock"
lock
if [[ ! -d "$seed" ]]; then
  echo "no copy for $key, running npm ci"
  npm ci --no-audit --no-fund
  rm -rf "$seed.tmp"; copy_tree node_modules "$seed.tmp"; mv "$seed.tmp" "$seed"
else
  rm -rf node_modules; copy_tree "$seed" node_modules
  echo "linked copy $key"
fi
unlock
private
