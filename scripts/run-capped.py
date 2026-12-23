#!/usr/bin/env python3
"""Run a command with a run-time cap: `run-capped.py SECONDS COMMAND [ARGS...]`.

launchd has no counterpart of systemd's TimeoutStartSec: its ExitTimeOut only limits the shutdown
after SIGTERM, so a hung `buildbox.py reap` would block every later interval. The launchd job of the
reaper runs through this wrapper instead.

The command gets its own process group. When the cap is over, the whole group gets SIGTERM, and
SIGKILL after a short grace. Exit codes: the command's own; 124 when the cap stopped it (as GNU
timeout); 127 when the command cannot be started; 2 on bad usage.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys

log = logging.getLogger("run-capped")

KILL_GRACE_SECONDS = 10


def stop_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Send `sig` to the whole process group of `proc`; the group may already be gone."""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def main(argv: list[str]) -> int:
    """Run the command under the cap and return the exit code described in the module docstring."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s run-capped: %(message)s")
    try:
        seconds = float(argv[0])
        command = argv[1:]
        if seconds <= 0 or not command:
            raise ValueError
    except (IndexError, ValueError):
        log.error("usage: run-capped.py SECONDS COMMAND [ARGS...]")
        return 2
    try:
        proc = subprocess.Popen(command, start_new_session=True)
    except OSError as error:
        log.error("cannot start %s: %s", command[0], error)
        return 127

    def forward(signum: int, _frame: object) -> None:
        # launchd stops the job with SIGTERM: pass it on, the command is in another group.
        stop_group(proc, signum)

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGHUP, forward)
    try:
        code = proc.wait(timeout=seconds)
        return code if code >= 0 else 128 - code  # killed by a signal: the shell's 128 + N
    except subprocess.TimeoutExpired:
        log.error("%s did not finish in %g s: stopping it", command[0], seconds)
    stop_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        log.error("%s ignored SIGTERM: killing it", command[0])
        stop_group(proc, signal.SIGKILL)
        proc.wait()
    return 124


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
