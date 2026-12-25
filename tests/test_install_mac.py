"""docs/install-mac.md works as written: its commands run in a throwaway home, from the first folder
to a green check of a job and back out again. The provider, ssh and launchctl are stand-ins."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import tomllib
import unittest
from pathlib import Path

from fake_provider import FakeProvider
from helpers import ROOT, git, make_repo

DOC = ROOT / "docs" / "install-mac.md"
SHELL = next((shell for shell in ("/bin/zsh", "/bin/bash") if Path(shell).exists()), "bash")


def block(name: str) -> str:
    """The commands (or settings) under `<!-- test: name -->`."""
    match = re.search(rf"^( *)<!-- test: {name} -->\n *```\w+\n(.*?)^ *```$", DOC.read_text(), re.M | re.S)
    assert match is not None, f"no block {name}"
    return textwrap.dedent(match[2])


class InstallMacTest(unittest.TestCase):
    """One walk through the document."""

    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="bb-home-"))).resolve()
        self.provider = FakeProvider()
        self.url = self.provider.start()
        self.addCleanup(self.provider.stop)
        self.ssh_dir = self.home / "fake-ssh"
        self.ssh_dir.mkdir()
        repo = self.put_repository("server-rent")
        stubs = self.home / "stubs"
        stubs.mkdir()
        (stubs / "launchctl").write_text(f'#!/bin/sh\nexec python3 "{repo}/tests/fake_launchctl.py" "$@"\n')
        (stubs / "launchctl").chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{stubs}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                    "TMPDIR": str(self.home), "LANG": "C.UTF-8"}
        self.addCleanup(self.stop_leftovers)

    def put_repository(self, name: str) -> Path:
        """The repository in ~/name; its ssh is the stand-in, everything else is as shipped."""
        repo = self.home / name
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", ".buildbox"))
        program = repo / "scripts" / "buildbox.py"
        text, stand_in = program.read_text(), ("/usr/bin/env", "python3", str(repo / "tests/fake_ssh.py"), "--dir", str(self.ssh_dir))
        self.assertEqual(text.count('= ("ssh",)'), 1)
        program.write_text(text.replace('= ("ssh",)', f"= {stand_in!r}"))
        return repo

    def put_job(self, jobs: Path, main: Path) -> tuple[Path, str]:
        """A project, a worktree of a job and a server that finds it green; returns worktree and commit."""
        commit = make_repo(main)
        work = jobs / "jobs" / "261224-1" / "work"
        work.parent.mkdir(parents=True)
        git(main, "worktree", "add", "-q", "--detach", str(work))
        tree = git(main, "rev-parse", "HEAD^{tree}")
        (self.ssh_dir / "rules.json").write_text(json.dumps([
            {"match": "run.sh", "exit": 0, "stdout": f"BUILDBOX-TREE {tree}\n12 passed\n", "completion_commit": commit}]))
        return work, commit

    def stop_leftovers(self) -> None:
        for entry in (self.home / ".fake-launchd").glob("com.example.*"):
            job = json.loads(entry.read_text())
            if job["code"] is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(job["pid"], signal.SIGKILL)

    def sh(self, commands: str, cwd: Path | None = None, code: int = 0) -> str:
        """Run commands as pasted into a terminal; the last exit code must be `code`."""
        done = subprocess.run([SHELL, "-c", commands], env=self.env, cwd=cwd or self.home, text=True, timeout=100,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, code, done.stdout)
        return done.stdout

    def configure(self, jobs: Path, main: Path) -> None:
        """What the document asks a human to put in place, with the stand-in provider added."""
        folder = self.home / ".config" / "buildbox"
        (folder / "provider.env").write_text("SERVERSPACE_API_KEY=test-key-not-real\n")
        settings = block("config").replace("/path/to/agent-jobs", str(jobs)).replace("/path/to/my-python-app", str(main))
        (folder / "config.toml").write_text(f'api_url = "{self.url}"\nmin_balance = 1000\n{settings}')
        self.provider.key_name = tomllib.loads(settings)["ssh_key_name"]

    def test_install_check_ask_and_roll_back(self) -> None:
        jobs, main = self.home / "agent-jobs", self.home / "my-python-app"
        work, commit = self.put_job(jobs, main)
        neighbour = "rent-build-1797000000-aaaa"
        self.provider.add_server(neighbour)

        self.sh(block("folders"))
        for private in (".config/buildbox", ".config/buildbox/provider.env", ".ssh/id_buildbox"):
            self.assertEqual((self.home / private).stat().st_mode & 0o077, 0, private)
        self.configure(jobs, main)
        self.sh(block("folders"))  # a second time changes nothing
        self.assertIn("test-key-not-real", (self.home / ".config/buildbox/provider.env").read_text())

        self.sh(block("start"))
        for plist in (self.home / "Library" / "LaunchAgents").iterdir():
            self.assertNotIn("__", plist.read_text().split("-->", 1)[1], "a placeholder is left")
        self.assert_jobs_run_from("server-rent")
        shown = self.sh(block("check"))
        for line in ("last exit code = 0", "state = running", "reaper last ran 0 min ago", "balance 100000.0"):
            self.assertIn(line, shown)
        self.assertNotIn("alert:", shown, "the server of the other host is no news")
        self.assertEqual(self.provider.count("POST", "/servers"), 0, "nothing is ordered by the installation")

        asked = self.sh(block("ask"), cwd=work)
        self.assertIn("12 passed", asked)
        self.assertEqual(git(work, "status", "--porcelain"), "")
        self.sh(f'python3 ~/server-rent/scripts/buildbox.py verify --repo "{main}" --commit {commit} --check python-full')

        self.sh(block("stop-to-update"))
        self.sh(block("start-again"))
        self.assertIn("state = running", self.sh(block("check")))

        ours, = [name for name in self.provider.names() if name != neighbour]
        self.assertTrue(ours.startswith("mac-build-"), ours)
        shown = self.sh(block("stop-daemon"))
        self.assertIn(ours, shown)
        self.sh(f"python3 ~/server-rent/scripts/buildbox.py delete {ours}")
        self.sh("python3 ~/server-rent/scripts/buildbox.py reap")  # as the reaper does five minutes later
        self.assertIn("no server in the ledger", self.sh("python3 ~/server-rent/scripts/buildbox.py show"))
        self.assertEqual(self.provider.names(), [neighbour])
        self.sh(block("remove"))
        self.assertEqual(list((self.home / "Library" / "LaunchAgents").iterdir()), [])
        self.assertEqual(list((self.home / ".fake-launchd").iterdir()), [])
        started = time.monotonic()
        self.sh(block("ask") .replace("--wait 540", "--status-timeout 1"), cwd=work, code=75)
        self.assertLess(time.monotonic() - started, 30)

    def assert_jobs_run_from(self, folder: str) -> None:
        """What the check of the document says about the loaded jobs, and that nothing else is left to load."""
        said = self.sh(block("check-folder")).splitlines()
        program = f"{self.home}/{folder}/scripts/buildbox.py"
        self.assertEqual([line.strip() for line in said if line.startswith("\t")], [program] * 2)
        self.assertNotIn("НЕ из", "\n".join(said))
        self.assertEqual([Path(line).name for line in said if line.endswith(".plist")],
                         ["com.example.buildbox-reap.plist", "com.example.buildboxd.plist"])

    def test_an_older_installation_is_drained_and_replaced(self) -> None:
        """The same labels, another folder, a server alive and the default prefix, as before the change."""
        jobs, main = self.home / "agent-jobs", self.home / "my-python-app"
        work, _ = self.put_job(jobs, main)
        self.put_repository("old-server-rent")
        neighbour = "rent-build-1797000000-aaaa"
        self.sh(block("folders"))
        self.configure(jobs, main)
        config = self.home / ".config" / "buildbox" / "config.toml"
        new = config.read_text()
        config.write_text(new.replace('"mac-build-"', '"rent-build-"').replace('= ["rent-build-"]', "= []"))
        self.sh(block("start").replace("server-rent", "old-server-rent"))
        self.sh(block("ask").replace("/server-rent/", "/old-server-rent/"), cwd=work)
        ours, = self.provider.names()
        self.assertTrue(ours.startswith("rent-build-"), ours)
        self.provider.add_server(neighbour)

        found = self.sh(block("old-find"))
        for text in (f"{self.home}/old-server-rent/scripts/buildbox.py", "com.example.buildboxd<", "com.example.buildbox-reap<"):
            self.assertIn(text, found)
        # The mistake: step 5 on top of the running jobs. They stay, look healthy, and only the folder tells.
        self.assertEqual(self.sh(block("start"), code=5).count("Bootstrap failed: 5"), 2)
        self.assertIn("state = running", self.sh(block("check")))
        self.assertEqual(self.sh(block("check-folder")).count("НЕ из ~/server-rent"), 2)

        names, loaded = block("old-names"), self.home / ".fake-launchd"
        self.assertIn(ours, self.sh(names + block("old-show")))
        self.assertIn(ours, self.sh(names + block("old-stop-daemon")))
        self.assertEqual([entry.name for entry in loaded.iterdir()], ["com.example.buildbox-reap"], "the reaper goes on")
        for command in (f"delete {ours}", "reap"):  # as the reaper does when the lease is over
            self.sh(f'{names}python3 "$old/scripts/buildbox.py" {command}')
        self.assertIn("no server in the ledger", self.sh(names + block("old-show")))
        self.assertEqual(self.provider.names(), [neighbour])
        self.sh(names + block("old-stop-reaper"))
        self.assertEqual(list(loaded.iterdir()) + list((self.home / "Library" / "LaunchAgents").iterdir()), [])

        self.sh(block("folders"))
        config.write_text(new)
        self.sh(block("start"))
        self.assert_jobs_run_from("server-rent")
        shown = self.sh(block("check"))
        self.assertIn("state = running", shown)
        self.assertIn(f"{neighbour} Active", shown)
        state = self.home / ".local" / "state" / "buildbox"
        self.assertIn(ours, (state / "ledger.json").read_text(), "the history of the older installation is kept")
        self.assertIn(ours, (state / "orders.jsonl").read_text())
        self.sh(block("unload-both"))
        self.assertEqual(list(loaded.iterdir()), [])
        self.sh(block("start"))
        self.assert_jobs_run_from("server-rent")

    def test_the_document_names_no_value(self) -> None:
        """It is public: no key, no address, no folder of a real user."""
        text = DOC.read_text()
        self.assertEqual(re.findall(r"/Users/\w+|/home/\w+|\d+\.\d+\.\d+\.\d+|SERVERSPACE_API_KEY=[^`\s]", text), [])


if __name__ == "__main__":
    unittest.main()
