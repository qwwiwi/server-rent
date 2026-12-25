"""The record of one pytest run, written by pytest itself and read by failures.py.

The same record as run-record.cjs writes for vitest and Playwright: what a check concludes comes
from here, never from what tests print or from an exit code a script can swallow. python_full.py
names this module in PYTEST_PLUGINS, so pytest loads it next to the repository's own plugins.
One file per pytest run, one JSON object per line:
  start     pytest was launched (written on import, before any conftest.py is read)
  progress  failed tests so far
  end       pytest is over, clean-up included: failed tests, errors outside tests, tests collected and run,
            passed and skipped, and whether the run was cut short (-x, --maxfail, interrupt, pytest.exit)
A start without an end is a run that did not finish.

The run also stops after the number of failures in the file `max-failures`.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

LIMIT_FILE = Path(__file__).resolve().parent.parent / "max-failures"
# Options with which pytest calls no test: it prints something or only runs fixtures. So no record.
LOOK_ONLY = ("help", "version", "collectonly", "markers", "showfixtures", "show_fixtures_per_test", "cacheshow",
             "setupplan", "setuponly")


class Record:
    """Plugin object of one recorded pytest run."""

    def __init__(self, folder: Path) -> None:
        self.pid = os.getpid()
        self.file = folder / f"pytest-{self.pid}-{time.time_ns()}.jsonl"
        self.planned: set[str] = set()
        self.ran: set[str] = set()
        self.failed: set[str] = set()
        self.passed: set[str] = set()
        self.skipped: set[str] = set()
        self.errors = 0
        self.cut = False
        self.session: pytest.Session | None = None
        self.write("start", runner="pytest")

    def write(self, event: str, **fields: object) -> None:
        """Append one event; a forked child of a test is not the run and writes nothing."""
        if os.getpid() == self.pid:
            with self.file.open("a") as out:
                out.write(json.dumps({"event": event, **fields}) + "\n")

    def fail(self, name: str) -> None:
        """Count one failed test (or file that could not be collected)."""
        if name not in self.failed:
            self.failed.add(name)
            self.write("progress", failed=len(self.failed))

    @pytest.hookimpl(tryfirst=True)
    def pytest_configure(self, config: pytest.Config) -> None:
        """Stop after the limit, or earlier when the repository says so. Before pytest-xdist reads it."""
        limit = int(LIMIT_FILE.read_text())
        config.option.maxfail = min(config.option.maxfail or limit, limit)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """What is about to run, after every deselection."""
        self.planned.update(item.nodeid for item in session.items)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        """The same with pytest-xdist: its workers collect, this process only hears of it."""
        self.planned.update(ids)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """One phase of a test is over; the last one is the teardown."""
        if report.failed:
            self.fail(report.nodeid)
        if report.passed and report.when == "call":
            self.passed.add(report.nodeid)
        if report.skipped and not hasattr(report, "wasxfail"):  # an expected failure did run
            self.skipped.add(report.nodeid)
        if report.when == "teardown":
            self.ran.add(report.nodeid)

    @pytest.hookimpl(tryfirst=True)
    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        """A file that cannot be imported is an error outside tests."""
        if report.failed:
            self.errors += 1
            self.fail(f"collecting {report.nodeid}")

    def pytest_internalerror(self) -> None:
        """pytest itself broke."""
        self.errors += 1

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        """Kept for its reasons to stop."""
        self.session = session

    def pytest_keyboard_interrupt(self) -> None:
        """Ctrl-C or pytest.exit(), which may ask for exit status 0."""
        self.cut = True

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_cmdline_main(self) -> Generator[None, Any, None]:
        """The whole run, its clean-up included: what fails after the last test (a coverage gate,
        an exception nobody caught) is in the result here. A status that a plugin or conftest.py
        sets to 0 does not hide a failed test: the failures were counted above."""
        global _busy
        _busy = True
        outcome = yield
        _busy = False
        try:
            status = outcome.get_result()
        except BaseException:  # noqa: BLE001 - only noted; pluggy raises it again
            status = None
        stopped = self.session is not None and bool(self.session.shouldstop or self.session.shouldfail)
        self.write("end", failed=len(self.failed), files=[], errors=self.errors, planned=len(self.planned),
                   ran=len(self.ran), passed=len(self.passed - self.failed),
                   skipped=len(self.skipped - self.passed - self.failed), cut=self.cut or stopped,
                   ok=status == 0 and not self.failed and not self.errors)


# Only this process writes records: what it starts (xdist workers, a pytest started by a test) does
# not learn where they are.
_folder = os.environ.pop("BUILDBOX_REPORT_DIR", "")
_waiting = Record(Path(_folder)) if _folder else None
_busy = False


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    """Tie a record to every pytest of this process, except one that a test runs inside a recorded one."""
    global _waiting
    if not _folder or _busy:
        return
    record, _waiting = _waiting or Record(Path(_folder)), None
    if any(getattr(early_config.known_args_namespace, name, False) for name in LOOK_ONLY):
        record.file.unlink()
        return
    early_config.pluginmanager.register(record, "buildbox-record-of-this-run")
