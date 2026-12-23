"""The backend check on the box: steps first, then parts at once, repeats alone, speed tests last."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "box"))

import backend_full  # noqa: E402
import failures  # noqa: E402

FAIL_LINE = " \x1b[41m FAIL \x1b[49m src/{} > suite > case\n"
BARE_PROJECT_FAIL = " FAIL   unit  src/modules/a/b.test.ts > suite > case"
PROJECT_FAIL_LINE = BARE_PROJECT_FAIL.replace("modules/a/b.test.ts", "{}") + "\n"


def summary(failed: int, passed: int = 10) -> str:
    """The closing lines of the test runner: its report that the part ran to the end."""
    head = f"{failed} failed | " if failed else ""
    return f" Test Files  {head}{passed} passed ({failed + passed})\n      Tests  {passed * 3} passed\n"


def write_record(log: Path, name: str, files: list[str], **end: object) -> None:
    """What the runner of a step writes beside the tree; `ended=False`: it died before its end.

    Args:
        log: Log file of the step; the record folder is found from it.
        name: Label of the part.
        files: Failed test files, one failed test each.
        end: Fields of the end event that differ from a complete run.
    """
    folder = log.parent.parent / "report" / name
    folder.mkdir(parents=True, exist_ok=True)
    events: list[dict] = [{"event": "start", "runner": "vitest"}]
    if end.pop("ended", True):
        events.append({"event": "end", "failed": len(files), "files": files, "errors": 0, "planned": 3,
                       "ran": 3, "cut": False, "ok": not files and not end.get("errors"), **end})
    (folder / "vitest-1.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))


class FakeBox:
    """Stands in for the run user on the box: answers by rules and records what ran and when."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.calls: list[tuple[str, list[str]]] = []
        self.in_flight = 0
        self.speed_ran_alone = True
        self.fail_once: set[str] = set()
        self.fail_always: set[str] = set()
        self.fail_line = FAIL_LINE
        self.crash_part: str = ""
        self.fail_step: str = ""
        self.raise_in: str = ""
        self.abort_part: str = ""
        self.silent_part: str = ""
        self.short_part: str = ""
        self.errors_part: str = ""
        self.lock = threading.Lock()

    def __call__(self, command: str, arguments: list[str], log: Path) -> int:
        text = command if not arguments else "bash part.sh " + " ".join(arguments)
        with self.lock:
            self.commands.append(text)
            self.calls.append((command, list(arguments)))
            self.in_flight += 1
            if " speed " in text and self.in_flight > 1:
                self.speed_ran_alone = False
        try:
            return self.answer(text, log)
        finally:
            with self.lock:
                self.in_flight -= 1

    def answer(self, command: str, log: Path) -> int:
        """Exit code and log text for one command."""
        if self.raise_in and f" {self.raise_in} " in command:
            raise OSError("cannot start the part")
        if self.fail_step and self.fail_step in command:
            log.write_text("step broke\n")
            return 1
        if self.crash_part and f" {self.crash_part} " in command:
            log.write_text("Error: migration failed\n")
            return 1
        if self.silent_part and f" {self.silent_part} " in command:
            log.write_text("nothing ran\n")
            return 0
        words = command.split()
        step = words[4] if command.startswith("bash part.sh ") else words[-1]
        failing = []
        for name in sorted(self.fail_always | self.fail_once):
            repeat = " repeat" in command and command.rstrip().endswith(name)
            in_part = (" part3 " in command and "perf" not in name) or (" speed " in command and "perf" in name)
            if (repeat and name in self.fail_always) or (in_part and " repeat" not in command):
                failing.append(name)
        text = "".join(self.fail_line.format(n) for n in failing)
        files = [f"src/{n}" for n in failing]
        if self.abort_part and f" {self.abort_part} " in command:
            write_record(log, step, [], ended=False)
            log.write_text(text + "Error: Channel closed\n")  # died before its end
            return 1
        short = self.short_part and f" {self.short_part} " in command
        errors = int(bool(self.errors_part and f" {self.errors_part} " in command))
        write_record(log, step, files, errors=errors, ran=2 if short else 3)
        log.write_text(text + summary(len(failing)))
        return 1 if failing or errors else 0


def plan(tmp: Path, **changes: object) -> backend_full.Plan:
    """A small plan: three parts, two steps, one speed test."""
    base = {"tree": tmp / "src", "logs": tmp / "logs", "parts": 3, "first_slot": 11,
            "pre_steps": (("npm ci", "npm ci"), ("lint", "npm run lint")), "speed_tests": ("social/scrub.perf",)}
    return backend_full.Plan(**{**base, **changes})


class BackendFullTest(unittest.TestCase):
    """Decisions of the backend check, with a fake box."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = FakeBox()
        self.lines: list[str] = []

    def run_suite(self, **changes: object) -> backend_full.Outcome:
        return backend_full.run_suite(plan(self.tmp, **changes), self.box, self.lines.append)

    def test_bail_in_one_part_prevents_all_repeats(self) -> None:
        self.box.short_part = "part1"
        self.box.fail_once = {"jobs/a.test.ts"}
        outcome = self.run_suite()
        self.assertEqual(outcome.exit_code, 1)
        self.assertFalse([c for c in self.box.commands if " repeat" in c])

    def test_green_suite_runs_steps_then_parts_then_speed_tests(self) -> None:
        """Order of work, and the speed tests are kept out of the parts."""
        outcome = self.run_suite()
        self.assertEqual((outcome.exit_code, outcome.flaky, outcome.red), (0, [], []))
        commands = self.box.commands
        self.assertEqual(commands[:2], ["npm ci", "npm run lint"])
        parts = [c for c in commands if "--shard=" in c]
        self.assertEqual(sorted(c.split("--shard=")[1].split()[0] for c in parts), ["1/3", "2/3", "3/3"])
        self.assertTrue(all("--exclude=**/social/scrub.perf*" in c for c in parts))
        self.assertIn(" speed ", commands[-1])
        self.assertTrue(commands[-1].rstrip().endswith("social/scrub.perf"))
        self.assertTrue(self.box.speed_ran_alone)
        self.assertEqual(len({c.split()[3] for c in parts}), 3, "every part needs its own database slot")

    def test_file_green_when_repeated_alone_is_flaky_and_passes(self) -> None:
        """One failure, green on the repeat: exit 0 and a flaky line for the host."""
        self.box.fail_once = {"jobs/a.test.ts"}
        outcome = self.run_suite()
        self.assertEqual((outcome.exit_code, outcome.flaky, outcome.red), (0, ["src/jobs/a.test.ts"], []))
        repeats = [c for c in self.box.commands if " repeat" in c]
        self.assertEqual(len(repeats), 1)
        self.assertIn("flaky (red once, green alone): src/jobs/a.test.ts", self.lines)
        self.assertIn("FAIL  src/jobs/a.test.ts > suite > case",
                      [line.strip() for entry in self.lines for line in entry.splitlines()])
        self.assertIn("BUILDBOX-FLAKY 1", self.lines)

    def test_file_red_twice_fails_the_check(self) -> None:
        """A file that fails in its part and again alone is a real failure."""
        self.box.fail_line = PROJECT_FAIL_LINE
        self.box.fail_always = {"modules/a/b.test.ts"}
        self.box.fail_once = {"jobs/a.test.ts"}
        outcome = self.run_suite()
        self.assertEqual(outcome.exit_code, 1)
        self.assertEqual((outcome.flaky, outcome.red), (["src/jobs/a.test.ts"], ["src/modules/a/b.test.ts"]))
        self.assertIn("flaky (red once, green alone): src/jobs/a.test.ts", self.lines)
        self.assertIn("red twice: src/modules/a/b.test.ts", self.lines)
        self.assertFalse([line for line in self.lines if line.startswith("BUILDBOX-FLAKY")])

    def test_a_persistent_failure_with_a_bare_project_label_is_red(self) -> None:
        self.box.fail_line = PROJECT_FAIL_LINE
        self.box.fail_always = {"modules/a/b.test.ts"}
        outcome = self.run_suite()
        self.assertEqual((outcome.exit_code, outcome.flaky, outcome.red), (1, [], ["src/modules/a/b.test.ts"]))
        self.assertEqual([args[-1] for _, args in self.box.calls if "repeat1" in args], ["src/modules/a/b.test.ts"])

    def test_a_file_is_repeated_once_not_more(self) -> None:
        """Exactly one repeat per failed file."""
        self.box.fail_always = {"jobs/b.test.ts"}
        self.run_suite()
        self.assertEqual(len([c for c in self.box.commands if " repeat" in c]), 1)

    def test_a_part_that_breaks_without_naming_a_file_fails(self) -> None:
        """A crash (no FAIL line) cannot be repeated by file, so the check is red."""
        self.box.crash_part = "part2"
        outcome = self.run_suite()
        self.assertEqual(outcome.exit_code, 1)

    def test_a_failed_step_stops_before_the_parts(self) -> None:
        """Lint fails: no test part is started."""
        self.box.fail_step = "npm run lint"
        outcome = self.run_suite()
        self.assertEqual(outcome.exit_code, 1)
        self.assertEqual(self.box.commands, ["npm ci", "npm run lint"])

    def test_a_slow_speed_test_gets_one_repeat_too(self) -> None:
        """Speed tests follow the same rule: red once then green alone is flaky."""
        self.box.fail_line = PROJECT_FAIL_LINE
        self.box.fail_once = {"social/scrub.perf.test.ts"}
        outcome = self.run_suite()
        self.assertEqual((outcome.exit_code, outcome.flaky), (0, ["src/social/scrub.perf.test.ts"]))
        self.assertIn("flaky (red once, green alone): src/social/scrub.perf.test.ts", self.lines)
        self.assertIn("FAIL   unit  src/social/scrub.perf.test.ts > suite > case",
                      [line.strip() for entry in self.lines for line in entry.splitlines()])

    def test_a_persistent_speed_failure_is_reported_as_red(self) -> None:
        self.box.fail_line = PROJECT_FAIL_LINE
        self.box.fail_always = {"social/scrub.perf.test.ts"}
        outcome = self.run_suite()
        self.assertEqual((outcome.exit_code, outcome.flaky, outcome.red), (1, [], ["src/social/scrub.perf.test.ts"]))
        self.assertIn("red twice: src/social/scrub.perf.test.ts", self.lines)

    def test_an_unfilled_placeholder_runs_nothing(self) -> None:
        """A step nobody configured yet stops the check with exit 78 before any command."""
        outcome = self.run_suite(pre_steps=(("lint", "<<PLACEHOLDER: lint command>>"),))
        self.assertEqual(outcome.exit_code, 78)
        self.assertEqual(self.box.commands, [])

    def test_a_failed_part_prints_at_most_30_fail_lines_even_when_repeats_pass(self) -> None:
        self.box.fail_line = " FAIL  src/{} > suite > case\n"
        self.box.fail_once = {f"jobs/file{i:02}.test.ts" for i in range(35)}
        with patch.object(backend_full, "max_failures", return_value=100):  # about the lines, not the stop
            outcome = self.run_suite()
        self.assertEqual((outcome.exit_code, len(outcome.flaky)), (0, 35))
        fail_lines = [line for entry in self.lines for line in entry.splitlines() if line.lstrip().startswith("FAIL ")]
        self.assertEqual(len(fail_lines), 30)
        self.assertIn("flaky (red once, green alone): src/jobs/file34.test.ts", self.lines)


class CompletionTest(BackendFullTest):
    """Every part must report that it ran to the end; a retry never rescues one that did not."""

    def test_signalled_part_is_interrupted_even_with_a_closing_report(self) -> None:
        def runner(command: str, arguments: list[str], log: Path) -> int:
            code = self.box(command, arguments, log)
            return -15 if "part1" in arguments else code

        outcome = backend_full.run_suite(plan(self.tmp), runner, self.lines.append)
        self.assertEqual(outcome.exit_code, 125)
        self.assertEqual(outcome.red, [])

    def test_red_twice_stays_red_when_speed_is_killed(self) -> None:
        self.box.fail_always = {"jobs/a.test.ts"}

        def runner(command: str, arguments: list[str], log: Path) -> int:
            code = self.box(command, arguments, log)
            return 137 if "speed" in arguments else code

        outcome = backend_full.run_suite(plan(self.tmp), runner, self.lines.append)
        self.assertIn(" speed ", self.box.commands[-1])
        self.assertEqual(outcome.red, ["src/jobs/a.test.ts"])
        self.assert_red_without_flaky_line(outcome)

    def test_incomplete_part_stays_red_when_another_part_is_killed(self) -> None:
        self.box.crash_part = "part2"

        def runner(command: str, arguments: list[str], log: Path) -> int:
            code = self.box(command, arguments, log)
            return 137 if "part1" in arguments else code

        outcome = backend_full.run_suite(plan(self.tmp), runner, self.lines.append)
        self.assertEqual(outcome.red, [])
        self.assert_red_without_flaky_line(outcome)

    def assert_red_without_flaky_line(self, outcome: backend_full.Outcome) -> None:
        self.assertEqual(outcome.exit_code, 1)
        self.assertFalse([line for line in self.lines if line.startswith("BUILDBOX-FLAKY")])
        self.assertTrue([line for line in self.lines if "FAILED" in line])

    def test_a_part_whose_runner_raises_is_red(self) -> None:
        """The thread of part 2 dies with OSError: the part is missing, so the check is red."""
        self.box.raise_in = "part2"
        outcome = self.run_suite()
        self.assert_red_without_flaky_line(outcome)
        self.assertTrue([line for line in self.lines if "part2" in line and "did not report" in line])

    def test_a_part_that_aborts_after_a_fail_line_stays_red_when_the_retry_is_green(self) -> None:
        """One FAIL line, then the runner dies without its closing report: the rest of the part
        never ran, so a green repeat of the named file must not turn the check green."""
        self.box.fail_once = {"jobs/a.test.ts"}
        self.box.abort_part = "part3"
        outcome = self.run_suite()
        self.assert_red_without_flaky_line(outcome)

    def test_an_abnormal_exit_with_a_closing_report_is_red_without_a_retry(self) -> None:
        for exit_code in (124, 137):
            with self.subTest(exit_code=exit_code):
                self.box = FakeBox()
                self.box.fail_once = {"jobs/a.test.ts"}
                self.lines.clear()

                def runner(command: str, arguments: list[str], log: Path) -> int:
                    code = self.box(command, arguments, log)
                    return exit_code if "part3" in arguments else code

                outcome = backend_full.run_suite(plan(self.tmp), runner, self.lines.append)
                self.assertEqual(outcome.exit_code, backend_full.EXIT_INTERRUPTED)
                self.assertFalse(any(line.startswith("BUILDBOX-FLAKY") for line in self.lines))
                self.assertFalse(any(" repeat" in command for command in self.box.commands))

    def test_a_part_that_exits_zero_without_a_closing_report_is_red(self) -> None:
        """Exit 0 alone proves nothing: the closing report of the test runner must be there."""
        self.box.silent_part = "part1"
        self.assertEqual(self.run_suite().exit_code, backend_full.EXIT_INTERRUPTED)

    def test_a_part_that_left_planned_files_unrun_is_red(self) -> None:
        """The runner planned three files and ran two: a green repeat says nothing about the third."""
        self.box.fail_once = {"jobs/a.test.ts"}
        self.box.short_part = "part3"
        self.assert_red_without_flaky_line(self.run_suite())

    def test_errors_outside_test_files_are_red(self) -> None:
        """An unhandled error is reported by the runner without a file: no repeat can clear it."""
        self.box.fail_once = {"jobs/a.test.ts"}
        self.box.errors_part = "part3"
        self.assert_red_without_flaky_line(self.run_suite())

    def judged(self, code: int, files: list[str]) -> tuple[bool, list[str]]:
        write_record(self.tmp / "logs" / "part1.log", "part1", files)
        return backend_full.judge(code, failures.read(self.tmp / "report" / "part1"))

    def test_invalid_fail_names_make_a_part_incomplete(self) -> None:
        for name in ("unit", "a.test.ts", "src/a.ts", "src/a.test.json", "unit src/a.ts", "|unit| src/a.ts",
                     "src/path with/spaces.test.ts"):
            with self.subTest(name=name):
                self.assertEqual(self.judged(1, [name]), (False, []))
                self.assertEqual(self.judged(1, [name, "src/a.test.ts"]), (False, []))
                self.assertFalse(self.judged(0, [name])[0])

    def test_invalid_speed_failure_keeps_the_check_red_without_a_repeat(self) -> None:
        self.box.fail_line = " FAIL   src/{} > suite > case\n"
        self.box.fail_once = {"social/scrub.perf.ts"}
        self.assert_red_without_flaky_line(self.run_suite())
        self.assertFalse(any(" repeat" in command for command in self.box.commands))

    def test_valid_test_file_suffixes_can_be_repeated(self) -> None:
        for kind in ("test", "spec"):
            for extension in ("ts", "tsx", "mts", "js"):
                name = f"src/jobs/a.{kind}.{extension}"
                with self.subTest(name=name):
                    self.assertEqual(self.judged(1, [name]), (True, [name]))

    def test_retry_paths_travel_as_arguments_never_inside_a_command_line(self) -> None:
        """The file name of a repeat is its own argument; the shell text is fixed."""
        self.box.fail_once = {"jobs/a.test.ts"}
        self.run_suite()
        command, arguments = next(call for call in self.box.calls if "repeat1" in call[1])
        self.assertEqual(arguments[-2:], ["--", "src/jobs/a.test.ts"])
        self.assertNotIn("a.test.ts", command)
        self.assertEqual(command, backend_full.PART_COMMAND)

    def test_a_retry_path_that_is_not_a_plain_file_name_is_not_run(self) -> None:
        """A FAIL line can carry anything the tests print: an odd name is red, never executed."""
        for name in ("$(touch${IFS}/tmp/pwned).test.ts", "--config=/tmp/evil.ts", "../../etc/passwd", "a;b.test.ts"):
            self.assertFalse(backend_full.safe_path(name), name)
        for name in ("src/jobs/a.test.ts", "src/app/[id]/(group)/page.test.tsx", "src/@scope/x_y-z.test.ts"):
            self.assertTrue(backend_full.safe_path(name), name)
        self.box.fail_once = {"$(touch${IFS}pwned).test.ts"}
        outcome = self.run_suite()
        self.assert_red_without_flaky_line(outcome)
        self.assertEqual([c for c in self.box.commands if " repeat" in c], [])

    def test_the_runner_command_line_keeps_arguments_apart(self) -> None:
        """What reaches the box: the user, one fixed shell text, then the arguments one by one."""
        argv = backend_full.build_argv(Path("/work/r/src"), 11, "bb-user", backend_full.PART_COMMAND,
                                       ["/work/r/src", "11", "repeat1", "--", "src/a b.test.ts"])
        self.assertEqual(argv[:3], ["bash", "/opt/buildbox/as-build.sh", "bb-user"])
        self.assertTrue(argv[3].endswith(backend_full.PART_COMMAND))
        self.assertEqual(argv[4:], ["/work/r/src", "11", "repeat1", "--", "src/a b.test.ts"])
        wrapper = (ROOT / "box" / "as-build.sh").read_text()
        self.assertIn('"${@:3}"', wrapper)


class ShippedPlanTest(unittest.TestCase):
    """box/backend-full.json is an example for a Node + Prisma + vitest backend."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shipped = backend_full.load_plan(ROOT / "box" / "backend-full.json", self.tmp, self.tmp)

    def test_the_shipped_config_names_its_steps(self) -> None:
        """npm ci, lint, typecheck; ten parts; no speed tests, as a filter that matches no file is red."""
        self.assertEqual([name for name, _ in self.shipped.pre_steps],
                         ["npm ci", "lint", "typecheck"])
        self.assertEqual((self.shipped.parts, self.shipped.speed_tests), (10, ()))

    def test_shipped_plan_runs_build_after_speed_and_reports_failure(self) -> None:
        calls = []
        lines = []
        fake = FakeBox()

        def runner(command: str, arguments: list[str], log: Path) -> int:
            calls.append((command, list(arguments)))
            if command == "bash /opt/buildbox/build.sh":
                log.write_text("compilation failed\n")
                return 1
            return fake(command, arguments, log)

        outcome = backend_full.run_suite(self.shipped, runner, lines.append)
        self.assertEqual(outcome.exit_code, 1)
        self.assertEqual(calls[-1][0], "bash /opt/buildbox/build.sh")
        self.assertTrue(any("build" in line and "FAILED" in line for line in lines))
        self.assertTrue(any("build" in line and "rc=" in line for line in lines))

    def test_build_unavailable_is_not_green(self) -> None:
        fake = FakeBox()
        lines = []

        def runner(command: str, arguments: list[str], log: Path) -> int:
            if command == "bash /opt/buildbox/build.sh":
                log.write_text("font download unavailable\n")
                return 80
            return fake(command, arguments, log)

        outcome = backend_full.run_suite(self.shipped, runner, lines.append)
        self.assertEqual(outcome.exit_code, 80)
        self.assertTrue(any("build" in line and "unavailable" in line for line in lines))
        self.assertFalse(any(line.startswith("BUILDBOX-FLAKY") for line in lines))

    def test_ambiguous_build_exit_or_launch_failure_is_red(self) -> None:
        for failure in (79, 124, 125, OSError("cannot launch build")):
            with self.subTest(failure=failure):
                fake = FakeBox()
                lines = []

                def runner(command: str, arguments: list[str], log: Path) -> int:
                    if command == "bash /opt/buildbox/build.sh":
                        if isinstance(failure, OSError):
                            raise failure
                        return failure
                    return fake(command, arguments, log)

                outcome = backend_full.run_suite(self.shipped, runner, lines.append)
                self.assertEqual(outcome.exit_code, 1)
                self.assertTrue(any("build FAILED" in line for line in lines))

    def test_no_step_is_a_placeholder(self) -> None:
        """Every step is filled in, so the check no longer answers «not configured»."""
        raw = (ROOT / "box" / "backend-full.json").read_text()
        self.assertNotIn("PLACEHOLDER", raw)
        json.loads(raw)

    def test_lint_and_typecheck_are_npm_scripts(self) -> None:
        """Both run scripts of package.json; the type check gets 6 GB."""
        steps = dict(self.shipped.pre_steps)
        self.assertEqual(steps["lint"], "npm run lint")
        self.assertEqual(steps["typecheck"], "NODE_OPTIONS=--max-old-space-size=6144 npm run typecheck")

    def test_each_part_runs_the_suite_on_its_own_database_and_redis(self) -> None:
        """part.sh: own Postgres port and Redis port per slot, a fresh
        database filled by `prepare_command`, then `npm test`."""
        script = (ROOT / "box" / "part.sh").read_text()
        for needle in ("pg=$((5440 + slot))", "redis=$((6400 + slot))", "DROP DATABASE IF EXISTS shard WITH (FORCE)",
                       "prepare_command", "export DATABASE_URL=$A/shard",
                       'npm test -- "$@"', "DOTENV_CONFIG_PATH=/dev/null", "redis://127.0.0.1:$redis/15",
                       "AUTH_SECRET=test-fake-not-a-real-auth-secret"):
            self.assertIn(needle, script, needle)


if __name__ == "__main__":
    unittest.main()
