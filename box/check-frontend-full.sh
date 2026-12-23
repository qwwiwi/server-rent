#!/usr/bin/env bash
# Check «frontend-full»: npm ci, then scripts/check.sh of the repository. Started by run.sh as root:
# check-frontend-full.sh <run id> <run user>. The repository's code runs as the user of the run.
# Stops at the first failed step. Playwright and vitest stop after the number of failures in
# max-failures (added by max-failures.cjs). Their verdict is what their own reporter wrote into
# the record folder of the run (made by run.sh): a run that failed, was cut short or did not
# finish makes the check red, whatever the script did with the exit code.
set -euo pipefail
run=$1
user=$2
D=/work/$run/src
out=/work/$run/logs/check.out
report=/work/$run/report
t0=$(date +%s)
step() { echo "==> box: $1 (at $(( $(date +%s) - t0 ))s)"; }
step "npm ci"
bash /opt/buildbox/as-build.sh "$user" "cd $D && npm ci --no-audit --no-fund"
step "scripts/check.sh"
# Into a file, not a pipe: a process the check leaves behind must not keep the check waiting.
# A background job of a script ignores SIGINT and SIGQUIT: env gives them back to the check.
: > "$out"
# env without --default-signal (BSD, macOS): the same through python3, which hands the defaults to exec.
if env --default-signal=INT,QUIT true 2>/dev/null; then
  default_signals=(env "--default-signal=INT,QUIT")
else
  default_signals=(python3 -c 'import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.execvp(sys.argv[1], sys.argv[1:])')
fi
"${default_signals[@]}" bash /opt/buildbox/as-build.sh "$user" \
  "cd $D && BUILDBOX_REPORT_DIR=$report NODE_OPTIONS='--require /opt/buildbox/max-failures.cjs' bash scripts/check.sh" > "$out" 2>&1 &
check=$!
if tail --pid=$$ -n 0 /dev/null 2>/dev/null; then
  tail --pid="$check" -s 0.2 -n +1 -f "$out"
else
  # tail without --pid (BSD, macOS): follow in the background, stop it when the check is gone.
  tail -n +1 -f "$out" &
  follower=$!
  while kill -0 "$check" 2>/dev/null; do sleep 0.2; done
  sleep 0.3
  kill "$follower" 2>/dev/null || true
  wait "$follower" 2>/dev/null || true
fi
rc=0
wait "$check" || rc=$?
verdict=0
python3 -I /opt/buildbox/failures.py "$report" "$rc" || verdict=$?
rc=$verdict
((rc == 0)) || exit "$rc"
step "done"
