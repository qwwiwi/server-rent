"""Two hosts on one provider account: each has its own name prefix and keeps to its own servers."""

from __future__ import annotations

import json

from helpers import Harness

import buildbox

OURS, THEIRS = "mac-build-", "rent-build-"


class PrefixTest(Harness):
    """This host is `mac-build-`; the other one rents under `rent-build-` on the same account."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.name_prefix = OURS
        self.cfg.neighbour_prefixes = (THEIRS,)
        self.box_answers()

    def alert_keys(self) -> list[str]:
        path = self.cfg.state_dir / "alerts.jsonl"
        return [json.loads(line)["key"] for line in path.read_text().splitlines()] if path.exists() else []

    def test_our_servers_carry_the_prefix_of_the_config(self) -> None:
        self.assertEqual(self.run_check().exit_code, 0)
        name, = self.provider.names()
        self.assertTrue(name.startswith(OURS), name)

    def test_two_servers_of_the_other_host_take_no_place_of_ours(self) -> None:
        """The other host is at its own limit of two; we still order."""
        theirs = [f"{THEIRS}1797000000-aaaa", f"{THEIRS}1797000001-bbbb"]
        for name in theirs:
            self.provider.add_server(name)
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        self.assertEqual(len(self.provider.names()), 3)

    def test_servers_of_the_other_host_are_never_deleted_or_reported(self) -> None:
        """Our whole cycle passes, a day goes by: DELETE went to our server only."""
        theirs = self.provider.add_server(f"{THEIRS}1797000000-aaaa")
        self.assertEqual(self.run_check().exit_code, 0)
        ours = next(iter(self.ledger().servers.values())).server_id
        for _ in range(50):
            self.clock.advance(1800)
            buildbox.reap(self.cfg)
        self.assertEqual(self.provider.names(), [f"{THEIRS}1797000000-aaaa"])
        self.assertEqual(self.provider.count("DELETE", "/servers/"), self.provider.count("DELETE", f"/servers/{ours}"))
        self.assertEqual(self.provider.count("POST", f"/servers/{theirs}"), 0, "not powered off either")
        self.assertEqual([key for key in self.alert_keys() if key.startswith(("unknown:", "untracked:"))], [])

    def test_both_hosts_side_by_side(self) -> None:
        """Two ledgers, one account: each host rents, and its reaper takes back only its own."""
        self.assertEqual(self.run_check().exit_code, 0)
        mine, = self.provider.names()
        self.cfg.state_dir = self.tmp / "other-state"
        self.cfg.name_prefix, self.cfg.neighbour_prefixes = THEIRS, (OURS,)
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 2, "the other host does not use our server")
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        for _ in range(3):
            buildbox.reap(self.cfg)
        self.assertEqual(self.provider.names(), [mine])

    def test_a_longer_prefix_of_the_other_host_is_not_ours(self) -> None:
        """`rent-build-` is the start of `rent-build-2-1797000000-aaaa`, still not its owner."""
        self.cfg.name_prefix, self.cfg.neighbour_prefixes = THEIRS, (f"{THEIRS}mac-", f"{THEIRS}2-")
        for name in ("mac-1797000000-aaaa", "2-1797000001-bbbb", "2-1797000002-cccc"):
            self.provider.add_server(THEIRS + name)
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_unknown_servers_with_our_prefix_still_count_and_are_reported(self) -> None:
        for name in ("1797000000-aaaa", "by-hand"):
            self.provider.add_server(OURS + name)
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        buildbox.reap(self.cfg)
        self.assertEqual(len([key for key in self.alert_keys() if key.startswith("untracked:")]), 2)

    def test_the_prefix_comes_from_the_config_file_and_odd_ones_are_refused(self) -> None:
        config = self.tmp / "config.toml"
        config.write_text(f'name_prefix = "{OURS}"\nneighbour_prefixes = ["{THEIRS}"]\n')
        cfg = buildbox.load_config(config)
        self.assertEqual((cfg.name_prefix, cfg.neighbour_prefixes), (OURS, (THEIRS,)))
        self.assertEqual(buildbox.Config().name_prefix, THEIRS, "the default stays what it was")
        for bad in ('name_prefix = ""', 'name_prefix = "a b-"', 'name_prefix = "mac"', 'name_prefix = "-"',
                    'neighbour_prefixes = [""]', f'name_prefix = "{OURS}"\nneighbour_prefixes = ["{OURS}"]'):
            config.write_text(bad + "\n")
            with self.assertRaises(ValueError, msg=bad):
                buildbox.load_config(config)


class ChangedPrefixTest(Harness):
    """This host rented under `rent-build-`, then became `mac-build-` with `rent-build-` as its
    neighbour. What it ordered before stays its own, whatever the name begins with."""

    def setUp(self) -> None:
        super().setUp()
        self.box_answers()

    def change_prefix(self) -> None:
        self.cfg.name_prefix, self.cfg.neighbour_prefixes = OURS, (THEIRS,)

    def unresolved_order(self) -> tuple[str, str]:
        """An order whose daemon was stopped before it learned the id; its server and one of the
        real neighbour exist. Returns the name and the id of ours."""
        self.provider.post_mode = "500_lost"
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.provider.post_mode = "ok"
        entry, = self.ledger().servers.values()
        self.provider.add_server(f"{THEIRS}1797000000-aaaa")
        return entry.name, self.provider.add_server(entry.name, created=entry.created + 1)

    def untracked_alerts(self) -> list[str]:
        path = self.cfg.state_dir / "alerts.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [key for key in (json.loads(line)["key"] for line in lines) if key.startswith(("untracked:", "unknown:"))]

    def shown(self, name: str) -> str:
        with self.assertLogs(buildbox.log, "INFO") as logs:
            buildbox.show(self.cfg)
        line, = [line for line in logs.output if f"provider: {name} " in line]
        return line

    def day_of_ticks(self) -> None:
        for _ in range(24):
            buildbox.reap(self.cfg)
            self.clock.advance(3600)

    def test_the_alert_of_an_unresolved_order_goes_on_after_the_change(self) -> None:
        """Every hour for a day about ours, never about the neighbour's, and nothing is deleted."""
        name, server_id = self.unresolved_order()
        self.change_prefix()
        self.day_of_ticks()
        self.assertEqual(self.untracked_alerts(), [f"untracked:{server_id}"] * 24)
        self.assertEqual(self.provider.names(), sorted([name, f"{THEIRS}1797000000-aaaa"]))
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.assertNotIn("another host", self.shown(name))
        self.assertIn("another host", self.shown(f"{THEIRS}1797000000-aaaa"))

    def test_an_order_only_the_journal_knows_is_ours_too(self) -> None:
        """The ledger file was replaced by an empty one; the open order in orders.jsonl is enough."""
        name, server_id = self.unresolved_order()
        self.change_prefix()
        (self.cfg.state_dir / "ledger.json").write_text('{"v": 1, "servers": {}}')
        self.day_of_ticks()
        self.assertEqual(self.untracked_alerts(), [f"untracked:{server_id}"] * 24)
        self.assertIn("NOT IN THE LEDGER", self.shown(name))

    def test_what_we_ordered_before_counts_towards_the_limit_and_the_neighbours_do_not(self) -> None:
        self.unresolved_order()
        self.change_prefix()
        (self.cfg.state_dir / "ledger.json").write_text('{"v": 1, "servers": {}}')
        self.provider.add_server(f"{OURS}by-hand")
        orders = self.provider.count("POST", "/servers")
        self.clock.advance(buildbox.BACKOFF_SECONDS + 1)
        self.assertEqual(self.run_check().exit_code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), orders, "ours by order and ours by prefix are two")
        buildbox.reap(self.cfg)
        sample = json.loads((self.cfg.state_dir / "balance.jsonl").read_text().splitlines()[-1])
        self.assertEqual(sample["servers"], 2)

    def test_a_server_of_the_ledger_is_deleted_at_the_end_of_its_lease_after_the_change(self) -> None:
        self.assertEqual(self.run_check().exit_code, 0)
        ours, = self.provider.names()
        self.provider.add_server(f"{THEIRS}1797000000-aaaa")
        self.change_prefix()
        self.assertNotIn("another host", self.shown(ours))
        self.day_of_ticks()
        self.assertEqual(self.provider.names(), [f"{THEIRS}1797000000-aaaa"])

    def test_a_closed_order_is_no_longer_ours(self) -> None:
        """A human cleared it: a name with the neighbour's prefix is the neighbour's again."""
        self.provider.post_mode = "500_lost"
        self.run_check()
        name, = self.ledger().servers
        self.change_prefix()
        self.assertEqual(buildbox.clear_order(self.cfg, name), 0)
        self.provider.add_server(name)
        self.day_of_ticks()
        self.assertEqual(self.untracked_alerts(), [])
