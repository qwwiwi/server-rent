"""Shell scripts of the box: they parse, and the root wrapper takes nothing but its three plain arguments."""

from __future__ import annotations

import subprocess
import unittest

from helpers import ROOT

import buildbox

BOX = ROOT / "box"


class BoxScriptsTest(unittest.TestCase):
    """Static checks; the scripts themselves need a real server."""

    def test_every_script_parses(self) -> None:
        """bash -n over box/*.sh and scripts/*.sh."""
        scripts = sorted(BOX.glob("*.sh")) + sorted((ROOT / "scripts").glob("*.sh"))
        self.assertGreaterEqual(len(scripts), 6)
        for script in scripts:
            done = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"{script.name}: {done.stderr}")

    def test_every_check_has_its_script(self) -> None:
        """Each name of the CHECKS table has box/check-<name>.sh, and run.sh knows it."""
        wrapper = (BOX / "run.sh").read_text()
        for name in buildbox.CHECKS:
            self.assertTrue((BOX / f"check-{name}.sh").is_file(), name)
            self.assertIn(name, wrapper)

    def test_wrapper_refuses_anything_but_a_run_id_a_known_check_and_a_number(self) -> None:
        """Bad arguments end with exit 64 before anything is touched."""
        good = ["261212-101500-abc123", "frontend-full", "600"]
        for position, bad in ((0, "../../etc"), (0, "x; rm -rf /"), (1, "anything"), (2, "1h"), (2, "")):
            arguments = list(good)
            arguments[position] = bad
            done = subprocess.run(["bash", str(BOX / "run.sh"), *arguments], capture_output=True, text=True)
            self.assertEqual(done.returncode, 64, f"{arguments}: {done.stdout}{done.stderr}")

    def test_run_ids_of_the_host_match_the_wrapper(self) -> None:
        """The id format the host generates is the one run.sh accepts."""
        self.assertIn("^[0-9]{6}-[0-9]{6}-[0-9a-f]{6}$", (BOX / "run.sh").read_text())
        self.assertRegex(buildbox.new_run_id(1_797_000_000.0), r"^[0-9]{6}-[0-9]{6}-[0-9a-f]{6}$")

    def test_setup_creates_database_clusters_before_any_run(self) -> None:
        """Clusters for every part exist after setup; nothing creates them during a run."""
        self.assertIn("pg_createcluster", (BOX / "setup-be.sh").read_text())
        for name in ("part.sh", "run.sh", "check-backend-full.sh", "backend_full.py"):
            self.assertNotIn("pg_createcluster", (BOX / name).read_text(), name)


if __name__ == "__main__":
    unittest.main()
