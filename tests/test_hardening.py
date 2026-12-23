"""Each case is a way a rule could be broken."""

from __future__ import annotations

import json
import os

from helpers import ROOT, Harness, git
from test_daemon import remote_check

import buildbox

BOX = ROOT / "box"


def open_fd_count() -> int:
    """Number of open file descriptors of this process; no /proc needed (macOS has none)."""
    count = 0
    for fd in range(1024):
        try:
            os.fstat(fd)
        except OSError:
            continue
        count += 1
    return count


class HardeningTest(Harness):
    """Host side."""

    def daemon(self) -> buildbox.Daemon:
        job = self.tmp / "jobs" / "j1"
        job.mkdir(parents=True)
        (job / "worktree.json").write_text(json.dumps({"path": str(self.repo)}))
        self.cfg.jobs_glob = str(self.tmp / "jobs" / "*" / "worktree.json")
        return buildbox.Daemon(self.cfg)

    def alerts(self) -> list[dict]:
        path = self.cfg.state_dir / "alerts.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_the_daemon_writes_nothing_into_the_git_folder_of_a_worktree(self) -> None:
        """A job controls its `.git`; a link planted there must not make the daemon write elsewhere."""
        victim = self.tmp / "victim.json"
        victim.write_text('{"keep": "me"}')
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.unlink(missing_ok=True)
        os.symlink(victim, exclude)
        daemon = self.daemon()
        self.box_answers()
        request_id = remote_check.submit(self.repo, "frontend-full", False)
        self.reaper_alive()
        daemon.tick()
        daemon.join()
        result = json.loads((self.repo / ".buildbox" / "res" / request_id / "result.json").read_text())
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(victim.read_text(), '{"keep": "me"}')
        self.assertEqual(git(self.repo, "status", "--porcelain"), "", "the client keeps the spool out of git status")

    def test_a_folder_named_like_a_request_is_ignored_and_leaks_nothing(self) -> None:
        """A directory `x.json` in the spool is not a request; ticks do not pile up open files or answers."""
        trap = self.repo / ".buildbox" / "req" / "x.json"
        trap.mkdir(parents=True)
        (trap / "inner").write_text("x")
        daemon = self.daemon()
        daemon.tick()
        before = open_fd_count()
        for _ in range(30):
            daemon.tick()
        self.assertLessEqual(open_fd_count(), before)
        self.assertFalse((self.repo / ".buildbox" / "res").exists())

    def test_a_broken_ledger_is_reported_not_guessed(self) -> None:
        """Nothing is ordered on a ledger that cannot be read; the reaper sets it aside, rebuilds
        it from the journal of orders and tells the owner once."""
        self.cfg.state_dir.mkdir(parents=True)
        (self.cfg.state_dir / "ledger.json").write_text('{"v": 1, "servers": {}}\n.buildbox/\n')
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("ledger-rebuilt")]), 1)
        self.assertEqual(self.ledger().servers, {})

    def test_no_order_without_a_living_reaper(self) -> None:
        """A server is only ordered when the watcher ticked within the last 15 minutes."""
        self.box_answers()
        result = buildbox.execute_run(self.cfg, self.repo, self.commit, "frontend-full")
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.reaper_alive()
        self.clock.advance(buildbox.REAPER_MAX_SILENCE_SECONDS + buildbox.BACKOFF_SECONDS + 1)
        result = buildbox.execute_run(self.cfg, self.repo, self.commit, "frontend-full")
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(self.ledger().servers, {})
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("reaper-silent")]), 1)
        self.clock.advance(buildbox.BACKOFF_SECONDS + 1)
        self.assertEqual(self.run_check().exit_code, 0)

    def test_power_off_is_tried_even_when_delete_itself_fails(self) -> None:
        """DELETE answers 500 for 15 minutes: the server is still powered off, and the alert does not claim more."""
        self.box_answers()
        self.run_check()
        self.provider.delete_mode = "500"
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        for _ in range(5):
            buildbox.reap(self.cfg)
            self.clock.advance(300)
        self.assertGreaterEqual(self.provider.count("POST", "/servers/srv1/power/off"), 1)
        stuck = [a for a in self.alerts() if a["key"].startswith("delete-stuck:")]
        self.assertEqual(len(stuck), 1)
        self.assertIn("удалите", stuck[0]["text"])

    def test_a_lost_order_counts_towards_the_limit_until_it_is_settled(self) -> None:
        """A server that may still appear takes a place, so a late one cannot be the third;
        an entry whose server was seen and vanished does not."""
        now = self.clock.now()
        ready = buildbox.Server(name="a", slot=1, state="READY", created=now, lease_until=now + 9999,
                                server_id="s", ip="i", runs={"r": buildbox.RunSlot(16, os.getpid(), now + 9999)})
        lost = buildbox.Server(name="b", slot=2, state="LOST", created=now, lease_until=now)
        ledger = buildbox.Ledger(servers={"a": ready, "b": lost})
        check = buildbox.CHECKS["frontend-full"]
        self.assertEqual(buildbox.admit(ledger, check, now + 200, waited=200).action, "wait")
        with self.assertRaises(buildbox.LimitError):
            buildbox.new_intent(ledger, now + 200)
        later = now + 2 * 3600
        ready.lease_until = later + 9999
        ready.runs["r"].deadline = later + 9999
        self.assertEqual(buildbox.admit(ledger, check, later, waited=200).action, "wait")
        lost.server_id = "seen-and-gone"
        self.assertEqual(buildbox.admit(ledger, check, later, waited=960).action, "order")

    def test_an_error_before_the_order_leaves_no_entry_and_no_long_wait(self) -> None:
        """An unreadable key file: 75 at once, no ORDERING entry that later runs wait half an hour for."""
        self.cfg.key_file.unlink()
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.ledger().servers, {})
        before = self.clock.now()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertLess(self.clock.now() - before, 60)

    def test_an_unclear_refusal_is_looked_for_by_name(self) -> None:
        """429 or a gateway error does not prove that nothing was created: adopt, never re-order."""
        self.provider.post_mode = "429_created"
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.assertEqual(len(self.provider.names()), 1)

    def test_run_deadline_covers_the_upload(self) -> None:
        """Cores stay reserved for the upload plus the check, so a live run is never pruned."""
        self.box_answers()
        self.run_check()
        check = buildbox.CHECKS["frontend-full"]
        server = buildbox.acquire(self.cfg, check, "probe")
        deadline = self.ledger().servers[server.name].runs["probe"].deadline
        self.assertGreaterEqual(deadline, self.clock.now() + check.timeout_seconds + buildbox.UPLOAD_TIMEOUT_SECONDS)

    def test_a_server_set_up_with_older_box_scripts_gets_no_new_run(self) -> None:
        """The signed record names the check definition, so a run must use a server that has it."""
        import shutil

        box = self.tmp / "box"
        shutil.copytree(self.cfg.box_dir, box, ignore=shutil.ignore_patterns("__pycache__"))
        self.cfg.box_dir = box
        self.box_answers()
        self.run_check()
        with (box / "check-frontend-full.sh").open("a") as out:
            out.write("true\n")
        result = self.run_check()
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 2)
        self.assertEqual(len([c for c in self.ssh_calls() if "setup.sh" in c["command"]]), 2)
        ok, reason = buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")
        self.assertTrue(ok, reason)

    def test_a_check_that_is_not_configured_on_the_server_is_not_a_red_check(self) -> None:
        """Exit 78 of the box means «not configured»: the job gets 75 and runs locally."""
        self.box_answers(exit_code=78)
        result = self.run_check("backend-full")
        self.assertEqual((result.exit_code, result.result), (buildbox.EXIT_UNAVAILABLE, "unavailable"))

    def test_box_scripts_keep_the_check_inside_its_unit(self) -> None:
        """No login session (`su -`) that would leave the run's unit; /work is root's; ssh's own
        failure code is never used by the wrapper."""
        for path in sorted(BOX.glob("*")):
            if path.is_file():
                self.assertNotIn("su - build", path.read_text(), path.name)
        self.assertIn("setpriv", (BOX / "as-build.sh").read_text())
        self.assertIn("install -d -o root -g root /work", (BOX / "setup.sh").read_text())
        self.assertIn("254", (BOX / "run.sh").read_text())
        runner_log = self.tmp / "runner.log"
        import backend_full

        argv = backend_full.build_argv(self.tmp, 11, "bb-user", "npm test", [])
        self.assertEqual(argv[:3], ["bash", "/opt/buildbox/as-build.sh", "bb-user"])
        self.assertIn(" && npm test", argv[3])
        self.assertNotIn("; npm test", argv[3])
        self.assertFalse(runner_log.exists())
