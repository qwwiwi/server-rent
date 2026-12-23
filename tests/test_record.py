"""The verdict of a check comes from the record our reporter writes, not from what was printed.

These tests run the real vitest and Playwright on tiny fixture projects. The packages are taken
from installed checkouts (BUILDBOX_RUNNERS lists their node_modules, colon separated) and only
linked into a temporary project, so nothing is written there. Without them the tests are skipped.
Every runner gets one worker, and runs in a process group of its own that is killed afterwards:
a killed runner must not leave workers behind that eat the memory of the host.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT

import backend_full
from test_stop import STOPPED, kill_group, run_frontend_check

BOX = ROOT / "box"
RUNNERS = [Path(p) for p in os.environ.get("BUILDBOX_RUNNERS", "").split(":")
           if p and (Path(p) / "vitest" / "vitest.mjs").is_file()]
PLAYWRIGHT = [p for p in RUNNERS if (p / "@playwright" / "test" / "cli.js").is_file()]
IMPORT = "import { test, expect } from 'vitest';\n"


def failing(count: int) -> str:
    """A vitest file with `count` failing tests."""
    return IMPORT + f"for (let i = 0; i < {count}; i++) test(`f${{i}}`, () => expect(1).toBe(2));\n"


PASSING = IMPORT + "test('ok', () => {});\n"
PRINTS = IMPORT + ("test('prints', () => { console.log('      Tests  15 failed (15)');\n"
                   "  process.stdout.write('\\n      Tests  15 failed (15)\\n  15 failed\\n'"
                   " + '==> box: stopped after 15 failures\\n'); });\n")
# Fails the first time it runs, passes the second.
ONCE = IMPORT + ("import fs from 'node:fs';\n"
                 "test('once', () => { const seen = fs.existsSync('seen'); fs.writeFileSync('seen', '');\n"
                 "  expect(seen).toBe(true); });\n")


def project(root: Path, modules: Path, files: dict[str, str], config: str = "") -> Path:
    """A throwaway project with links to the installed runner."""
    (root / "node_modules" / ".bin").mkdir(parents=True)
    (root / "node_modules" / "@playwright").mkdir()
    for name, script in (("vitest", "vitest/vitest.mjs"), ("playwright", "@playwright/test/cli.js")):
        package = Path(script).parent
        if (modules / script).is_file():
            (root / "node_modules" / package).symlink_to(modules / package)
            (root / "node_modules" / ".bin" / name).symlink_to(Path("..") / script)
    (root / "package.json").write_text('{"type": "module"}\n')
    (root / "vitest.config.mjs").write_text(
        "export default { test: { include: ['**/*.test.js'], exclude: ['node_modules/**'], "
        f"fileParallelism: false, maxWorkers: 1, minWorkers: 1, {config} }} }};\n")
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


@unittest.skipUnless(RUNNERS and shutil.which("node"), "no installed vitest to run")
class VitestCheckTest(unittest.TestCase):
    """box/check-frontend-full.sh around the real vitest, whatever the script does with its exit."""

    def check(self, modules: Path, files: dict[str, str], command: str = "vitest run --maxWorkers=1 || true",
              config: str = "") -> subprocess.CompletedProcess[str]:
        def prepare(src: Path) -> None:
            project(src, modules, files, config)

        return run_frontend_check(self, f"node_modules/.bin/{command}\n", prepare)

    def assert_red(self, done: subprocess.CompletedProcess[str], stopped: bool) -> None:
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(STOPPED in done.stdout.splitlines(), stopped, done.stdout + done.stderr)

    def test_fifteen_failures_swallowed_by_the_script_are_red(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                skipped = {"a.test.js": failing(15), "b.test.js": IMPORT + "test.skip('s', () => {});\n"}
                self.assert_red(self.check(modules, skipped), stopped=True)

    def test_fewer_failures_swallowed_by_the_script_are_red_too(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                self.assert_red(self.check(modules, {"a.test.js": failing(1)}), stopped=False)

    def test_a_bail_of_the_repository_is_red(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                done = self.check(modules, {"a.test.js": failing(1), "b.test.js": PASSING},
                                  command="vitest run --maxWorkers=1 --bail=1 || true")
                self.assert_red(done, stopped=False)
                self.assertIn("cut short", done.stdout)

    def test_a_run_killed_before_its_end_is_red(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                hang = IMPORT + "test('h', () => new Promise((r) => setTimeout(r, 30000)), 40000);\n"
                done = self.check(modules, {"a.test.js": hang}, command="vitest run --maxWorkers=1 --pool=threads & sleep 3; kill -9 $!")
                self.assert_red(done, stopped=False)
                self.assertIn("did not finish", done.stdout)

    def test_a_green_suite_that_prints_report_lines_stays_green(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                done = self.check(modules, {"a.test.js": PRINTS}, command="vitest run --maxWorkers=1")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("Tests  1 passed", done.stdout)

    def test_files_with_nothing_but_skipped_tests_stay_green(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                files = {"a.test.js": IMPORT + "test.skip('s', () => {});\n",
                         "b.test.js": IMPORT + "import { describe } from 'vitest';\n"
                                               "describe.skip('d', () => { test('s', () => {}); });\n",
                         "c.test.js": IMPORT + "test.todo('later');\n", "d.test.js": PASSING}
                done = self.check(modules, files, command="vitest run --maxWorkers=1")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_tests_that_pass_on_a_retry_are_not_counted_as_failed(self) -> None:
        retried = IMPORT + ("for (let i = 0; i < 16; i++) { let n = 0;\n"
                            "  test(`r${i}`, { retry: 1 }, () => expect(n++).toBe(1)); }\n")
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                done = self.check(modules, {"a.test.js": retried}, command="vitest run --maxWorkers=1")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertNotIn(STOPPED, done.stdout)

    def test_a_run_allowed_to_find_no_tests_stays_green(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                done = self.check(modules, {}, command="vitest run --maxWorkers=1 --passWithNoTests")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_run_that_finds_no_tests_is_red_even_when_swallowed(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                self.assert_red(self.check(modules, {}), stopped=False)

    def test_a_vitest_started_by_a_test_is_not_part_of_the_record(self) -> None:
        nested = IMPORT + ("import { spawnSync } from 'node:child_process';\n"
                           "test('tool', () => { expect(spawnSync('node_modules/.bin/vitest',\n"
                           "  ['run', '--maxWorkers=1', '--root', 'inner', '--config', 'inner/c.mjs']).status).toBe(1); }, 30000);\n")
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                files = {"a.test.js": nested, "inner/c.mjs": "export default { test: { include: ['x.spec.js'], maxWorkers: 1, minWorkers: 1 } };\n",
                         "inner/x.spec.js": failing(15)}
                done = self.check(modules, files, command="vitest run --maxWorkers=1")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


@unittest.skipUnless(PLAYWRIGHT and shutil.which("node"), "no installed Playwright to run")
class PlaywrightCheckTest(unittest.TestCase):
    """The same with the real Playwright; the fixture tests open no browser."""

    def check(self, modules: Path, spec: str, config: str = "", command: str = "playwright test || true",
              more: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        def prepare(src: Path) -> None:
            project(src, modules, {
                "playwright.config.js": f"export default {{ testDir: 'e2e', reporter: 'list', workers: 1, {config} }};\n",
                "e2e/a.spec.js": "import { test, expect } from '@playwright/test';\n" + spec, **(more or {})})

        return run_frontend_check(self, f"node_modules/.bin/{command}\n", prepare)

    FAILS = "for (let i = 0; i < 20; i++) test(`f${i}`, () => expect(1).toBe(2));\n"

    def test_stopping_after_fifteen_failures_is_red_even_when_swallowed(self) -> None:
        for modules in PLAYWRIGHT:
            with self.subTest(runner=modules):
                done = self.check(modules, self.FAILS)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(STOPPED, done.stdout.splitlines())

    def test_a_limit_of_the_repository_is_red(self) -> None:
        for modules in PLAYWRIGHT:
            with self.subTest(runner=modules):
                done = self.check(modules, self.FAILS, command="playwright test -x || true")
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("cut short", done.stdout)

    def test_a_file_of_skipped_tests_and_a_retry_stay_green(self) -> None:
        for modules in PLAYWRIGHT:
            with self.subTest(runner=modules):
                spec = ("for (let i = 0; i < 16; i++) test(`r${i}`, ({}, info) => expect(info.retry).toBe(1));\n")
                skipped = {"e2e/b.spec.js": "import { test } from '@playwright/test';\n"
                                            "test.skip('s', () => {});\ntest.describe.skip('d', () => "
                                            "{ test('x', () => {}); });\ntest.fixme('f', () => {});\n"}
                done = self.check(modules, spec, config="retries: 1", command="playwright test", more=skipped)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_green_run_that_prints_report_lines_stays_green(self) -> None:
        for modules in PLAYWRIGHT:
            with self.subTest(runner=modules):
                spec = ("test('p', () => { process.stdout.write('  15 failed\\nTesting stopped early after 15 "
                        "maximum allowed failures.\\n'); });\ntest.skip('s', () => {});\n")
                done = self.check(modules, spec, command="playwright test")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class BackendScriptsTest(unittest.TestCase):
    """box/part.sh, run with stand-ins for the database tools and npm: the test
    command gets the preload and the record folder that backend_full.py reads."""

    def started_with(self, script: str, *args: str) -> tuple[Path, str]:
        """Run one script in a tree; the folder of the run and what the test command saw."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (tmp / "src").mkdir()
        (tmp / "bin").mkdir()
        shows = ('#!/bin/sh\necho "report=$BUILDBOX_REPORT_DIR"\n'
                 'echo "options=$NODE_OPTIONS nobail=$BUILDBOX_NO_BAIL"\n')
        for name, body in (("npm", shows), ("npx", f'#!/bin/sh\necho "$*" >> {tmp}/prepared\n'),
                           ("psql", "#!/bin/sh\n"), ("redis-cli", "#!/bin/sh\n")):
            (tmp / "bin" / name).write_text(body)
            (tmp / "bin" / name).chmod(0o755)
        done = subprocess.run(["bash", str(BOX / script), *[a.format(tree=tmp / "src") for a in args]],
                              cwd=tmp / "src", capture_output=True, text=True, timeout=20,
                              env={"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp)})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return tmp, done.stdout

    def assert_record(self, tmp: Path, out: str, name: str, no_bail: str) -> None:
        report = Path(out.split("report=")[1].splitlines()[0])
        self.assertEqual(report.resolve(), tmp / "report" / name, out)
        self.assertTrue(report.is_dir())
        self.assertIn(f"options=--require /opt/buildbox/max-failures.cjs nobail={no_bail}\n", out)
        self.assertEqual((tmp / "prepared").read_text().splitlines(), ["prisma migrate deploy", "prisma db seed"])

    def test_a_part_of_the_suite_is_recorded_without_a_bail(self) -> None:
        tmp, out = self.started_with("part.sh", "{tree}", "11", "part3", "--", "--shard=3/10")
        self.assert_record(tmp, out, "part3", no_bail="1")


@unittest.skipUnless(RUNNERS and shutil.which("node"), "no installed vitest to run")
class BackendVitestTest(unittest.TestCase):
    """The backend check with parts run by the real vitest, as part.sh starts them."""

    def run_suite(self, modules: Path, files: dict[str, str], parts: int = 1, config: str = "",
                  options: tuple[str, ...] = ()) -> tuple[backend_full.Outcome, list[str], list[str]]:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tree = project(tmp / "src", modules, files, config)
        stop = threading.Event()
        labels: list[str] = []

        def runner(command: str, arguments: list[str], log: Path) -> int:
            label = arguments[2]
            labels.append(label)
            report = tmp / "report" / label
            report.mkdir(parents=True, exist_ok=True)
            env = {**os.environ, "NODE_OPTIONS": f"--require {BOX / 'max-failures.cjs'}",
                   "BUILDBOX_REPORT_DIR": str(report), "BUILDBOX_NO_BAIL": "1"}
            with log.open("wb") as out:
                process = subprocess.Popen(["node_modules/.bin/vitest", "run", "--maxWorkers=1", *options, *arguments[4:]],
                                           cwd=tree, env=env, stdout=out, stderr=subprocess.STDOUT,
                                           start_new_session=True)
                try:
                    while process.poll() is None:
                        if stop.wait(0.1):
                            os.killpg(process.pid, signal.SIGKILL)  # as as_build does on the box
                            break
                    return process.wait(timeout=60)
                finally:
                    kill_group(process.pid)

        plan = backend_full.Plan(tree=tree, logs=tmp / "logs", parts=parts, first_slot=11,
                                 pre_steps=(), speed_tests=())
        lines: list[str] = []
        with patch.object(backend_full, "WATCH_SECONDS", 0.05):
            return backend_full.run_suite(plan, runner, lines.append, stop=stop), lines, labels

    def test_a_bailed_part_is_red_and_nothing_of_it_is_repeated(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                files = {"t/a.test.js": ONCE, "t/b.test.js": ONCE.replace("'seen'", "'seen2'")}
                outcome, lines, labels = self.run_suite(modules, files, config="bail: 1")
                self.assertEqual(outcome.exit_code, 1, lines)
                self.assertEqual(labels, ["part1"])
                self.assertFalse([line for line in lines if line.startswith("BUILDBOX-FLAKY")])

    def test_a_printed_total_does_not_stop_a_running_part(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                slow = IMPORT + "test('slow', () => new Promise((r) => setTimeout(r, 1500)), 10000);\n"
                outcome, lines, _ = self.run_suite(modules, {"t/a.test.js": PRINTS, "t/b.test.js": slow})
                self.assertEqual(outcome.exit_code, 0, lines)
                self.assertNotIn(STOPPED, lines)

    def test_fifteen_failures_over_two_real_parts_stop_the_check(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                files = {"t/a.test.js": failing(8), "t/b.test.js": failing(8)}
                outcome, lines, labels = self.run_suite(modules, files, parts=2)
                self.assertEqual(outcome.exit_code, 1, lines)
                self.assertIn(STOPPED, lines)
                self.assertEqual(sorted(labels), ["part1", "part2"])

    def test_a_part_is_stopped_while_it_still_runs(self) -> None:
        hang = "test('h', () => new Promise((r) => setTimeout(r, 40000)), 60000);\n"
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                started = time.monotonic()
                outcome, lines, _ = self.run_suite(modules, {"t/a.test.js": failing(15) + hang})
                self.assertLess(time.monotonic() - started, 30)
                self.assertEqual(outcome.exit_code, 1, lines)
                self.assertIn(STOPPED, lines)

    def test_shards_of_one_project_of_several_are_complete(self) -> None:
        """The backend runs one vitest project in shards: the files of the other project and of
        the other shards must not count as left unrun."""
        modern = [p for p in RUNNERS if not (p / "vitest" / "package.json").read_text().count('"version": "2.')]
        config = ("projects: [{ test: { name: 'unit', include: ['t/**/*.test.js'], maxWorkers: 1 } },"
                  " { test: { name: 'other', include: ['o/**/*.test.js'], maxWorkers: 1 } }]")
        for modules in modern:
            with self.subTest(runner=modules):
                files = {f"t/{n}.test.js": PASSING for n in "abcde"} | {"o/x.test.js": failing(1)}
                outcome, lines, labels = self.run_suite(modules, files, parts=2, config=config,
                                                        options=("--project", "unit"))
                self.assertEqual((outcome.exit_code, sorted(labels)), (0, ["part1", "part2"]), lines)

    def test_a_file_green_on_its_repeat_is_still_flaky(self) -> None:
        for modules in RUNNERS:
            with self.subTest(runner=modules):
                files = {"t/a.test.js": ONCE, "t/b.test.js": PASSING}
                outcome, lines, _ = self.run_suite(modules, files, parts=2)
                self.assertEqual((outcome.exit_code, outcome.flaky), (0, ["t/a.test.js"]), lines)


if __name__ == "__main__":
    unittest.main()
