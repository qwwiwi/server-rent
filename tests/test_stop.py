"""A full check stops after 15 failed tests, is reported red and never verifies."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT, Harness
from test_backend_full import write_record

import backend_full
import buildbox

STOPPED = "==> box: stopped after 15 failures"
BOX = ROOT / "box"


def file_line(name: str, failed: int) -> str:
    """What vitest prints when a test file is done."""
    return f" ❯ {name} ({failed + 3} tests | {failed} failed) 12ms\n"


def report(tests_failed: int, files: tuple[str, ...] = ()) -> str:
    """FAIL lines and the closing report of vitest."""
    text = "".join(f" FAIL  {name} > suite > case\n" for name in files)
    red = f"{len(files)} failed | " if files else ""
    tests = f"{tests_failed} failed | " if tests_failed else ""
    return text + f" Test Files  {red}2 passed ({len(files) + 2})\n      Tests  {tests}9 passed ({tests_failed + 9})\n"


class Box:
    """Fake runner: `failures` maps a label (part1, speed, ...) to the failed tests its record names;
    a label in `hang` writes nothing more and waits until it is told to stop."""

    def __init__(self, stop: threading.Event, failures: dict[str, int], hang: tuple[str, ...] = (),
                 noise: str = "") -> None:
        self.stop, self.failures, self.hang, self.noise = stop, failures, hang, noise
        self.calls: list[list[str]] = []
        self.killed: list[str] = []

    def __call__(self, command: str, arguments: list[str], log: Path) -> int:
        if not arguments:
            log.write_text("ok\n")
            return 0
        label = arguments[2]
        self.calls.append(list(arguments))
        if label in self.hang:
            write_record(log, label, [], ended=False)
            log.write_text("still running\n")
            if self.stop.wait(5):
                self.killed.append(label)
                return -9
        count = self.failures.get(label, 0) if "repeat" not in label else 0
        files = [f"src/{label}.test.ts"] if count else []
        write_record(log, label, files, failed=count)
        log.write_text(self.noise + (file_line(files[0], count) if count else "") + report(count, tuple(files)))
        return 1 if count else 0


class BackendStopTest(unittest.TestCase):
    """The backend check counts failed tests over all its parts."""

    def run_suite(self, failures: dict[str, int], hang: tuple[str, ...] = (),
                  noise: str = "") -> backend_full.Outcome:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stop = threading.Event()
        self.box, self.lines = Box(stop, failures, hang, noise), []
        plan = backend_full.Plan(tree=tmp / "src", logs=tmp / "logs", parts=3, first_slot=11,
                                 pre_steps=(("lint", "npm run lint"),), speed_tests=("social/scrub.perf",))
        with patch.object(backend_full, "WATCH_SECONDS", 0.02):
            return backend_full.run_suite(plan, self.box, self.lines.append, stop=stop)

    def labels(self) -> list[str]:
        return [call[2] for call in self.box.calls]

    def test_the_limit_is_fifteen(self) -> None:
        self.assertEqual(backend_full.max_failures(), 15)

    def test_no_part_is_cut_short_by_the_runner_itself(self) -> None:
        """A part that bails leaves files unrun, and green repeats would turn the check green:
        only the watcher stops a part, and then the check is red."""
        self.run_suite({"part1": 3})
        self.assertGreater(len(self.box.calls), 3)
        self.assertFalse([arg for call in self.box.calls for arg in call if arg.startswith("--bail")])

    def test_report_lines_printed_by_a_green_suite_do_not_stop_it(self) -> None:
        """Test console output is in the same log as the report of the runner."""
        outcome = self.run_suite({}, noise="      Tests  20 failed | 1 passed (21)\n  20 failed\n")
        self.assertEqual(outcome.exit_code, 0, self.lines)
        self.assertNotIn(STOPPED, self.lines)

    def test_a_bare_playwright_total_means_nothing_to_the_backend(self) -> None:
        outcome = self.run_suite({"part1": 1}, noise="  20 failed\n")
        self.assertNotIn(STOPPED, self.lines)
        self.assertEqual(outcome.exit_code, 0, "green when repeated: flaky")

    def test_fifteen_failures_over_the_parts_stop_the_check(self) -> None:
        outcome = self.run_suite({"part1": 8, "part2": 7})
        self.assertEqual(outcome.exit_code, 1)
        self.assertIn(STOPPED, self.lines)
        self.assertEqual(sorted(self.labels()), ["part1", "part2", "part3"], "no repeat, no speed tests")
        self.assertFalse([line for line in self.lines if line.startswith("BUILDBOX-FLAKY")])

    def test_fourteen_failures_do_not_stop(self) -> None:
        outcome = self.run_suite({"part1": 7, "part2": 7})
        self.assertNotIn(STOPPED, self.lines)
        self.assertIn("speed", self.labels())
        self.assertEqual(outcome.exit_code, 0, "green when repeated: flaky, as before")

    def test_running_parts_are_stopped(self) -> None:
        started = time.monotonic()
        outcome = self.run_suite({"part1": 15}, hang=("part2", "part3"))
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(sorted(self.box.killed), ["part2", "part3"])
        self.assertEqual(outcome.exit_code, 1, "stopped is red, not interrupted")
        self.assertIn(STOPPED, self.lines)

    def test_speed_test_failures_add_up(self) -> None:
        outcome = self.run_suite({"part1": 10, "speed": 5})
        self.assertEqual(outcome.exit_code, 1)
        self.assertIn(STOPPED, self.lines)
        self.assertFalse([label for label in self.labels() if label.startswith("repeat") and "speed" in label])

    def test_the_real_runner_kills_its_command_when_told(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stop = threading.Event()
        # The shell starts a child of its own: the whole group has to go.
        with patch.object(backend_full, "build_argv", return_value=["bash", "-c", "sleep 30 & wait"]):
            run = backend_full.as_build(tmp, 11, "bb-test", stop)
            threading.Timer(0.3, stop.set).start()
            started = time.monotonic()
            code = run("x", [], tmp / "log")
        self.assertLess(time.monotonic() - started, 10)
        self.assertNotEqual(code, 0)


class PreloadTest(unittest.TestCase):
    """box/max-failures.cjs adds the runners' own options to `playwright test` and `vitest`."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        modules = self.tmp / "node_modules"
        (modules / ".bin").mkdir(parents=True)
        for package, script, name in (("@playwright/test", "cli.js", "playwright"),
                                      ("vitest", "vitest.mjs", "vitest"), ("other", "cli.js", "other")):
            (modules / package).mkdir(parents=True)
            body = "console.log(JSON.stringify(process.argv.slice(2)))"
            (modules / package / script).write_text(
                f"#!/usr/bin/env node\nimport process from 'node:process';\n{body}\n"
                if script.endswith(".mjs") else f"#!/usr/bin/env node\n{body}\n")
            (modules / package / script).chmod(0o755)
            (modules / ".bin" / name).symlink_to(Path("..") / package / script)

    def arguments(self, name: str, *args: str) -> str:
        env = {**os.environ, "NODE_OPTIONS": f"--require {BOX / 'max-failures.cjs'}"}
        done = subprocess.run([str(self.tmp / "node_modules" / ".bin" / name), *args], env=env,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_playwright_test_gets_max_failures(self) -> None:
        self.assertEqual(self.arguments("playwright", "test", "--project=a"),
                         '["test","--max-failures=15","--project=a"]')

    def test_vitest_gets_bail(self) -> None:
        self.assertEqual(self.arguments("vitest", "run", "src"), '["run","--bail=15","src"]')
        self.assertEqual(self.arguments("vitest"), '["--bail=15"]')
        self.assertEqual(self.arguments("vitest", "--project", "unit"), '["--bail=15","--project","unit"]')

    def test_other_commands_and_own_limits_are_left_alone(self) -> None:
        self.assertEqual(self.arguments("playwright", "install"), '["install"]')
        self.assertEqual(self.arguments("vitest", "list"), '["list"]')
        self.assertEqual(self.arguments("other", "test"), '["test"]')
        self.assertEqual(self.arguments("playwright", "test", "--max-failures=1"), '["test","--max-failures=1"]')
        self.assertEqual(self.arguments("vitest", "run", "--bail", "1"), '["run","--bail","1"]')


def kill_group(pid: int) -> None:
    """Kill whatever is left of a process group: nothing of a run survives its test."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def run_frontend_check(case: unittest.TestCase, check_sh: str,
                       prepare: Callable[[Path], None] | None = None) -> subprocess.CompletedProcess[str]:
    """Run box/check-frontend-full.sh on a throwaway work folder whose scripts/check.sh is `check_sh`;
    `prepare` fills the tree first. The box folder of the run is named in `case.opt`."""
    tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    work, opt, stubs = tmp / "work", tmp / "opt", tmp / "bin"
    src = work / "r1" / "src"
    (work / "r1" / "logs").mkdir(parents=True)
    (work / "r1" / "report").mkdir()
    opt.mkdir()
    stubs.mkdir()
    if prepare:
        prepare(src)
    (src / "scripts").mkdir(parents=True)
    (src / "scripts" / "check.sh").write_text(check_sh)
    for source in BOX.iterdir():
        if source.is_file():
            text = source.read_text()
            if source.name == "check-frontend-full.sh":
                text = text.replace("/work", str(work)).replace("/opt/buildbox", str(opt))
            (opt / source.name).write_text(text)
    (opt / "as-build.sh").write_text('exec bash -c "$2"\n')
    (stubs / "npm").write_text("#!/bin/sh\nexit 0\n")
    (stubs / "npm").chmod(0o755)
    case.opt = opt
    process = subprocess.Popen(["bash", str(opt / "check-frontend-full.sh"), "r1", "bb-r1"], text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                               env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"})
    try:
        out, err = process.communicate(timeout=60)
    finally:
        kill_group(process.pid)
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


class FrontendCheckTest(unittest.TestCase):
    """box/check-frontend-full.sh, run for real with a stand-in for as-build.sh and npm."""

    def run_check(self, check_sh: str) -> subprocess.CompletedProcess[str]:
        done = run_frontend_check(self, check_sh)
        return done

    def test_empty_record_is_red(self) -> None:
        done = self.run_check("exit 0\n")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def green(self, check_sh: str) -> subprocess.CompletedProcess[str]:
        return self.recorded(check_sh, {"event": "end", "failed": 0, "files": [], "errors": 0,
                                        "planned": 1, "ran": 1, "cut": False, "ok": True})

    def test_check_runs_with_the_preload(self) -> None:
        done = self.green('echo "options: $NODE_OPTIONS"\n')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"--require {self.opt}/max-failures.cjs", done.stdout)
        self.assertNotIn(STOPPED, done.stdout)

    def recorded(self, check_sh: str, *events: dict) -> subprocess.CompletedProcess[str]:
        """A check that leaves a record of one run with these events, as a runner would."""
        lines = "".join(json.dumps(event) + "\\n" for event in ({"event": "start"}, *events))
        return self.run_check(f"printf '%b' '{lines}' > \"$BUILDBOX_REPORT_DIR/vitest-1.jsonl\"\n{check_sh}")

    def test_printed_report_lines_decide_nothing(self) -> None:
        for line in ("      Tests  15 failed | 3 passed (18)", "  17 failed", STOPPED,
                     "Testing stopped early after 15 maximum allowed failures.",
                     " ❯ a.test.ts (20 tests | 15 failed) 3ms"):
            for code in (0, 2):
                with self.subTest(line=line, code=code):
                    done = self.green(f'echo "{line}"; exit {code}\n')
                    self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                    self.assertNotIn("==> box: red", done.stdout)

    def test_fewer_failures_keep_the_exit_code(self) -> None:
        end = {"event": "end", "failed": 14, "files": [], "errors": 0, "planned": 1, "ran": 1,
               "cut": False, "ok": False}
        done = self.recorded("exit 2\n", end)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertNotIn(STOPPED, done.stdout)

    def test_a_timed_out_run_without_an_end_keeps_its_exit_code(self) -> None:
        done = self.recorded("exit 124\n", {"event": "progress", "failed": 3})
        self.assertEqual(done.returncode, 124, done.stdout + done.stderr)
        self.assertIn("did not finish", done.stdout)

    def test_a_record_that_cannot_be_read_is_red(self) -> None:
        """A link is not opened (the checker runs as root), and a run without an end is not green."""
        done = self.run_check('ln -s /etc/hostname "$BUILDBOX_REPORT_DIR/vitest-1.jsonl"\n')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        done = self.run_check('rm -r "$BUILDBOX_REPORT_DIR"\n')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_the_check_can_still_interrupt_its_own_processes(self) -> None:
        """A shell ignores SIGINT for what it starts in the background; check.sh must not."""
        done = self.green("python3 -c 'import signal, sys; "
                              "sys.exit(signal.getsignal(signal.SIGINT) == signal.SIG_IGN or "
                              "signal.getsignal(signal.SIGQUIT) == signal.SIG_IGN)'\n")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_process_left_behind_does_not_hold_the_check(self) -> None:
        started = time.monotonic()
        done = self.green("sleep 8 >&1 & echo started\n")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("started", done.stdout)


class HostStopTest(Harness):
    """The host: a stopped run is red whatever its exit code says, and `verify` refuses it."""

    def test_empty_record_cannot_verify(self) -> None:
        done = run_frontend_check(self, "exit 0\n")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.box_answers(exit_code=done.returncode, stdout=done.stdout)
        result = self.run_check()
        self.assertEqual(result.exit_code, 1)
        self.assertFalse(buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")[0])

    def test_stopped_run_is_red_and_supersedes_a_green_one(self) -> None:
        self.box_answers()
        self.run_check()
        self.assertTrue(buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")[0])
        self.clock.advance(60)
        self.box_answers(exit_code=1, stdout=STOPPED + "\n")
        result = self.run_check()
        self.assertEqual((result.result, result.exit_code, result.reason),
                         ("failed", 1, "stopped after 15 failures"))
        self.assertIsNone(result.stamp)
        ok, reason = buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")
        self.assertEqual((ok, reason), (False, "the latest run of this commit and check was red"))
        row = (self.cfg.state_dir / "runs.jsonl").read_text().splitlines()[-1]
        self.assertIn('"note": "stopped after 15 failures"', row)

    def test_a_printed_stop_line_does_not_turn_a_green_run_red(self) -> None:
        """The log holds what tests print; the box's exit code carries the runner's verdict."""
        self.box_answers(stdout=STOPPED + "\n")
        result = self.run_check()
        self.assertEqual((result.result, result.exit_code, result.reason), ("passed", 0, ""))
        self.assertTrue(buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")[0])


if __name__ == "__main__":
    sys.exit(unittest.main())
