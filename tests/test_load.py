"""Admission by measured load: a rented server is filled before a second one is rented."""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import ROOT, START, Harness, load_rule

import buildbox

MINUTE = 60


def slot(check: str, ago: float) -> "buildbox.RunSlot":
    """A booking of this process for a check that started `ago` seconds before START."""
    return buildbox.RunSlot(cores=buildbox.CHECKS[check].cores, pid=os.getpid(), deadline=START + 99999,
                            check=check, started=START - ago)


def server(*runs: "buildbox.RunSlot", name: str = "a", number: int = 1, state: str = "READY") -> "buildbox.Server":
    """A ledger entry holding these bookings."""
    return buildbox.Server(name=name, slot=number, state=state, created=START - 3600, lease_until=START + 99999,
                           server_id="srv1", ip="10.0.0.1", runs={f"r{i}": run for i, run in enumerate(runs)})


def load(cpu: float, mem_mb: int = 6000) -> "buildbox.Load":
    """A fresh measurement of the last three minutes."""
    return buildbox.Load(cpu_percent=cpu, mem_mb=mem_mb, mem_total_mb=32000, cpu_pressure=None)


def decide(entry: "buildbox.Server", check: str, waited: float = 0, measured: "buildbox.Load | None" = None,
           *others: "buildbox.Server") -> "buildbox.Decision":
    """The admission decision for one waiting run at START."""
    ledger = buildbox.Ledger(servers={s.name: s for s in (entry, *others)})
    loads = {entry.name: measured} if measured else {}
    return buildbox.admit(ledger, buildbox.CHECKS[check], START, waited, loads=loads)


class AdmissionTest(unittest.TestCase):
    """The rules, on a ledger and a measurement."""

    def test_below_seventy_percent_backend_and_frontend_share(self) -> None:
        """Both checks can share a server below the CPU threshold."""
        decision = decide(server(slot("backend-full", 5 * MINUTE)), "frontend-full", measured=load(69))
        self.assertEqual((decision.action, decision.server), ("use", "a"))

    def test_below_seventy_percent_no_second_server_however_long_the_wait(self) -> None:
        """Held back by the floor or the one-backend rule, the run waits: nothing is rented."""
        just_started = server(slot("frontend-full", MINUTE))
        self.assertEqual(decide(just_started, "frontend-full", 3600, load(20)).action, "wait")
        backend = server(slot("backend-full", 10 * MINUTE))
        self.assertEqual(decide(backend, "backend-full", 3600, load(20)).action, "wait")

    def test_at_seventy_percent_the_run_waits_and_then_a_second_server_is_ordered(self) -> None:
        """A loaded server with seven minutes left: wait. Ten minutes of waiting: order."""
        entry = server(slot("frontend-full", 10 * MINUTE))  # usual 17 minutes, 7 left
        self.assertEqual(decide(entry, "frontend-full", 0, load(70)).action, "wait")
        self.assertEqual(decide(entry, "frontend-full", 10 * MINUTE - 1, load(70)).action, "wait")
        decision = decide(entry, "frontend-full", 10 * MINUTE, load(70))
        self.assertEqual(decision.action, "order")
        self.assertIn("CPU 70 %", decision.reason)

    def test_a_long_expected_wait_orders_at_once(self) -> None:
        """A loaded server whose run has more than ten minutes left: waiting it out is too long."""
        decision = decide(server(slot("frontend-full", 5 * MINUTE)), "frontend-full", 0, load(90))
        self.assertEqual(decision.action, "order")
        self.assertIn("12 min", decision.reason)

    def test_usual_durations_replace_the_default(self) -> None:
        """A check that usually ends in eight minutes is worth waiting for."""
        ledger = buildbox.Ledger(servers={"a": server(slot("frontend-full", 5 * MINUTE))})
        decision = buildbox.admit(ledger, buildbox.CHECKS["frontend-full"], START, 0, loads={"a": load(90)},
                                  usual={"frontend-full": 8 * MINUTE})
        self.assertEqual(decision.action, "wait")

    def test_a_stale_measurement_falls_back_to_the_reservations(self) -> None:
        """No measurement: cores decide, as before; a second server still only for a long wait."""
        self.assertEqual(decide(server(slot("backend-full", 15 * MINUTE)), "frontend-full").action, "use")
        self.assertEqual(decide(server(slot("backend-full", 5 * MINUTE)), "frontend-full").action, "use")
        self.assertEqual(decide(server(slot("frontend-full", MINUTE)), "frontend-full").action, "use")

    def test_memory_full_takes_no_run_and_may_rent_a_second_server(self) -> None:
        """An idle CPU does not help when the check's peak does not fit."""
        entry = server(slot("frontend-full", 10 * MINUTE))
        self.assertEqual(decide(entry, "backend-full", 0, load(20, mem_mb=25000)).action, "wait")
        decision = decide(entry, "backend-full", 10 * MINUTE, load(20, mem_mb=25000))
        self.assertEqual(decision.action, "order")
        self.assertIn("memory", decision.reason)

    def test_with_memory_full_the_wait_lasts_until_the_server_is_empty(self) -> None:
        """A run that just started holds the memory for longer than ten minutes: order at once."""
        entry = server(slot("frontend-full", MINUTE))
        self.assertEqual(decide(entry, "backend-full", 0, load(20, mem_mb=25000)).action, "order")

    def test_never_more_than_three_runs_on_a_server(self) -> None:
        """The fourth waits, and an unloaded server rents no second one."""
        runs = [slot("frontend-full", 10 * MINUTE) for _ in range(3)]
        self.assertEqual(buildbox.MAX_PARALLEL_RUNS, 3)
        self.assertEqual(decide(server(*runs), "frontend-full", 3600, load(30)).action, "wait")
        self.assertEqual(decide(server(*runs[:2]), "frontend-full", 0, load(30)).action, "use")

    def test_two_backend_checks_never_share_a_server(self) -> None:
        """Their database slots are fixed: the second would sit on the lock inside its own timeout."""
        entry = server(slot("backend-full", 10 * MINUTE))
        self.assertEqual(decide(entry, "backend-full", 0, load(10)).action, "wait")
        self.assertEqual(decide(entry, "backend-full", 3600, load(95)).action, "order")

    def test_a_server_in_preparation_counts_as_capacity(self) -> None:
        """While the second is prepared the run waits for it, whatever the load of the first."""
        coming = server(name="b", number=2, state="PROVISIONING")
        decision = decide(server(slot("frontend-full", 5 * MINUTE)), "frontend-full", 3600, load(95), coming)
        self.assertEqual(decision.action, "wait")

    def test_a_run_that_just_ended_does_not_make_the_server_full(self) -> None:
        """The last three minutes still hold its load: nothing is rented on that."""
        entry = server(slot("frontend-full", 5 * MINUTE))
        entry.released = START - MINUTE
        self.assertEqual(decide(entry, "frontend-full", 3600, load(95)).action, "wait")
        entry.released = START - 3 * MINUTE
        self.assertEqual(decide(entry, "frontend-full", 0, load(95)).action, "order")

    def test_no_server_is_rented_that_would_be_ready_after_the_first_is_free(self) -> None:
        """A new one takes about six minutes; with less than that left the run waits it out."""
        almost = server(slot("frontend-full", 16 * MINUTE))  # one usual minute left
        self.assertEqual(decide(almost, "frontend-full", 10 * MINUTE, load(95)).action, "wait")
        overdue = server(slot("frontend-full", 20 * MINUTE))
        self.assertEqual(decide(overdue, "frontend-full", 16 * MINUTE - 1, load(95)).action, "wait")
        self.assertEqual(decide(overdue, "frontend-full", 16 * MINUTE, load(95)).action, "order")

    def test_an_empty_server_takes_a_run_without_a_look_at_the_load(self) -> None:
        """The last three minutes may show a run that has just ended."""
        self.assertEqual(decide(server(), "backend-full", 0, load(95, mem_mb=30000)).action, "use")


class SharingTest(Harness):
    """The whole path: the measurement comes over ssh, the booking is made under the lock."""

    def ready_server(self) -> str:
        """One green run leaves an empty ready server; returns its name."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        return next(iter(self.ledger().servers))

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in (self.cfg.state_dir / "runs.jsonl").read_text().splitlines()]

    def slow_box(self, seconds: float) -> None:
        """The check on the box takes this long by the fake clock."""
        original = buildbox.ssh

        def slow_ssh(cfg, server, command, **kwargs):  # noqa: ANN001, ANN003, ANN202
            if "run.sh" in command:
                self.clock.advance(seconds)
            return original(cfg, server, command, **kwargs)

        buildbox.ssh = slow_ssh
        self.addCleanup(setattr, buildbox, "ssh", original)

    def test_two_starters_at_the_same_moment_start_a_floor_apart(self) -> None:
        """Both measure an unloaded server before either books; the second still waits out the floor."""
        name = self.ready_server()
        self.box_answers(extra=[load_rule(cpu=20)])
        both_measured = threading.Barrier(2, timeout=30)
        original, measured = buildbox.ssh, threading.local()

        def together(cfg, server, command, **kwargs):  # noqa: ANN001, ANN003, ANN202
            code = original(cfg, server, command, **kwargs)
            if "buildbox-load" in command and not getattr(measured, "once", False):
                measured.once = True
                both_measured.wait()
            return code

        buildbox.ssh = together
        self.addCleanup(setattr, buildbox, "ssh", original)
        threads = [threading.Thread(target=buildbox.acquire,
                                    args=(self.cfg, buildbox.CHECKS["frontend-full"], run_id))
                   for run_id in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        runs = self.ledger().servers[name].runs
        self.assertEqual(sorted(runs), ["one", "two"])
        self.assertGreaterEqual(abs(runs["one"].started - runs["two"].started), buildbox.START_FLOOR_SECONDS)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_frontend_joins_a_running_backend_over_the_measurement(self) -> None:
        """Reservations alone would have rented a second server."""
        name = self.ready_server()
        self.box_answers(extra=[load_rule(cpu=40)])
        buildbox.acquire(self.cfg, buildbox.CHECKS["backend-full"], "backend")
        self.assertEqual(buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "frontend").name, name)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_a_server_not_yet_asked_is_asked_before_a_run_joins_it(self) -> None:
        """It became ready and was booked after this waiter's measurement: the reservations would
        start a second run at once; one more look holds it to the floor."""
        name = self.ready_server()
        self.box_answers(extra=[load_rule(cpu=20)])
        buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "first")
        original, looks = buildbox.measure, []

        def too_early(cfg, box_hash):  # noqa: ANN001, ANN202
            looks.append(1)
            return {} if len(looks) == 1 else original(cfg, box_hash)

        buildbox.measure = too_early
        self.addCleanup(setattr, buildbox, "measure", original)
        buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "second")
        runs = self.ledger().servers[name].runs
        self.assertGreaterEqual(runs["second"].started - runs["first"].started, buildbox.START_FLOOR_SECONDS)

    def test_one_lost_answer_rents_no_second_server(self) -> None:
        """Reservations alone would call the server full; a single miss is not believed."""
        name = self.ready_server()
        self.box_answers(extra=[load_rule(cpu=20)])
        buildbox.acquire(self.cfg, buildbox.CHECKS["backend-full"], "backend")
        self.clock.advance(2 * MINUTE)
        original, asked = buildbox.live_load, []

        def one_miss(cfg, server):  # noqa: ANN001, ANN202
            asked.append(1)
            return None if len(asked) == 3 else original(cfg, server)

        buildbox.live_load = one_miss
        self.addCleanup(setattr, buildbox, "live_load", original)
        self.assertEqual(buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "frontend").name, name)
        self.assertGreater(len(asked), 3)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_without_a_sampler_the_reservations_decide_after_one_window(self) -> None:
        """No measurement at all: the second run joins by its cores, three minutes later."""
        name = self.ready_server()
        buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "first")
        buildbox.acquire(self.cfg, buildbox.CHECKS["frontend-full"], "second")
        runs = self.ledger().servers[name].runs
        apart = runs["second"].started - runs["first"].started
        self.assertTrue(buildbox.LOAD_WINDOW_SECONDS <= apart < buildbox.LOAD_WINDOW_SECONDS + 30, apart)

    def test_the_end_of_a_run_is_written_down(self) -> None:
        """The server remembers when it last got lighter."""
        name = self.ready_server()
        self.assertEqual(self.ledger().servers[name].released, self.clock.now())

    def test_a_torn_line_of_the_run_log_does_not_stop_a_run(self) -> None:
        """The usual durations are a help, not a condition of a run."""
        self.cfg.state_dir.mkdir(parents=True)
        (self.cfg.state_dir / "runs.jsonl").write_text('{"check": "frontend-full", "resu\n')
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)

    def test_only_lines_of_numbers_are_samples(self) -> None:
        """What a server answers is data: warnings, junk and absurd numbers are skipped."""
        junk = ["Warning: added host", "BUILDBOX-NOW 1000", "rm -rf /", "9" * 5000 + " 1 1 1 - -",
                "995 250 10 20 - -", "990 40 10 20 0.50 -"]
        samples = buildbox.parse_samples("\n".join(junk))
        self.assertEqual([(s.age, s.cpu) for s in samples], [(5, 100), (10, 40)])

    def test_old_samples_are_no_measurement(self) -> None:
        """The newest sample must be recent and there must be two minutes of them."""
        name = self.ready_server()
        entry = self.ledger().servers[name]
        for rule, fresh in ((load_rule(), True), (load_rule(age=60), False), (load_rule(count=5), False)):
            self.box_answers(extra=[rule])
            self.assertEqual(buildbox.live_load(self.cfg, entry) is not None, fresh, rule["stdout"][:80])

    def test_the_usual_duration_is_the_median_of_the_run_log(self) -> None:
        """Completed runs count; stopped ones do not; without any the table's value holds."""
        self.cfg.state_dir.mkdir(parents=True)
        rows = [("passed", 10), ("failed", 12), ("flaky", 20), ("interrupted", 40), ("unavailable", "")]
        with (self.cfg.state_dir / "runs.jsonl").open("w") as out:
            for result, minutes in rows:
                out.write(json.dumps({"check": "frontend-full", "result": result, "minutes": minutes}) + "\n")
        usual = buildbox.usual_seconds(self.cfg)
        self.assertEqual(usual["frontend-full"], 12 * MINUTE)
        self.assertEqual(usual["backend-full"], buildbox.CHECKS["backend-full"].usual_seconds)

    def test_the_reason_of_an_order_is_journaled_and_shown(self) -> None:
        """orders.jsonl and `show` say why a server was rented; `show` prints its load."""
        self.box_answers(extra=[load_rule(cpu=88, mem_mb=9000)])
        self.run_check()
        name = next(iter(self.ledger().servers))
        posts = [r for r in buildbox.read_journal(self.cfg) if r["event"] == "post"]
        self.assertEqual(posts[0]["reason"], "no server can take frontend-full")
        with self.assertLogs("buildbox", level=logging.INFO) as captured:
            buildbox.show(self.cfg)
        text = "\n".join(captured.output)
        self.assertIn(f"{name} ordered because: no server can take frontend-full", text)
        self.assertIn("load of the last 3 min: CPU 88 %, memory peak 8.8 of 31.2 GB", text)

    def test_a_row_holds_the_load_of_the_server_during_the_run(self) -> None:
        """Mean and p90 CPU and the memory peak, from the samples that fall into the run."""
        now = 500_000
        samples = [f"BUILDBOX-NOW {now}", f"{now - 900} 100 30000 32000 - -"]  # before the run
        samples += [f"{now - 5 * i} {cpu} {mem} 32000 - -" for i, (cpu, mem) in enumerate(
            zip((90, 10, 20, 30, 40, 50, 60, 70, 80, 90), (5000, 7000, *([4000] * 8))))]
        self.box_answers(extra=[{"match": "buildbox-load", "exit": 0, "stdout": "\n".join(samples) + "\n"}])
        self.slow_box(600)
        result = self.run_check()
        row = self.rows()[0]
        self.assertEqual((row["cpu_mean"], row["cpu_p90"], row["mem_peak_mb"]), (54, 90, 7000))
        self.assertEqual(row["server"], result.server)
        self.assertEqual(row["busy_until"] - row["busy_from"], 600)

    def test_a_server_without_a_sampler_leaves_the_load_empty(self) -> None:
        """No samples: the row says nothing about the load, the run is unaffected."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        row = self.rows()[0]
        self.assertEqual((row["cpu_mean"], row["cpu_p90"], row["mem_peak_mb"]), ("", "", ""))


class SamplerTest(unittest.TestCase):
    """box/load.sh against the /proc of this machine."""

    @unittest.skipUnless(Path("/proc/stat").exists(), "load.sh runs on the Linux build server: it reads /proc")
    def test_the_sampler_writes_lines_the_host_reads(self) -> None:
        """Three samples a second apart: parsed, in range, memory below the total."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "buildbox-load"
            subprocess.run(["bash", str(ROOT / "box" / "load.sh"), str(out), "1", "3"], check=True,
                           capture_output=True, timeout=30)
            lines = out.read_text().splitlines()
        now = int(lines[-1].split()[0])
        samples = buildbox.parse_samples("\n".join([f"BUILDBOX-NOW {now}", *lines]))
        self.assertEqual(len(samples), 3, lines)
        total = int(Path("/proc/meminfo").read_text().split()[1]) // 1024
        for sample in samples:
            self.assertTrue(0 <= sample.cpu <= 100, sample)
            self.assertEqual(sample.mem_total_mb, total)
            self.assertTrue(0 < sample.mem_mb < total, sample)
            self.assertEqual(sample.cpu_pressure is None, not Path("/proc/pressure/cpu").exists())

    def test_setup_starts_the_sampler(self) -> None:
        """First boot starts it as a unit of the server, so it lives and dies with the box, and
        the unit is restarted when the sampler ends."""
        setup = (ROOT / "box" / "setup.sh").read_text().replace("\\\n", " ")
        command = shlex.split(next(line for line in setup.splitlines() if line.startswith("systemd-run ")))
        self.assertIn("--unit=buildbox-load", command)
        self.assertIn(("-p", "Restart=always"), list(zip(command, command[1:])))
        self.assertEqual(command[-2:], ["/bin/bash", "/opt/buildbox/load.sh"])  # box/ is installed there
        self.assertTrue((ROOT / "box" / Path(command[-1]).name).is_file())
        self.assertIn("/run/buildbox-load", (ROOT / "box" / "load.sh").read_text())


if __name__ == "__main__":
    unittest.main()
