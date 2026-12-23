"""Shared test fixtures: a fake clock, throwaway git repositories and a harness
that wires buildbox to the fake provider and the fake ssh."""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Every default path of buildbox (state, config, keys) hangs off the home folder. Tests get a
# throwaway home before the module is imported, so a test that forgets to set a path cannot
# touch the real ledger, run log or keys of this host.
_HOME = tempfile.TemporaryDirectory(prefix="buildbox-test-home-")
atexit.register(_HOME.cleanup)
os.environ["HOME"] = _HOME.name
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "box"))

import buildbox  # noqa: E402
from fake_provider import FakeProvider  # noqa: E402

buildbox.log.setLevel(logging.CRITICAL)  # keep test output clean; assertLogs still sees everything

START = 1_797_000_000.0  # some moment on 2026-12-12 UTC


class FakeClock:
    """Time that only moves when somebody sleeps or the test says so."""

    def __init__(self, start: float = START) -> None:
        self.t = start
        self.lock = threading.Lock()

    def now(self) -> float:
        """Current fake time."""
        with self.lock:
            return self.t

    def sleep(self, seconds: float) -> None:
        """Advance instead of waiting."""
        with self.lock:
            self.t += seconds

    advance = sleep


def git(cwd: Path, *args: str, stdin: bytes | None = None) -> str:
    """Run git in cwd and return its output."""
    done = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        cwd=cwd, input=stdin, capture_output=True, check=True,
    )
    return done.stdout.decode().strip()


def make_repo(path: Path, files: dict[str, str] | None = None) -> str:
    """Create a repository with one commit; returns the commit id."""
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    return commit_files(path, files or {"package.json": "{}\n", "scripts/check.sh": "echo ok\n"}, "first")


def commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    """Write files, commit them, return the commit id."""
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git(repo, "add", "-f", name)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def load_rule(cpu: float = 20, mem_mb: int = 4000, count: int = 40, age: int = 0) -> dict:
    """What the fake box answers when asked for its load: `count` samples, one every 5 seconds,
    the newest `age` seconds old by the box's own clock."""
    now = 500_000
    lines = [f"BUILDBOX-NOW {now}"]
    lines += [f"{now - age - 5 * back} {cpu} {mem_mb} 32000 1.50 0.00" for back in reversed(range(count))]
    return {"match": "buildbox-load", "exit": 0, "stdout": "\n".join(lines) + "\n"}


class Harness(unittest.TestCase):
    """Base class: temp state folder, fake provider, fake ssh, one allowed repository."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.provider = FakeProvider()
        url = self.provider.start()
        self.addCleanup(self.provider.stop)
        self.clock = FakeClock()
        self.provider.now = self.clock.now
        self.ssh_dir = self.tmp / "ssh"
        self.ssh_dir.mkdir()
        self.repo = self.tmp / "repo"
        self.commit = make_repo(self.repo)
        key_file = self.tmp / "provider.env"
        key_file.write_text("SERVERSPACE_API_KEY=test-key-not-real\n")
        ssh_key = self.tmp / "box_key"
        ssh_key.write_text("not a real key\n")
        self.cfg = buildbox.Config(
            state_dir=self.tmp / "state",
            api_url=url,
            key_file=key_file,
            stamp_key_file=self.tmp / "stamp.key",
            ssh_argv=(sys.executable, str(ROOT / "tests" / "fake_ssh.py"), "--dir", str(self.ssh_dir)),
            ssh_key=ssh_key,
            box_dir=ROOT / "box",
            playwright_cache=None,
            repos={str(self.repo.resolve()): buildbox.RepoRule(project="demo", checks=("frontend-full", "backend-full"))},
            now=self.clock.now,
            sleep=self.clock.sleep,
        )

    def box_answers(self, exit_code: int = 0, stdout: str = "", commit: str | None = None,
                    extra: list[dict] | None = None) -> None:
        """Set what the fake box says when a check is started."""
        full = commit or self.commit
        tree = git(self.repo, "rev-parse", f"{full}^{{tree}}")
        rules = [*(extra or []), {"match": "run.sh", "exit": exit_code, "stdout": f"BUILDBOX-TREE {tree}\n{stdout}",
                                   "completion_commit": full}]
        (self.ssh_dir / "rules.json").write_text(json.dumps(rules))

    def ssh_calls(self) -> list[dict]:
        """Every call of the fake ssh so far."""
        calls = self.ssh_dir / "calls.jsonl"
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def reaper_alive(self) -> None:
        """Leave the mark of a reaper tick, as the timer does every five minutes."""
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.state_dir / "reaper.last").write_text(f"{int(self.cfg.now())}\n")

    def run_check(self, check: str = "frontend-full", **kwargs: object) -> "buildbox.RunResult":
        """Run one check of the test repository through the whole path (with a live reaper)."""
        self.reaper_alive()
        return buildbox.execute_run(self.cfg, self.repo, kwargs.pop("commit", self.commit), check, **kwargs)

    def ledger(self) -> "buildbox.Ledger":
        """The ledger as it is on disk."""
        return buildbox.read_ledger(self.cfg)
