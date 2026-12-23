"""`run --affected-green`: the note of the run row, the warning without it, the red share in `stats`."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from unittest.mock import patch

from helpers import Harness

import buildbox

WARNING = "affected tests should be green"


class AffectedGreenTest(Harness):
    def main_run(self, *extra: str) -> list[str]:
        """The `run` command; returns the warning lines about the affected tests."""
        self.reaper_alive()
        argv = ["run", "--repo", str(self.repo), "--commit", self.commit, "--check", "frontend-full", *extra]
        with patch.object(buildbox, "load_config", return_value=self.cfg), \
                self.assertLogs(buildbox.log, "INFO") as logs, redirect_stdout(io.StringIO()):
            self.code = buildbox.main(argv)
        return [line for line in logs.output if WARNING in line]

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in (self.cfg.state_dir / "runs.jsonl").read_text().splitlines()]

    def test_the_note_is_stored_in_the_run_row_and_no_warning_is_printed(self) -> None:
        self.box_answers()
        self.assertEqual(self.main_run("--affected-green", "npm test -- src/a: 12 green\nsecond line"), [])
        self.assertEqual(self.code, 0)
        self.assertEqual(self.rows()[-1]["affected_green"], "npm test -- src/a: 12 green second line")

    def test_without_the_note_the_check_runs_with_one_warning(self) -> None:
        self.box_answers()
        for extra in ((), ("--affected-green", "  ")):
            with self.subTest(extra=extra):
                self.assertEqual(len(self.main_run(*extra)), 1)
                self.assertEqual(self.code, 0)
                self.assertEqual((self.rows()[-1]["result"], self.rows()[-1]["affected_green"]), ("passed", ""))

    def test_the_csv_keeps_its_columns(self) -> None:
        self.box_answers()
        self.main_run("--affected-green", "secret-note")
        target = self.tmp / "runs.csv"
        buildbox.export_runs(self.cfg, target)
        text = target.read_text()
        self.assertEqual(text.splitlines()[0], ",".join(buildbox.RUN_COLUMNS))
        self.assertNotIn("secret-note", text)

    def test_stats_show_the_red_share_with_and_without_the_note_also_after_an_export(self) -> None:
        for code, note in ((0, "ok"), (1, "ok"), (0, "ok"), (0, "ok"), (1, ""), (0, "")):
            self.box_answers(exit_code=code)
            self.run_check(affected_green=note)
        self.run_check("no-such-check")  # not run: counts nowhere
        with (self.cfg.state_dir / "runs.jsonl").open("a") as out:  # a row of the version before the note
            out.write(json.dumps({"date_utc": "2026-12-11", "result": "failed", "check": "frontend-full"}) + "\n")
        buildbox.export_runs(self.cfg, self.tmp / "runs.csv")
        text = "\n".join(buildbox.stats_lines(self.cfg, self.tmp / "runs.csv", 7))
        self.assertIn("Красные полные проверки: с отметкой о зелёных затронутых тестах – 25 % (1 из 4), "
                      "без отметки – 50 % (1 из 2)", text)

    def test_stats_without_such_runs_say_so(self) -> None:
        text = "\n".join(buildbox.stats_lines(self.cfg, self.tmp / "runs.csv", 7))
        self.assertIn("Красные полные проверки: с отметкой о зелёных затронутых тестах – нет прогонов, без отметки – нет прогонов", text)
