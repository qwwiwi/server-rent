#!/usr/bin/env python3
"""A stand-in for the ssh binary, for tests only: fake_ssh.py --dir DIR <ssh arguments>.

It records every call (arguments, remote command, environment names, stdin
saved to a file) in DIR/calls.jsonl and answers by the first matching rule of
DIR/rules.json: [{"match": "substring of the remote command", "exit": 0,
"stdout": "text"}]. Without a matching rule it prints nothing and exits 0.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path


def main() -> int:
    """Record the call and answer by the rules."""
    directory = Path(sys.argv[2])
    args = sys.argv[3:]
    host_at = next(i for i, a in enumerate(args) if a.startswith("root@"))
    command = " ".join(args[host_at + 1:])
    stdin = sys.stdin.buffer.read()
    with (directory / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        calls = directory / "calls.jsonl"
        number = len(calls.read_text().splitlines()) if calls.exists() else 0
        stdin_file = ""
        if stdin:
            stdin_file = str(directory / f"stdin-{number}.bin")
            Path(stdin_file).write_bytes(stdin)
        with calls.open("a") as out:
            out.write(json.dumps({
                "args": args[:host_at], "host": args[host_at], "command": command,
                "env": sorted(os.environ), "stdin": stdin_file,
            }) + "\n")
    rules_file = directory / "rules.json"
    for rule in json.loads(rules_file.read_text()) if rules_file.exists() else []:
        if rule["match"] in command:
            output = rule.get("stdout", "")
            if "completion_commit" in rule:
                run = command.split()[2]
                output += f"\nBUILDBOX-COMPLETE {run} {rule['completion_commit']} {rule.get('exit', 0)}\n"
            sys.stdout.buffer.write(output.encode("utf-8", "surrogateescape"))
            sys.stdout.flush()
            return int(rule.get("exit", 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
