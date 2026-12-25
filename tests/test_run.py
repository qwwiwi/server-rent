"""`buildbox.py run`: limits, what travels to the box, what comes back."""

from __future__ import annotations

import io
import logging
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import Harness, START, commit_files, git, make_repo

import buildbox
from fake_provider import SECRET_PASSWORD


def server(name: str = "rent-build-1-aaaa", slot: int = 1, state: str = "READY", cores_used: int = 0,
           created: float = START) -> buildbox.Server:
    """A ledger entry for the pure decision tests."""
    runs = {"r": buildbox.RunSlot(cores=cores_used, pid=1, deadline=START + 9999)} if cores_used else {}
    return buildbox.Server(name=name, slot=slot, state=state, created=created, lease_until=START + 9999,
                           server_id="srv1", ip="10.0.0.1", runs=runs)


class LimitsTest(unittest.TestCase):
    """The hard limits live in one place."""

    def test_at_most_two_servers_of_16_cores_and_32_gb(self) -> None:
        """The constants, the order body and the refusal of a third server."""
        self.assertEqual((buildbox.MAX_SERVERS, buildbox.SERVER_CPU, buildbox.SERVER_RAM_MB), (2, 16, 32768))
        body = buildbox.order_body("rent-build-1-aaaa", 77, "ds1")
        self.assertEqual((body["cpu"], body["ram_mb"]), (16, 32768))
        ledger = buildbox.Ledger()
        buildbox.new_intent(ledger, START)
        buildbox.new_intent(ledger, START)
        with self.assertRaises(buildbox.LimitError):
            buildbox.new_intent(ledger, START)
        self.assertEqual(sorted(s.slot for s in ledger.servers.values()), [1, 2])

    def test_a_deleting_server_still_counts_towards_the_limit(self) -> None:
        """Two servers exist until deletion is confirmed, so no third order."""
        ledger = buildbox.Ledger(servers={"a": server("a", 1, "DELETING"), "b": server("b", 2)})
        with self.assertRaises(buildbox.LimitError):
            buildbox.new_intent(ledger, START)

    def test_second_server_for_a_run_with_no_estimate_after_sixteen_minutes(self) -> None:
        """A full first server whose end cannot be estimated: wait the 10 minute limit and the 6
        a new server takes, then order the second."""
        ledger = buildbox.Ledger(servers={"a": server("a", cores_used=16)})
        check = buildbox.CHECKS["frontend-full"]
        self.assertEqual(buildbox.admit(ledger, check, START, waited=959).action, "wait")
        self.assertEqual(buildbox.admit(ledger, check, START, waited=960).action, "order")

    def test_first_server_is_ordered_at_once(self) -> None:
        """With no server at all there is nothing to wait for."""
        self.assertEqual(buildbox.admit(buildbox.Ledger(), buildbox.CHECKS["frontend-full"], START, 0).action, "order")

    def test_no_third_server_however_long_the_wait(self) -> None:
        """Two full servers: the run waits."""
        ledger = buildbox.Ledger(servers={"a": server("a", 1, cores_used=16), "b": server("b", 2, cores_used=16)})
        self.assertEqual(buildbox.admit(ledger, buildbox.CHECKS["frontend-full"], START, 3600).action, "wait")

    def test_slots_are_planned_by_cores(self) -> None:
        """Without a measurement a run fits while the cores of its check are free."""
        backend, frontend = buildbox.CHECKS["backend-full"], buildbox.CHECKS["frontend-full"]
        self.assertEqual(frontend.cores, 8)
        self.assertEqual(backend.cores, 8)
        ledger = buildbox.Ledger(servers={"a": server("a", cores_used=frontend.cores)})
        self.assertEqual(buildbox.admit(ledger, frontend, START, 0).action, "use")
        ledger = buildbox.Ledger(servers={"a": server("a", cores_used=backend.cores)})
        self.assertEqual(buildbox.admit(ledger, frontend, START, 0).action, "use")
        self.assertEqual(buildbox.admit(ledger, backend, START, 0).action, "use")

    def test_a_server_close_to_the_age_cap_takes_no_new_run(self) -> None:
        """No run is admitted that could not finish before the 6 hour cap."""
        check = buildbox.CHECKS["frontend-full"]
        old = server("a", created=START - buildbox.MAX_AGE_SECONDS + check.timeout_seconds - 1)
        self.assertNotEqual(buildbox.admit(buildbox.Ledger(servers={"a": old}), check, START, 0).action, "use")


class TransferTest(unittest.TestCase):
    """Only one commit travels: no history, no untracked files, no secrets."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.tmp / "repo"
        make_repo(self.repo, {"old-secret.txt": "TOKEN-FROM-THE-PAST\n", "a.txt": "1\n"})
        git(self.repo, "rm", "-q", "old-secret.txt")
        self.commit = commit_files(self.repo, {"a.txt": "2\n"}, "second")
        (self.repo / ".env").write_text("KEY=UNTRACKED-SECRET\n")
        (self.repo / "notes.txt").write_text("untracked\n")

    def test_one_commit_without_history_or_untracked_files(self) -> None:
        """The packed tree has the exact commit, one commit deep, tracked files only."""
        packed = buildbox.pack_commit(self.repo, self.commit, self.tmp / "out")
        self.assertEqual(git(packed.src, "rev-parse", "HEAD"), self.commit)
        self.assertEqual(git(packed.src, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(sorted(p.name for p in packed.src.iterdir()), [".git", "a.txt"])
        everything = b"".join(p.read_bytes() for p in packed.src.rglob("*") if p.is_file())
        self.assertNotIn(str(self.repo).encode(), everything)
        self.assertNotIn(b"UNTRACKED-SECRET", everything)
        old_blob = git(self.repo, "rev-parse", "HEAD~1:old-secret.txt")
        gone = subprocess.run(["git", "cat-file", "-e", old_blob], cwd=packed.src, capture_output=True)
        self.assertNotEqual(gone.returncode, 0, "a blob of an older commit reached the packed tree")
        with tarfile.open(packed.tar) as tar:
            names = tar.getnames()
        self.assertIn("src/a.txt", names)
        self.assertFalse([n for n in names if n.endswith(".env") or "FETCH_HEAD" in n or "/logs/" in n])

    def test_dirty_sends_the_diff_of_tracked_files_only(self) -> None:
        """With the dirty flag the tracked change travels, the untracked file does not."""
        (self.repo / "a.txt").write_text("3\n")
        packed = buildbox.pack_commit(self.repo, self.commit, self.tmp / "out", dirty_from=self.repo)
        self.assertEqual((packed.src / "a.txt").read_text(), "3\n")
        self.assertFalse((packed.src / "notes.txt").exists())
        self.assertFalse((packed.src / ".env").exists())

    def test_secret_like_paths_are_named(self) -> None:
        """Keys, .env files and secrets folders are refused; examples are fine."""
        paths = [".env", "app/.env.production", "deploy/key.pem", "x/server.key", "secrets/a.txt", "a/secrets/b",
                 "id_rsa", ".env.example", "src/env.ts", "docs/secrets.md", "keys.ts"]
        self.assertEqual(buildbox.secret_paths(paths),
                         [".env", "app/.env.production", "deploy/key.pem", "x/server.key", "secrets/a.txt",
                          "a/secrets/b", "id_rsa"])


class RunTest(Harness):
    """The whole path against the fake provider and the fake ssh."""

    def test_run_orders_one_server_and_returns_log_and_exit_code(self) -> None:
        """Order, provision, send, run: the box exit code and log come back."""
        self.box_answers(exit_code=3, stdout="==> lint\nfailed here\n")
        result = self.run_check()
        self.assertEqual(result.exit_code, 3)
        self.assertEqual(result.result, "failed")
        self.assertIn("failed here", result.log_path.read_text())
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        body = self.provider.bodies("POST", "/servers")[0]
        self.assertEqual((body["cpu"], body["ram_mb"], body["location_id"]), (16, 32768, "ds1"))
        entry = next(iter(self.ledger().servers.values()))
        self.assertEqual((entry.state, entry.runs), ("READY", {}))
        self.assertAlmostEqual(entry.lease_until, self.clock.now() + buildbox.IDLE_SECONDS, delta=5)

    def test_a_green_run_exits_zero(self) -> None:
        """Exit code 0 is a pass."""
        self.box_answers(exit_code=0)
        result = self.run_check()
        self.assertEqual((result.exit_code, result.result), (0, "passed"))

    def test_the_box_gets_the_commit_and_nothing_else(self) -> None:
        """What the fake box received: the one commit, no key, a locked-down ssh."""
        (self.repo / ".env").write_text("KEY=UNTRACKED-SECRET\n")
        self.box_answers()
        self.run_check()
        calls = self.ssh_calls()
        sent = next(c for c in calls if "/work/in/" in c["command"] and c["stdin"])
        with tarfile.open(sent["stdin"]) as tar:
            names = tar.getnames()
            blob = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
        self.assertIn("src/package.json", names)
        self.assertNotIn(b"UNTRACKED-SECRET", blob)
        self.assertNotIn(b"test-key-not-real", blob)
        for call in calls:
            self.assertNotIn("SERVERSPACE_API_KEY", call["env"])
            # macOS adds __CF_USER_TEXT_ENCODING to every process it starts, whatever env says.
            self.assertLessEqual(set(call["env"]), {"PATH", "HOME", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"})
            options = " ".join(call["args"])
            for wanted in ("IdentitiesOnly=yes", "ForwardAgent=no", "ClearAllForwardings=yes", "BatchMode=yes",
                           "UserKnownHostsFile=" + str(self.cfg.state_dir / "known_hosts")):
                self.assertIn(wanted, options)
            self.assertNotIn("test-key-not-real", call["command"])
        every_stdin = b"".join(Path(c["stdin"]).read_bytes() for c in calls if c["stdin"])
        self.assertNotIn(b"test-key-not-real", every_stdin)

    def test_second_run_reuses_the_server(self) -> None:
        """A server that is up is used, not ordered again."""
        self.box_answers()
        self.run_check()
        self.run_check()
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.assertEqual(len([c for c in self.ssh_calls() if "setup.sh" in c["command"]]), 1)

    def test_two_runs_at_once_give_one_server(self) -> None:
        """Two processes that both find no server order exactly one."""
        self.box_answers()
        self.cfg.now, self.cfg.sleep = time.time, lambda seconds: time.sleep(0.02)
        self.provider.now = time.time  # the provider stamps creation times with the same clock
        self.reaper_alive()
        results: list[buildbox.RunResult] = []
        one = lambda: results.append(buildbox.execute_run(self.cfg, self.repo, self.commit, "frontend-full"))  # noqa: E731
        threads = [threading.Thread(target=one) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual([r.exit_code for r in results], [0, 0])
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.assertEqual(len(self.provider.names()), 1)

    def test_a_tracked_secret_is_never_sent(self) -> None:
        """A commit with a tracked .env is refused before anything is ordered or sent."""
        commit = commit_files(self.repo, {".env": "KEY=TRACKED\n"}, "oops")
        result = self.run_check(commit=commit)
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertIn(".env", result.reason)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(self.ssh_calls(), [])

    def test_unknown_check_or_repository_is_refused(self) -> None:
        """Only checks from the table, only repositories from the allowlist."""
        self.assertEqual(self.run_check("rm -rf /").exit_code, buildbox.EXIT_UNAVAILABLE)
        other = self.tmp / "other"
        commit = make_repo(other)
        self.assertEqual(buildbox.execute_run(self.cfg, other, commit, "frontend-full").exit_code,
                         buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)

    def test_what_comes_back_is_only_text_and_a_number(self) -> None:
        """Escape sequences are stripped from the log; a connection loss interrupts the run."""
        self.box_answers(exit_code=0, stdout="\x1b[31mred\x1b[0m \x1b]0;title\x07plain\x00\n")
        result = self.run_check()
        text = result.log_path.read_bytes()
        self.assertIn(b"red plain", text)
        self.assertNotIn(b"\x1b", text)
        self.assertNotIn(b"\x00", text)
        self.box_answers(exit_code=255)
        self.assertEqual(self.run_check().result, "interrupted")

    def test_a_box_that_reports_another_tree_is_not_believed(self) -> None:
        """The tree hash the box prints must be the one the host packed."""
        (self.ssh_dir / "rules.json").write_text('[{"match": "run.sh", "exit": 0, "stdout": "BUILDBOX-TREE ' + "0" * 40 + '\\n"}]')
        result = self.run_check()
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertIn("tree", result.reason)

    def test_eight_bit_controls_and_direction_overrides_are_stripped(self) -> None:
        """U+009B starts an escape sequence in some terminals, U+202E turns the text after it
        around. Neither gets into a log, nor do the bytes that would form them once cleaned."""
        def kept(data: bytes) -> str:
            out = io.BytesIO()
            buildbox.copy_log(io.BytesIO(data), out)
            return out.getvalue().decode()

        every = "".join(map(chr, [*range(0x80, 0xA0), *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x61C]))
        self.assertEqual(kept(f"a{every}b\n".encode()), "ab\n")
        self.assertEqual(kept("\x9b31mred\x9b0m \x9d0;title\x9cplain\n".encode()), "red plain\n")
        self.assertEqual(kept("проверка – «да» \u00a0 é 漢字 🙂\n".encode()), "проверка – «да» \u00a0 é 漢字 🙂\n")
        for data in (b"a\x9b31m\n", b"a\xc2\x00\x9b31m\n", b"a\xc2\x1b[0m\x9b31m\n", b"a" * 65535 + b"\xc2\x9b31m\n"):
            text = kept(data)
            self.assertEqual([c for c in text if "\x7f" <= c < "\xa0"], [], data[-12:])

    def test_a_line_of_unfinished_sequences_is_cleaned_in_no_time(self) -> None:
        """The box may send anything; 40 MB of this must not keep the host busy for hours."""
        for start in ("\x9d", "\x9b", "\x1b]", "\x1b["):
            began = time.monotonic()
            buildbox.copy_log(io.BytesIO((start * 100_000).encode() + b"\n"), io.BytesIO())
            self.assertLess(time.monotonic() - began, 2, ascii(start))

    def test_a_long_line_keeps_its_letters(self) -> None:
        """Lines are read in pieces; a letter on the border of two is not lost."""
        for shift in range(2):
            line = "x" * shift + "ж" * 100_000 + "\n"
            out = io.BytesIO()
            buildbox.copy_log(io.BytesIO(line.encode()), out)
            self.assertEqual(out.getvalue().decode(), line)

    def test_log_is_capped(self) -> None:
        """A flood from the box cannot fill the disk."""
        out = io.BytesIO()
        kept = buildbox.copy_log(io.BytesIO(b"x" * 200 + b"\n" + b"y" * 5000), out, cap=1000)
        self.assertLessEqual(kept, 1000)
        self.assertLess(len(out.getvalue()), 1100)
        self.assertIn(b"truncated", out.getvalue())

    def test_provider_answers_with_passwords_are_never_logged(self) -> None:
        """The server record carries a password: it must not reach logs, ledger or files."""
        self.box_answers()
        with self.assertLogs("buildbox", level=logging.DEBUG) as captured:
            self.run_check()
            buildbox.show(self.cfg)
        self.assertNotIn(SECRET_PASSWORD, "\n".join(captured.output))
        for path in self.cfg.state_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET_PASSWORD.encode(), path.read_bytes(), path)


if __name__ == "__main__":
    unittest.main()
