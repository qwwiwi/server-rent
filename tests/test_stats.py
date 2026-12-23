"""The run log: one row per run, export to a CSV file, the daily cost line and the comparison."""

from __future__ import annotations

import csv
import json
import os
import time
from pathlib import Path

from helpers import Harness, commit_files

import buildbox

HEADER = "date_utc,project,check,commit,host,cores,ram_gb,parts,parallel_runs,minutes,result,note"


class RunLogTest(Harness):
    """Rows hold numbers and fixed words only."""

    def rows(self) -> list[dict]:
        path = self.cfg.state_dir / "runs.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_every_run_appends_one_row(self) -> None:
        """Green, red, flaky and «no server» each leave exactly one row with the agreed columns."""
        self.box_answers()
        self.run_check()
        self.box_answers(exit_code=2)
        self.run_check()
        self.box_answers(stdout="BUILDBOX-FLAKY 3\n")
        self.run_check("backend-full")
        self.run_check("no-such-check")
        rows = self.rows()
        self.assertEqual([r["result"] for r in rows], ["passed", "failed", "flaky", "unavailable"])
        first = rows[0]
        self.assertLessEqual(set(HEADER.split(",")), set(first))
        self.assertEqual((first["project"], first["check"], first["commit"], first["host"]),
                         ("demo", "frontend-full", self.commit[:7], "rented-ds1"))
        self.assertEqual((first["cores"], first["ram_gb"], first["parts"], first["parallel_runs"]), (16, 32, 1, 1))
        self.assertEqual(first["date_utc"], "2026-12-11")
        self.assertEqual((rows[2]["parts"], rows[2]["note"]), (10, "flaky files: 3"))
        self.assertEqual(rows[1]["note"], "exit 2")
        self.assertEqual(rows[3]["minutes"], "")

    def test_minutes_are_the_time_of_the_check(self) -> None:
        """Minutes come from the host clock around the run on the box."""
        self.box_answers()
        original = buildbox.ssh

        def slow_ssh(cfg, server, command, **kwargs):  # noqa: ANN001, ANN003, ANN202
            if "run.sh" in command:
                self.clock.advance(630)
            return original(cfg, server, command, **kwargs)

        buildbox.ssh = slow_ssh
        self.addCleanup(setattr, buildbox, "ssh", original)
        self.run_check()
        self.assertEqual(self.rows()[0]["minutes"], 10.5)

    def test_rows_hold_no_log_text_and_no_file_names(self) -> None:
        """Whatever the box prints or the repository holds, the row has fixed words only."""
        self.box_answers(exit_code=1, stdout="customer ivan@example.com token=abc123\n")
        self.run_check()
        secret_commit = commit_files(self.repo, {"deploy/prod-customer.pem": "x\n"}, "oops")
        self.run_check(commit=secret_commit)
        text = (self.cfg.state_dir / "runs.jsonl").read_text()
        for leak in ("ivan@example.com", "abc123", "prod-customer", str(self.repo)):
            self.assertNotIn(leak, text)
        self.assertEqual(self.rows()[1]["note"], "not run on a server")

    def test_export_appends_only_new_rows(self) -> None:
        """`export` adds each row to the CSV once and keeps what is already there."""
        target = self.tmp / "runs.csv"
        target.write_text(HEADER + "\n2026-12-12,my-app,frontend-full,abc1234,main,8,16,1,5,20,failed,by hand\n")
        self.box_answers()
        self.run_check()
        self.assertEqual(buildbox.export_runs(self.cfg, target), 1)
        self.assertEqual(buildbox.export_runs(self.cfg, target), 0)
        self.run_check()
        self.assertEqual(buildbox.export_runs(self.cfg, target), 1)
        with target.open(newline="") as source:
            rows = list(csv.DictReader(source))
        self.assertEqual([r["host"] for r in rows], ["main", "rented-ds1", "rented-ds1"])
        self.assertEqual(rows[1]["commit"], self.commit[:7])
        self.assertEqual(target.read_text().splitlines()[0], HEADER)

    def test_export_creates_the_file_and_refuses_another_header(self) -> None:
        """A missing file gets the header; a file with other columns is left alone."""
        self.box_answers()
        self.run_check()
        target = self.tmp / "new.csv"
        self.assertEqual(buildbox.export_runs(self.cfg, target), 1)
        self.assertEqual(target.read_text().splitlines()[0], HEADER)
        other = self.tmp / "other.csv"
        other.write_text("a,b\n1,2\n")
        with self.assertRaises(ValueError):
            buildbox.export_runs(self.cfg, other)
        self.assertEqual(other.read_text(), "a,b\n1,2\n")

    def test_daily_cost_line_has_hours_roubles_and_runs(self) -> None:
        """Server time is billed in ten-minute steps; the line names hours, roubles and runs."""
        self.box_answers()
        self.run_check()
        day = self.clock.now() - self.clock.now() % 86400
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.servers.clear()
            ledger.history.append({"name": "rent-build-a", "slot": 1, "created": day + 3600,
                                   "deleted": day + 3600 + 65 * 60})
            ledger.history.append({"name": "rent-build-b", "slot": 2, "created": day + 7200,
                                   "deleted": day + 7200 + 20 * 60})
        costs = buildbox.day_costs(self.cfg, days=1)
        self.assertEqual(len(costs), 1)
        self.assertAlmostEqual(costs[0].hours, 1.5)
        self.assertAlmostEqual(costs[0].roubles, 52.5)
        self.assertEqual((costs[0].runs, costs[0].servers), (1, 2))
        line = "\n".join(buildbox.stats_lines(self.cfg, self.tmp / "none.csv", since_days=1))
        self.assertIn("1,5 сервер-часа", line)
        self.assertIn("52 ₽", line)
        self.assertIn("прогонов 1", line)

    def test_stats_compare_check_by_check(self) -> None:
        """Median per host and month, share of failed and flaky, roubles per check on rented servers."""
        target = self.tmp / "runs.csv"
        rows = [
            "2026-11-30,my-app,frontend-full,aaaaaaa,main,8,16,1,5,20,passed,",
            "2026-12-01,my-app,frontend-full,bbbbbbb,main,8,16,1,5,18,passed,",
            "2026-12-02,my-app,frontend-full,ccccccc,main,8,16,1,5,22,failed,",
            "2026-12-03,my-app,frontend-full,ddddddd,main,8,16,1,5,,stopped,",
            "2026-12-02,my-app,frontend-full,ccccccc,rented-ds1,16,32,1,1,10,passed,",
            "2026-12-03,my-app,frontend-full,ddddddd,rented-ds1,16,32,1,2,12,flaky,flaky files: 1",
            "2026-12-04,my-app,frontend-full,eeeeeee,rented-ds1,16,32,1,2,11,passed,",
            "2026-12-04,my-app,frontend-full,fffffff,rented-ds1,16,32,1,2,30,failed,exit 1",
        ]
        target.write_text(HEADER + "\n" + "\n".join(rows) + "\n")
        groups = {(g.check, g.host, g.month): g for g in buildbox.compare(self.cfg, target, since_days=None)}
        local = groups[("frontend-full", "main", "2026-12")]
        rented = groups[("frontend-full", "rented-ds1", "2026-12")]
        self.assertEqual((local.runs, local.median_minutes, local.failed_share), (3, 20.0, 0.5))
        self.assertEqual((rented.runs, rented.median_minutes), (4, 11.5))
        self.assertEqual((rented.failed_share, rented.flaky_share), (0.25, 0.25))
        self.assertEqual(groups[("frontend-full", "main", "2026-11")].runs, 1)
        self.assertIsNone(local.roubles)
        self.assertAlmostEqual(rented.roubles, 11.5 / 60 * 35.0 * 8 / 16, places=2)
        text = "\n".join(buildbox.stats_lines(self.cfg, target, since_days=None))
        self.assertIn("frontend-full", text)
        self.assertIn("rented-ds1", text)
        self.assertIn("11,5", text)

    def test_stats_include_rows_not_exported_yet(self) -> None:
        """A run of a minute ago is in the comparison before anybody ran export."""
        self.box_answers()
        self.run_check()
        groups = buildbox.compare(self.cfg, self.tmp / "none.csv", since_days=7)
        self.assertEqual([(g.check, g.host, g.runs) for g in groups], [("frontend-full", "rented-ds1", 1)])


class LoadStatsTest(Harness):
    """What the rented hours were used for, per day."""

    def write(self, history: list[tuple[str, float, float]], rows: list[dict]) -> None:
        """Closed servers (name, from, seconds) and run rows, times counted from midnight."""
        day = self.clock.now() - self.clock.now() % 86400
        with buildbox.ledger_lock(self.cfg) as ledger:
            for number, (name, start, seconds) in enumerate(history, start=1):
                ledger.history.append({"name": name, "slot": number, "created": day + start,
                                       "deleted": day + start + seconds})
        date = time.strftime("%Y-%m-%d", time.gmtime(day))
        with (self.cfg.state_dir / "runs.jsonl").open("a") as out:
            for row in rows:
                if "busy_from" in row:
                    row = {**row, "busy_from": day + row["busy_from"], "busy_until": day + row["busy_until"]}
                out.write(json.dumps({"date_utc": date, "check": "frontend-full", "result": "passed", **row}) + "\n")

    def text(self) -> str:
        return "\n".join(buildbox.stats_lines(self.cfg, self.tmp / "none.csv", since_days=1))

    def test_busy_idle_two_servers_and_load(self) -> None:
        """Parallel runs count once; a run on one server does not fill the other; idle is 0 % load."""
        self.write([("a", 3600, 3600), ("b", 5400, 1800)], [
            {"server": "a", "busy_from": 3600, "busy_until": 4800, "cpu_mean": 80},
            {"server": "a", "busy_from": 4200, "busy_until": 5400, "cpu_mean": 60},
        ])
        cost = buildbox.day_costs(self.cfg, days=1)[0]
        self.assertAlmostEqual(cost.busy_hours, 0.5)
        self.assertAlmostEqual(cost.idle_hours, 1.0)
        self.assertAlmostEqual(cost.two_server_hours, 0.5)
        self.assertAlmostEqual(cost.cpu_percent, (600 * 80 + 600 * 70 + 600 * 60) / 5400)
        self.assertIn("с прогоном 0,5 ч, простой 1,0 ч, два сервера сразу 0,5 ч, загрузка процессора 23 %",
                      self.text())

    def test_rows_without_a_server_name_say_no_data(self) -> None:
        """Nobody knows which server an old row held; the server lifetimes are still known."""
        self.write([("a", 3600, 3600), ("b", 5400, 1800)], [{"minutes": 10}])
        cost = buildbox.day_costs(self.cfg, days=1)[0]
        self.assertEqual((cost.busy_hours, cost.idle_hours, cost.cpu_percent), (None, None, None))
        self.assertIn("с прогоном: нет данных, простой: нет данных, два сервера сразу 0,5 ч, "
                      "загрузка процессора: нет данных", self.text())

    def test_a_run_without_a_measurement_is_left_out_of_the_load(self) -> None:
        """Its hours are busy; the average is over the rest and the line says how much is missing."""
        self.write([("a", 3600, 3600)], [
            {"server": "a", "busy_from": 3600, "busy_until": 5400, "cpu_mean": ""},
            {"server": "a", "busy_from": 5400, "busy_until": 6300, "cpu_mean": 90},
        ])
        cost = buildbox.day_costs(self.cfg, days=1)[0]
        self.assertAlmostEqual(cost.busy_hours, 0.75)
        self.assertAlmostEqual(cost.cpu_percent, 45)
        self.assertIn("загрузка процессора 45 % (не считая 0,5 ч без замера)", self.text())

    def test_a_run_in_flight_is_busy_time(self) -> None:
        """It has no row yet; its booking in the ledger says since when."""
        now = self.clock.now()
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.servers["a"] = buildbox.Server(
                name="a", slot=1, state="READY", created=now - 3600, lease_until=now + 9999, server_id="s",
                runs={"r": buildbox.RunSlot(8, os.getpid(), now + 9999, check="frontend-full", started=now - 1800)})
        cost = buildbox.day_costs(self.cfg, days=1)[0]
        self.assertAlmostEqual(cost.busy_hours, 0.5)
        self.assertAlmostEqual(cost.idle_hours, 0.5)
