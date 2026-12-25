#!/usr/bin/env python3
"""A stand-in for launchctl, for tests only: bootstrap, bootout and print of one user's domain.

It starts what a real launchd would start on load, with the environment a launchd job gets: the
home folder and what the plist names, nothing of the caller's shell. `print` shows what
was loaded, not the file of today. It does not repeat a job (StartInterval) and does not restart one
(KeepAlive). State lies in $HOME/.fake-launchd.
"""

from __future__ import annotations

import json
import os
import plistlib
import signal
import subprocess
import sys
from pathlib import Path


def main() -> int:
    """Run one subcommand; the exit codes of failures are those of launchctl."""
    state = Path(os.environ["HOME"]) / ".fake-launchd"
    state.mkdir(exist_ok=True)
    command, target = sys.argv[1], sys.argv[2]
    domain = f"gui/{os.getuid()}"
    if command == "bootstrap":
        plist = plistlib.loads(Path(sys.argv[3]).read_bytes())
        entry = state / plist["Label"]
        if target != domain or entry.exists():
            print("Bootstrap failed: 5: Input/output error", file=sys.stderr)
            return 5
        env = {"HOME": os.environ["HOME"], "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "USER": "tester",
               **plist.get("EnvironmentVariables", {})}
        with open(plist["StandardOutPath"], "ab") as out:
            job = subprocess.Popen(plist["ProgramArguments"], env=env, cwd="/", stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=out, start_new_session=True)
        ends = "KeepAlive" not in plist
        entry.write_text(json.dumps({"pid": job.pid, "path": sys.argv[3], "arguments": plist["ProgramArguments"],
                                     "code": job.wait(timeout=60) if ends else None}))
        return 0
    entry = state / target.removeprefix(f"{domain}/")
    if not entry.exists():
        print("Could not find service", file=sys.stderr)
        return 113
    job = json.loads(entry.read_text())
    if command == "bootout":
        if job["code"] is None:
            os.kill(job["pid"], signal.SIGTERM)
        entry.unlink()
        return 0
    print(f"{target} = {{\n\tpath = {job['path']}\n\tstate = {'running' if job['code'] is None else 'not running'}\n")
    print("\targuments = {", *(f"\t\t{argument}" for argument in job["arguments"]), "\t}\n", sep="\n")
    print(f"\tlast exit code = {'(never exited)' if job['code'] is None else job['code']}\n}}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
