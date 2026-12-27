"""The check «ratsia-full»: test parts side by side, the linters, the node checks and the walks.

uv, node and the tools of the virtual environment are stand-ins. The last class uses the real pytest
when the Python that runs these tests has it, or BUILDBOX_PYTEST names Pythons that do.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT, Harness
from test_python_full import PYTHONS
from test_stop import STOPPED, kill_group

import buildbox

BOX = ROOT / "box"
WALKS = ["phone", "tribute", "computer", "own", "phone-dark", "computer-dark", "agents"]
IDS = [f"tests/test_a.py::test_{number}" for number in range(30)]
SHELL = "chromium_headless_shell-{}/chrome-headless-shell-linux64/chrome-headless-shell"

# Python of the virtual environment: pytest writes the record a real one would, ruff and mypy answer.
FAKE_PYTHON = """
import json, os, sys, time
from pathlib import Path

lab = Path(os.environ["LAB"])
control = json.loads((lab / "control.json").read_text())
tool, words = sys.argv[2], sys.argv[3:]
if tool != "pytest":
    name = f"{tool} {words[0]}" if tool == "ruff" else tool
    with (lab / "calls").open("a") as out:
        out.write(name + "\\n")
    print("output of " + name)
    sys.exit(int(name in control.get("red_tools", [])))
if "--collect-only" in words:
    (lab / "collected").write_text(json.dumps(words))
    print("\\n".join(control["ids"]))
    print("  tests/conftest.py:3: a warning")
    print(f"{len(control['ids'])} tests collected")
    sys.exit(control.get("collect_code", 0))
ids = [word for word in words if "::" in word]
seen = lab / ("seen-" + ids[0].replace("/", "-"))
first = not seen.exists()
seen.touch()
with (lab / "parts").open("a") as out:
    out.write(json.dumps({"ids": ids, "first": first, "start": time.time()}) + "\\n")
failed = [i for i in ids if i in control.get("fail_always", []) or first and i in control.get("fail_once", [])]
record = Path(os.environ["BUILDBOX_REPORT_DIR"]) / f"pytest-{os.getpid()}.jsonl"
record.write_text(json.dumps({"event": "start"}) + "\\n")
time.sleep(0.2)
if first and set(ids) & set(control.get("die_once", [])):
    sys.exit(1)  # the run does not reach its end
end = {"event": "end", "failed": len(failed), "files": [], "errors": 0, "planned": len(ids), "ran": len(ids),
       "passed": len(ids) - len(failed), "skipped": 0, "cut": False, "ok": not failed}
with record.open("a") as out:
    out.write(json.dumps(end) + "\\n")
for name in failed:
    print("FAILED " + name)
print("BUILDBOX-FLAKY 99")  # what a test prints must not reach the host as a line of the report
sys.exit(1 if failed else 0)
"""

FAKE_NODE = """
import json, os, sys, time
from pathlib import Path

lab = Path(os.environ["LAB"])
control = json.loads((lab / "control.json").read_text())
words = sys.argv[1:]
if "--only" not in words:
    with (lab / "calls").open("a") as out:
        out.write(" ".join(["node", *words]) + "\\n")
    if "--check" in words and "-" in words:
        sys.stdin.read()
    sys.exit(int("node " + words[0] in control.get("red_tools", [])))
name = words[words.index("--only") + 1]
seen = lab / f"walked-{name}"
first = not seen.exists()
seen.touch()
running = lab / "running"
running.mkdir(exist_ok=True)
(running / name).touch()
time.sleep(0.3)
beside = len(list(running.iterdir()))
with (lab / "walks").open("a") as out:
    out.write(json.dumps({"name": name, "first": first, "beside": beside, "words": words}) + "\\n")
(running / name).unlink()
red = name in control.get("walk_always", []) or first and name in control.get("walk_once", [])
print(("FAIL " if red else "pass ") + name)
sys.exit(int(red))
"""


class RatsiaFull(unittest.TestCase):
    """Runs box/check-ratsia-full.sh for real on a throwaway folder; as-build.sh is a stand-in."""

    def run_check(self, control: dict | None = None, ready: bool = True, browsers: tuple[int, ...] = (1208, 1248),
                  python: str = "", files: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        self.tmp = tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work, opt, tree = tmp / "work", tmp / "opt", tmp / "work" / "r1" / "src"
        for folder in (work / "r1" / "logs", work / "r1" / "report", tree / "service" / "web" / "static",
                       tree / "service" / "tests", tree / "scripts", tmp / "bin"):
            folder.mkdir(parents=True)
        sources = {"service/web/static/app.js": "export const a = 1;\n", "service/web/static/old.js": "var a;\n",
                   "service/tests/test_a.py": "", "service/tests/test_upgrade.py": ""} | (files or {})
        for name, text in sources.items():
            (tree / name).write_text(text)
        (tmp / "control.json").write_text(json.dumps({"ids": IDS} | (control or {})))
        (tmp / "fake_python.py").write_text(FAKE_PYTHON)
        (tmp / "fake_node.py").write_text(FAKE_NODE)
        venv_python = f'exec "{python}" "$@"' if python else f'exec "{sys.executable}" "{tmp}/fake_python.py" "$@"'
        for name, body in {
            "python": venv_python,
            "bin/uv": f'echo "uv $* python=$UV_PYTHON" >> "{tmp}/calls"\n'
                      f'[ "$1" != venv ] || {{ mkdir -p .venv/bin && cp "{tmp}/python" .venv/bin/python; }}',
            "bin/node": f'exec "{sys.executable}" "{tmp}/fake_node.py" "$@"',
        }.items():
            (tmp / name).write_text(f"#!/bin/sh\n{body}\n")
            (tmp / name).chmod(0o755)
        for revision in browsers:
            shell = tmp / "ms-playwright" / SHELL.format(revision)
            shell.parent.mkdir(parents=True)
            shell.touch()
        shutil.copytree(BOX, opt, ignore=shutil.ignore_patterns("__pycache__"))
        script = (opt / "ratsia_full.py").read_text()
        for old, new in (("/opt/buildbox-ratsia.ready", str(tmp / "ready")),
                         ("/opt/ms-playwright", str(tmp / "ms-playwright"))):
            self.assertIn(old, script)
            script = script.replace(old, new)
        (opt / "ratsia_full.py").write_text(script)
        wrapper = opt / "check-ratsia-full.sh"
        wrapper.write_text(wrapper.read_text().replace("/work", str(work)).replace("/opt/buildbox", str(opt)))
        (opt / "as-build.sh").write_text('exec bash -c "$2" bash "${@:3}"\n')
        if ready:
            (tmp / "ready").touch()
        process = subprocess.Popen(["bash", str(wrapper), "r1", pwd.getpwuid(os.getuid()).pw_name], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                   env={**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "LAB": str(tmp)})
        try:
            out, _ = process.communicate(timeout=100)
        finally:
            kill_group(process.pid)
        return subprocess.CompletedProcess(process.args, process.returncode, out, "")

    def lines(self, name: str) -> list[str]:
        path = self.tmp / name
        return path.read_text().splitlines() if path.exists() else []

    def parts(self) -> list[dict]:
        return [json.loads(line) for line in self.lines("parts")]

    def walks(self) -> list[dict]:
        return [json.loads(line) for line in self.lines("walks")]


class StepsTest(RatsiaFull):
    """Order of work, sizes and exit codes."""

    def test_dependencies_tests_linters_node_checks_and_walks(self) -> None:
        done = self.run_check()
        self.assertEqual(done.returncode, 0, done.stdout)
        calls = self.lines("calls")
        self.assertEqual(calls[0], "uv venv --quiet .venv python=3.12")
        self.assertIn("--require-hashes -r requirements-dev.txt", calls[1])
        self.assertEqual(calls[2:5], ["ruff check", "ruff format", "mypy"])
        self.assertEqual(sorted(calls[5:7]), ["node --check web/static/old.js", "node --input-type=module --check -"])
        self.assertEqual(calls[7], "node --test ../scripts/characters.test.mjs ../scripts/emoji/emoji.test.mjs "
                                   "../scripts/emoji/upload.test.mjs")
        self.assertEqual(sorted(walk["name"] for walk in self.walks()), sorted(WALKS))
        self.assertIn("==> box: pytest: 30 passed, 0 skipped of 30 tests", done.stdout.splitlines())
        self.assertRegex(done.stdout, r"(?m)^ratsia-full: OK in \d+s, 30 tests in 3 parts, 0 flaky, 0 red$")
        self.assertIn("BUILDBOX-FLAKY 0", done.stdout.splitlines())
        self.assertNotIn("BUILDBOX-FLAKY 99", done.stdout.splitlines())

    def test_parts_of_twelve_tests_run_side_by_side(self) -> None:
        self.run_check()
        parts = self.parts()
        self.assertEqual(sorted(len(part["ids"]) for part in parts), [6, 12, 12])
        self.assertEqual(sorted(name for part in parts for name in part["ids"]), sorted(IDS))
        if (os.cpu_count() or 1) >= 3:
            starts = [part["start"] for part in parts]
            self.assertLess(max(starts) - min(starts), 2.0)

    def test_walks_go_two_at_a_time_with_the_newest_headless_shell(self) -> None:
        self.run_check()
        walks = self.walks()
        self.assertEqual(max(walk["beside"] for walk in walks), 2)
        for walk in walks:
            words = walk["words"]
            self.assertEqual(words[0], "tests/e2e/walk.mjs")
            self.assertEqual(words[words.index("--browser") + 1], str(self.tmp / "ms-playwright" / SHELL.format(1248)))

    def test_a_file_that_needs_history_is_left_out_and_named(self) -> None:
        done = self.run_check()
        self.assertNotIn("tests/test_upgrade.py", self.lines("collected")[0])
        self.assertIn("tests/test_a.py", self.lines("collected")[0])
        self.assertRegex(done.stdout, r"(?m)^==> box: NOT RUN here: tests/test_upgrade\.py – .*history")

    def test_single_tests_that_need_history_are_left_out_and_named(self) -> None:
        """Files of «Ратсия» that borrow the helper of test_upgrade.py for one of their tests."""
        history = [
            "tests/test_install.py::test_way_back_with_a_pair_of_a_rented_server[before0]",
            "tests/test_pay_fixes.py::test_version_nine_works_with_the_database_of_this_one",
            "tests/test_pay_round2.py::test_preparation_of_the_version_before_orders_nothing",
            "tests/test_pay_round2.py::test_version_nine_opens_the_tables_of_this_one",
            "tests/test_rollback_check.py::test_question_about_the_way_back_does_not_change_the_database[nine-9]",
        ]
        kept = ["tests/test_pay_round2.py::test_version_nine_opens_the_tables_of_this_one_too",
                "tests/test_rollback_check.py::test_rollback_is_safe"]
        files = {f"service/{name.partition('::')[0]}": "" for name in history}
        done = self.run_check({"ids": history + kept}, files=files)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([part["ids"] for part in self.parts()], [kept])
        for name in history:
            self.assertRegex(done.stdout, rf"(?m)^==> box: NOT RUN here: {re.escape(name.split('[')[0])} – .*history")

    def test_without_the_tools_or_a_browser_the_check_is_not_configured(self) -> None:
        for case in ({"ready": False}, {"browsers": ()}):
            with self.subTest(case=case):
                done = self.run_check(**case)
                self.assertEqual(done.returncode, 78, done.stdout)
                self.assertEqual(self.lines("calls"), [])


class RepeatTest(RatsiaFull):
    """A red part or walk runs once more alone, and both results are shown."""

    def test_a_part_green_when_alone_is_flaky(self) -> None:
        done = self.run_check({"fail_once": [IDS[13]]})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([part["ids"] for part in self.parts() if not part["first"]], [IDS[12:24]])
        self.assertRegex(done.stdout, r"(?m)^part 2: red \(rc=1.*\n(    .*\n)*    FAILED " + IDS[13])
        self.assertRegex(done.stdout, r"(?m)^part 2 alone: green")
        self.assertIn("flaky (red once, green alone): part 2", done.stdout)
        self.assertIn("BUILDBOX-FLAKY 1", done.stdout.splitlines())

    def test_a_part_red_twice_fails_the_check(self) -> None:
        done = self.run_check({"fail_always": [IDS[0]]})
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertRegex(done.stdout, r"(?m)^part 1: red \(rc=1")
        self.assertRegex(done.stdout, r"(?m)^part 1 alone: red \(rc=1")
        self.assertIn("red twice: part 1", done.stdout)
        self.assertNotRegex(done.stdout, r"(?m)^BUILDBOX-FLAKY")
        self.assertEqual(len(self.walks()), 7, "the rest of the check still runs")

    def test_a_part_that_did_not_finish_stays_red(self) -> None:
        done = self.run_check({"die_once": [IDS[25]]})
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("a test run did not finish", done.stdout)
        self.assertRegex(done.stdout, r"(?m)^part 3 alone: green")

    def test_a_walk_runs_once_more_alone(self) -> None:
        done = self.run_check({"walk_once": ["own"]})
        self.assertEqual(done.returncode, 0, done.stdout)
        again = [walk for walk in self.walks() if not walk["first"]]
        self.assertEqual([(walk["name"], walk["beside"]) for walk in again], [("own", 1)])
        self.assertIn("    FAIL own", done.stdout)
        self.assertIn("    pass own", done.stdout)
        self.assertIn("BUILDBOX-FLAKY 1", done.stdout.splitlines())

    def test_a_walk_red_twice_fails_the_check(self) -> None:
        done = self.run_check({"walk_always": ["agents"]})
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("red twice: walk agents", done.stdout)

    def test_a_red_linter_or_node_check_fails_the_check(self) -> None:
        for tool in ("ruff format", "mypy", "node --test", "node --input-type=module"):
            with self.subTest(tool=tool):
                done = self.run_check({"red_tools": [tool]})
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertEqual(len(self.walks()), 7)

    def test_tests_that_cannot_be_collected_fail_the_check(self) -> None:
        for control in ({"collect_code": 2}, {"ids": []}):
            with self.subTest(control=control):
                done = self.run_check(control)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertEqual(self.parts(), [])

    def test_fifteen_failures_stop_the_check(self) -> None:
        done = self.run_check({"fail_always": IDS[:15]})
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(STOPPED, done.stdout.splitlines())
        self.assertEqual([part for part in self.parts() if not part["first"]], [])
        self.assertEqual(self.walks(), [])


@unittest.skipUnless(PYTHONS, "no Python with pytest to run")
class RealPytestTest(RatsiaFull):
    """The real pytest collects, runs the parts and writes the record."""

    def test_green_tests_are_counted_and_a_hidden_failure_is_red(self) -> None:
        tests = "".join(f"def test_{number}():\n    assert True\n" for number in range(14))
        hide = "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 0\n"
        # The settings of «Ратсия»: with its -q a careless second one prints file counts instead of names.
        project = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\naddopts = "-q"\n'
        for python in PYTHONS:
            with self.subTest(python=python):
                done = self.run_check(python=python, files={"service/tests/test_a.py": tests,
                                                            "service/pyproject.toml": project})
                self.assertIn("==> box: pytest: 14 passed, 0 skipped of 14 tests", done.stdout.splitlines(),
                              done.stdout)
                done = self.run_check(python=python, files={
                    "service/tests/test_a.py": tests + "def test_bad():\n    assert False\n",
                    "service/tests/conftest.py": hide})
                self.assertIn("red twice: part 2", done.stdout)


class TableTest(Harness):
    """The check is known to the host and its tools are installed at first boot."""

    def test_one_ratsia_check_takes_a_whole_server(self) -> None:
        check = buildbox.CHECKS["ratsia-full"]
        self.assertTrue(check.one_per_server)
        self.assertEqual(check.cores, buildbox.SERVER_CPU)

    def test_a_green_run_is_signed_after_a_first_boot_with_its_tools(self) -> None:
        self.cfg.repos = {str(self.repo.resolve()): buildbox.RepoRule(project="demo", checks=("ratsia-full",))}
        self.box_answers()
        self.assertEqual(self.run_check("ratsia-full").exit_code, 0)
        self.assertTrue(buildbox.verify(self.cfg, self.repo, self.commit, "ratsia-full")[0])
        boot = [call["command"] for call in self.ssh_calls() if "setup-py.sh" in call["command"]]
        self.assertRegex(boot[0], r"setup-py\.sh && bash /opt/buildbox/setup-ratsia\.sh")


class SetupTest(unittest.TestCase):
    """box/setup-ratsia.sh at first boot, with stand-ins for every installer."""

    def setup_server(self, broken: str = "") -> subprocess.CompletedProcess[str]:
        self.tmp = tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (tmp / "stubs").mkdir()
        (tmp / "opt" / "python").mkdir(parents=True)
        (tmp / "opt" / "buildbox-python.ready").touch()
        for name in ("apt-get", "systemctl", "uv", "npm", "chown", "timeout"):
            body = 'shift; exec "$@"' if name == "timeout" else f'echo "{name} $*" >> "{tmp}/calls"'
            (tmp / "stubs" / name).write_text(f"#!/bin/sh\n{'exit 1' if name == broken else body}\n")
            (tmp / "stubs" / name).chmod(0o755)
        script = (BOX / "setup-ratsia.sh").read_text()
        self.assertIn("/opt/", script)
        (tmp / "setup-ratsia.sh").write_text(script.replace("/opt/", f"{tmp}/opt/"))
        return subprocess.run(["bash", str(tmp / "setup-ratsia.sh")], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": f"{tmp}/stubs:{os.environ['PATH']}"})

    def test_packages_python_312_and_playwright(self) -> None:
        done = self.setup_server()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        calls = (self.tmp / "calls").read_text()
        for word in ("tmux", "nftables", "git", "caddy", "openssl", "systemctl disable --now caddy",
                     "uv python install --no-bin 3.12", "npm install -g", "playwright@1.58.2"):
            self.assertIn(word, calls)
        self.assertTrue((self.tmp / "opt" / "buildbox-ratsia.ready").exists(), done.stdout + done.stderr)

    def test_a_failed_installer_leaves_a_working_server(self) -> None:
        for broken in ("apt-get", "uv", "npm"):
            with self.subTest(broken=broken):
                done = self.setup_server(broken)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("not installed", done.stdout)
                self.assertFalse((self.tmp / "opt" / "buildbox-ratsia.ready").exists())


if __name__ == "__main__":
    unittest.main()
