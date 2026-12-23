"""The command line and the config file (commands that need no server)."""

from __future__ import annotations

import contextlib
import io

from helpers import ROOT, Harness

import buildbox


class CliTest(Harness):
    """`buildbox.py --config FILE <command>` against the fake provider."""

    def setUp(self) -> None:
        super().setUp()
        self.config = self.tmp / "config.toml"
        self.config.write_text(
            f'state_dir = "{self.cfg.state_dir}"\n'
            f'api_url = "{self.cfg.api_url}"\n'
            f'key_file = "{self.cfg.key_file}"\n'
            f'stamp_key_file = "{self.cfg.stamp_key_file}"\n'
            f'ssh_key = "{self.cfg.ssh_key}"\n'
            "rub_per_hour = 40.5\n"
            "min_balance = 1000\n"
            f'[repos."{self.repo}"]\n'
            'project = "demo"\n'
            'checks = ["frontend-full"]\n'
        )

    def main(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = buildbox.main(["--config", str(self.config), *args])
        return code, out.getvalue()

    def test_config_file_is_read(self) -> None:
        """Paths, price and the allowlist come from the file; limits cannot be set there."""
        cfg = buildbox.load_config(self.config)
        self.assertEqual((cfg.rub_per_hour, cfg.min_balance, cfg.state_dir), (40.5, 1000.0, self.cfg.state_dir))
        self.assertEqual(cfg.repos[str(self.repo.resolve())].checks, ("frontend-full",))
        self.config.write_text(self.config.read_text() + "")
        with self.assertRaises(AttributeError):
            _ = cfg.max_servers

    def test_the_example_config_parses_and_allows_nothing_by_accident(self) -> None:
        """config.example.toml is valid TOML; its placeholders open no real path."""
        cfg = buildbox.load_config(ROOT / "config.example.toml")
        self.assertFalse(cfg.ssh_key.exists())
        self.assertEqual(sorted(rule.project for rule in cfg.repos.values()), ["my-api", "my-app"])

    def test_a_missing_config_allows_no_repository(self) -> None:
        """Without a config file no repository is allowed and no ssh key is set, so nothing can run."""
        cfg = buildbox.load_config(self.tmp / "absent.toml")
        self.assertEqual((cfg.repos, cfg.ssh_key), ({}, None))

    def test_tests_cannot_reach_the_real_home(self) -> None:
        """Default paths point into a throwaway home while tests run."""
        self.assertIn("buildbox-test-home-", str(buildbox.Config().state_dir))
        self.assertIn("buildbox-test-home-", str(buildbox.Config().key_file))

    def test_commands_without_a_server(self) -> None:
        """show, reap, stats, export, verify and delete answer with sane exit codes."""
        self.assertEqual(self.main("show")[0], 1, "no reaper tick yet: show says so with its exit code")
        self.assertEqual(self.main("reap")[0], 0)
        self.assertEqual(self.main("show")[0], 0)
        self.assertEqual(self.main("clear", "rent-build-unknown")[0], 2)
        code, text = self.main("stats", "--since", "7d", "--csv", str(self.tmp / "runs.csv"))
        self.assertEqual(code, 0)
        self.assertIn("Арендованные серверы по дням", text)
        self.assertEqual(self.main("export", "--csv", str(self.tmp / "runs.csv"))[0], 0)
        self.assertEqual(self.main("export")[0], 0)
        self.assertTrue((self.cfg.state_dir / "runs.csv").exists(), "the default file is in the state folder")
        self.assertEqual(self.main("verify", "--repo", str(self.repo), "--commit", self.commit,
                                   "--check", "frontend-full")[0], 1)
        self.assertEqual(self.main("delete", "rent-build-unknown")[0], 2)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(self.provider.count("DELETE", "/servers/"), 0)

    def test_a_refused_run_is_one_row_and_exit_75(self) -> None:
        """`run` of a check the repository may not run: exit 75, nothing ordered, one log row."""
        code, _ = self.main("run", "--repo", str(self.repo), "--commit", self.commit, "--check", "backend-full")
        self.assertEqual(code, buildbox.EXIT_UNAVAILABLE)
        self.assertEqual(self.provider.count("POST", "/servers"), 0)
        self.assertEqual(len((self.cfg.state_dir / "runs.jsonl").read_text().splitlines()), 1)
