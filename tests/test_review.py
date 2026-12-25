"""Regression tests: ways an ownership, packing or record rule could be broken."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from unittest import mock

from fake_provider import FakeProvider
from helpers import ROOT, Harness, commit_files, git, make_repo

import buildbox

spec = importlib.util.spec_from_file_location("remote_check", ROOT / "tools" / "remote-check.py")
remote_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remote_check)

TICK = 300


class ReviewHarness(Harness):
    """Shared helpers of the review tests."""

    def alerts(self) -> list[dict]:
        """Owner alerts written so far."""
        path = self.cfg.state_dir / "alerts.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def ticks(self, count: int) -> None:
        """Run the reaper count times, five minutes apart."""
        for _ in range(count):
            self.clock.advance(TICK)
            buildbox.reap(self.cfg)


class RedirectTest(ReviewHarness):
    """The provider key never follows a redirect."""

    def test_a_redirect_is_refused_and_the_key_stays_at_the_first_origin(self) -> None:
        """A 307 to another origin ends the call; the second origin never sees a request."""
        other = FakeProvider()
        self.provider.redirect_to = other.start()
        self.addCleanup(other.stop)
        with self.assertRaises(buildbox.ProviderError) as caught:
            buildbox.Provider(self.cfg).list_servers()
        self.assertFalse(caught.exception.refused, "a redirect proves nothing about what the provider did")
        self.assertEqual(other.seen_keys, [])
        self.assertEqual(other.requests, [])


class RefusalWordsTest(ReviewHarness):
    """A refused order says what was refused and why, and nothing else of the answer."""

    def refuse(self, answer: object) -> str:
        """The text of the error when an order gets this answer with status 400."""
        self.provider.handle = lambda *_: (400, answer)
        with self.assertRaises(buildbox.ProviderError) as caught:
            buildbox.Provider(self.cfg).create_server("mac-build-1", 1)
        self.assertTrue(caught.exception.refused)
        return str(caught.exception)

    def test_the_reason_is_named_without_the_rest_of_the_answer(self) -> None:
        key = buildbox.Provider(self.cfg)._key()
        said = self.refuse({"errors": [{"code": 7, "message": f"Limit of\nservers {key}"}], "password": "hidden-pw"})
        self.assertEqual(said, "POST /servers: HTTP 400 – Limit of servers ***")

    def test_an_answer_of_another_shape_leaves_the_status(self) -> None:
        for answer in ({}, [], {"errors": "text"}, {"errors": [1]}, {"errors": None}, {"errors": [{}]}):
            with self.subTest(answer=answer):
                self.assertEqual(self.refuse(answer), "POST /servers: HTTP 400")


class OwnershipTest(ReviewHarness):
    """A server is deleted only when its name AND its provider id are the ones of the ledger."""

    def test_a_server_with_our_name_and_another_id_is_never_deleted(self) -> None:
        """The ledger knows id A; the listing shows the same name with id B: alert, no DELETE."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        entry = next(iter(self.ledger().servers.values()))
        with self.provider.lock:
            self.provider.servers.clear()
        other = self.provider.add_server(entry.name)
        self.assertNotEqual(other, entry.server_id)
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.ticks(3)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(self.provider.names(), [entry.name])
        self.assertIn(f"untracked:{other}", [a["key"] for a in self.alerts()])

    def test_an_unanswered_order_does_not_adopt_late_servers_of_the_same_name(self) -> None:
        self.provider.post_mode = "500_lost"
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        entry = next(iter(self.ledger().servers.values()))
        self.clock.advance(6 * 3600)
        stranger = self.provider.add_server(entry.name)  # created six hours after the order
        self.ticks(3)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertIsNone(self.ledger().servers[entry.name].server_id)
        self.assertIn(f"untracked:{stranger}", [a["key"] for a in self.alerts()])
        ours = self.provider.add_server(entry.name, created=entry.created + 5)
        self.ticks(1)
        self.assertIsNone(self.ledger().servers[entry.name].server_id)
        self.assertIn(f"untracked:{ours}", [a["key"] for a in self.alerts()])
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)

    def test_a_server_without_a_creation_time_is_not_adopted(self) -> None:
        """No readable creation time in the listing: nothing proves the server is ours."""
        self.provider.post_mode = "500_lost"
        self.box_answers()
        self.run_check()
        entry = next(iter(self.ledger().servers.values()))
        server_id = self.provider.add_server(entry.name, created=entry.created)
        with self.provider.lock:
            del self.provider.servers[server_id]["created"]
        self.ticks(3)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)

    def test_the_name_of_the_creation_time_field_comes_from_the_config(self) -> None:
        """Another field name at the provider is a line in the config file, not a code change."""
        config = self.tmp / "config.toml"
        config.write_text('created_field = "date_created"\n')
        self.assertEqual(buildbox.load_config(config).created_field, "date_created")
        self.assertEqual(buildbox.Config().created_field, "created")
        self.provider.created_field = self.cfg.created_field = "date_created"
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)

    def test_an_order_whose_server_shows_no_creation_time_stops_at_once_and_tells_the_owner(self) -> None:
        """The listing has our name but nothing proves the server is ours: no adoption, no
        ten minutes of waiting, no delete; the order stays reserved and the owner is told how to end it."""
        self.provider.created_field = ""
        self.box_answers()
        before = self.clock.now()
        result = self.run_check()
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertLess(self.clock.now() - before, buildbox.ORDER_SEARCH_SECONDS)
        entry = next(iter(self.ledger().servers.values()))
        self.assertEqual((entry.state, entry.server_id), ("LOST", None))
        told = [a for a in self.alerts() if a["key"].startswith("unadoptable:")]
        self.assertEqual(len(told), 1)
        self.assertIn("created_field", told[0]["text"])
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(len(buildbox.existing(self.ledger())), 1)
        with self.assertLogs(buildbox.log, "WARNING") as logs:
            buildbox.show(self.cfg)
        self.assertTrue([line for line in logs.output if "creation time" in line])

class UnresolvedOrderTest(ReviewHarness):
    """An order without a known outcome keeps its slot."""

    def lost_order(self) -> buildbox.Server:
        """An order the provider took without ever answering or listing; returns its entry."""
        self.provider.post_mode = "500_lost"
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.provider.post_mode = "ok"
        return next(iter(self.ledger().servers.values()))

    def test_an_unresolved_order_keeps_its_slot_until_a_human_clears_it(self) -> None:
        """More than a day later the slot is still taken: with the other one busy no third order."""
        entry = self.lost_order()
        self.clock.advance(26 * 3600)
        buildbox.reap(self.cfg)
        now = self.clock.now()
        busy = buildbox.Server(name="busy", slot=3 - entry.slot, state="READY", created=now, lease_until=now + 9999,
                               server_id="s", ip="i", runs={"r": buildbox.RunSlot(16, os.getpid(), now + 9999)})
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.servers["busy"] = busy
        ledger = self.ledger()
        self.assertIn(entry.name, ledger.servers)
        check = buildbox.CHECKS["frontend-full"]
        self.assertEqual(buildbox.admit(ledger, check, now, waited=9999).action, "wait")
        with self.assertRaises(buildbox.LimitError):
            buildbox.new_intent(ledger, now)
        self.assertEqual(buildbox.clear_order(self.cfg, "busy"), 2, "a server that was seen is not cleared by hand")
        self.assertEqual(buildbox.clear_order(self.cfg, entry.name), 0)
        ledger = self.ledger()
        self.assertNotIn(entry.name, ledger.servers)
        self.assertEqual(buildbox.admit(ledger, check, now, waited=9999).action, "order")

    def test_a_late_server_after_ledger_rebuild_is_left_alone(self) -> None:
        entry = self.lost_order()
        self.clock.advance(25 * 3600)
        (self.cfg.state_dir / "ledger.json").write_text('{"v": 1, "servers": {"x": ')
        server_id = self.provider.add_server(entry.name, created=entry.created + 2)
        self.ticks(2)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(self.provider.names(), [entry.name])
        self.assertIn(f"untracked:{server_id}", [a["key"] for a in self.alerts()])

    def test_the_owner_is_told_once_after_an_hour(self) -> None:
        """The alert names the server and the command that frees the slot."""
        entry = self.lost_order()
        buildbox.reap(self.cfg)
        self.assertEqual([a for a in self.alerts() if a["key"].startswith("order-unresolved")], [])
        self.clock.advance(3600)
        buildbox.reap(self.cfg)
        buildbox.reap(self.cfg)
        told = [a for a in self.alerts() if a["key"].startswith("order-unresolved")]
        self.assertEqual(len(told), 1)
        self.assertIn(entry.name, told[0]["text"])
        self.assertIn("clear", told[0]["text"])

    def test_clear_refuses_an_order_whose_server_is_listed(self) -> None:
        """The order slot stays reserved while the provider lists the name."""
        entry = self.lost_order()
        self.provider.add_server(entry.name, created=entry.created + 2)
        self.assertEqual(buildbox.clear_order(self.cfg, entry.name), 2)
        self.assertIn(entry.name, self.ledger().servers)


class RecoveryTest(ReviewHarness):
    """A broken ledger is rebuilt; a silent reaper stops orders and is reported."""

    def daemon(self) -> buildbox.Daemon:
        job = self.tmp / "jobs" / "j1"
        job.mkdir(parents=True)
        (job / "worktree.json").write_text(json.dumps({"path": str(self.repo)}))
        self.cfg.jobs_glob = str(self.tmp / "jobs" / "*" / "worktree.json")
        return buildbox.Daemon(self.cfg)

    def break_ledger(self) -> None:
        (self.cfg.state_dir / "ledger.json").write_text('{"v": 1, "servers": {"x": ')

    def test_the_order_is_in_the_journal_before_it_is_sent(self) -> None:
        """The journal line of an order exists at the moment the POST leaves."""
        seen: list[list[str]] = []
        original = buildbox.Provider.create_server

        def spy(provider: buildbox.Provider, name: str, key_id: int) -> None:
            seen.append([r["name"] for r in buildbox.read_journal(self.cfg) if r["event"] == "post"])
            seen.append([name])
            original(provider, name, key_id)

        buildbox.Provider.create_server = spy
        self.addCleanup(setattr, buildbox.Provider, "create_server", original)
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(seen[0], seen[1])

    def test_a_broken_ledger_is_rebuilt_from_the_journal_and_the_listing(self) -> None:
        """Our server (journal name and id) is back in the ledger and deleted when its lease ends;
        a server with our prefix that the journal does not know is reported, never deleted."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        entry = next(iter(self.ledger().servers.values()))
        self.provider.add_server("rent-build-foreign")
        self.break_ledger()
        self.assertEqual(buildbox.reap(self.cfg), 0)
        rebuilt = self.ledger().servers
        self.assertEqual(list(rebuilt), [entry.name])
        self.assertEqual(rebuilt[entry.name].server_id, entry.server_id)
        self.assertNotEqual(rebuilt[entry.name].state, "READY", "a recovered server gets no new run")
        self.assertTrue(list(self.cfg.state_dir.glob("ledger.broken-*")), "the broken file is kept for a look")
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("ledger-rebuilt")]), 1)
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.ticks(3)
        self.assertEqual(self.provider.names(), ["rent-build-foreign"])
        self.assertEqual(self.provider.count("DELETE", "/servers/"), self.provider.count("DELETE", "/servers/srv1"))

    def test_a_rebuilt_server_keeps_twenty_minutes_for_a_run_nobody_remembers(self) -> None:
        """A broken ledger forgets the runs in flight, so a recovered server is not cut to the idle time."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        self.break_ledger()
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.clock.advance(19 * 60)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        text = " ".join(a["text"] for a in self.alerts())
        self.assertIn("удаляются через 20 минут", text)
        self.clock.advance(2 * 60)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)

    def test_a_rebuilt_ledger_keeps_an_unanswered_order_reserved(self) -> None:
        """An order sent but never seen is in the journal: after the rebuild it still holds its slot."""
        self.provider.post_mode = "500_lost"
        self.box_answers()
        self.run_check()
        name = next(iter(self.ledger().servers))
        self.break_ledger()
        self.assertEqual(buildbox.reap(self.cfg), 0)
        ledger = self.ledger()
        self.assertEqual([s.name for s in buildbox.existing(ledger)], [name])
        self.assertIsNone(ledger.servers[name].server_id)

    def test_a_missing_ledger_with_an_open_order_is_rebuilt_like_a_broken_one(self) -> None:
        """The file is gone, orders.jsonl is not: nothing is ordered, then our server is taken back
        into the ledger and deleted when its lease ends."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        entry, = self.ledger().servers.values()
        (self.cfg.state_dir / "ledger.json").unlink()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 1, "a second order on top of a forgotten server")
        self.assertEqual(buildbox.reap(self.cfg), 0)
        rebuilt, = self.ledger().servers.values()
        self.assertEqual((rebuilt.name, rebuilt.server_id, rebuilt.state), (entry.name, entry.server_id, "LEGACY"))
        told, = [a["text"] for a in self.alerts() if a["key"].startswith("ledger-rebuilt")]
        self.assertIn("пропал", told)
        self.clock.advance(buildbox.REBUILT_LEASE_SECONDS + 1)
        self.ticks(3)
        self.assertEqual(self.provider.names(), [])
        self.assertEqual(self.ledger().servers, {})

    def test_a_missing_ledger_without_an_open_order_is_an_empty_one(self) -> None:
        """A first start, and a state folder whose servers are all closed."""
        self.assertEqual(self.ledger().servers, {})
        self.box_answers()
        self.run_check()
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.ticks(3)
        (self.cfg.state_dir / "ledger.json").unlink()
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.assertEqual(self.ledger().servers, {})
        self.assertEqual([a for a in self.alerts() if a["key"].startswith("ledger-rebuilt")], [])

    def test_a_closed_server_does_not_come_back_from_the_journal(self) -> None:
        """Deleted and confirmed gone: the journal says closed, a rebuild does not reserve its slot."""
        self.box_answers()
        self.run_check()
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.ticks(3)
        self.assertEqual(self.provider.names(), [])
        self.break_ledger()
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.assertEqual(self.ledger().servers, {})

    def test_the_daemon_refuses_and_alerts_when_the_reaper_is_silent(self) -> None:
        """Fifteen minutes without a reaper tick: requests get 75 and the owner is told once."""
        daemon = self.daemon()
        self.box_answers()
        self.reaper_alive()
        self.clock.advance(buildbox.REAPER_MAX_SILENCE_SECONDS + 1)
        daemon.tick()  # no request at all: the daemon still notices
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("reaper-silent")]), 1)
        folder = self.repo / ".buildbox" / "req"
        folder.mkdir(parents=True)
        (folder / "r1.json").write_text(json.dumps({"v": 1, "check": "frontend-full", "dirty": False,
                                                    "commit": self.commit}))
        daemon.tick()
        daemon.join()
        answer = json.loads((self.repo / ".buildbox" / "res" / "r1" / "result.json").read_text())
        self.assertEqual(answer["exit_code"], buildbox.EXIT_UNAVAILABLE)
        self.assertIn("reaper", answer["reason"])
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("reaper-silent")]), 1)

    def test_a_reaper_that_goes_silent_during_the_measurement_gets_no_booking(self) -> None:
        """Asking the servers for their load takes seconds: freshness is looked at again before
        a server is booked or ordered."""
        measure = buildbox.measure

        def slow_measure(cfg: buildbox.Config, scripts_hash: str) -> dict:
            self.clock.advance(2)
            return measure(cfg, scripts_hash)

        for standing in (False, True):
            with self.subTest(standing_server=standing):
                self.reaper_alive()
                if standing:
                    buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "first")
                    buildbox.release(self.cfg, next(iter(self.ledger().servers)), "first")
                    self.reaper_alive()
                orders = self.provider.count("POST", "/servers")
                self.clock.advance(buildbox.REAPER_MAX_SILENCE_SECONDS - 1)
                with patch.object(buildbox, "measure", slow_measure), \
                        self.assertRaisesRegex(buildbox.Unavailable, "reaper"):
                    buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "late")
                self.assertEqual(self.provider.count("POST", "/servers"), orders)
                self.assertFalse([s for s in self.ledger().servers.values() if "late" in s.runs])
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("reaper-silent")]), 1)

    def test_show_fails_and_alerts_when_the_reaper_is_silent(self) -> None:
        """`show` is green only with a living reaper."""
        self.reaper_alive()
        self.assertEqual(buildbox.show(self.cfg), 0)
        self.clock.advance(buildbox.REAPER_MAX_SILENCE_SECONDS + 1)
        self.assertEqual(buildbox.show(self.cfg), 1)
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("reaper-silent")]), 1)

    def test_docs_say_that_nothing_at_the_provider_expires_a_server(self) -> None:
        """The owner must know that our timer is the only cleaner."""
        text = (ROOT / "docs" / "problems.md").read_text()
        self.assertIn("no provider-side expiry", text)


class PackingTest(unittest.TestCase):
    """The archive holds the commit and nothing the secret check did not see."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.tmp / "repo"
        self.commit = make_repo(self.repo, {"a.txt": "1\n"})

    def contents(self, packed: buildbox.Packed) -> bytes:
        """Names and bytes of everything in the archive."""
        blob = b""
        with tarfile.open(packed.tar) as tar:
            for member in tar.getmembers():
                blob += member.name.encode() + b"\n"
                if member.isfile():
                    blob += tar.extractfile(member).read()
        return blob

    def test_a_file_staged_after_the_scan_never_reaches_the_archive(self) -> None:
        """A `.env` staged in the worktree between the path scan and the capture stays at home."""
        (self.repo / ".env").write_text("KEY=STAGED-SECRET\n")
        git(self.repo, "add", "-f", ".env")
        (self.repo / "a.txt").write_text("2\n")
        try:
            packed = buildbox.pack_commit(self.repo, self.commit, self.tmp / "out", dirty_from=self.repo)
        except buildbox.Unavailable:
            return  # refusing the whole run is as good
        blob = self.contents(packed)
        self.assertNotIn(b"STAGED-SECRET", blob)
        self.assertNotIn(b".env", blob)
        self.assertEqual((packed.src / "a.txt").read_text(), "2\n", "the tracked change still travels")

    def test_git_templates_and_user_config_stay_out_of_the_archive(self) -> None:
        """Neither an init template nor the user's git config leaves a trace in the packed `.git`."""
        template = self.tmp / "template"
        (template / "hooks").mkdir(parents=True)
        (template / "config").write_text("[marker]\n\tvalue = TEMPLATE-MARKER\n")
        (template / "hooks" / "post-checkout").write_text("#!/bin/sh\necho TEMPLATE-MARKER\n")
        home = self.tmp / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(f"[init]\n\ttemplateDir = {template}\n[marker]\n\tuser = USER-MARKER\n")
        with mock.patch.dict(os.environ, {"GIT_TEMPLATE_DIR": str(template), "HOME": str(home)}):
            packed = buildbox.pack_commit(self.repo, self.commit, self.tmp / "out")
        blob = self.contents(packed)
        self.assertNotIn(b"TEMPLATE-MARKER", blob)
        self.assertNotIn(b"USER-MARKER", blob)
        self.assertNotIn(b"hooks", blob)

    def test_the_packed_file_list_itself_is_scanned(self) -> None:
        """Packing refuses when the list of what it packed names a secret-like file."""
        commit = commit_files(self.repo, {"config/.env.production": "KEY=TRACKED\n"}, "oops")
        with self.assertRaises(buildbox.Unavailable) as caught:
            buildbox.pack_commit(self.repo, commit, self.tmp / "out")
        self.assertIn("config/.env.production", str(caught.exception))

    def test_a_stalled_git_ends_at_the_deadline(self) -> None:
        """A git that hangs is killed and the run answers «unavailable»."""
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "git").write_text("#!/bin/sh\nsleep 8\n")
        (fake / "git").chmod(0o755)
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"PATH": f"{fake}:{os.environ['PATH']}"}), \
                mock.patch.object(buildbox, "GIT_TIMEOUT_SECONDS", 0.5, create=True), \
                self.assertRaises(buildbox.Unavailable):
            buildbox._git(self.tmp, "status")
        self.assertLess(time.monotonic() - started, 5)


class PayloadTest(ReviewHarness):
    """What gets signed is the definition the server really had, not the one on disk later."""

    def setUp(self) -> None:
        super().setUp()
        box = self.tmp / "box"
        shutil.copytree(self.cfg.box_dir, box, ignore=shutil.ignore_patterns("__pycache__"))
        self.cfg.box_dir = box

    def test_provision_refuses_symlinks_in_the_payload(self) -> None:
        server = buildbox.Server("test", 1, buildbox.PROVISIONING, self.clock.now(),
                                 self.clock.now() + 60, ip="10.0.0.1")
        nested = self.cfg.box_dir / "nested"
        nested.mkdir()
        for name, target in (("file", self.repo / "package.json"), ("directory", self.repo),
                             ("dangling", self.tmp / "missing"), ("__pycache__", self.repo)):
            with self.subTest(name=name):
                link = nested / name
                link.symlink_to(target)
                try:
                    with self.assertRaisesRegex(buildbox.BoxError, "symlink"):
                        buildbox.provision(self.cfg, server)
                finally:
                    link.unlink()
        self.assertFalse(any(call["stdin"] for call in self.ssh_calls()))

    def test_a_definition_deployed_during_the_run_does_not_get_the_stamp(self) -> None:
        """Green run of definition A, definition B lands while A runs: verify refuses."""
        before = buildbox.box_hash(self.cfg)
        original = buildbox.ssh

        def deploy_meanwhile(cfg: buildbox.Config, server: buildbox.Server, command: str, **kwargs: object) -> int:
            if "run.sh" in command:
                with (cfg.box_dir / "check-frontend-full.sh").open("a") as out:
                    out.write("false  # definition B\n")
            return original(cfg, server, command, **kwargs)

        buildbox.ssh = deploy_meanwhile
        self.addCleanup(setattr, buildbox, "ssh", original)
        self.box_answers()
        result = self.run_check()
        self.assertEqual(result.exit_code, 0)
        self.assertNotEqual(buildbox.box_hash(self.cfg), before)
        ok, reason = buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")
        self.assertFalse(ok)
        self.assertIn("definition", reason)

    def test_the_digest_of_the_installed_payload_travels_with_the_run(self) -> None:
        """The server is told which payload it must have; the record names the same digest."""
        digest = buildbox.box_hash(self.cfg)
        self.box_answers()
        result = self.run_check()
        commands = [c["command"] for c in self.ssh_calls()]
        self.assertTrue([c for c in commands if "/opt/buildbox.payload" in c and digest in c], "written at first boot")
        run = next(c for c in commands if "run.sh" in c)
        self.assertTrue(run.endswith(f" {digest}"), run)
        self.assertEqual(json.loads(result.stamp.read_text())["payload"], digest)
        self.assertEqual(self.ledger().servers[result.server].box_hash, digest)

    def test_a_server_with_another_payload_is_not_believed(self) -> None:
        """The box answers «another payload» (exit 79): no result, the job runs locally."""
        self.box_answers(exit_code=79)
        result = self.run_check()
        self.assertEqual((result.exit_code, result.result), (buildbox.EXIT_UNAVAILABLE, "unavailable"))

    def test_the_wrapper_checks_the_payload_before_it_touches_anything(self) -> None:
        """run.sh takes a fourth argument, a sha256, and compares it with the installed digest."""
        text = (ROOT / "box" / "run.sh").read_text()
        self.assertIn("/opt/buildbox.payload", text)
        self.assertIn("exit 79", text)
        done = subprocess.run(["bash", str(ROOT / "box" / "run.sh"), "261212-101500-abc123", "frontend-full", "600",
                               "not-a-digest"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 64, done.stdout + done.stderr)


class LatestOutcomeTest(ReviewHarness):
    """One record per repository, commit and check holds the latest outcome, under a lock."""

    def outcome(self, word: str, started: float, finished: float) -> buildbox.RunResult:
        """A finished clean run as execute_run would hand it to update_stamp."""
        log_path = self.cfg.state_dir / "logs" / f"{word}-{int(started)}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("log\n")
        result = buildbox.RunResult(
            run_id=f"{word}-{int(started)}", exit_code=0 if word == "passed" else 1, result=word,
            log_path=log_path, commit=self.commit, check="frontend-full", server="s", started=started,
            finished=finished, repo=str(buildbox.repo_root(self.repo)),
            tree=git(self.repo, "rev-parse", f"{self.commit}^{{tree}}"))
        result.payload = buildbox.box_hash(self.cfg)
        result.completion = (result.run_id, result.commit, result.exit_code)
        return result

    def verify(self) -> tuple[bool, str]:
        return buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")

    def test_an_older_green_writer_does_not_undo_a_newer_red(self) -> None:
        """Green ran 0-100 s, red 50-200 s; the green writer comes last: the record stays red."""
        now = self.clock.now()
        buildbox.update_stamp(self.cfg, self.outcome("failed", now + 50, now + 200))
        buildbox.update_stamp(self.cfg, self.outcome("passed", now, now + 100))
        self.clock.advance(300)
        ok, reason = self.verify()
        self.assertFalse(ok)
        self.assertIn("red", reason)

    def test_a_red_run_is_kept_as_a_signed_record(self) -> None:
        """Red is not the absence of a file: it is the latest outcome, signed like a green one."""
        self.box_answers(exit_code=1)
        result = self.run_check()
        self.assertIsNone(result.stamp, "a red run never hands out a green record")
        path = buildbox.stamp_path(self.cfg, result.repo, result.commit, result.check)
        record = json.loads(path.read_text())
        self.assertEqual((record["result"], record["exit_code"]), ("failed", 1))
        self.assertEqual(record["mac"], buildbox._mac(buildbox.stamp_key(self.cfg), record))
        self.assertEqual(self.verify(), (False, "the latest run of this commit and check was red"))

    def test_a_green_run_that_began_after_the_red_one_ended_counts(self) -> None:
        """A later full run decides; an overlapping one does not."""
        now = self.clock.now()
        buildbox.update_stamp(self.cfg, self.outcome("failed", now, now + 100))
        buildbox.update_stamp(self.cfg, self.outcome("passed", now + 90, now + 190))
        self.clock.advance(400)
        self.assertFalse(self.verify()[0], "the green run overlapped the red one")
        buildbox.update_stamp(self.cfg, self.outcome("passed", now + 200, now + 300))
        self.assertTrue(self.verify()[0])
        buildbox.update_stamp(self.cfg, self.outcome("failed", now + 250, now + 350))
        self.assertFalse(self.verify()[0], "a newer red wins over an older green")

    def test_writers_wait_for_the_lock_of_that_commit_and_check(self) -> None:
        """While somebody holds the lock of the record, no writer touches it."""
        now = self.clock.now()
        result = self.outcome("passed", now, now + 100)
        path = buildbox.stamp_path(self.cfg, result.repo, result.commit, result.check)
        path.parent.mkdir(parents=True)
        with open(f"{path}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            writer = threading.Thread(target=buildbox.update_stamp, args=(self.cfg, result))
            writer.start()
            writer.join(0.5)
            self.assertTrue(writer.is_alive(), "the writer must wait for the lock")
            self.assertFalse(path.exists())
            fcntl.flock(lock, fcntl.LOCK_UN)
            writer.join(10)
        self.assertTrue(path.exists())

    def test_the_accepted_risk_is_written_down(self) -> None:
        """Forgery by the same unix user on this host is accepted, and the docs say so."""
        self.assertIn("same unix user", (ROOT / "docs" / "problems.md").read_text())


class CommitBindingTest(ReviewHarness):
    """Request and answer are bound to the commit the job submitted."""

    def setUp(self) -> None:
        super().setUp()
        job = self.tmp / "jobs" / "j1"
        job.mkdir(parents=True)
        (job / "worktree.json").write_text(json.dumps({"path": str(self.repo)}))
        self.cfg.jobs_glob = str(self.tmp / "jobs" / "*" / "worktree.json")
        self.daemon = buildbox.Daemon(self.cfg)
        self.box_answers()
        self.reaper_alive()

    def answer(self, request_id: str) -> dict:
        self.daemon.tick()
        self.daemon.join()
        return json.loads((self.repo / ".buildbox" / "res" / request_id / "result.json").read_text())

    def test_the_request_names_the_commit_and_the_answer_is_for_it(self) -> None:
        """The client writes HEAD into the request; the daemon runs exactly that commit."""
        request_id = remote_check.submit(self.repo, "frontend-full", False)
        self.assertEqual(remote_check.head_of(self.repo), self.commit)
        answer = self.answer(request_id)
        self.assertEqual((answer["exit_code"], answer["commit"]), (0, self.commit))

    def test_a_head_that_moved_after_the_request_gets_no_green(self) -> None:
        """HEAD switched between submit and pick-up: the daemon answers 75, nothing runs."""
        request_id = remote_check.submit(self.repo, "frontend-full", False)
        commit_files(self.repo, {"b.txt": "new\n"}, "moved on")
        answer = self.answer(request_id)
        self.assertEqual(answer["exit_code"], buildbox.EXIT_UNAVAILABLE)
        self.assertIn("HEAD", answer["reason"])
        self.assertEqual([c for c in self.ssh_calls() if "run.sh" in c["command"]], [])

    def test_a_request_without_a_commit_is_refused(self) -> None:
        """An old client that names no commit cannot be bound to one: 75."""
        folder = self.repo / ".buildbox" / "req"
        folder.mkdir(parents=True)
        (folder / "old.json").write_text(json.dumps({"v": 1, "check": "frontend-full", "dirty": False}))
        self.assertEqual(self.answer("old")["exit_code"], buildbox.EXIT_UNAVAILABLE)

    def test_the_client_refuses_an_answer_for_another_commit(self) -> None:
        """A green answer that names another commit than the submitted one is exit 75."""
        self.assertEqual(remote_check.exit_code_of({"exit_code": 0, "commit": self.commit}, self.commit), 0)
        self.assertEqual(remote_check.exit_code_of({"exit_code": 0, "commit": "0" * 40}, self.commit), 75)
        self.assertEqual(remote_check.exit_code_of({"exit_code": 0}, self.commit), 75)
        self.assertEqual(remote_check.exit_code_of({"exit_code": 3, "commit": self.commit}, self.commit), 3)
        self.assertEqual(remote_check.exit_code_of({"exit_code": 75, "commit": ""}, self.commit), 75)
        self.assertEqual(remote_check.exit_code_of({"exit_code": True, "commit": self.commit}, self.commit), 75)


STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case $(basename "$0") in
  install) for a in "$@"; do case $a in /*) mkdir -p "$a" ;; esac; done ;;
  id) echo 4242 ;;
  systemd-run)
    for arg in "$@"; do
      case $arg in
        ExecStopPost=*) stop=${arg#ExecStopPost=} ;;
        /bin/bash) break ;;
      esac
      shift
    done
    "$@" || exit "$?"
    SERVICE_RESULT=success EXIT_CODE=exited EXIT_STATUS=0 $stop
    ;;
esac
exit 0
"""
RUN = "261212-101500-abc123"
RUN_USER = "bb-261212101500abc123"


class BoxIsolationTest(unittest.TestCase):
    """Every run has its own unix user on the server; its tree is closed to all others;
    the runner scripts and the logs root writes are out of its reach.

    run.sh is executed for real against a throwaway folder, with the commands that need root
    (useradd, install, chown, systemd-run, ...) replaced by recording stubs. What only a live
    server can show is listed in the report.
    """

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = self.tmp / "repo"
        self.commit = make_repo(repo)
        packed = buildbox.pack_commit(repo, self.commit, self.tmp / "packed")
        self.tree = packed.tree
        self.work, self.opt = self.tmp / "work", self.tmp / "opt" / "buildbox"
        (self.work / "in").mkdir(parents=True)
        shutil.copy(packed.tar, self.work / "in" / f"{RUN}.tar")
        self.opt.mkdir(parents=True)
        self.digest = "ab" * 32
        (self.tmp / "opt" / "buildbox.payload").write_text(self.digest + "\n")
        for name in ("run.sh", "run-unit.sh"):
            text = (ROOT / "box" / name).read_text()
            text = text.replace("/work", str(self.work)).replace("/opt/buildbox", str(self.opt))
            (self.opt / name).write_text(text)
        (self.opt / "check-frontend-full.sh").write_text('exit "$(cat "$STUB_CHECK_EXIT")"\n')
        stubs = self.tmp / "bin"
        stubs.mkdir()
        for name in ("useradd", "userdel", "pkill", "crontab", "find", "chown", "install", "systemd-run", "nft", "id"):
            (stubs / name).write_text(STUB)
            (stubs / name).chmod(0o755)
        self.log = self.tmp / "stub.log"
        self.check_exit = self.tmp / "check-exit"
        self.check_exit.write_text("0")
        self.env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(self.log),
                    "STUB_CHECK_EXIT": str(self.check_exit)}

    def run_wrapper(self, check: str = "frontend-full") -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.opt / "run.sh"), RUN, check, "600", self.digest],
                              capture_output=True, text=True, env=self.env, timeout=60)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_a_run_gets_its_own_user_and_a_tree_closed_to_everybody_else(self) -> None:
        """User first, then the tree handed to it with mode 700, the check as that user, and at
        the end the user and everything of the run are gone."""
        done = self.run_wrapper()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"BUILDBOX-TREE {self.tree}", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], f"BUILDBOX-COMPLETE {RUN} {self.commit} 0")
        calls = self.calls()
        run_dir = self.work / RUN
        created = next(i for i, c in enumerate(calls) if c.startswith("useradd "))
        self.assertTrue(calls[created].endswith(RUN_USER), calls[created])
        self.assertIn(f"--home-dir {run_dir}/home", calls[created])
        handed = next(i for i, c in enumerate(calls) if c == f"chown -R {RUN_USER}:{RUN_USER} {run_dir}/src")
        started = next(i for i, c in enumerate(calls) if c.startswith("systemd-run "))
        removed = next(i for i, c in enumerate(calls) if c == f"userdel {RUN_USER}")
        self.assertLess(created, handed)
        self.assertLess(handed, started)
        self.assertLess(started, removed)
        self.assertTrue(calls[started].endswith(f"run-unit.sh check {RUN} frontend-full {RUN_USER} {self.commit}"),
                        calls[started])
        self.assertIn(f"install -d -m 750 -o root -g {RUN_USER} {run_dir}", calls)
        self.assertIn(f"install -d -m 700 -o root -g root {run_dir}/logs", calls)
        self.assertIn(f"install -d -m 700 -o {RUN_USER} -g {RUN_USER} {run_dir}/home {run_dir}/tmp {run_dir}/report", calls)
        self.assertIn(f"pkill -KILL -u {RUN_USER}", calls)
        self.assertFalse(run_dir.exists(), "the tree of the run must be removed")
        self.assertFalse((self.work / "in" / f"{RUN}.tar").exists())
        self.assertNotIn("build:build", "\n".join(calls))

    def cancel(self) -> None:
        """Leave the mark the stop command leaves."""
        (self.work / "cancel").mkdir()
        (self.work / "cancel" / RUN).touch()

    def test_a_cancelled_run_does_not_start_its_unit(self) -> None:
        """The host asked to stop the run before run.sh got to start it."""
        self.cancel()
        done = self.run_wrapper()
        self.assertEqual(done.returncode, 125, done.stdout + done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], f"BUILDBOX-INTERRUPTED {RUN} {self.commit} cancelled")
        self.assertFalse([c for c in self.calls() if c.startswith("systemd-run ")])
        self.assertIn(f"userdel {RUN_USER}", self.calls())

    def test_a_run_cancelled_while_its_unit_starts_runs_no_check(self) -> None:
        """A stop between run.sh's look and the start of the unit finds no unit: the unit looks again."""
        self.cancel()
        (self.work / RUN / "logs").mkdir(parents=True)
        (self.opt / "check-frontend-full.sh").write_text(f'touch "{self.tmp}/ran"\n')
        done = subprocess.run(["bash", str(self.opt / "run-unit.sh"), "check", RUN, "frontend-full", RUN_USER,
                               self.commit], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse((self.tmp / "ran").exists())
        self.assertFalse((self.work / RUN / "logs" / "completion").exists())

    def test_the_tree_is_closed_before_any_code_of_the_run_starts(self) -> None:
        """Mode 700 on the tree is set before the check is started."""
        text = (ROOT / "box" / "run.sh").read_text()
        self.assertLess(text.index('chmod 700 "$D"'), text.index("systemd-run"))
        self.assertLess(text.index("BUILDBOX-TREE"), text.index("systemd-run"))

    def test_a_failed_check_still_removes_the_user(self) -> None:
        """Exit code of the check comes back, cleanup happens all the same."""
        self.check_exit.write_text("3")
        done = self.run_wrapper()
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], f"BUILDBOX-COMPLETE {RUN} {self.commit} 3")
        self.assertIn(f"userdel {RUN_USER}", self.calls())
        self.assertFalse((self.work / RUN).exists())

    def test_another_payload_touches_nothing(self) -> None:
        """A digest that is not the installed one: exit 79, no user, nothing unpacked."""
        (self.tmp / "opt" / "buildbox.payload").write_text("cd" * 32 + "\n")
        done = self.run_wrapper()
        self.assertEqual(done.returncode, 79, done.stdout + done.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.work / "in" / f"{RUN}.tar").exists())

    def test_no_script_runs_code_as_a_shared_user(self) -> None:
        """Nothing in box/ names the old shared user `build`; the user is always an argument."""
        for path in sorted((ROOT / "box").glob("*")):
            if path.is_file():
                text = path.read_text()
                for needle in ("build:build", "-o build", "--reuid build", "useradd -m -s /bin/bash build",
                               "/home/build"):
                    self.assertNotIn(needle, text, path.name)
        wrapper = (ROOT / "box" / "as-build.sh").read_text()
        self.assertIn('--reuid "$user" --regid "$user" --init-groups --reset-env', wrapper)
        for name in ("check-frontend-full.sh", "check-backend-full.sh"):
            self.assertIn("user=$2", (ROOT / "box" / name).read_text(), name)

    def test_the_runner_scripts_and_the_browser_cache_belong_to_root(self) -> None:
        """First boot leaves /opt/buildbox and the browser cache root-owned and not writable by a run."""
        source = (ROOT / "scripts" / "buildbox.py").read_text()
        self.assertIn("chown -R root:root /opt/buildbox && chmod -R go-w /opt/buildbox", source)
        self.assertIn("chown -R root:root /opt/ms-playwright && chmod -R a+rX,go-w /opt/ms-playwright", source)
        # A run writes only to a folder of its own, which links to the shared read-only copy.
        wrapper = (ROOT / "box" / "as-build.sh").read_text()
        self.assertIn("browsers=$home/ms-playwright", wrapper)
        self.assertIn('ln -s "$dir" "$browsers/"', wrapper)
        self.assertIn('PLAYWRIGHT_BROWSERS_PATH="$browsers"', wrapper)
        self.assertIn("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1", wrapper)

    def test_databases_of_the_parts_are_closed_to_other_runs(self) -> None:
        """Only root and the run that holds the backend lock reach the Postgres and Redis ports of
        the parts; the sockets of those clusters are closed; leftovers of Redis are flushed."""
        setup = (ROOT / "box" / "setup-be.sh").read_text()
        self.assertIn("unix_socket_permissions=0700", setup)
        self.assertIn("meta skuid != @allowed reject", setup)
        check = (ROOT / "box" / "check-backend-full.sh").read_text()
        self.assertIn("nft add element inet bbdb allowed", check)
        self.assertIn("flock", check)
        self.assertIn("nft delete element inet bbdb allowed", (ROOT / "box" / "run.sh").read_text())
        self.assertIn("flushall", (ROOT / "box" / "part.sh").read_text())

    def test_box_scripts_pass_shellcheck(self) -> None:
        """Static analysis of every script that runs as root on the server (when the tool is there)."""
        tool = shutil.which("shellcheck")
        if tool is None:
            self.skipTest("shellcheck is not installed")
        scripts = sorted(str(path) for path in (ROOT / "box").glob("*.sh"))
        done = subprocess.run([tool, "--severity=warning", *scripts], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)


if __name__ == "__main__":
    unittest.main()
