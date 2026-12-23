"""The reaper and the failure cases of ordering: no server is ever left behind,
and nothing outside the ledger is ever deleted."""

from __future__ import annotations

import json
import unittest

from helpers import Harness

import buildbox

TICK = 300


class LifecycleTest(Harness):
    """Every case runs against the fake provider with a fake clock."""

    def up(self) -> buildbox.Server:
        """One green run, so that one idle server is up; returns its ledger entry."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        return next(iter(self.ledger().servers.values()))

    def ticks(self, count: int) -> None:
        """Run the reaper count times, five minutes apart."""
        for _ in range(count):
            self.clock.advance(TICK)
            buildbox.reap(self.cfg)

    def alerts(self) -> list[dict]:
        """Owner alerts written so far."""
        path = self.cfg.state_dir / "alerts.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_idle_server_is_deleted_after_ten_minutes(self) -> None:
        """Nothing before 10 minutes without work, DELETE after."""
        self.up()
        self.clock.advance(9 * 60)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.clock.advance(2 * 60)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)

    def test_a_ready_server_waits_ten_minutes_for_its_first_run(self) -> None:
        """A reaper tick between «ready» and the first run leaves the server, and the run takes it."""
        self.reaper_alive()
        with buildbox.ledger_lock(self.cfg) as ledger:
            name = buildbox.new_intent(ledger, self.clock.now()).name
        buildbox.order_server(self.cfg, name)
        self.assertAlmostEqual(self.ledger().servers[name].lease_until, self.clock.now() + 10 * 60, delta=1)
        self.ticks(1)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "first").name, name)

    def test_a_run_longer_than_the_idle_time_keeps_its_server(self) -> None:
        """Ticks all through a run of the longest check: no DELETE; ten idle minutes later, one."""
        self.box_answers()
        original = buildbox.ssh

        def long_ssh(cfg, server, command, **kwargs):  # noqa: ANN001, ANN003, ANN202
            if "run.sh" in command:
                for _ in range(11):  # 55 minutes, a reaper tick every five
                    self.ticks(1)
                    self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
            return original(cfg, server, command, **kwargs)

        buildbox.ssh = long_ssh
        self.addCleanup(setattr, buildbox, "ssh", original)
        self.assertEqual(self.run_check("backend-full").exit_code, 0)
        self.ticks(2)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)

    def test_a_queued_run_takes_the_server_the_first_run_frees(self) -> None:
        """The second run does not fit beside the first; a tick between them deletes nothing."""
        self.reaper_alive()
        first = buildbox.acquire(self.cfg, buildbox.CHECKS["backend-full"], "first")
        self.clock.advance(15 * 60)  # five usual minutes left: waited out, no second server
        self.reaper_alive()

        def first_run_ends(seconds: float) -> None:
            self.clock.advance(seconds)
            if "first" in self.ledger().servers[first.name].runs:
                buildbox.release(self.cfg, first.name, "first")
                buildbox.reap(self.cfg)

        self.cfg.sleep = first_run_ends
        second = buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "second")
        self.assertEqual(second.name, first.name)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_deletion_is_confirmed_before_the_entry_is_closed(self) -> None:
        """A server can be hidden from the list while an accepted delete is still pending."""
        entry = self.up()
        self.provider.delete_mode = "hang"
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        buildbox.reap(self.cfg)
        self.assertEqual(self.ledger().servers[entry.name].state, "DELETING")
        with self.provider.lock:
            self.provider.servers[entry.server_id]["_hidden"] = 2
        self.ticks(2)
        self.assertIn(entry.name, self.ledger().servers)
        self.assertNotIn("closed", [r["event"] for r in buildbox.read_journal(self.cfg)])
        self.assertGreater(self.provider.count("GET", f"/servers/{entry.server_id}"), 0)

        self.provider.delete_mode = "ok"
        self.ticks(1)
        ledger = self.ledger()
        self.assertEqual(ledger.servers, {})
        self.assertEqual([h["name"] for h in ledger.history], [entry.name])
        self.assertEqual(buildbox.read_journal(self.cfg)[-1]["event"], "closed")
        self.assertEqual(self.provider.names(), [])

    def test_age_cap_deletes_a_server_whose_lease_still_runs(self) -> None:
        """Six hours is the end even when the lease says otherwise."""
        entry = self.up()
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.servers[entry.name].lease_until = self.clock.now() + 10 * 3600
        self.clock.advance(buildbox.MAX_AGE_SECONDS - 600)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.ticks(3)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)

    def test_a_server_outside_the_ledger_is_never_deleted(self) -> None:
        """Both foreign servers are reported and left alone."""
        self.provider.add_server("somebody-else")
        self.provider.add_server("rent-build-123-beef")
        self.up()
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.ticks(4)
        self.assertEqual(self.provider.names(), ["rent-build-123-beef", "somebody-else"])
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)
        unknown = [a for a in self.alerts() if a["key"].startswith(("unknown:", "untracked:"))]
        self.assertEqual(len(unknown), 2)

    def test_a_forgotten_server_alert_is_limited_to_once_per_hour(self) -> None:
        self.clock.t = self.clock.now() // 3600 * 3600 + 3590
        name = "rent-build-forgotten"
        self.provider.add_server(name, created=self.clock.now() - 42 * 60)
        self.provider.add_server("somebody-else")

        def paid_alerts() -> list[dict]:
            return [a for a in self.alerts() if "платный сервер вне учёта" in a["text"]]

        buildbox.reap(self.cfg)
        alerts = paid_alerts()
        self.assertEqual(len(alerts), 1)
        first = alerts[0]
        self.assertIn(name, first["text"])
        self.assertIn("42 мин", first["text"])
        self.clock.advance(20)  # crossed the hour, but it is too soon to alert again
        (self.cfg.state_dir / "ledger.json").write_text('{"v": 1, "servers": {}}')
        buildbox.reap(self.cfg)
        self.assertEqual(paid_alerts(), [first])
        self.clock.advance(3580)
        buildbox.reap(self.cfg)
        self.assertEqual(len(paid_alerts()), 2)
        self.assertEqual(self.provider.names(), sorted(["somebody-else", name]))
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)

    def test_foreign_servers_with_our_prefix_count_towards_the_limit(self) -> None:
        """Two servers that look like ours but are not in the ledger: no order."""
        self.provider.add_server("rent-build-1-aaaa")
        self.provider.add_server("rent-build-2-bbbb")
        self.box_answers()
        result = self.run_check()
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)

    def test_a_lost_order_is_found_by_name_and_not_repeated(self) -> None:
        """The provider answers 500 but creates the server: adopt it, never order again."""
        self.provider.post_mode = "500_created"
        self.provider.appear_after_lists = 3
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.assertEqual(len(self.provider.names()), 1)

    def test_an_order_that_never_appears_gives_75_without_a_second_order(self) -> None:
        """Ten minutes of looking, then the run gives up; the name stays owned."""
        self.provider.post_mode = "500_lost"
        self.box_answers()
        result = self.run_check()
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        entry = next(iter(self.ledger().servers.values()))
        self.assertEqual(entry.state, "LOST")

    def test_a_server_that_appears_late_is_reported_and_left_alone(self) -> None:
        self.provider.post_mode = "500_lost"
        self.box_answers()
        self.run_check()
        entry = next(iter(self.ledger().servers.values()))
        self.clock.advance(3 * 3600)
        self.provider.add_server(entry.name, created=entry.created + 1)  # made when ordered, listed late
        self.ticks(3)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(self.provider.names(), [entry.name])
        paid, = [a for a in self.alerts() if "платный сервер вне учёта" in a["text"]]
        self.assertIn(entry.name, paid["text"])

    def test_reaper_reports_a_server_after_an_order_crashes_before_recording_its_id(self) -> None:
        with buildbox.ledger_lock(self.cfg) as ledger:
            order = buildbox.new_intent(ledger, self.clock.now())
            order.posted = self.clock.now()
            buildbox.journal(self.cfg, "post", order.name, slot=order.slot)
        server_id = self.provider.add_server(order.name)

        buildbox.reap(self.cfg)
        self.assertIn(f"untracked:{server_id}", [a["key"] for a in self.alerts()])
        self.assertIsNone(self.ledger().servers[order.name].server_id)

    def test_an_unanswered_order_is_not_forgotten_after_a_day(self) -> None:
        """Time alone never ends an order whose outcome is unknown; `clear` does."""
        self.provider.post_mode = "500_lost"
        self.box_answers()
        self.run_check()
        self.clock.advance(24 * 3600 + 1)
        buildbox.reap(self.cfg)
        name = next(iter(self.ledger().servers))
        self.assertEqual(buildbox.clear_order(self.cfg, name), 0)
        self.assertEqual(self.ledger().servers, {})

    def test_a_refused_order_is_dropped_and_backs_off(self) -> None:
        """A 4xx means no server: no entry stays, the next run does not hammer the provider."""
        self.provider.post_mode = "400"
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.ledger().servers, {})
        self.provider.post_mode = "ok"
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.clock.advance(buildbox.BACKOFF_SECONDS + 1)
        self.assertEqual(self.run_check().exit_code, 0)

    def test_a_hanging_delete_is_repeated_then_powered_off_and_reported(self) -> None:
        """DELETE every tick, power off after 15 minutes, one alert for the owner."""
        entry = self.up()
        self.provider.delete_mode = "hang"
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        buildbox.reap(self.cfg)
        self.ticks(4)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 5)
        self.assertGreaterEqual(self.provider.count("POST", "/servers/srv1/power/off"), 1)
        self.assertEqual(self.ledger().servers[entry.name].state, "DELETING")
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("delete-stuck:")]), 1)
        self.provider.delete_mode = "ok"
        self.ticks(3)
        self.assertEqual(self.ledger().servers, {})

    def test_low_balance_means_no_order(self) -> None:
        """Below the minimum balance nothing is ordered and the run answers 75."""
        self.provider.balance = 100.0
        self.box_answers()
        result = self.run_check()
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(self.ledger().servers, {})

    def test_daily_cap_of_twelve_hours_per_server(self) -> None:
        """After 12 server-hours of a slot in one UTC day that slot orders nothing more."""
        day_start = self.clock.now() - self.clock.now() % 86400
        with buildbox.ledger_lock(self.cfg) as ledger:
            for slot in (1, 2):
                ledger.history.append({"name": f"rent-build-old-{slot}", "slot": slot, "created": day_start,
                                       "deleted": day_start + buildbox.DAILY_CAP_SECONDS})
        self.clock.t = day_start + 13 * 3600
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.clock.t = day_start + 86400 + 60
        self.assertEqual(self.run_check().exit_code, 0)

    def test_a_server_at_its_daily_cap_is_deleted_when_idle(self) -> None:
        """A capped server drains: it is deleted at the first tick without work."""
        entry = self.up()
        day_start = self.clock.now() - self.clock.now() % 86400
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.history.append({"name": "rent-build-old-1", "slot": entry.slot, "created": day_start,
                                   "deleted": day_start + buildbox.DAILY_CAP_SECONDS})
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)

    def test_a_dead_daemon_leaves_no_server_behind(self) -> None:
        """A run whose owner died stops moving the lease: the server goes after the lease."""
        entry = self.up()
        deadline = self.clock.now() + 1800
        with buildbox.ledger_lock(self.cfg) as ledger:
            live = ledger.servers[entry.name]
            live.runs["dead-run"] = buildbox.RunSlot(cores=4, pid=2**22 + 12345, deadline=deadline)
            live.lease_until = deadline + buildbox.LEASE_GRACE_SECONDS
        self.clock.t = deadline + buildbox.LEASE_GRACE_SECONDS + 1
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)
        self.ticks(2)
        self.assertEqual((self.ledger().servers, self.provider.names()), ({}, []))

    def test_a_failed_first_boot_deletes_the_server(self) -> None:
        """Setup fails: the run answers 75, the server is marked for deletion, orders back off."""
        self.box_answers(extra=[{"match": "setup.sh", "exit": 1, "stdout": "apt broke\n"}])
        result = self.run_check()
        self.assertEqual(result.exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(next(iter(self.ledger().servers.values())).state, "DELETING")
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_an_unexpected_error_answers_75_and_holds_no_cores(self) -> None:
        """A bug or a broken disk must look like «no server», never like a failed check."""
        self.up()
        original = buildbox.ssh

        def broken(*args: object, **kwargs: object) -> int:
            raise OSError("disk full")

        buildbox.ssh = broken
        self.addCleanup(setattr, buildbox, "ssh", original)
        result = self.run_check()
        self.assertEqual((result.exit_code, result.result), (buildbox.EXIT_UNAVAILABLE, "unavailable"))
        self.assertEqual(next(iter(self.ledger().servers.values())).runs, {})

    def test_an_order_abandoned_by_a_dead_process_does_not_block_the_next_run(self) -> None:
        """An ORDERING entry whose time is over is not waited for; the limit still counts it."""
        with buildbox.ledger_lock(self.cfg) as ledger:
            buildbox.new_intent(ledger, self.clock.now())
        self.clock.advance(buildbox.ORDER_LEASE_SECONDS + 1)
        self.box_answers()
        before = self.clock.now()
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertLess(self.clock.now() - before, 120)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.assertEqual(len(buildbox.existing(self.ledger())), 2)

    def test_an_entry_closed_while_it_was_being_set_up_gives_75(self) -> None:
        """The reaper may close an entry during a slow first boot; the run then answers 75."""
        original = buildbox.provision

        def closed_meanwhile(cfg: buildbox.Config, server: buildbox.Server) -> None:
            with buildbox.ledger_lock(cfg) as ledger:
                del ledger.servers[server.name]

        buildbox.provision = closed_meanwhile
        self.addCleanup(setattr, buildbox, "provision", original)
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)

    def test_owner_is_told_once_about_a_failed_first_boot_and_the_daily_cap(self) -> None:
        """One alert per event, in the alerts file the orchestrator relays."""
        self.box_answers(extra=[{"match": "setup.sh", "exit": 1}])
        self.run_check()
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("boot-failed:")]), 1)
        self.box_answers()
        self.clock.advance(buildbox.BACKOFF_SECONDS + 1)
        self.ticks(3)
        entry = self.up()
        day_start = self.clock.now() - self.clock.now() % 86400
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.history.append({"name": "rent-build-old-1", "slot": entry.slot, "created": day_start,
                                   "deleted": day_start + buildbox.DAILY_CAP_SECONDS})
        buildbox.reap(self.cfg)
        buildbox.reap(self.cfg)
        self.assertEqual(len([a for a in self.alerts() if a["key"].startswith("daily-cap:")]), 1)

    def test_a_server_of_the_old_ledger_format_stays_ours(self) -> None:
        """An older version wrote {name: {created, until}}: such a server is still deleted by the
        reaper when its lease ends, counts towards the limit, and never gets a run."""
        self.cfg.state_dir.mkdir(parents=True)
        now = self.clock.now()
        name = "rent-build-1797000000"
        (self.cfg.state_dir / "ledger.json").write_text(json.dumps({name: {"created": now - 600, "until": now + 1800}}))
        (self.cfg.state_dir / "known_hosts").write_text("old style single file\n")
        self.provider.add_server(name)
        entry = self.ledger().servers[name]
        self.assertEqual((entry.state, entry.lease_until), ("LEGACY", now + 1800))
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        calls = self.ssh_calls()
        self.assertTrue(calls and all(c["host"] != "root@10.0.0.1" for c in calls), "the old server must get no run")
        self.assertEqual(len(buildbox.existing(self.ledger())), 2)
        self.clock.advance(1801)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/srv1"), 1)

    def test_a_server_deleted_behind_our_back_is_closed_and_replaced(self) -> None:
        """A listing gap leaves the live entry alone. A direct 404 closes it and frees the slot."""
        entry = self.up()
        with self.provider.lock:
            self.provider.servers[entry.server_id]["_hidden"] = 2
        for _ in range(2):  # two ticks inside the idle time, so only the gap is at play
            self.clock.advance(60)
            buildbox.reap(self.cfg)
        self.assertEqual(self.ledger().servers[entry.name].state, "READY")
        with self.provider.lock:
            self.provider.servers.clear()
        self.ticks(1)
        ledger = self.ledger()
        self.assertNotIn(entry.name, ledger.servers)
        self.assertEqual([h["name"] for h in ledger.history], [entry.name])
        self.assertEqual(buildbox.read_journal(self.cfg)[-1]["event"], "closed")
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 2)

    def test_reaper_does_nothing_when_the_listing_fails(self) -> None:
        """No listing, no decision: an unreachable provider never closes an entry."""
        entry = self.up()
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.provider.stop()
        self.assertEqual(buildbox.reap(self.cfg), 1)
        self.assertEqual(self.ledger().servers[entry.name].state, "READY")


if __name__ == "__main__":
    unittest.main()
