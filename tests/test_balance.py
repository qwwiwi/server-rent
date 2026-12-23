"""Real cost: balance samples of the provider, spending per day in `stats`."""

from __future__ import annotations

import json
import threading
import time

from helpers import START, Harness

import buildbox

DAY = "2026-12-11"  # START
NEXT_DAY = "2026-12-12"


class BalanceSampleTest(Harness):
    """The reaper tick and `show` write samples, at most one per five minutes."""

    def samples(self) -> list[dict]:
        path = self.cfg.state_dir / "balance.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def balance_calls(self) -> int:
        return self.provider.count("GET", "/project")

    def test_a_tick_writes_time_balance_and_servers(self) -> None:
        self.provider.add_server("rent-build-1-aaaa")
        self.provider.add_server("somebody-else")
        self.provider.balance = 90_000.0
        buildbox.reap(self.cfg)
        self.assertEqual(self.samples(), [{"ts": int(START), "balance": 90_000.0, "servers": 1}])

    def test_at_most_one_sample_and_one_request_per_five_minutes(self) -> None:
        buildbox.reap(self.cfg)
        self.clock.advance(299)
        buildbox.reap(self.cfg)
        self.assertEqual((len(self.samples()), self.balance_calls()), (1, 1))
        self.clock.advance(1)
        self.provider.balance -= 10
        buildbox.reap(self.cfg)
        self.assertEqual((len(self.samples()), self.balance_calls()), (2, 2))
        self.assertEqual(self.samples()[0]["balance"], 100_000.0, "appended, not rewritten")

    def test_show_writes_a_sample_with_the_request_it_makes_anyway(self) -> None:
        self.reaper_alive()
        buildbox.show(self.cfg)
        self.assertEqual((len(self.samples()), self.balance_calls()), (1, 1))
        buildbox.show(self.cfg)
        self.assertEqual((len(self.samples()), self.balance_calls()), (1, 2))

    def test_two_ticks_at_once_ask_the_provider_once(self) -> None:
        """A second tick arrives while the first still waits for the balance."""
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        original = self.provider.handle

        def slow(method: str, path: str, body: object) -> tuple[int, object]:
            if path == "/project":
                time.sleep(0.5)
            return original(method, path, body)

        self.provider.handle = slow
        provider = buildbox.Provider(self.cfg)
        ticks = [threading.Thread(target=buildbox.sample_balance, args=(self.cfg, provider, [])) for _ in range(2)]
        for tick in ticks:
            tick.start()
            time.sleep(0.1)
        for tick in ticks:
            tick.join()
        self.assertEqual((len(self.samples()), self.balance_calls()), (1, 1))

    def test_a_failed_balance_request_changes_nothing_else(self) -> None:
        original = self.provider.handle

        def broken(method: str, path: str, body: object) -> tuple[int, object]:
            return (500, {}) if path == "/project" else original(method, path, body)

        self.provider.handle = broken
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.assertEqual(self.samples(), [])
        self.assertTrue((self.cfg.state_dir / "reaper.last").exists())
        self.assertEqual(buildbox.show(self.cfg), 0)

    def test_a_sample_that_cannot_be_written_does_not_fail_the_tick(self) -> None:
        (self.cfg.state_dir / "balance.jsonl").mkdir(parents=True)
        self.assertEqual(buildbox.reap(self.cfg), 0)
        self.assertTrue((self.cfg.state_dir / "reaper.last").exists())


class SpendingTest(Harness):
    """`stats` sums the decreases of the balance per day and converts them."""

    def write(self, *samples: tuple[float, float]) -> None:
        """(seconds after START, balance); START is at 14:40 UTC."""
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        with (self.cfg.state_dir / "balance.jsonl").open("w") as out:
            for offset, balance in samples:
                out.write(json.dumps({"ts": int(START + offset), "balance": balance, "servers": 1}) + "\n")

    def stats(self) -> str:
        return "\n".join(buildbox.stats_lines(self.cfg, self.tmp / "no.csv", 7))

    def test_decreases_are_spending_and_a_top_up_is_not(self) -> None:
        # 1000 spent, 50 000 topped up, 120 spent; next day 560 spent.
        self.write((0, 40_000), (300, 39_000), (600, 89_000), (900, 88_880), (86_400, 88_320))
        self.clock.advance(86_400)
        spent = buildbox.spending(self.cfg)
        self.assertEqual({day: s.kzt for day, s in spent.items()}, {DAY: 1120.0, NEXT_DAY: 560.0})

    def test_stats_print_both_figures_with_their_source(self) -> None:
        self.write((0, 40_000), (300, 38_880))
        self.clock.advance(3600)
        self.cfg.state_dir.joinpath("ledger.json").write_text(json.dumps({"v": 1, "servers": {}, "history": [
            {"name": "rent-build-1-aaaa", "slot": 1, "created": START, "deleted": START + 3600}]}))
        text = self.stats()
        self.assertIn("35 ₽ по настройке (rub_per_hour)", text)
        self.assertIn("по счёту поставщика: 1120 тенге ≈ 200 ₽ (курс 5,6 тенге за рубль", text)
        self.assertIn("замеры баланса 14:40–14:45 UTC", text)

    def test_a_day_without_samples_says_so(self) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.state_dir.joinpath("ledger.json").write_text(json.dumps({"v": 1, "servers": {}, "history": [
            {"name": "rent-build-1-aaaa", "slot": 1, "created": START - 3600, "deleted": START}]}))
        self.assertIn("по счёту поставщика: нет замеров", self.stats())

    def test_spending_of_a_day_without_a_known_server_is_still_shown(self) -> None:
        self.write((0, 40_000), (300, 39_440))
        self.clock.advance(600)
        text = self.stats()
        self.assertIn(DAY, text)
        self.assertIn("560 тенге ≈ 100 ₽", text)

    def test_the_rate_comes_from_the_config(self) -> None:
        self.assertEqual(buildbox.Config().kzt_per_rub, 5.6)
        path = self.tmp / "config.toml"
        path.write_text("kzt_per_rub = 7\n")
        self.assertEqual(buildbox.load_config(path).kzt_per_rub, 7.0)
        path.write_text("kzt_per_rub = 0\n")
        with self.assertRaises(ValueError):
            buildbox.load_config(path)

    def test_a_torn_line_does_not_swallow_the_next_sample(self) -> None:
        self.write((0, 40_000))
        path = self.cfg.state_dir / "balance.jsonl"
        with path.open("a") as out:
            out.write('{"ts": 17')  # the writer died in the middle: no newline
        for balance in (39_000, 45_000):
            self.clock.advance(300)
            buildbox.record_balance(self.cfg, balance, [])
        self.assertEqual(buildbox.spending(self.cfg)[DAY].kzt, 1000.0)

    def test_a_torn_line_is_skipped(self) -> None:
        self.write((0, 40_000), (300, 39_000))
        with (self.cfg.state_dir / "balance.jsonl").open("a") as out:
            out.write('{"ts": 17')
        self.assertEqual(buildbox.spending(self.cfg)[DAY].kzt, 1000.0)
