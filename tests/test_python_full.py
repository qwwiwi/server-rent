"""The check «python-full»: its steps, its database, and a verdict that comes from pytest's own record.

The real pytest is used when the Python that runs these tests has it, or BUILDBOX_PYTEST names
Pythons that do (colon separated). The real PostgreSQL is used when `initdb` is on PATH.
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT, Harness
from test_stop import STOPPED, kill_group

import buildbox

BOX = ROOT / "box"
PYTHONS = [p for p in os.environ.get("BUILDBOX_PYTEST", "").split(":") if p]
if not PYTHONS and importlib.util.find_spec("pytest"):
    PYTHONS = [sys.executable]
INITDB = shutil.which("initdb")
GREEN = {"event": "end", "failed": 0, "files": [], "errors": 0, "planned": 1, "ran": 1, "cut": False, "ok": True}


def writes_record(*events: dict, name: str = "pytest-1") -> str:
    """Shell line that leaves a record, as a test runner would."""
    lines = "".join(json.dumps(event) + "\\n" for event in ({"event": "start"}, *events))
    return f"printf '%b' '{lines}' > \"$BUILDBOX_REPORT_DIR/{name}.jsonl\"\n"


def make_stubs() -> Path:
    """Stand-ins shared by all tests: macOS takes a third of a second for the first start of every
    new program file. What differs between tests comes in the environment."""
    folder = tempfile.TemporaryDirectory()
    atexit.register(folder.cleanup)
    root = Path(folder.name).resolve()
    note = 'echo "{} $*" >> "$LAB/calls"\n'
    for name, body in {
        "bin/uv": 'echo "uv $* python=$UV_PYTHON" >> "$LAB/calls"\neval "$LAB_UV"\n',
        "bin/install": 'for last; do :; done\nmkdir -m 700 -p "$last"\n',
        "bin/chgrp": "exit 0\n",
        "pg/initdb": note.format("initdb") + 'mkdir -p "$LAB/work/r1/pg/data"\neval "$LAB_INITDB"\n',
        "pg/pg_ctl": note.format("pg_ctl"),
        "pg/createdb": note.format("createdb"),
    }.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text(f"#!/bin/sh\n{body}")
        (root / name).chmod(0o755)
    return root


class PythonFull(unittest.TestCase):
    """Runs box/check-python-full.sh for real on a throwaway folder; as-build.sh is a stand-in."""

    stubs: Path | None = None

    def run_check(self, check_sh: str, files: dict[str, str] | None = None, plan: dict[str, str] | None = None,
                  ready: bool = True, real_postgres: bool = False, uv: str = "", initdb: str = "",
                  ) -> subprocess.CompletedProcess[str]:
        # /tmp: the socket of a real PostgreSQL needs a short path.
        self.tmp = tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        PythonFull.stubs = stubs = PythonFull.stubs or make_stubs()
        work, opt, pg = tmp / "work", tmp / "opt", stubs / "pg"
        run = work / "r1"
        for folder in (run / "logs", run / "report", run / "src" / "scripts"):
            folder.mkdir(parents=True)
        for name, text in ({"scripts/check.sh": check_sh} | (files or {})).items():
            (run / "src" / name).parent.mkdir(parents=True, exist_ok=True)
            (run / "src" / name).write_text(text)
        shutil.copytree(BOX, opt, ignore=shutil.ignore_patterns("__pycache__"))
        if real_postgres:
            pg = Path(str(INITDB)).parent
        script = (opt / "python_full.py").read_text()
        for old, new in (("/usr/lib/postgresql/16/bin", str(pg)), ("/opt/buildbox-python.ready", str(tmp / "ready"))):
            self.assertIn(old, script)
            script = script.replace(old, new)
        (opt / "python_full.py").write_text(script)
        wrapper = opt / "check-python-full.sh"
        wrapper.write_text(wrapper.read_text().replace("/work", str(work)).replace("/opt/buildbox", str(opt)))
        (opt / "as-build.sh").write_text('echo "$2" >> "' + str(tmp) + '/commands"\nexec bash -c "$2"\n')
        if plan is not None:
            (opt / "python-full.json").write_text(json.dumps({"sync_command": "uv sync --locked", **plan}))
        if ready:
            (tmp / "ready").touch()
        process = subprocess.Popen(["bash", str(wrapper), "r1", pwd.getpwuid(os.getuid()).pw_name], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                   env={**os.environ, "PATH": f"{stubs / 'bin'}:{os.environ['PATH']}", "LAB": str(tmp),
                                        "LAB_UV": uv, "LAB_INITDB": initdb})
        try:
            out, _ = process.communicate(timeout=100)
        finally:
            kill_group(process.pid)
        return subprocess.CompletedProcess(process.args, process.returncode, out, "")

    def calls(self) -> list[str]:
        return (self.tmp / "calls").read_text().splitlines()


class StepsTest(PythonFull):
    """Order of work and exit codes, with stand-ins for uv, PostgreSQL and pytest."""

    def test_database_then_sync_then_the_check_of_the_repository(self) -> None:
        done = self.run_check(writes_record(GREEN) + f'echo "checked $TEST_DATABASE_URL"\n')
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([call.split()[0] for call in self.calls()], ["initdb", "pg_ctl", "createdb", "uv", "pg_ctl"])
        self.assertIn("uv sync --locked python=3.13", self.calls())
        self.assertRegex(done.stdout, r"checked postgresql://postgres:[0-9a-f]{32}@127\.0\.0\.1:\d{5}/test\n")

    def test_the_password_is_on_no_command_line(self) -> None:
        done = self.run_check(writes_record(GREEN) + 'echo "url $TEST_DATABASE_URL"\n')
        password = done.stdout.split("url postgresql://postgres:")[1].split("@")[0]
        self.assertNotIn(password, (self.tmp / "commands").read_text())
        self.assertNotIn(password, "\n".join(self.calls()))

    def test_the_exit_code_of_the_check_is_the_result(self) -> None:
        done = self.run_check(writes_record(GREEN) + "exit 3\n")
        self.assertEqual(done.returncode, 3, done.stdout)

    def test_a_swallowed_failure_is_red(self) -> None:
        done = self.run_check(writes_record({**GREEN, "failed": 1, "ok": False}) + "exit 0\n")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("tests failed", done.stdout)

    def test_fifteen_failures_are_reported_as_stopped(self) -> None:
        done = self.run_check(writes_record({**GREEN, "failed": 15, "ok": False, "cut": True}) + "exit 0\n")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(STOPPED, done.stdout.splitlines())

    def test_a_check_that_never_ran_pytest_is_red(self) -> None:
        for body in ("echo '15 passed'\n", writes_record(GREEN, name="vitest-1")):
            with self.subTest(body=body):
                done = self.run_check(body)
                self.assertEqual(done.returncode, 1, done.stdout)

    def test_the_counts_of_the_record_are_printed(self) -> None:
        """A suite that skipped itself is green; the line says how little ran."""
        done = self.run_check(writes_record({**GREEN, "planned": 5, "ran": 5, "passed": 1, "skipped": 4})
                              + writes_record({**GREEN, "planned": 2, "ran": 2, "passed": 2, "skipped": 0}, name="pytest-2"))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("==> box: pytest: 3 passed, 4 skipped of 7 tests", done.stdout.splitlines())

    def test_a_failed_sync_ends_the_check(self) -> None:
        done = self.run_check(writes_record(GREEN) + "echo checked\n", uv="exit 2\n")
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertNotIn("checked", done.stdout)

    def test_the_extra_command_runs_last_and_only_after_a_green_check(self) -> None:
        plan = {"extra_name": "screens", "extra_command": 'echo "shots of $TEST_DATABASE_URL"; exit 4'}
        done = self.run_check(writes_record(GREEN) + "echo checked\n", plan=plan)
        self.assertEqual(done.returncode, 4, done.stdout)
        self.assertLess(done.stdout.index("checked"), done.stdout.index("shots of postgresql://"))
        done = self.run_check(writes_record(GREEN) + "exit 1\n", plan=plan)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertNotIn("shots", done.stdout)

    def test_failures_the_extra_command_swallows_are_red(self) -> None:
        extra = (writes_record({**GREEN, "failed": 2, "ok": False}, name="pytest-2") + "exit 0").replace("\n", "; ")
        done = self.run_check(writes_record(GREEN), plan={"extra_command": extra})
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_no_tools_or_no_database_is_not_a_verdict(self) -> None:
        """78: the host answers 75. 125: interrupted. Neither is a red test."""
        done = self.run_check(writes_record(GREEN), ready=False)
        self.assertEqual(done.returncode, 78, done.stdout)
        done = self.run_check(writes_record(GREEN), initdb="exit 1")
        self.assertEqual(done.returncode, 125, done.stdout)

    def test_the_repository_cannot_borrow_the_codes_of_the_box(self) -> None:
        for code in (75, 78, 79, 80):
            done = self.run_check(writes_record(GREEN) + f"exit {code}\n")
            self.assertEqual(done.returncode, 1, done.stdout)

    def test_a_process_left_behind_does_not_hold_the_check(self) -> None:
        done = self.run_check(writes_record(GREEN) + "sleep 60 &\necho started\n")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("started", done.stdout)


class SetupTest(unittest.TestCase):
    """box/setup-py.sh at first boot, with stand-ins for the download and for uv itself."""

    def setup_server(self, curl: str = "", checksum: str = "exit 0") -> subprocess.CompletedProcess[str]:
        self.tmp = tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        name = "uv-x86_64-unknown-linux-gnu"
        for folder in (name, "stubs", "opt/python", "local"):
            (tmp / folder).mkdir(parents=True)
        for program in ("uv", "uvx"):
            (tmp / name / program).write_text(f'#!/bin/sh\necho "$UV_PYTHON_INSTALL_DIR $*" >> {tmp}/calls\n')
        subprocess.run(["tar", "-czf", "uv.tar.gz", name], cwd=tmp, check=True)
        for stub, body in {"curl": curl or f'while [ "$1" != -o ]; do shift; done; cp {tmp}/uv.tar.gz "$2"',
                           "sha256sum": checksum, "chown": "exit 0", "timeout": 'shift; exec "$@"'}.items():
            (tmp / "stubs" / stub).write_text(f"#!/bin/sh\n{body}\n")
            (tmp / "stubs" / stub).chmod(0o755)
        script = (BOX / "setup-py.sh").read_text()
        for old, new in (("/opt/", f"{tmp}/opt/"), ("/usr/local/bin", f"{tmp}/local"),
                         ("/usr/lib/postgresql/16/bin/initdb", "/bin/sh")):
            self.assertIn(old, script)
            script = script.replace(old, new)
        (tmp / "setup-py.sh").write_text(script)
        return subprocess.run(["bash", str(tmp / "setup-py.sh")], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": f"{tmp}/local:{tmp}/stubs:{os.environ['PATH']}"})

    def test_uv_and_one_python_for_all_runs(self) -> None:
        done = self.setup_server()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((self.tmp / "calls").read_text(), f"{self.tmp}/opt/python python install --no-bin 3.13\n")
        self.assertTrue((self.tmp / "opt" / "buildbox-python.ready").exists(), done.stdout + done.stderr)

    def test_a_failed_download_or_a_wrong_checksum_leaves_a_working_server(self) -> None:
        """The first boot goes on for the Node checks; only python-full is not configured."""
        self.assertIn("timeout 240 bash", (BOX / "setup-py.sh").read_text(), "one limit over all of it")
        for case in ({"curl": "exit 7"}, {"checksum": "exit 1"}):
            with self.subTest(case=case):
                done = self.setup_server(**case)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("not installed", done.stdout)
                self.assertFalse((self.tmp / "opt" / "buildbox-python.ready").exists())
                self.assertFalse((self.tmp / "calls").exists(), "nothing unchecked was started")


@unittest.skipUnless(INITDB and shutil.which("psql"), "no installed PostgreSQL to run")
class PostgresTest(PythonFull):
    """TEST_DATABASE_URL opens a real server that is gone when the check ends."""

    def test_the_url_opens_an_empty_database_and_nothing_else_does(self) -> None:
        done = self.run_check(writes_record(GREEN) + (
            'psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -Atq -c "create table t(a int)" -c "create database second" '
            '-c "select current_database(), current_setting(\'server_version_num\')::int >= 160000" || exit 5\n'
            'rest=${TEST_DATABASE_URL#*@}\n'
            'psql -w "postgresql://postgres:wrong@$rest" -c "select 1" && exit 6\n'
            'psql -w "postgresql://postgres@$rest" -c "select 1" && exit 7\n'
            'echo "port=${rest%/test}"\n'), real_postgres=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("test|t", done.stdout)
        self.assertFalse((self.tmp / "work/r1/pg/data/postmaster.pid").exists(), "PostgreSQL outlived the check")


@unittest.skipUnless(PYTHONS, "no installed pytest to run")
class PytestRecordTest(PythonFull):
    """The real pytest under the check, whatever the script does with its exit code."""

    ONE = "def test_ok():\n    pass\n"
    FAILS = "import pytest\n@pytest.mark.parametrize('n', range({}))\ndef test_no(n):\n    assert n < 0\n"

    def check(self, files: dict[str, str], command: str = "pytest -q -p no:cacheprovider || true",
              ) -> list[tuple[str, subprocess.CompletedProcess[str]]]:
        """The same check under every pytest there is."""
        return [(python, self.run_check(f"{python} -m {command}\n", files)) for python in PYTHONS]

    def assert_red(self, files: dict[str, str], why: str, **kwargs: str) -> None:
        for python, done in self.check(files, **kwargs):
            with self.subTest(python=python):
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn(why, done.stdout)

    def assert_green(self, files: dict[str, str], command: str = "pytest -q -p no:cacheprovider") -> None:
        for python, done in self.check(files, command):
            with self.subTest(python=python):
                self.assertEqual(done.returncode, 0, done.stdout)

    def test_a_green_suite_is_green(self) -> None:
        skips = "import pytest\n@pytest.mark.skip\ndef test_s(): pass\n@pytest.mark.xfail\ndef test_x(): assert 0\n"
        self.assert_green({"test_a.py": self.ONE, "test_b.py": skips,
                           "test_c.py": f"def test_p():\n    print('15 failed'); print('{STOPPED}')\n"})

    def test_a_swallowed_failure_is_red(self) -> None:
        self.assert_red({"test_a.py": self.FAILS.format(1), "test_b.py": self.ONE}, "tests failed")

    def test_the_run_stops_after_fifteen_failures(self) -> None:
        for _, done in self.check({"test_a.py": self.FAILS.format(40)}):
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn(STOPPED, done.stdout.splitlines())
            self.assertIn("15 failed", done.stdout)

    def test_a_conftest_that_clears_the_exit_status_hides_nothing(self) -> None:
        clears = "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n"
        self.assert_red({"conftest.py": clears, "test_a.py": self.FAILS.format(1)}, "tests failed",
                        command="pytest -q")

    def test_a_run_cut_short_is_red(self) -> None:
        self.assert_red({"test_a.py": self.FAILS.format(1), "test_b.py": self.ONE}, "cut short",
                        command="pytest -q -x || true")
        leaves = "import pytest\ndef test_leave():\n    pytest.exit('enough', returncode=0)\ndef test_later(): pass\n"
        self.assert_red({"test_a.py": leaves}, "cut short", command="pytest -q")

    def test_a_run_that_dies_is_red(self) -> None:
        self.assert_red({"test_a.py": "import os\ndef test_die():\n    os._exit(0)\n"}, "did not finish")

    def test_errors_before_the_first_test_are_red(self) -> None:
        for files, command in (({"test_a.py": "import nothing_like_this\n"}, "pytest -q || true"),
                               ({"conftest.py": "raise RuntimeError\n", "test_a.py": self.ONE}, "pytest -q || true"),
                               ({"test_a.py": self.ONE}, "pytest --no-such-option || true"),
                               ({}, "pytest -q || true")):
            with self.subTest(command=command, files=files):
                self.assert_red(files, "red", command=command)

    def test_a_failure_after_the_last_test_is_red(self) -> None:
        """Coverage gates and clean-up run when the session is over; pytest still fails then."""
        for hook in ("def pytest_sessionfinish(session):\n    pytest.exit('coverage too low', returncode=1)\n",
                     "def pytest_sessionfinish(session):\n    raise RuntimeError('gate')\n",
                     "def pytest_sessionfinish(session):\n    session.exitstatus = 1\n",
                     "def pytest_unconfigure(config):\n    raise RuntimeError('clean-up')\n"):
            with self.subTest(hook=hook):
                self.assert_red({"conftest.py": f"import pytest\n{hook}", "test_a.py": self.ONE}, "tests failed")

    def test_leaving_before_the_first_test_is_red(self) -> None:
        leaves = "import pytest\ndef pytest_collection(session):\n    pytest.exit('no database', returncode=0)\n"
        self.assert_red({"conftest.py": leaves, "test_a.py": self.ONE}, "cut short", command="pytest -q")

    def test_every_run_of_one_process_is_recorded(self) -> None:
        both = "import pytest\npytest.main(['-q', '{}'])\npytest.main(['-q', '{}'])\n"
        files = {"bad/test_a.py": self.FAILS.format(1), "good/test_b.py": self.ONE}
        for python in PYTHONS:
            for order in (("good", "bad"), ("bad", "good")):
                done = self.run_check(f"{python} run.py\n", {**files, "run.py": both.format(*order)})
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertEqual(len(list((self.tmp / "work/r1/report").iterdir())), 2)
            done = self.run_check(f"{python} run.py\n", {**files, "run.py": both.format("good", "good")})
            self.assertEqual(done.returncode, 0, done.stdout)

    def test_one_bad_run_of_two_is_red(self) -> None:
        for python in PYTHONS:
            done = self.run_check(f"{python} -m pytest -q a || true\n{python} -m pytest -q b\n",
                                  {"a/test_a.py": self.FAILS.format(1), "b/test_b.py": self.ONE})
            self.assertEqual(done.returncode, 1, done.stdout)

    def test_looking_is_not_running(self) -> None:
        """--collect-only leaves no record: neither a green one nor an unfinished one."""
        self.assert_red({"test_a.py": self.ONE}, "no test runner record", command="pytest --collect-only -q")
        for python in PYTHONS:
            done = self.run_check(f"{python} -m pytest --collect-only -q\n{python} -m pytest -q\n",
                                  {"test_a.py": self.ONE})
            self.assertEqual(done.returncode, 0, done.stdout)

    def test_setting_up_is_not_running(self) -> None:
        """--setup-only runs the fixtures and calls no test."""
        fixture = "import pytest\n@pytest.fixture\ndef f(): return 1\ndef test_no(f): assert f == 2\n"
        self.assert_red({"test_a.py": fixture}, "no test runner record", command="pytest --setup-only -q")
        for _, done in self.check({"test_a.py": self.ONE}, "pytest --setup-show -q"):
            self.assertEqual(done.returncode, 0, done.stdout)

    def test_passed_and_skipped_are_counted(self) -> None:
        """Skipped by a mark, in a fixture and in the test; an expected failure is neither."""
        mixed = ("import pytest\n@pytest.mark.skip\ndef test_a(): pass\ndef test_b(): pytest.skip('no')\n"
                 "@pytest.fixture\ndef f(): pytest.skip('no')\ndef test_c(f): pass\n"
                 "@pytest.mark.xfail\ndef test_x(): assert 0\ndef test_d(): pass\ndef test_e(): pass\n")
        all_skipped = "import pytest\npytestmark = pytest.mark.skip\ndef test_a(): pass\ndef test_b(): pass\n"
        for text, line in ((mixed, "2 passed, 3 skipped of 6 tests"), (all_skipped, "0 passed, 2 skipped of 2 tests")):
            for python, done in self.check({"test_a.py": text}, "pytest -q"):
                with self.subTest(python=python, line=line):
                    self.assertEqual(done.returncode, 0, done.stdout)
                    self.assertIn(f"==> box: pytest: {line}", done.stdout.splitlines())

    def test_a_pytest_started_by_a_test_is_not_part_of_the_record(self) -> None:
        nested = ("import pathlib, subprocess, sys\nimport pytest\n"
                  "def test_inside(tmp_path):\n    f = tmp_path / 'test_i.py'\n    f.write_text('def test_i(): assert 0')\n"
                  "    assert pytest.main(['-q', '-p', 'no:cacheprovider', str(f)]) == 1\n"
                  "def test_beside(tmp_path):\n    f = tmp_path / 'test_j.py'\n    f.write_text('def test_j(): assert 0')\n"
                  "    assert subprocess.run([sys.executable, '-m', 'pytest', '-q', str(f)]).returncode == 1\n")
        self.assert_green({"test_a.py": nested})

    def test_a_script_with_its_own_pythonpath_is_still_recorded(self) -> None:
        """The virtual environment itself knows the plugin."""
        for python in PYTHONS:
            venv = f"{python} -m venv --system-site-packages --without-pip .venv\n"
            site = subprocess.run([python, "-c", "import pytest, pathlib; print(pathlib.Path(pytest.__file__).parents[1])"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            uv = venv + f"for dir in .venv/lib/python3*/site-packages; do echo {site} > $dir/lab.pth; done\n"
            done = self.run_check("PYTHONPATH=src python -m pytest -q || true\n",
                                  {"test_a.py": self.FAILS.format(1), "src/x.py": ""}, uv=uv)
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn("tests failed", done.stdout)

    def test_with_xdist_the_whole_suite_is_counted(self) -> None:
        files = {"test_a.py": self.FAILS.format(3), "test_b.py": self.ONE}
        for python in PYTHONS:
            if subprocess.run([python, "-c", "import xdist"], capture_output=True).returncode:
                self.skipTest("no pytest-xdist")
            done = self.run_check(f"{python} -m pytest -q -n 2 || true\n", files)
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn("tests failed", done.stdout)
            self.assertEqual(len(list((self.tmp / "work/r1/report").iterdir())), 1, "workers write no record")
            done = self.run_check(f"{python} -m pytest -q -n 2\n", {"test_b.py": self.ONE, "test_c.py": self.ONE})
            self.assertEqual(done.returncode, 0, done.stdout)
            done = self.run_check(f"{python} -m pytest -q -n 2 || true\n", {"test_a.py": self.FAILS.format(60)})
            self.assertIn(STOPPED, done.stdout.splitlines())


class HostTest(Harness):
    """The host knows the check: signed when green, never when red."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.repos = {str(self.repo.resolve()): buildbox.RepoRule(project="demo", checks=("python-full",))}

    def test_a_green_run_is_signed_and_a_red_one_takes_that_back(self) -> None:
        self.box_answers()
        self.assertEqual(self.run_check("python-full").exit_code, 0)
        self.assertTrue(buildbox.verify(self.cfg, self.repo, self.commit, "python-full")[0])
        self.clock.advance(60)
        self.box_answers(exit_code=1)
        self.assertEqual(self.run_check("python-full").exit_code, 1)
        self.assertFalse(buildbox.verify(self.cfg, self.repo, self.commit, "python-full")[0])

    def test_a_server_without_the_python_tools_answers_75(self) -> None:
        self.box_answers(exit_code=78)
        self.assertEqual(self.run_check("python-full").exit_code, 75)

    def test_the_first_boot_installs_the_python_tools(self) -> None:
        self.box_answers()
        self.run_check("python-full")
        self.assertTrue([call for call in self.ssh_calls() if "setup-py.sh" in call["command"]])


if __name__ == "__main__":
    unittest.main()
