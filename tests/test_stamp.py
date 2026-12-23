"""The signed result record: only the host can vouch for «this check of this commit was green»."""

from __future__ import annotations

import json
import shutil
import stat
from pathlib import Path

from helpers import Harness, commit_files

import buildbox


class StampTest(Harness):
    """`verify` accepts an exact, untouched, fresh record of a clean green run and nothing else."""

    def verify(self, commit: str | None = None, check: str = "frontend-full", **kwargs: object) -> bool:
        ok, _ = buildbox.verify(self.cfg, self.repo, commit or self.commit, check, **kwargs)
        return ok

    def green(self) -> Path:
        """One clean green run; returns the record file."""
        self.box_answers()
        result = self.run_check()
        self.assertIsNotNone(result.stamp)
        return result.stamp

    def test_clean_green_run_is_verified(self) -> None:
        """Exit 0 of a clean commit gives a record that verify accepts."""
        self.assertFalse(self.verify())
        self.green()
        self.assertTrue(self.verify())

    def test_record_lives_outside_the_worktree_and_holds_no_key(self) -> None:
        """Jobs cannot reach the record; the signing key is a private file and not part of it."""
        stamp = self.green()
        self.assertTrue(stamp.is_relative_to(self.cfg.state_dir))
        self.assertFalse(stamp.is_relative_to(self.repo))
        key_file = self.cfg.stamp_key_file
        self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
        self.assertNotIn(key_file.read_text().strip(), stamp.read_text())

    def test_failed_run_gives_no_record_and_withdraws_an_older_one(self) -> None:
        """Red is never verified, and a later red run of the same commit ends an earlier green."""
        self.green()
        self.box_answers(exit_code=1)
        self.assertIsNone(self.run_check().stamp)
        self.assertFalse(self.verify())

    def test_dirty_run_gives_no_record(self) -> None:
        """Uncommitted changes were checked, not the commit: no record."""
        self.box_answers()
        (self.repo / "package.json").write_text('{"changed": true}\n')
        result = self.run_check(dirty=True)
        self.assertEqual(result.exit_code, 0)
        self.assertIsNone(result.stamp)
        self.assertFalse(self.verify())

    def test_run_that_the_host_did_not_believe_gives_no_record(self) -> None:
        """A box that reports another tree gets exit 75 and no record."""
        (self.ssh_dir / "rules.json").write_text(json.dumps(
            [{"match": "run.sh", "exit": 0, "stdout": "BUILDBOX-TREE " + "0" * 40 + "\n"}]))
        self.assertIsNone(self.run_check().stamp)
        self.assertFalse(self.verify())

    def test_another_commit_or_check_is_not_covered(self) -> None:
        """The record is for one commit and one check."""
        self.green()
        other = commit_files(self.repo, {"b.txt": "b\n"}, "next")
        self.assertFalse(self.verify(commit=other))
        self.assertFalse(self.verify(check="backend-full"))
        self.assertTrue(self.verify())

    def test_edited_record_is_refused(self) -> None:
        """Any change of a field breaks the signature; so does a record moved to another commit."""
        stamp = self.green()
        original = stamp.read_text()
        other = commit_files(self.repo, {"b.txt": "b\n"}, "next")
        for field, value in (("commit", other), ("check", "backend-full"), ("finished", 9e9), ("tree", "0" * 40)):
            data = json.loads(original)
            data[field] = value
            stamp.write_text(json.dumps(data))
            self.assertFalse(self.verify(), field)
        forged = json.loads(original)
        forged["commit"] = other
        stamp.with_name(f"{other}.frontend-full.json").write_text(json.dumps(forged))
        self.assertFalse(self.verify(commit=other))
        stamp.write_text(original)
        self.assertTrue(self.verify())

    def test_record_signed_with_another_key_is_refused(self) -> None:
        """Only this host's key counts."""
        self.green()
        self.cfg.stamp_key_file.write_text("0" * 64 + "\n")
        self.assertFalse(self.verify())

    def test_record_expires(self) -> None:
        """Like the local check stamp, a record is good for six hours by default."""
        self.green()
        self.clock.advance(6 * 3600 - 60)
        self.assertTrue(self.verify())
        self.clock.advance(120)
        self.assertFalse(self.verify())
        self.assertTrue(self.verify(max_age_seconds=24 * 3600))

    def test_record_of_older_box_scripts_is_refused(self) -> None:
        """When the definition of the check changes, earlier records stop counting."""
        box = self.tmp / "box"
        shutil.copytree(self.cfg.box_dir, box, ignore=shutil.ignore_patterns("__pycache__"))
        self.cfg.box_dir = box
        self.green()
        self.assertTrue(self.verify())
        with (box / "check-frontend-full.sh").open("a") as out:
            out.write("true\n")
        self.assertFalse(self.verify())

    def test_flaky_run_passes_and_says_so(self) -> None:
        """Files green on the repeat do not fail the check; the record keeps the count."""
        self.box_answers(stdout="BUILDBOX-FLAKY 2\n")
        result = self.run_check("backend-full")
        self.assertEqual((result.exit_code, result.result, result.flaky), (0, "flaky", 2))
        self.assertTrue(self.verify(check="backend-full"))
        self.assertEqual(json.loads(result.stamp.read_text())["flaky"], 2)

    def test_verify_command_exit_codes(self) -> None:
        """`buildbox.py verify` exits 0 for a good record and 1 otherwise."""
        self.green()
        ok, reason = buildbox.verify(self.cfg, self.repo, self.commit[:10], "frontend-full")
        self.assertTrue(ok, reason)
        self.assertEqual(buildbox.verify_command(self.cfg, self.repo, self.commit, "frontend-full", 6.0), 0)
        self.assertEqual(buildbox.verify_command(self.cfg, self.repo, self.commit, "backend-full", 6.0), 1)
        self.assertEqual(buildbox.verify_command(self.cfg, self.repo, "not-a-commit", "frontend-full", 6.0), 1)
