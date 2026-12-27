#!/usr/bin/env bash
# One run on the build server, started by the host as root:
#   run.sh <run id> <check> <timeout seconds> <payload digest>
# The tree was sent to /work/in/<run id>.tar. The check runs in its own systemd unit, so a
# timeout or the end of the check kills everything it started.
#
# Every run gets its own unix user, made here and removed at the end. The tree belongs to that
# user and is closed to everybody else, so code of another run on the same server can neither
# read nor change it. What root itself writes for the run (the logs) lies beside the tree in a
# folder the run user cannot write, and the scripts in /opt/buildbox are root's.
set -euo pipefail
run=${1:-} check=${2:-} limit=${3:-} payload=${4:-}
[[ $run =~ ^[0-9]{6}-[0-9]{6}-[0-9a-f]{6}$ ]] || { echo "run.sh: bad run id"; exit 64; }
case $check in
  frontend-full|backend-full|python-full|ratsia-full) ;;
  *) echo "run.sh: unknown check"; exit 64 ;;
esac
[[ $limit =~ ^[0-9]{1,5}$ ]] || { echo "run.sh: bad timeout"; exit 64; }
[[ $payload =~ ^[0-9a-f]{64}$ ]] || { echo "run.sh: bad payload digest"; exit 64; }
# The host signs a result under the digest it names here. Scripts of another digest would be
# another check: refuse before anything is touched.
[[ $(cat /opt/buildbox.payload 2>/dev/null) == "$payload" ]] || { echo "run.sh: another payload is installed"; exit 79; }

R=/work/$run          # root's; the run user may enter it, nobody else
D=$R/src              # the tree: the run user's, mode 700
user=bb-${run//-/}    # the unix user of this run and of nothing else
uid=""
cleanup() {
  # Nothing of the run survives it: processes, scheduled jobs, files outside its folder,
  # its right to reach the databases of the backend parts, the user itself.
  pkill -KILL -u "$user" 2>/dev/null || true
  crontab -r -u "$user" 2>/dev/null || true
  if [[ -n $uid ]]; then nft delete element inet bbdb allowed "{ $uid }" 2>/dev/null || true; fi
  find /tmp /var/tmp /dev/shm -xdev -user "$user" -delete 2>/dev/null || true
  rm -rf "$R" "/work/in/$run.tar"
  userdel "$user" 2>/dev/null || true
}
trap cleanup EXIT
rm -rf "$R"
useradd --user-group --no-create-home --home-dir "$R/home" --shell /bin/bash "$user"
uid=$(id -u "$user")
install -d -m 750 -o root -g "$user" "$R"
install -d -m 700 -o root -g root "$R/logs"
install -d -m 700 -o "$user" -g "$user" "$R/home" "$R/tmp" "$R/report" # report: run-record.cjs, pyrecord/
tar -xf "/work/in/$run.tar" -C "$R" --no-same-owner
chown -R "$user:$user" "$D"
chmod 700 "$D"
# Root reads the tree only here, before any process of the run user exists.
g() { git -c safe.directory="$D" -C "$D" "$@"; }
[[ $(g rev-list --count HEAD) == 1 ]] || { echo "run.sh: more than one commit arrived"; exit 65; }
echo "BUILDBOX-TREE $(g rev-parse 'HEAD^{tree}')"
commit=$(g rev-parse HEAD)
echo "==> box: $check of $commit, $(nproc) cores, load $(cut -d' ' -f1 /proc/loadavg)"

# The host may have given this run up while it was being prepared (the stop command leaves a
# mark): then its unit is not started. run-unit.sh looks again from inside the unit.
if [[ -e /work/cancel/$run ]]; then
  printf '\n==> box: interrupted: the run was cancelled before it started\nBUILDBOX-INTERRUPTED %s %s cancelled\n' "$run" "$commit"
  exit 125
fi

rc=0
systemd-run --quiet --wait --collect --pipe --unit "bb-$run" --slice bb.slice \
  -p KillMode=control-group -p RuntimeMaxSec="$limit" -p CPUWeight=100 -p TasksMax=16384 \
  -p OOMPolicy=kill -p "ExecStopPost=/bin/bash /opt/buildbox/run-unit.sh stop $run" \
  /bin/bash /opt/buildbox/run-unit.sh check "$run" "$check" "$user" "$commit" || rc=$?

interrupt() {
  local reason=$1 code=$2 message=$3
  printf '\n==> box: interrupted: %s\nBUILDBOX-INTERRUPTED %s %s %s\n' "$message" "$run" "$commit" "$reason"
  exit "$code"
}

# ExecStopPost saves systemd's result before --collect unloads the unit. A clean signal
# (e.g. SIGTERM) can have SERVICE_RESULT=success, so inspect the exit kind too.
if [[ -f $R/logs/service-result ]]; then
  read -r service exit_kind exit_status < "$R/logs/service-result" ||
    interrupt service 125 "invalid service result"
  case $service in
    timeout) interrupt timeout 124 "service timed out" ;;
    oom-kill) interrupt oom 137 "service was OOM-killed" ;;
  esac
  if [[ $exit_kind == killed || $exit_kind == dumped ]]; then
    code=125
    if signal=$(kill -l "${exit_status#SIG}" 2>/dev/null) && [[ $signal =~ ^[0-9]{1,2}$ ]]; then
      code=$((128 + signal))
    fi
    interrupt signal "$code" "service stopped by signal $exit_status"
  fi
fi

[[ -f $R/logs/completion ]] || interrupt missing 125 "check completion record missing"
[[ ${service:-} == success && $exit_kind == exited && $exit_status == 0 && $rc == 0 ]] ||
  interrupt service 125 "service did not finish normally"
read -r completed_run completed_commit rc extra < "$R/logs/completion" &&
  [[ $completed_run == "$run" && $completed_commit == "$commit" && -z $extra &&
     $rc =~ ^(0|[1-9][0-9]{0,2})$ ]] && (( rc <= 255 )) ||
  interrupt missing 125 "invalid check completion record"
case $rc in
  124) interrupt timeout 124 "check timed out" ;;
  125) interrupt step 125 "a check step did not complete" ;;
esac
if (( rc > 128 && rc <= 192 )); then
  interrupt signal "$rc" "check stopped by signal $((rc - 128))"
fi
# 255 is what ssh itself answers when the connection breaks; the check never reports it.
if (( rc == 255 )); then rc=254; fi
printf '\n==> box: exit %s\nBUILDBOX-COMPLETE %s %s %s\n' "$rc" "$run" "$commit" "$rc"
exit "$rc"
