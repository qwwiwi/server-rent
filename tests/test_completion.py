"""Completion protocol regressions with no sockets or privileged commands."""

import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT, FakeClock, git, load_rule, make_repo

import buildbox

RUN = "261213-183834-abc123"
BUILD_UNAVAILABLE = 80


class HostCompletionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.tmp / "repo"
        self.commit = make_repo(self.repo)
        key = self.tmp / "ssh-test"
        key.touch()
        self.ssh_dir = self.tmp / "ssh"
        self.ssh_dir.mkdir()
        self.clock = FakeClock()
        self.cfg = buildbox.Config(
            state_dir=self.tmp / "state", stamp_key_file=self.tmp / "signing-test",
            ssh_key=key, box_dir=ROOT / "box",
            ssh_argv=(sys.executable, str(ROOT / "tests" / "fake_ssh.py"), "--dir", str(self.ssh_dir)),
            repos={str(self.repo): buildbox.RepoRule(project="test", checks=("frontend-full", "backend-full"))},
            now=self.clock.now,
        )
        self.server = buildbox.Server(name="test", slot=1, state="READY", created=0, lease_until=0, ip="unused",
                                      box_hash=buildbox.box_hash(self.cfg))

    def run_answer(self, trailer, code, check="frontend-full"):
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        (self.ssh_dir / "rules.json").write_text(json.dumps([
            {"match": "run.sh", "exit": code, "stdout": f"BUILDBOX-TREE {tree}\n" + trailer.decode()},
            load_rule(),
        ]))
        with (patch.object(buildbox, "new_run_id", return_value=RUN),
              patch.object(buildbox, "acquire", return_value=self.server),
              patch.object(buildbox, "release", side_effect=lambda *args, **kwargs: self.clock.advance(120))):
            result = buildbox.execute_run(self.cfg, self.repo, self.commit, check)
        self.row = json.loads((self.cfg.state_dir / "runs.jsonl").read_text().splitlines()[-1])
        self.assertEqual(self.row["result"], result.result)
        return result

    def build_unavailable(self):
        record = f"BUILDBOX-COMPLETE {RUN} {self.commit} {BUILD_UNAVAILABLE}\n".encode()
        return self.run_answer(record, BUILD_UNAVAILABLE, "backend-full")

    def test_repo_reached_through_symlink_is_allowed(self):
        """A configured path with a symlink in it (macOS /var -> /private/var) must match git's resolved root."""
        link = self.tmp / "link"
        link.symlink_to(self.tmp)
        linked_repo = link / "repo"
        self.assertNotEqual(str(linked_repo), str(linked_repo.resolve()))
        rule = buildbox.RepoRule(project="test", checks=("frontend-full",))
        self.cfg = dataclasses.replace(self.cfg, repos={str(linked_repo): rule})
        self.assertEqual(list(self.cfg.repos), [str(self.repo.resolve())])
        self.repo = linked_repo
        result = self.run_answer(b"", 143)
        self.assertEqual((result.exit_code, result.result), (125, "interrupted"))
        self.assertEqual(result.project, "test")
        self.assertEqual(result.repo, str(self.repo.resolve()))

    def test_build_unavailable_requires_matching_completion(self):
        result = self.build_unavailable()
        self.assertEqual((result.exit_code, result.result), (buildbox.EXIT_UNAVAILABLE, "unavailable"))
        self.assertEqual(result.reason, "backend production build unavailable; see run log")
        self.assertEqual(result.completion, (RUN, self.commit, BUILD_UNAVAILABLE))
        self.assertIsNone(result.stamp)

    def test_build_unavailable_with_invalid_completion_is_interrupted(self):
        for trailer in (
            "",
            f"BUILDBOX-COMPLETE 261213-183834-def123 {self.commit} {BUILD_UNAVAILABLE}\n",
            f"BUILDBOX-COMPLETE {RUN} {'0' * 40} {BUILD_UNAVAILABLE}\n",
            f"BUILDBOX-COMPLETE {RUN} {self.commit} 79\n",
        ):
            with self.subTest(trailer=trailer):
                result = self.run_answer(trailer.encode(), BUILD_UNAVAILABLE, "backend-full")
                self.assertEqual((result.exit_code, result.result), (125, "interrupted"))
                self.assertEqual(result.reason, "check completion record missing or invalid")
                self.assertIsNone(result.completion)

    def test_completed_unavailable_build_records_time_and_outcome(self):
        self.build_unavailable()
        self.assertEqual((self.row["minutes"], self.row["result"], self.row["note"]),
                         (2.0, "unavailable", "backend production build unavailable"))
        self.assertEqual((self.row["cpu_mean"], self.row["mem_peak_mb"]), (20, 4000))

    def test_run_row_keeps_duration_for_verified_unavailable_build(self):
        result = buildbox.RunResult(
            RUN, buildbox.EXIT_UNAVAILABLE, "unavailable", check="backend-full", commit=self.commit,
            started=100, check_started=130, finished=250, completion=(RUN, self.commit, BUILD_UNAVAILABLE),
        )
        row = buildbox.run_row(self.cfg, result)
        self.assertEqual((row["minutes"], row["wait_minutes"], row["note"]),
                         (2.0, 0.5, "backend production build unavailable"))

    def test_payload_mismatch_retains_its_reason_and_has_no_run_duration(self):
        result = self.run_answer(b"", 79, "backend-full")
        self.assertIn("other box scripts installed", result.reason)
        self.assertIsNone(result.completion)
        self.assertEqual((self.row["minutes"], self.row["result"], self.row["note"]),
                         ("", "unavailable", "not run on a server"))

    def test_missing_record_cannot_pass(self):
        result = self.run_answer(b"", 0)
        self.assertEqual(result.result, "interrupted")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIsNone(result.stamp)
        self.assertFalse(buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")[0])

    def test_record_for_another_run_or_commit_cannot_pass(self):
        for run, commit in (("261213-183834-def123", self.commit), (RUN, "0" * 40)):
            with self.subTest(run=run, commit=commit):
                result = self.run_answer(f"BUILDBOX-COMPLETE {run} {commit} 0\n".encode(), 0)
                self.assertEqual(result.result, "interrupted")
                self.assertIsNone(result.stamp)

    def test_sigterm_is_logged_as_interrupted(self):
        result = self.run_answer(f"BUILDBOX-INTERRUPTED {RUN} {self.commit} signal\n".encode(), 143)
        self.assertEqual((result.exit_code, result.result), (143, "interrupted"))
        self.assertIn("signal", result.reason)
        self.assertIsNone(result.stamp)

    def test_matching_record_with_zero_creates_stamp(self):
        result = self.run_answer(f"BUILDBOX-COMPLETE {RUN} {self.commit} 0\n".encode(), 0)
        self.assertEqual((result.exit_code, result.result), (0, "passed"))
        self.assertIsNotNone(result.stamp)
        self.assertTrue(buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")[0])

    def test_matching_record_with_nonzero_is_a_test_failure(self):
        result = self.run_answer(f"BUILDBOX-COMPLETE {RUN} {self.commit} 3\n".encode(), 3)
        self.assertEqual((result.exit_code, result.result), (3, "failed"))
        self.assertIsNone(result.stamp)

    def test_only_the_final_complete_raw_line_survives_the_log_cap_as_reply(self):
        record = f"BUILDBOX-COMPLETE {RUN} {self.commit} 0\n".encode()
        for data, expected in (
            (b"x" * 65536 + b"\n" + record, [record]),
            (b"x" * 65536 + record, []),
            (record + b"x", []),
            (b"\x1b[0m" + record, [b"\x1b[0m" + record]),
        ):
            with self.subTest(expected=expected):
                reply: list[bytes] = []
                out = io.BytesIO()
                buildbox.copy_log(io.BytesIO(data), out, cap=32, reply=reply)
                self.assertEqual(reply, expected)

    def test_a_cancelled_run_is_interrupted_and_says_why(self):
        commit = self.commit
        result = self.run_answer(f"BUILDBOX-INTERRUPTED {RUN} {commit} cancelled\n".encode(), 125)
        self.assertEqual((result.result, result.exit_code, result.reason),
                         ("interrupted", 125, "the run was cancelled before it started"))


class BoxCompletionTest(unittest.TestCase):
    def test_service_status_cannot_turn_sigterm_or_missing_record_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            # Run the service launch/result block only. Earlier setup is privileged and unrelated.
            wrapper = (ROOT / "box" / "run.sh").read_text().split("\nrc=0\n", 1)[1]
            (directory / "systemd-run").write_text(
                "#!/bin/bash\n"
                "case $MODE in\n"
                "  missing) exit 0 ;;\n"
                "  signal) status='success killed TERM' ;;\n"
                "  timeout) status='timeout killed TERM' ;;\n"
                "  oom) status='oom-kill killed KILL' ;;\n"
                "esac\n"
                "printf '%s\\n' \"$status\" > \"$FIXTURE/logs/service-result\"\n"
                "exit 0\n"
            )
            (directory / "systemd-run").chmod(0o700)
            (directory / "logs").mkdir()
            for mode, code in (("signal", 143), ("missing", 125), ("timeout", 124), ("oom", 137)):
                with self.subTest(mode=mode):
                    (directory / "logs" / "service-result").unlink(missing_ok=True)
                    result = subprocess.run(
                        ["bash", "-eu", "-c",
                         "R=$FIXTURE; run=$RUN; check=frontend-full; user=test; limit=60; "
                         "commit=$COMMIT\nrc=0\n" + wrapper],
                        env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "FIXTURE": tmp,
                             "MODE": mode, "RUN": RUN, "COMMIT": "c" * 40},
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                    self.assertIn(f"BUILDBOX-INTERRUPTED {RUN} {'c' * 40} {mode}", result.stdout)
