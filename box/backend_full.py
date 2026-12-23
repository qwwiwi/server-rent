#!/usr/bin/env python3
"""The check «backend-full» on the build server. Run as root: backend_full.py <tree> <log dir> <run user>.

Order of work:
  1. steps one after another (`pre_steps` of backend-full.json: npm ci, lint, typecheck);
     the first failed step ends the check;
  2. the test suite in N parts at once, each with its own database, Redis and tmp folder
     (part.sh), speed tests left out;
  3. every failed test file once more, alone;
  4. the speed tests, alone, with the same one repeat;
  5. the production build, after tests so generated files cannot interfere.
Once the parts and the speed tests have as many failed tests as `max-failures` says, the parts
still running are killed and the check ends red with «stopped after N failures»: no repeat, no
speed tests. The parts get no `--bail` of the test runner on purpose: a part that bailed leaves
files unrun, and green repeats of the failed ones would turn the check green.
A file that is green when repeated is reported as flaky and does not fail the check;
a file that is red twice does. The last line `BUILDBOX-FLAKY <n>` tells the host how many.

What a part came to is read from the record its test runner wrote (run-record.cjs, folder
`report/<label>` beside the tree), never from its log: tests print into the log. A part without
a record, one that did not finish, was cut short or had errors outside test files makes the
check red; a repeat never changes that. Repeat filters must be safe repository-relative test
file paths with a directory and a supported test suffix. They travel as arguments, never inside
a shell command line. The FAIL lines of a log are only quoted in the report.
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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import failures

WATCH_SECONDS = 5.0  # how often the failures of the running parts are counted
PART_SCRIPT = "/opt/buildbox/part.sh"
AS_BUILD_SCRIPT = "/opt/buildbox/as-build.sh"
# The one shell text of a test part; tree, slot, label and the test runner's arguments follow
# as positional arguments.
PART_COMMAND = f'exec bash {PART_SCRIPT} "$@"'
EXIT_NOT_CONFIGURED = 78
EXIT_INTERRUPTED = 125
EXIT_BUILD_UNAVAILABLE = 80
log = logging.getLogger("backend-full")

Runner = Callable[[str, list[str], Path], int]

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_FAIL = re.compile(r"^[ \t]*FAIL(?=[ \t]|$)(.*)$", re.M)
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_@][A-Za-z0-9_@./()\[\]+-]*$")
_TEST_SUFFIX = re.compile(r"\.(?:test|spec)\.(?:ts|tsx|mts|js)$")


@dataclass(frozen=True)
class Plan:
    """What to run.

    Attributes:
        tree: Checked-out repository on the box.
        logs: Folder for step and part logs.
        parts: Number of parts of the suite that run at once.
        first_slot: Database slot of part 1; part i uses first_slot + i - 1.
        pre_steps: (name, shell command) pairs run before the suite.
        speed_tests: File name filters of tests with a time limit; run last, alone.
    """

    tree: Path
    logs: Path
    parts: int
    first_slot: int
    pre_steps: tuple[tuple[str, str], ...]
    speed_tests: tuple[str, ...]
    build_command: str = ""


@dataclass
class Outcome:
    """Result of the check.

    Attributes:
        exit_code: 0 green (flaky files allowed), 1 red, 78 not configured,
            80 build unavailable, 125 interrupted.
        flaky: Files red once and green when repeated alone.
        red: Files red twice.
    """

    exit_code: int = 0
    flaky: list[str] = field(default_factory=list)
    red: list[str] = field(default_factory=list)


def load_plan(config: Path, tree: Path, logs: Path) -> Plan:
    """Read backend-full.json."""
    data = json.loads(config.read_text())
    return Plan(
        tree=tree, logs=logs, parts=int(data["parts"]), first_slot=int(data["first_slot"]),
        pre_steps=tuple((str(s["name"]), str(s["command"])) for s in data["pre_steps"]),
        speed_tests=tuple(str(s) for s in data["speed_tests"]),
        build_command=str(data.get("build_command", "")),
    )


def safe_path(name: str) -> bool:
    """Whether a file name from test output may be handed to the test runner as an argument."""
    return ("/" in name and bool(_SAFE_PATH.fullmatch(name)) and ".." not in name.split("/")
            and bool(_TEST_SUFFIX.search(name)))


def judge(code: int, record: failures.Record) -> tuple[bool, list[str]]:
    """Read the result of one part.

    Args:
        code: Exit code of the part.
        record: What its test runner wrote.

    Returns:
        (complete, files to repeat). `complete` is False when the runner did not reach its end
        or was cut short, the part exited abnormally, something failed outside the test files,
        or a failed file cannot be repeated. Such a part makes the check red whatever the
        repeats say.
    """
    if not record.finished or record.cut or record.errors:
        return False, []
    if code == 0:
        return not record.problem(), []
    files = record.failed_files
    if code != 1 or not files or not all(safe_path(name) for name in files):
        return False, []
    return True, list(files)


def _read(path: Path) -> str:
    return path.read_text(errors="replace") if path.exists() else ""


def max_failures() -> int:
    """Failed tests after which the check stops."""
    return failures.limit()


def run_suite(plan: Plan, runner: Runner, say: Callable[[str], None],
              stop: threading.Event | None = None) -> Outcome:
    """Run the whole check.

    Args:
        plan: What to run.
        runner: Runs one shell command with positional arguments as the run user inside the
            tree, output to a log file, and returns the exit code.
        say: Prints one line of the report.
        stop: Set here once too many tests failed; the runner then kills what it runs.

    Returns:
        The outcome; `say` has received the summary and, when green, the BUILDBOX-FLAKY line.
    """
    outcome = Outcome()
    missing = [name for name, command in plan.pre_steps if "<<PLACEHOLDER" in command]
    if missing:
        say(f"backend-full is not configured: fill in box/backend-full.json for: {', '.join(missing)}")
        outcome.exit_code = EXIT_NOT_CONFIGURED
        return outcome
    plan.logs.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    stop = stop or threading.Event()
    limit = max_failures()
    counted = [f"part{i}" for i in range(1, plan.parts + 1)]

    def record(name: str) -> failures.Record:
        return failures.read(plan.tree.parent / "report" / name)  # as part.sh names it

    def failed_so_far() -> int:
        return sum(record(name).failed for name in counted)

    def step(label: str, command: str, arguments: list[str]) -> tuple[int, str]:
        say(f"==> {label}")
        path = plan.logs / (re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") + ".log")
        step_started = time.monotonic()
        code = runner(command, arguments, path)
        say(f"    {label}: rc={code} at {round(time.monotonic() - started)}s "
            f"(duration {round(time.monotonic() - step_started)}s)")
        text = _read(path)
        if label == "build":
            return code, text  # build.sh already classifies its own failures
        if stop.is_set() and code < 0:
            say(f"    {label}: stopped")
            return code, text
        if code < 0 or code in (124, EXIT_INTERRUPTED) or 128 < code <= 192:
            say(f"    {label}: interrupted (rc={code})")
            return EXIT_INTERRUPTED, text
        if command == PART_COMMAND:
            name = label.split()[0]
            if not text.strip() or (code == 0 and not record(name).finished):
                say(f"    {label}: interrupted (missing test completion report)")
                return EXIT_INTERRUPTED, text
        return code, text

    def part(label: str, slot: int, arguments: list[str]) -> tuple[int, str]:
        return step(label, PART_COMMAND, [str(plan.tree), str(slot), label.split()[0], "--", *arguments])

    def report_failure(text: str, tail: int = 0) -> None:
        failures = []
        other = []
        for line in _ANSI.sub("", text).splitlines():
            if _FAIL.match(line):
                failures.append(line)
            elif tail:
                other.append(line)
        for line in failures[:30]:
            say(line)
        if other:
            say("\n".join(other[-tail:]))

    def stopped() -> Outcome:
        stop.set()
        for name in counted:
            report_failure(_read(plan.logs / f"{name}.log"))
            for file in record(name).failed_files[:30]:
                say(f"failed: {file}")
        say(failures.stopped_line(limit))
        outcome.exit_code = 1
        say(f"backend-full: FAILED in {round(time.monotonic() - started)}s, stopped early")
        return outcome

    for name, command in plan.pre_steps:
        code, text = step(name, command, [])
        if code != 0:
            say("\n".join(text.splitlines()[-60:]))
            outcome.exit_code = EXIT_INTERRUPTED if code == EXIT_INTERRUPTED else 1
            return outcome

    excludes = [f"--exclude=**/{name}*" for name in plan.speed_tests]
    results: dict[int, tuple[int, str]] = {}

    def one_part(index: int) -> None:
        try:
            results[index] = part(f"part{index}", plan.first_slot + index - 1,
                                  [f"--shard={index}/{plan.parts}", *excludes])
        except Exception as error:  # noqa: BLE001 - a part that cannot run must be counted, not lost
            say(f"part{index} could not run: {type(error).__name__}")

    threads = [threading.Thread(target=one_part, args=(i,)) for i in range(1, plan.parts + 1)]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    running = threads
    while running:
        running[0].join(WATCH_SECONDS)
        running = [t for t in running if t.is_alive()]
        if not stop.is_set() and failed_so_far() >= limit:
            stop.set()
    if failed_so_far() >= limit:
        return stopped()

    to_repeat: list[str] = []
    broken = False
    interrupted = False
    for index in range(1, plan.parts + 1):
        if index not in results:
            broken = True
            say(f"part{index} did not report: the check is red")
            continue
        code, text = results[index]
        interrupted |= code == EXIT_INTERRUPTED
        tests = record(f"part{index}")
        complete, files = judge(code, tests)
        if not complete:
            broken |= code != EXIT_INTERRUPTED
            why = tests.problem() or "no complete record"
            say(f"part{index} did not report a complete run (rc={code}, {why}); no repeat can clear that:")
        if code != 0 or not complete:
            report_failure(text, tail=0 if complete else 40)
        to_repeat += [f for f in files if f not in to_repeat]

    def repeat(files: list[str]) -> None:
        nonlocal interrupted
        for file in files:
            number = len(outcome.flaky) + len(outcome.red) + 1
            code, text = part(f"repeat{number} {file}", plan.first_slot, [file])
            if code == EXIT_INTERRUPTED:
                interrupted = True
                report_failure(text, tail=60)
                return
            if code == 0 and judge(code, record(f"repeat{number}"))[0]:
                outcome.flaky.append(file)
            else:
                outcome.red.append(file)
                report_failure(text, tail=60)

    if not broken and not interrupted:
        repeat(to_repeat)

    if plan.speed_tests and not broken and not interrupted:
        code, text = part("speed", plan.first_slot, list(plan.speed_tests))
        counted.append("speed")
        if failed_so_far() >= limit:
            return stopped()
        interrupted = code == EXIT_INTERRUPTED
        complete, files = judge(code, record("speed"))
        if not complete:
            broken |= not interrupted
            say("the speed tests did not report a complete run:")
        if code != 0 or not complete:
            report_failure(text, tail=0 if complete else 40)
        repeat(files)

    if plan.build_command and not broken and not interrupted and not outcome.red:
        try:
            code, text = step("build", plan.build_command, [])
        except OSError as error:
            say(f"build FAILED: {type(error).__name__}")
            outcome.exit_code = 1
            return outcome
        if code < 0 or code == EXIT_BUILD_UNAVAILABLE:
            say("build unavailable: did not complete")
            say("\n".join(text.splitlines()[-60:]))
            outcome.exit_code = EXIT_BUILD_UNAVAILABLE
            return outcome
        if code:
            say("build FAILED")
            say("\n".join(text.splitlines()[-60:]))
            outcome.exit_code = 1
            return outcome

    for file in outcome.flaky:
        say(f"flaky (red once, green alone): {file}")
    for file in outcome.red:
        say(f"red twice: {file}")
    if broken or outcome.red:
        outcome.exit_code = 1
    elif interrupted:
        outcome.exit_code = EXIT_INTERRUPTED
    status = {0: "OK", 1: "FAILED", EXIT_INTERRUPTED: "INTERRUPTED"}[outcome.exit_code]
    say(f"backend-full: {status} in {round(time.monotonic() - started)}s, "
        f"{len(outcome.flaky)} flaky, {len(outcome.red)} red")
    if outcome.exit_code == 0:
        say(f"BUILDBOX-FLAKY {len(outcome.flaky)}")
    return outcome


def build_argv(tree: Path, first_slot: int, user: str, command: str, arguments: list[str]) -> list[str]:
    """Command line that runs one shell command as the run user inside the tree (no login session).

    The arguments stay separate words all the way: as-build.sh hands them to the shell as
    positional parameters, so none of them is ever parsed as shell text.
    """
    env = (f"export CHECK_PG_ADMIN_URL=postgresql://postgres@127.0.0.1:{5440 + first_slot}/postgres "
           f"REDIS_URL=redis://127.0.0.1:{6400 + first_slot}/15")
    return ["bash", AS_BUILD_SCRIPT, user, f"cd {tree} && {env} && {command}", *arguments]


def as_build(tree: Path, first_slot: int, user: str, stop: threading.Event) -> Runner:
    """The real runner: the run user inside the tree, output into the log file. When `stop` is
    set, the command and everything it started in its process group is killed."""

    def run(command: str, arguments: list[str], log_path: Path) -> int:
        with log_path.open("wb") as out:
            process = subprocess.Popen(build_argv(tree, first_slot, user, command, arguments),
                                       stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            while True:
                try:
                    return process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    if stop.is_set():
                        os.killpg(process.pid, signal.SIGKILL)
                        return process.wait()

    return run


def main() -> int:
    """Entry point on the box."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    tree, logs, user = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    plan = load_plan(Path(__file__).with_name("backend-full.json"), tree, logs)
    stop = threading.Event()
    return run_suite(plan, as_build(tree, plan.first_slot, user, stop), log.info, stop).exit_code


if __name__ == "__main__":
    sys.exit(main())
