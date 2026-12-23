"""Reusing a standing server: no extra one is rented, an idle one goes, and a check left alive
on a server is stopped before the server is used again."""

from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import START, Harness
from test_load import load, server, slot

import buildbox

MINUTE = 60
TICK = 300
DEAD_PID = 2**22 + 12345  # above the largest process id of Linux
FRONTEND = buildbox.CHECKS["frontend-full"]


class ReuseHarness(Harness):
    """One standing idle server, and helpers to leave runs on it."""

    def up(self) -> str:
        """One green run leaves an empty ready server; returns its name."""
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        return next(iter(self.ledger().servers))

    def ticks(self, count: int) -> None:
        """Run the reaper count times, five minutes apart."""
        for _ in range(count):
            self.clock.advance(TICK)
            buildbox.reap(self.cfg)

    def leave_dead_run(self, name: str, run_id: str = "dead-run", seconds: float = 3600) -> None:
        """A booking whose owner died, as after a crash of the daemon."""
        deadline = self.clock.now() + seconds
        with buildbox.ledger_lock(self.cfg) as ledger:
            entry = ledger.servers[name]
            entry.runs[run_id] = buildbox.RunSlot(cores=FRONTEND.cores, pid=DEAD_PID, deadline=deadline,
                                                  check=FRONTEND.name, started=self.clock.now())
            entry.lease_until = deadline + buildbox.LEASE_GRACE_SECONDS

    def acquire(self, run_id: str = "next") -> "buildbox.Server":
        """Book a frontend check with a live reaper."""
        self.reaper_alive()
        return buildbox.acquire(self.cfg, FRONTEND, run_id)

    def stops(self) -> list[str]:
        """Commands sent to stop a unit."""
        return [call["command"] for call in self.ssh_calls() if "systemctl stop" in call["command"]]


class EndedLeaseTest(ReuseHarness):
    """Between the end of a lease and the next reaper tick the server still stands and is paid."""

    def test_an_idle_server_past_its_lease_takes_the_next_run_and_none_is_rented(self) -> None:
        name = self.up()
        self.clock.advance(buildbox.IDLE_SECONDS + 1)
        self.assertEqual(self.acquire().name, name)
        self.assertEqual(self.provider.count("POST", "/servers"), 1)
        buildbox.reap(self.cfg)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)

    def test_a_server_told_to_go_takes_no_run(self) -> None:
        """`delete` sets the lease to zero: that server is not picked up again."""
        name = self.up()
        with buildbox.ledger_lock(self.cfg) as ledger:
            ledger.servers[name].lease_until = 0.0
        self.assertNotEqual(self.acquire().name, name)


class DeadOwnerTest(ReuseHarness):
    """The reaper needs nothing from the process that booked a run."""

    def test_the_server_of_a_dead_owner_goes_after_ten_idle_minutes_without_a_new_run(self) -> None:
        name = self.up()
        self.leave_dead_run(name)
        self.ticks(2)  # the first tick frees the run, ten minutes start there
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)
        self.ticks(1)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 1)

    def test_freeing_a_dead_run_cuts_the_lease_and_marks_the_release(self) -> None:
        """The mark keeps the load of that run from renting a second server."""
        alone = server(slot("frontend-full", MINUTE))
        alone.runs["r0"].pid = DEAD_PID
        shared = server(slot("frontend-full", MINUTE), slot("frontend-full", MINUTE), name="b", number=2)
        shared.runs["r0"].pid = DEAD_PID
        buildbox.prune_runs(buildbox.Ledger(servers={"a": alone, "b": shared}), START)
        self.assertEqual((alone.runs, alone.lease_until, alone.released), ({}, START + buildbox.IDLE_SECONDS, START))
        self.assertEqual((list(shared.runs), shared.lease_until, shared.released), (["r1"], START + 99999, START))


class LeftAliveTest(ReuseHarness):
    """A run the ledger no longer counts may still be running on the server."""

    def lose_connection(self, stop_exit: int = 0) -> "buildbox.RunResult":
        """A run whose ssh connection breaks while the check runs."""
        self.box_answers(exit_code=255, extra=[{"match": "systemctl stop", "exit": stop_exit}])
        result = self.run_check()
        self.assertEqual(result.result, "interrupted")
        return result

    def test_a_lost_connection_stops_the_unit_of_the_run(self) -> None:
        name = self.up()
        result = self.lose_connection()
        self.assertEqual(len(self.stops()), 1)
        self.assertIn(f"bb-{result.run_id}.service", self.stops()[0])
        self.assertEqual(self.ledger().servers[name].orphans, [])

    def test_an_interrupted_caller_stops_the_unit_of_the_run(self) -> None:
        self.up()
        original = buildbox.ssh

        def interrupted(cfg, server, command, **kwargs):  # noqa: ANN001, ANN003, ANN202
            if "run.sh" in command:
                raise KeyboardInterrupt
            return original(cfg, server, command, **kwargs)

        buildbox.ssh = interrupted
        self.addCleanup(setattr, buildbox, "ssh", original)
        result = self.run_check()
        self.assertEqual(result.exit_code, 130)
        self.assertEqual(len(self.stops()), 1)
        self.assertIn(f"bb-{result.run_id}.service", self.stops()[0])

    def test_a_run_that_ended_normally_stops_nothing(self) -> None:
        self.up()
        self.box_answers(exit_code=1)
        self.assertEqual(self.run_check().exit_code, 1)
        self.assertEqual(self.stops(), [])

    def test_an_unconfirmed_stop_keeps_the_server_from_taking_a_run_as_empty(self) -> None:
        name = self.up()
        result = self.lose_connection(stop_exit=255)
        self.assertEqual(self.ledger().servers[name].orphans, [result.run_id])
        with self.assertRaises(buildbox.Unavailable):
            self.acquire()
        self.assertEqual(self.ledger().servers[name].runs, {})
        self.assertGreater(len(self.stops()), 1)  # asked again while waiting
        self.assertEqual(self.provider.count("POST", "/servers"), 1)

    def test_the_server_is_taken_once_the_stop_is_confirmed(self) -> None:
        name = self.up()
        self.lose_connection(stop_exit=255)
        self.box_answers()
        self.assertEqual(self.acquire().name, name)
        self.assertEqual(self.ledger().servers[name].orphans, [])

    def test_a_pruned_run_is_stopped_outside_the_lock_before_the_server_is_reused(self) -> None:
        name = self.up()
        self.leave_dead_run(name)
        original, seen = buildbox.ssh, []

        def watching(cfg, server, command, **kwargs):  # noqa: ANN001, ANN003, ANN202
            if "systemctl stop" in command:
                with (cfg.state_dir / "ledger.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises when the ledger is locked
                seen.append(list(buildbox.read_ledger(cfg).servers[name].runs))
            return original(cfg, server, command, **kwargs)

        buildbox.ssh = watching
        self.addCleanup(setattr, buildbox, "ssh", original)
        self.assertEqual(self.acquire().name, name)
        self.assertEqual(seen, [[]])  # stopped once, while nothing new was booked
        self.assertIn("bb-dead-run.service", self.stops()[0])

    def test_a_run_pruned_by_the_reaper_is_stopped_before_reuse(self) -> None:
        name = self.up()
        self.leave_dead_run(name)
        self.ticks(1)
        self.assertEqual(self.stops(), [])
        self.assertEqual(self.acquire().name, name)
        self.assertEqual(len(self.stops()), 1)

    def test_a_server_with_an_unconfirmed_stop_is_not_full_by_that_alone(self) -> None:
        """Waiting is the answer on an unloaded server: nothing is rented beside it."""
        entry = server()
        entry.orphans = ["gone"]
        ledger = buildbox.Ledger(servers={"a": entry})
        decision = buildbox.admit(ledger, FRONTEND, START, 20 * MINUTE, loads={"a": load(5)})
        self.assertEqual(decision.action, "wait")


class SilentReaperTest(ReuseHarness):
    """Without a reaper nothing would delete a server: a standing one takes no run either."""

    def test_a_standing_server_takes_no_run_while_the_reaper_is_silent(self) -> None:
        name = self.up()
        self.reaper_alive()
        self.clock.advance(buildbox.REAPER_MAX_SILENCE_SECONDS + 1)
        with self.assertRaisesRegex(buildbox.Unavailable, "reaper"):
            buildbox.acquire(self.cfg, FRONTEND, "next")
        self.assertEqual(self.ledger().servers[name].runs, {})
        alerts = (self.cfg.state_dir / "alerts.jsonl").read_text()
        self.assertIn("reaper-silent", alerts)


class StopCommandTest(unittest.TestCase):
    """The command itself, against a stub systemctl."""

    def test_the_mark_of_the_run_is_left_before_the_unit_is_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "systemctl"
            stub.write_text(f'#!/bin/sh\n[ "$1" = stop ] && {{ [ -e {tmp}/cancel/r1 ]; exit; }}\n'
                            f'[ -e {tmp}/cancel/r1 ] && echo inactive || echo active\n')
            stub.chmod(0o700)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}"}
            command = buildbox.stop_unit_command("r1", marks=f"{tmp}/cancel")
            self.assertEqual(subprocess.run(["sh", "-c", command], env=env).returncode, 0)
            self.assertTrue((Path(tmp) / "cancel" / "r1").exists())

    def test_a_mark_that_cannot_be_left_is_not_a_confirmed_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "file").touch()
            stub = Path(tmp) / "systemctl"
            stub.write_text(f'#!/bin/sh\n[ "$1" = stop ] && {{ touch {tmp}/stopped; exit; }}\necho inactive\n')
            stub.chmod(0o700)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}"}
            command = buildbox.stop_unit_command("r1", marks=f"{tmp}/file/cancel")
            done = subprocess.run(["sh", "-c", command], env=env, capture_output=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertTrue((Path(tmp) / "stopped").exists(), "the unit is stopped all the same")

    def confirmed(self, show: str, stop_exit: int = 0) -> bool:
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "systemctl"
            stub.write_text(f'#!/bin/sh\n[ "$1" = stop ] && exit {stop_exit}\n{show}\n')
            stub.chmod(0o700)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}"}
            command = buildbox.stop_unit_command("r1", marks=f"{tmp}/cancel")
            return subprocess.run(["sh", "-c", command], env=env).returncode == 0

    def test_only_a_unit_that_is_not_running_is_confirmed(self) -> None:
        self.assertTrue(self.confirmed("echo inactive", stop_exit=5))  # no such unit any more
        self.assertTrue(self.confirmed("echo failed"))
        for state in ("active", "deactivating", "activating"):
            self.assertFalse(self.confirmed(f"echo {state}", stop_exit=1), state)
        self.assertFalse(self.confirmed("exit 1", stop_exit=1))  # systemd does not answer


class ServerWithRunsFirstTest(unittest.TestCase):
    """An empty server is left to reach the end of its lease."""

    def pick(self, busy_cpu: float) -> str:
        empty = server(name="a")
        busy = server(slot("frontend-full", 10 * MINUTE), name="b", number=2)
        ledger = buildbox.Ledger(servers={"a": empty, "b": busy})
        decision = buildbox.admit(ledger, FRONTEND, START, 0, loads={"a": load(2), "b": load(busy_cpu)})
        self.assertEqual(decision.action, "use")
        return decision.server

    def test_a_half_empty_server_is_filled_before_an_idle_one(self) -> None:
        self.assertEqual(self.pick(30), "b")

    def test_the_idle_server_takes_what_the_loaded_one_cannot(self) -> None:
        self.assertEqual(self.pick(90), "a")


if __name__ == "__main__":
    unittest.main()
