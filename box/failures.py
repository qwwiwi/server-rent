#!/usr/bin/env python3
"""What the test runs of a check came to, by the records their runners wrote (run-record.cjs,
pyrecord/buildbox_record.py).

Nothing here reads test output: tests can print anything, and a script can swallow the exit
code of a runner. A record is a folder with one JSON-lines file per runner process.

As a command: `failures.py <record folder> <exit code of the check>` prints why the record makes
the check red, if it does, and exits with the exit code the check counts as.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Record:
    """All runner processes of one folder together.

    Attributes:
        runs: Runner processes that were started.
        failed: Failed tests.
        failed_files: Test files with a failure (vitest only).
        errors: Errors outside test files.
        unfinished: A run has no end: it was killed, crashed or never reported.
        cut: A run was cut short (bail, maxFailures, interrupt) or left planned files unrun.
        red: A run did not end green.
        broken: The folder is missing: nothing can be said about the runs.
        planned: Tests that were to run.
        passed: Tests that passed (pytest only).
        skipped: Tests that were skipped (pytest only).
    """

    runs: int = 0
    failed: int = 0
    failed_files: list[str] = field(default_factory=list)
    errors: int = 0
    unfinished: bool = False
    cut: bool = False
    red: bool = False
    broken: bool = False
    planned: int = 0
    passed: int = 0
    skipped: int = 0

    @property
    def finished(self) -> bool:
        """Whether there was a run and every run reached its end."""
        return self.runs > 0 and not self.unfinished and not self.broken

    def problem(self) -> str:
        """Why these runs are not green; "" when they are."""
        if self.broken:
            return "the record folder is missing"
        if not self.runs:
            return "no test runner record"
        if self.unfinished:
            return "a test run did not finish"
        if self.cut:
            return "a test run was cut short"
        if self.red or self.failed:
            return "tests failed"
        return ""


def _events(path: Path) -> list[dict]:
    """The events of one file; a line that is not an event (being written, damaged) is skipped."""
    events = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def read(folder: Path) -> Record:
    """Read the record of a folder. The run user writes there: links and odd files are not opened."""
    record = Record()
    if not folder.is_dir():
        record.broken = True
        return record
    for path in sorted(folder.glob("*.jsonl")):
        record.runs += 1
        failed, ended = 0, False
        if not path.is_symlink() and path.is_file():
            for event in _events(path):
                try:
                    failed = max(failed, int(event.get("failed", 0)))
                    if event.get("event") != "end":
                        continue
                    files = [str(name) for name in event["files"]]
                    counts = [int(event.get(name, 0)) for name in ("planned", "passed", "skipped")]
                    record.errors += int(event["errors"])
                    record.cut |= bool(event["cut"]) or int(event["ran"]) < int(event["planned"])
                    record.red |= not event["ok"]
                    record.failed_files += [name for name in files if name not in record.failed_files]
                    record.planned, record.passed, record.skipped = (
                        old + new for old, new in zip((record.planned, record.passed, record.skipped), counts))
                    ended = True
                except (KeyError, TypeError, ValueError):
                    continue
        record.failed += failed
        record.unfinished |= not ended
    return record


def limit() -> int:
    """Failed tests after which a check stops (box/max-failures)."""
    return int(Path(__file__).with_name("max-failures").read_text())


def stopped_line(failed: int) -> str:
    """The line of the report that names a stopped check; the host looks for it."""
    return f"==> box: stopped after {failed} failures"


def verdict(record: Record, code: int) -> tuple[int, str]:
    """The exit code a check counts as, and the line that says why the record made it red ("")."""
    if record.failed >= limit():
        return 1, stopped_line(limit())
    if why := record.problem():
        return code or 1, f"==> box: red by the test runner's record: {why}"
    return code, ""


def main() -> int:
    """The exit code the check counts as."""
    code, line = verdict(read(Path(sys.argv[1])), int(sys.argv[2]))
    if line:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
