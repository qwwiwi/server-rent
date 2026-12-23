#!/usr/bin/env bash
# Root-only callbacks of the transient unit. The run user cannot write in logs.
set -euo pipefail
mode=$1 run=$2
logs=/work/$run/logs
case $mode in
  stop)
    printf '%s %s %s\n' "${SERVICE_RESULT:-unknown}" "${EXIT_CODE:--}" "${EXIT_STATUS:--}" > "$logs/service-result"
    ;;
  check)
    check=$3 user=$4 commit=$5
    # A stop that came before the unit existed found nothing to stop; its mark is here.
    [[ ! -e /work/cancel/$run ]] || exit 0
    rc=0
    bash "/opt/buildbox/check-$check.sh" "$run" "$user" || rc=$?
    # No EXIT trap: a wrapper killed before this point must leave no completion record.
    printf '%s %s %s\n' "$run" "$commit" "$rc" > "$logs/completion"
    ;;
esac
