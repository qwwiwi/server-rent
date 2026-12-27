#!/usr/bin/env python3
"""The check «ratsia-full» on the build server. Run as root: ratsia_full.py <run folder> <run user>.

Order of work, as the owner of «Ратсия» runs it on a computer (ratsia-full.json):
  1. `sync_command`: a virtual environment with Python 3.12 and exactly requirements-dev.txt;
  2. the tests of service/tests in parts of `part_size`, as many parts at once as the server has
     cores, the files and tests of `skip` left out and named in the report;
  3. every red part once more, alone;
  4. `checks`: ruff, mypy, node;
  5. the walks (service/tests/e2e/walk.mjs), `walks_at_once` at a time, then every red one alone.
A part or walk that is green when alone is reported as flaky and does not fail the check; red twice
does. A red linter or node check fails it too, and the steps after it still run. Once the parts
have as many failed tests as `max-failures` says, the check stops red.

What a part came to is read from the record pytest wrote (pyrecord/buildbox_record.py, a folder per
run of a part), never from its output. A part that did not reach its end stays red whatever its
repeat says. A walk is a plain node program with no record: its exit code decides.
Whatever the code of the repository prints is indented in the report: a line of it must not pass
for a line of the check.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import failures

BOX = Path(__file__).resolve().parent
READY = Path("/opt/buildbox-ratsia.ready")  # setup-ratsia.sh
BROWSERS = Path("/opt/ms-playwright")
SHELLS = ("chrome-headless-shell-linux64/chrome-headless-shell", "chrome-linux/headless_shell")
PYTHON = "3.12"  # Keep in sync with setup-ratsia.sh.
EXIT_NOT_CONFIGURED = 78
EXIT_INTERRUPTED = 125
FOLLOW_SECONDS = 0.2
TAIL_LINES = 40
_PROBLEM_LINE = re.compile(r"^(FAILED|ERROR|FAIL)\b")
log = logging.getLogger("ratsia-full")


@dataclass(frozen=True)
class Plan:
    """What to run, from ratsia-full.json.

    Attributes:
        sync_command: Installs the dependencies into service/.venv.
        part_size: Tests in one part.
        skip: (test file or test below service/, why it cannot run here) pairs.
        checks: (name, shell command) pairs run after the tests.
        walks: Names for `walk.mjs --only`.
        walks_at_once: Walks that run side by side.
    """

    sync_command: str
    part_size: int
    skip: tuple[tuple[str, str], ...]
    checks: tuple[tuple[str, str], ...]
    walks: tuple[str, ...]
    walks_at_once: int


def load_plan(config: Path) -> Plan:
    """Read ratsia-full.json."""
    data = json.loads(config.read_text())
    return Plan(
        sync_command=str(data["sync_command"]), part_size=int(data["part_size"]),
        skip=tuple((str(name), str(why)) for name, why in data["skip"].items()),
        checks=tuple((str(c["name"]), str(c["command"])) for c in data["checks"]),
        walks=tuple(str(name) for name in data["walks"]), walks_at_once=int(data["walks_at_once"]),
    )


def headless_shell(folder: Path) -> Path | None:
    """The headless shell of the newest revision in a browser cache."""
    found = []
    for browser in folder.glob("chromium_headless_shell-*"):
        revision = browser.name.rpartition("-")[2]
        found += [(int(revision), browser / name) for name in SHELLS
                  if revision.isdigit() and (browser / name).is_file()]
    return max(found)[1] if found else None


def interrupted(code: int) -> bool:
    """Whether a command was stopped from outside (timeout, signal), neither green nor red."""
    return code in (124, EXIT_INTERRUPTED) or 128 < code <= 192


class Check:
    """One run of the check: its folder (logs, report, src beside each other) and its unix user."""

    def __init__(self, run: Path, user: str) -> None:
        self.run, self.user = run, user
        self.tree, self.logs, self.report = run / "src", run / "logs", run / "report"
        self.jobs = os.cpu_count() or 1
        self.started = time.monotonic()
        self.stop = threading.Event()
        self.flaky: list[str] = []
        self.red: list[str] = []
        self.broken_off: list[str] = []

    def shell(self, label: str, command: str, *arguments: str) -> tuple[int, str]:
        """Run one shell command as the run user inside the tree.

        The arguments reach the command as "$1", "$2", ...: test names are never parsed as shell
        text. The output goes into a file, not a pipe: a process the command leaves behind must
        not keep the check waiting. Once `stop` is set the process group is killed.

        Returns:
            Exit code and output.
        """
        path = self.logs / (re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") + ".out")
        env = (f"export LANG=C.UTF-8 PATH=\"$PATH:/usr/sbin:/sbin\" UV_PYTHON_INSTALL_DIR=/opt/python "
               f"UV_PYTHON={PYTHON} UV_PYTHON_DOWNLOADS=never RATSIA_VENV={self.tree}/service/.venv")
        with path.open("wb") as out:
            process = subprocess.Popen(
                ["bash", str(BOX / "as-build.sh"), self.user, f"cd {self.tree} && {env} && {command}", *arguments],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            while True:
                try:
                    code = process.wait(FOLLOW_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    if self.stop.is_set():
                        os.killpg(process.pid, signal.SIGKILL)
                        code = process.wait()
                        break
        return code if code >= 0 else 128 - code, path.read_text(errors="replace")

    def say(self, line: str) -> None:
        """One line of the report, with the time since the start."""
        log.info("%s (at %ds)", line, time.monotonic() - self.started)

    def quote(self, text: str) -> None:
        """Show the output of the repository's code: its failure lines and its end, indented."""
        lines = text.splitlines()
        named = [line for line in lines[:-TAIL_LINES] if _PROBLEM_LINE.match(line)][:30]
        for line in named + lines[-TAIL_LINES:]:
            log.info("    %s", line)

    def collect(self, plan: Plan) -> list[str]:
        """The names of the tests to run; [] when they cannot be told (the check is then red)."""
        skipped = dict(plan.skip)
        present = sorted(str(path.relative_to(self.tree / "service"))
                         for path in (self.tree / "service" / "tests").glob("test_*.py"))
        files = [name for name in present if name not in skipped]
        for name, why in plan.skip:  # only what this commit has
            if name.partition("::")[0] in present:
                log.info("==> box: NOT RUN here: %s – %s", name, why)
        # One «file::test» line per test, whatever the repository puts into addopts about -q and -v.
        code, text = self.shell("collect", (
            "cd service && .venv/bin/python -m pytest --collect-only --verbosity=-1 -p no:cacheprovider "
            '"$@"'), *files)
        # Ids are the unindented «file::test» lines; warnings below them are indented or have no «::».
        # A single test of `skip` goes with all its parameters.
        ids = [line for line in text.splitlines()
               if line.startswith("tests/") and "::" in line and line.partition("[")[0] not in skipped]
        if code or not ids or not files:
            self.say(f"tests could not be collected (rc={code}, {len(ids)} tests)")
            self.quote(text)
            self.red.append("collecting the tests")
            return []
        return ids

    def part(self, label: str, ids: list[str]) -> tuple[int, str, failures.Record]:
        """Run some tests in one pytest, with a record of their own."""
        folder = self.report / label.replace(" ", "-")
        code, text = self.shell(label, (
            f"mkdir -p {folder} && cd service && BUILDBOX_REPORT_DIR={folder} PYTEST_PLUGINS=buildbox_record "
            f'PYTHONPATH={BOX}/pyrecord .venv/bin/python -m pytest -p no:cacheprovider "$@"'), *ids)
        return code, text, failures.read(folder)

    def tests(self, plan: Plan) -> tuple[int, int]:
        """All parts side by side, then every red one alone; returns how many tests and parts."""
        ids = self.collect(plan)
        parts = {f"part {number}": ids[start:start + plan.part_size]
                 for number, start in enumerate(range(0, len(ids), plan.part_size), 1)}
        if not parts:
            return 0, 0
        self.say(f"==> box: {len(ids)} tests in {len(parts)} parts, {self.jobs} at once")
        records: list[failures.Record] = []
        again: dict[str, bool] = {}  # red part -> whether it reached its end, so a repeat may clear it

        def first(label: str) -> tuple[int, str, failures.Record] | None:
            return None if self.stop.is_set() else self.part(label, parts[label])

        with ThreadPoolExecutor(self.jobs) as pool:
            running = {pool.submit(first, label): label for label in parts}
            for future in as_completed(running):
                label, result = running[future], future.result()
                if result is None:
                    continue
                code, text, record = result
                if self.stop.is_set() and code == 128 + signal.SIGKILL:
                    continue  # killed by us
                records.append(record)
                complete = (record.finished and not record.cut and not record.errors
                            and record.planned >= len(parts[label]))
                if code == 0 and complete and not record.problem():
                    self.say(f"{label}: green")
                elif interrupted(code):
                    self.say(f"{label}: interrupted (rc={code}), {parts[label][0]} and on")
                    self.broken_off.append(label)
                    self.quote(text)
                else:
                    why = record.problem() or ("a bad exit code" if complete else "not all of its tests ran")
                    self.say(f"{label}: red (rc={code}, {why}), runs once more alone")
                    self.quote(text)
                    again[label] = complete
                if sum(r.failed for r in records) >= failures.limit():
                    self.stop.set()
        log.info("==> box: pytest: %d passed, %d skipped of %d tests", sum(r.passed for r in records),
                 sum(r.skipped for r in records), sum(r.planned for r in records))
        if self.stop.is_set():
            return len(ids), len(parts)
        for label in sorted(again, key=lambda name: int(name.split()[1])):
            code, text, record = self.part(f"{label} alone", parts[label])
            green = (code == 0 and not record.problem() and record.planned >= len(parts[label]))
            self.say(f"{label} alone: green" if green else f"{label} alone: red (rc={code})")
            self.quote(text)
            if interrupted(code):
                self.broken_off.append(label)
            else:
                (self.flaky if green and again[label] else self.red).append(label)
            if green and not again[label]:
                log.info("%s: its first run did not reach its end; a green repeat cannot clear that", label)
        return len(ids), len(parts)

    def checks(self, plan: Plan) -> None:
        """The linters and node checks, one after another."""
        for name, command in plan.checks:
            code, text = self.shell(name, command)
            self.say(f"{name}: {'green' if code == 0 else f'red (rc={code})'}")
            self.quote(text if code else "\n".join(text.splitlines()[-3:]))
            if code:
                (self.broken_off if interrupted(code) else self.red).append(name)

    def walk(self, name: str, shell: Path, attempt: str) -> tuple[int, str]:
        """One walk through the pages; its screenshots go to the folder of the run and die with it."""
        return self.shell(f"walk {name}{attempt}",
                          'cd service && node tests/e2e/walk.mjs --only "$1" --out "$TMPDIR/$2" --browser "$3"',
                          name, f"walk-{name}{attempt.replace(' ', '-')}", str(shell))

    def walks(self, plan: Plan, shell: Path) -> None:
        """The walks a few at a time, then every red one alone."""
        results: dict[str, tuple[int, str]] = {}
        with ThreadPoolExecutor(plan.walks_at_once) as pool:
            running = {pool.submit(self.walk, name, shell, ""): name for name in plan.walks}
            for future in as_completed(running):
                name = running[future]
                results[name] = code, text = future.result()
                self.say(f"walk {name}: {'green' if code == 0 else f'red (rc={code}), runs once more alone'}")
                self.quote(text)
        for name in plan.walks:
            if not results[name][0]:
                continue
            code, text = self.walk(name, shell, " alone")
            self.say(f"walk {name} alone: {'green' if code == 0 else f'red (rc={code})'}")
            self.quote(text)
            if interrupted(results[name][0]) or interrupted(code):
                self.broken_off.append(f"walk {name}")
            else:
                (self.flaky if code == 0 else self.red).append(f"walk {name}")

    def main(self, plan: Plan) -> int:
        """The whole check; returns its exit code."""
        shell = headless_shell(BROWSERS)
        if not READY.exists() or shell is None:
            log.info("ratsia-full: %s", "the browser cache of this server holds no Chromium headless shell"
                     if READY.exists() else "its tools are missing on this server, see its setup log")
            return EXIT_NOT_CONFIGURED
        self.say("==> box: dependencies")
        code, text = self.shell("sync", plan.sync_command)
        if code:
            self.quote(text)
            self.say("ratsia-full: the dependencies were not installed")
            return EXIT_INTERRUPTED if interrupted(code) else 1
        tests, parts = self.tests(plan)
        if self.stop.is_set():
            log.info("%s", failures.stopped_line(failures.limit()))
            return 1
        self.checks(plan)
        self.walks(plan, shell)
        for name in self.flaky:
            log.info("flaky (red once, green alone): %s", name)
        for name in self.red:
            log.info("red twice: %s" if name.startswith(("part ", "walk ")) else "red: %s", name)
        code = 1 if self.red else EXIT_INTERRUPTED if self.broken_off else 0
        log.info("ratsia-full: %s in %ds, %d tests in %d parts, %d flaky, %d red",
                 {0: "OK", 1: "FAILED"}.get(code, "INTERRUPTED"), time.monotonic() - self.started, tests, parts,
                 len(self.flaky), len(self.red))
        if code == 0:
            log.info("BUILDBOX-FLAKY %d", len(self.flaky))
        return code


def main() -> int:
    """Entry point on the box."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    return Check(Path(sys.argv[1]), sys.argv[2]).main(load_plan(BOX / "ratsia-full.json"))


if __name__ == "__main__":
    sys.exit(main())
