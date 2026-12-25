#!/usr/bin/env python3
"""The check «python-full» on the build server. Run as root: python_full.py <run folder> <run user>.

Order of work, the first failure ends the check:
  1. a PostgreSQL 16 cluster of this run alone: it lives in the folder of the run, runs as the run
     user, listens on a port of its own with a random password and dies with the unit of the run.
     TEST_DATABASE_URL points at the empty database `test` in it;
  2. `sync_command` of python-full.json (uv sync --locked: exactly uv.lock, or red);
  3. scripts/check.sh of the repository;
  4. `extra_command` of python-full.json, when there is one.
After 3 and 4 the record of the test runners decides (failures.py): a pytest, vitest or Playwright
run that failed, was cut short or did not finish makes the check red, whatever a script did with
the exit code. scripts/check.sh has to run pytest: a check without a pytest record is red.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import failures

BOX = Path(__file__).resolve().parent
PG_BIN = Path("/usr/lib/postgresql/16/bin")
READY = Path("/opt/buildbox-python.ready")  # setup-py.sh
PYTHON = "3.13"
EXIT_NOT_CONFIGURED = 78
EXIT_STEP = 125  # run.sh: «a check step did not complete», neither green nor red
# Exit codes with a meaning of their own between run.sh and the host (buildbox.py): from the
# repository's code they are just a failure.
RESERVED = frozenset({75, 78, 79, 80})
FOLLOW_SECONDS = 0.2
# The virtual environment of the repository learns where the record plugin is. PYTHONPATH alone is
# not enough: a check script may set its own.
LINK_RECORD = ("for dir in .venv/lib/python3*/site-packages; do "
               f'[ ! -d "$dir" ] || echo {BOX}/pyrecord > "$dir/buildbox-record.pth"; done')
log = logging.getLogger("python-full")


@dataclass(frozen=True)
class Plan:
    """What to run, from python-full.json.

    Attributes:
        sync_command: Installs the dependencies.
        extra_name: Name of the extra step in the report.
        extra_command: One more command after scripts/check.sh, or "".
    """

    sync_command: str
    extra_name: str
    extra_command: str


def load_plan(config: Path) -> Plan:
    """Read python-full.json."""
    data = json.loads(config.read_text())
    return Plan(sync_command=str(data["sync_command"]), extra_name=str(data.get("extra_name") or "extra command"),
                extra_command=str(data.get("extra_command", "")))


class Check:
    """One run of the check: its folder (logs, report, src beside each other) and its unix user."""

    def __init__(self, run: Path, user: str) -> None:
        self.run, self.user = run, user
        self.tree, self.logs, self.report = run / "src", run / "logs", run / "report"
        self.env_file = run / "python-full.env"
        self.started = time.monotonic()

    def step(self, name: str, command: str) -> int:
        """Run one shell command as the run user inside the tree and show its output.

        The output goes into a file, not a pipe: a process the command leaves behind must not
        keep the check waiting.
        """
        log.info("==> box: %s (at %ds)", name, time.monotonic() - self.started)
        path = self.logs / (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".out")
        with path.open("wb") as out:
            process = subprocess.Popen(["bash", str(BOX / "as-build.sh"), self.user, f"cd {self.tree} && {command}"],
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        with path.open("rb") as shown:
            code = None
            while code is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    code = process.wait(FOLLOW_SECONDS)
                while chunk := shown.read(65536):  # after the wait: also what came right before the end
                    sys.stdout.buffer.write(chunk)
                sys.stdout.flush()
        return code if code >= 0 else 128 - code

    def private(self, name: str, text: str) -> Path:
        """A file of root in the folder of the run that the run user may read and other runs may
        not. Passwords travel this way: a command line is open to everybody on the server."""
        path = self.run / name
        path.touch(mode=0o640)
        path.write_text(text)
        subprocess.run(["chgrp", self.user, str(path)], check=True)
        return path

    def database(self) -> bool:
        """Start the PostgreSQL of this run and write the environment of the later steps."""
        data, password = self.run / "pg", secrets.token_hex(16)
        # Unique among the runs of the server, as the unix user is; below the ephemeral ports.
        port = 10000 + int(subprocess.run(["id", "-u", self.user], capture_output=True, text=True,
                                          check=True).stdout) % 20000
        subprocess.run(["install", "-d", "-m", "700", "-o", self.user, "-g", self.user, str(data)], check=True)
        settings = {
            "TEST_DATABASE_URL": f"postgresql://postgres:{password}@127.0.0.1:{port}/test",
            "UV_PYTHON_INSTALL_DIR": "/opt/python", "UV_PYTHON": PYTHON, "UV_PYTHON_DOWNLOADS": "never",
        }
        self.env_file = self.private("python-full.env",
                                     "".join(f"export {name}={value}\n" for name, value in settings.items()))
        password_file = self.private("postgres.password", password + "\n")
        # Local connections go through a socket in a folder that only the run user may enter.
        return self.step("postgres", " && ".join((
            "export LC_ALL=C",  # without a valid locale the server refuses to start on macOS
            f"{PG_BIN}/initdb -D {data}/data -U postgres -E UTF8 --locale=C --no-sync --auth-local=trust "
            f"--auth-host=scram-sha-256 --pwfile={password_file} > /dev/null",
            f"printf '%s\\n' \"listen_addresses = '127.0.0.1'\" 'port = {port}' \"unix_socket_directories = '{data}'\" "
            f"'max_connections = 300' 'shared_buffers = 512MB' 'fsync = off' 'synchronous_commit = off' "
            # Many test files side by side, each with databases of its own, run out of the default 64 locks. JIT is on
            # in the packages of Ubuntu and spends seconds on compiling a wide query over a few test rows.
            f"'full_page_writes = off' 'max_locks_per_transaction = 1024' 'jit = off' >> {data}/data/postgresql.conf",
            f"{{ {PG_BIN}/pg_ctl -D {data}/data -l {data}/server.log -w -t 60 start > /dev/null || "
            f"{{ tail -n 20 {data}/server.log; false; }}; }}",
            f"{PG_BIN}/createdb -h {data} -p {port} -U postgres test",
        ))) == 0

    def stop_database(self) -> None:
        """Stop it. The end of the unit would do as well; a test on a computer has no unit."""
        self.step("postgres-stop", f"{PG_BIN}/pg_ctl -D {self.run}/pg/data -m immediate stop > /dev/null 2>&1 || true")

    def recorded(self, name: str, command: str) -> int:
        """Run a step whose test runners are recorded; returns the exit code it counts as."""
        code = self.step(name, (
            f". {self.env_file} && export PATH={self.tree}/.venv/bin:$PATH BUILDBOX_REPORT_DIR={self.report} "
            f"NODE_OPTIONS='--require {BOX}/max-failures.cjs' "
            f"PYTEST_PLUGINS=buildbox_record PYTHONPATH={BOX}/pyrecord && {command}"))
        record = failures.read(self.report)
        if any(self.report.glob("pytest-*.jsonl")):  # green with everything skipped must be seen
            log.info("==> box: pytest: %d passed, %d skipped of %d tests", record.passed, record.skipped, record.planned)
        code, line = failures.verdict(record, 1 if code in RESERVED else code)
        if not line and code == 0 and not any(self.report.glob("pytest-*.jsonl")):
            code, line = 1, "==> box: red: no pytest run was recorded"
        if line:
            log.info("%s", line)
        return code

    def main(self, plan: Plan) -> int:
        """The whole check; returns its exit code."""
        if not READY.exists():
            log.info("python-full: uv, Python %s or PostgreSQL 16 is missing on this server, see its setup log", PYTHON)
            return EXIT_NOT_CONFIGURED
        try:
            if not self.database():
                log.info("python-full: the database did not start")
                return EXIT_STEP
            code = self.step("sync", f". {self.env_file} && {plan.sync_command} && {LINK_RECORD}")
            if code:
                return 1 if code in RESERVED else code
            code = self.recorded("scripts/check.sh", "bash scripts/check.sh")
            if code == 0 and plan.extra_command:
                code = self.recorded(f"extra: {plan.extra_name}", plan.extra_command)
        finally:
            self.stop_database()
        if code == 0:
            log.info("==> box: done (at %ds)", time.monotonic() - self.started)
        return code


def main() -> int:
    """Entry point on the box."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    return Check(Path(sys.argv[1]), sys.argv[2]).main(load_plan(BOX / "python-full.json"))


if __name__ == "__main__":
    sys.exit(main())
