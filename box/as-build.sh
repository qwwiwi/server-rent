#!/usr/bin/env bash
# Run one shell command as the unix user of a run: as-build.sh <user> '<command>' [arguments...].
# The arguments reach the command as "$1", "$2", ...: they are never parsed as shell text, so a
# file name that came out of test output cannot become a command.
# No login session is opened on purpose: `su -` would move the process into a session scope
# of its own, outside the systemd unit of the run, and the unit's timeout and cleanup would
# no longer reach it.
set -euo pipefail
user=$1 command=$2
home=$(getent passwd "$user" | cut -d: -f6)
[[ $home == /work/*/home ]] || { echo "as-build.sh: $user is not the user of a run"; exit 64; }
# The environment is reset; the run gets a tmp folder of its own. The browsers are one read-only
# copy in /opt; `playwright install` waits for minutes on a lock it cannot create there, so every
# run gets a folder of its own with links to them, and downloads are off (the CDN does not answer).
browsers=$home/ms-playwright
if [[ ! -d $browsers ]]; then
  install -d -o "$user" -g "$user" "$browsers"
  for dir in /opt/ms-playwright/*; do [[ ! -e $dir ]] || ln -s "$dir" "$browsers/"; done
fi
exec setpriv --reuid "$user" --regid "$user" --init-groups --reset-env \
  env TMPDIR="${home%/home}/tmp" PLAYWRIGHT_BROWSERS_PATH="$browsers" \
  PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 PLAYWRIGHT_SKIP_BROWSER_GC=1 \
  bash -lc "$command" bash "${@:3}"
