"""The host side runs on macOS (launchd) as well as on Linux (systemd): units, hook, helper scripts."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT, Harness

import buildbox

REAP_LABEL = "com.example.buildbox-reap"
DAEMON_LABEL = "com.example.buildboxd"
HOOK = ROOT / "hooks" / "prefer-buildbox-reminder.sh"


def load_plist(label: str) -> dict:
    return plistlib.loads((ROOT / "launchd" / f"{label}.plist").read_bytes())


class LaunchdTest(unittest.TestCase):
    """launchd/ holds what systemd/ holds."""

    def test_the_reaper_runs_every_five_minutes(self) -> None:
        plist = load_plist(REAP_LABEL)
        self.assertEqual(plist["Label"], REAP_LABEL)
        self.assertEqual(plist["StartInterval"], 300)
        self.assertEqual(plist["ProgramArguments"][-1], "reap")
        self.assertTrue(plist["RunAtLoad"])

    def test_the_reaper_run_is_capped_at_two_minutes(self) -> None:
        """systemd has TimeoutStartSec=120; launchd has no such cap, so a wrapper holds it."""
        arguments = load_plist(REAP_LABEL)["ProgramArguments"]
        self.assertEqual(arguments[:3], ["/usr/bin/env", "python3", "__REPO__/scripts/run-capped.py"])
        self.assertEqual(arguments[3], "120")
        self.assertEqual(arguments[-3:], ["python3", "__REPO__/scripts/buildbox.py", "reap"])
        self.assertIn("TimeoutStartSec=120", (ROOT / "systemd" / "buildbox-reap.service").read_text())

    def test_the_daemon_is_kept_alive_after_a_failure(self) -> None:
        plist = load_plist(DAEMON_LABEL)
        self.assertEqual(plist["Label"], DAEMON_LABEL)
        self.assertEqual(plist["ProgramArguments"][-1], "daemon")
        self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})

    def test_paths_are_filled_in_on_install_and_logs_go_to_the_state_folder(self) -> None:
        for label in (REAP_LABEL, DAEMON_LABEL):
            plist = load_plist(label)
            script = plist["ProgramArguments"][-2]
            self.assertEqual(script, "__REPO__/scripts/buildbox.py")
            self.assertEqual(plist["ProgramArguments"][:2], ["/usr/bin/env", "python3"])
            self.assertTrue(plist["StandardOutPath"].startswith("__HOME__/.local/state/buildbox/"))
            self.assertEqual(plist["StandardOutPath"], plist["StandardErrorPath"])
            self.assertNotIn("~", json.dumps(plist), "launchd does not expand ~")

    def test_every_systemd_command_has_its_launchd_twin(self) -> None:
        """The subcommands of the units and of the plists are the same."""
        systemd = {"reap": "buildbox-reap.service", "daemon": "buildboxd.service"}
        for command, unit in systemd.items():
            text = (ROOT / "systemd" / unit).read_text()
            self.assertIn(f"buildbox.py {command}", text)
        self.assertEqual({load_plist(REAP_LABEL)["ProgramArguments"][-1], load_plist(DAEMON_LABEL)["ProgramArguments"][-1]},
                         set(systemd))

    @unittest.skipUnless(Path("/usr/bin/plutil").exists(), "plutil is a macOS tool")
    def test_plutil_accepts_both_plists(self) -> None:
        for label in (REAP_LABEL, DAEMON_LABEL):
            done = subprocess.run(["/usr/bin/plutil", "-lint", str(ROOT / "launchd" / f"{label}.plist")],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class ReaperLivenessTest(Harness):
    """`show` judges the reaper by its mark file: no systemctl, no launchctl."""

    def test_show_needs_no_service_manager(self) -> None:
        self.reaper_alive()
        calls: list[object] = []
        real_run = subprocess.run

        def watch(argv, *args, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(argv)
            return real_run(argv, *args, **kwargs)

        with patch.object(subprocess, "run", watch), patch.dict(os.environ, {"PATH": "/nonexistent"}):
            self.assertEqual(buildbox.show(self.cfg), 0)
        self.assertEqual([c for c in calls if "systemctl" in str(c) or "launchctl" in str(c)], [])


class HookTest(unittest.TestCase):
    """hooks/prefer-buildbox-reminder.sh: one reminder per session, never a block."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def fire(self, command: str, session: str = "s1", raw: str | None = None) -> subprocess.CompletedProcess:
        payload = raw if raw is not None else json.dumps({"session_id": session, "tool_input": {"command": command}})
        env = {**os.environ, "TMPDIR": self.tmp.name}
        return subprocess.run(["bash", str(HOOK)], input=payload, capture_output=True, text=True, env=env, timeout=30)

    def text(self, done: subprocess.CompletedProcess) -> str:
        return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"] if done.stdout else ""

    def test_a_full_run_gets_the_checklist_once_per_session(self) -> None:
        command = "python3 scripts/buildbox.py run --repo . --commit abc --check frontend-full"
        first = self.fire(command)
        self.assertEqual(first.returncode, 0, first.stderr)
        for word in ("affected", "frozen", "delete NAME", "show"):
            self.assertIn(word, self.text(first))
        again = self.fire(command)
        self.assertEqual((again.returncode, again.stdout), (0, ""))
        other = self.fire(command, session="s2")
        self.assertIn("frozen", self.text(other))

    def test_the_equals_form_and_other_full_checks_count(self) -> None:
        done = self.fire("python3 ~/x/scripts/buildbox.py run --check=backend-full --repo .")
        self.assertIn("frozen", self.text(done))

    def test_other_commands_are_silent(self) -> None:
        for command in (
            "python3 scripts/buildbox.py run --repo . --commit abc --check frontend",
            "python3 scripts/buildbox.py show",
            "echo buildbox.py run --check x-full",
            "ls",
        ):
            done = self.fire(command)
            self.assertEqual((done.returncode, done.stdout), (0, ""), command)

    def test_bad_input_never_blocks(self) -> None:
        for raw in ("", "not json", "[]", json.dumps({"tool_input": {}}), json.dumps({"tool_input": {"command": "'"}})):
            done = self.fire("", raw=raw)
            self.assertEqual((done.returncode, done.stdout), (0, ""), raw)

    def test_an_unwritable_marker_means_silence(self) -> None:
        """The reminder cannot be limited to once: print nothing instead of repeating it on every call."""
        command = "python3 scripts/buildbox.py run --repo . --commit abc --check frontend-full"
        payload = json.dumps({"session_id": "s1", "tool_input": {"command": command}})
        env = {**os.environ, "TMPDIR": str(Path(self.tmp.name) / "missing")}
        for _ in range(2):
            done = subprocess.run(["bash", str(HOOK)], input=payload, capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual((done.returncode, done.stdout), (0, ""))


class JobNodeModulesTest(unittest.TestCase):
    """scripts/job-node-modules.sh with a stub npm and node: key, lock and copy work without GNU tools."""

    def test_second_run_links_the_copy_the_first_one_made(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "node").write_text('#!/bin/sh\necho v1.2.3\n')
            (bin_dir / "npm").write_text('#!/bin/sh\nmkdir -p node_modules/pkg && echo x > node_modules/pkg/index.js\n')
            for stub in ("node", "npm"):
                (bin_dir / stub).chmod(0o755)
            work = root / "work"
            (work / "patches").mkdir(parents=True)
            (work / "package-lock.json").write_text("{}")
            (work / "patches" / "b.patch").write_text("b")
            (work / "patches" / "a.patch").write_text("a")
            env = {**os.environ, "HOME": str(root), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
            script = str(ROOT / "scripts" / "job-node-modules.sh")
            first = subprocess.run(["bash", script, "t"], cwd=work, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("running npm ci", first.stdout)
            (bin_dir / "npm").write_text("#!/bin/sh\nexit 9\n")
            second = subprocess.run(["bash", script, "t"], cwd=work, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertIn("linked copy", second.stdout)
            self.assertEqual((work / "node_modules" / "pkg" / "index.js").read_text(), "x\n")
            self.assertFalse((root / ".cache" / "job-seeds" / "t" / ".lockdir").exists())


@unittest.skipIf(shutil.which("flock", path="/usr/bin:/bin"), "the lock folder is the fallback of hosts without flock")
class JobNodeModulesLockTest(unittest.TestCase):
    """Without flock the lock is a folder: it must not outlive its owner."""

    SCRIPT = str(ROOT / "scripts" / "job-node-modules.sh")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "node").write_text("#!/bin/sh\necho v1.2.3\n")
        self.set_npm("mkdir -p node_modules/pkg && echo x > node_modules/pkg/index.js")
        self.work = self.root / "work"
        self.work.mkdir()
        (self.work / "package-lock.json").write_text("{}")
        self.seeds = self.root / ".cache" / "job-seeds" / "t"
        self.lockdir = self.seeds / ".lockdir"
        self.env = {**os.environ, "HOME": str(self.root), "PATH": f"{self.bin}:/usr/bin:/bin",  # system tools only: a Homebrew flock must not hide the fallback
                    "JOB_NODE_MODULES_LOCK_GRACE": "2"}

    def set_npm(self, body: str) -> None:
        (self.bin / "npm").write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / "npm").chmod(0o755)
        (self.bin / "node").chmod(0o755)

    def start(self) -> subprocess.Popen:
        proc = subprocess.Popen(["bash", self.SCRIPT, "t"], cwd=self.work, env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(self.reap, proc)
        return proc

    @staticmethod
    def reap(proc: subprocess.Popen) -> None:
        """A run that hangs must not outlive its test."""
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()

    def dead_pid(self) -> int:
        child = subprocess.Popen(["true"])
        child.wait()
        return child.pid

    def test_a_cancelled_run_releases_the_lock(self) -> None:
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)):
            with self.subTest(signal=sig.name):
                shutil.rmtree(self.seeds, ignore_errors=True)
                self.set_npm("touch started; sleep 30")
                (self.work / "started").unlink(missing_ok=True)
                proc = self.start()
                deadline = time.monotonic() + 20
                while not (self.work / "started").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(self.lockdir.is_dir(), "the lock is taken while npm ci runs")
                os.killpg(proc.pid, sig)  # the whole group, as a job runner cancels
                out, _ = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, code, out)
                self.assertFalse(self.lockdir.exists(), "a cancelled run left its lock")

    def test_the_lock_of_a_dead_owner_is_taken_over(self) -> None:
        self.lockdir.mkdir(parents=True)
        (self.lockdir / "pid").write_text(f"{self.dead_pid()}\n")
        proc = self.start()
        out, _ = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("running npm ci", out)
        self.assertFalse(self.lockdir.exists())

    def test_the_lock_of_a_live_owner_is_waited_for(self) -> None:
        self.lockdir.mkdir(parents=True)
        (self.lockdir / "pid").write_text(f"{os.getpid()}\n")
        proc = self.start()
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.communicate(timeout=4)  # longer than the grace for a lock without a pid
        self.assertTrue(self.lockdir.is_dir(), "a live owner keeps its lock")
        shutil.rmtree(self.lockdir)
        out, _ = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, out)

    def test_a_lock_without_a_pid_is_taken_over_after_the_grace(self) -> None:
        """A lock left by an older version of the script (no pid file)."""
        self.lockdir.mkdir(parents=True)
        proc = self.start()
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, out)
        self.assertFalse(self.lockdir.exists())


class RunCappedTest(unittest.TestCase):
    """scripts/run-capped.py stops a hung command: launchd has no run-time cap of its own."""

    SCRIPT = str(ROOT / "scripts" / "run-capped.py")

    def run_capped(self, seconds: str, *argv: str) -> tuple[subprocess.CompletedProcess, float]:
        started = time.monotonic()
        done = subprocess.run([sys.executable, self.SCRIPT, seconds, *argv], capture_output=True, text=True, timeout=30)
        return done, time.monotonic() - started

    def test_the_exit_code_and_output_pass_through(self) -> None:
        done, _ = self.run_capped("10", sys.executable, "-c", "import sys; print('hi'); sys.exit(3)")
        self.assertEqual((done.returncode, done.stdout), (3, "hi\n"))

    def test_a_hung_command_is_stopped_with_its_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            code = ("import subprocess, sys, time\n"
                    "child = subprocess.Popen(['sleep', '60'])\n"
                    f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
                    "time.sleep(60)\n")
            done, spent = self.run_capped("1", sys.executable, "-c", code)
            self.assertEqual(done.returncode, 124, done.stderr)
            self.assertLess(spent, 15)
            self.assertIn("1 s", done.stderr)
            child = int(pidfile.read_text())
            for _ in range(50):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                os.kill(child, signal.SIGKILL)
                self.fail("the child of the hung command is still alive")

    def test_a_command_that_ignores_sigterm_is_killed(self) -> None:
        code = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n"
        done, spent = self.run_capped("1", sys.executable, "-c", code)
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertLess(spent, 25)

    def test_a_missing_command_is_an_error_not_a_hang(self) -> None:
        done, _ = self.run_capped("5", "/nonexistent/command")
        self.assertEqual(done.returncode, 127, done.stderr)


if __name__ == "__main__":
    unittest.main()
