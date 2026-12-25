"""The browser cache of a server: Linux builds only, made on any host, sent without private paths."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT, Harness

import buildbox

SCRIPT = ROOT / "scripts" / "linux_browsers.py"
ELF_X64 = b"\x7fELF\x02\x01\x01" + b"\0" * 9 + b"\x02\x00\x3e\x00" + b"\0" * 20
ELF_ARM = ELF_X64.replace(b"\x3e\x00", b"\xb7\x00")
MACH_O = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + b"\0" * 24


def add_browser(cache: Path, program: str, start: bytes) -> None:
    """Put one executable into a cache folder."""
    path = cache / program
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(start)
    path.chmod(0o755)


class CacheTest(unittest.TestCase):
    """browser_cache_problem says why a cache is useless on a server, or nothing."""

    def setUp(self) -> None:
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory())) / "cache"

    def test_linux_browsers_are_fine(self) -> None:
        add_browser(self.cache, "chromium-1208/chrome-linux64/chrome", ELF_X64)
        self.assertEqual(buildbox.browser_cache_problem(self.cache), "")

    def test_other_builds_and_empty_caches_are_named(self) -> None:
        self.assertIn("no browser cache", buildbox.browser_cache_problem(self.cache))
        self.assertIn("no browser cache", buildbox.browser_cache_problem(None))
        self.cache.mkdir()
        self.assertIn("holds no browser", buildbox.browser_cache_problem(self.cache))
        add_browser(self.cache, "chromium-1208/chrome-linux64/chrome", ELF_X64)
        add_browser(self.cache, "firefox-1500/Nightly.app/Contents/MacOS/firefox", MACH_O)
        self.assertIn("firefox-1500", buildbox.browser_cache_problem(self.cache))

    def test_linux_for_another_processor_is_named(self) -> None:
        add_browser(self.cache, "chromium-1208/chrome-linux/chrome", ELF_ARM)
        self.assertIn("chromium-1208", buildbox.browser_cache_problem(self.cache))


class FinderTest(Harness):
    """macOS leaves `.DS_Store` in every folder somebody opened."""

    def test_a_look_into_the_box_folder_changes_no_check(self) -> None:
        """The digest of the scripts decides which servers are used and which records hold."""
        self.cfg.box_dir = self.tmp / "box"
        shutil.copytree(ROOT / "box", self.cfg.box_dir, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        before = buildbox.box_hash(self.cfg)
        self.box_answers()
        self.assertEqual(self.run_check().exit_code, 0)
        for folder in (self.cfg.box_dir, self.cfg.box_dir / "pyrecord"):
            (folder / ".DS_Store").write_bytes(b"\0\0\0\1Bud1")
        self.assertEqual(buildbox.box_hash(self.cfg), before)
        self.assertTrue(buildbox.verify(self.cfg, self.repo, self.commit, "frontend-full")[0])


class FirstBootTest(Harness):
    """What a new server gets."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.playwright_cache = self.tmp / "cache"
        self.box_answers()

    def sent(self) -> list[dict]:
        return [call for call in self.ssh_calls() if "/opt/ms-playwright" in call["command"]]

    def test_linux_browsers_are_sent_without_the_paths_of_this_host(self) -> None:
        """`.links` of the cache names folders of the user."""
        add_browser(self.cfg.playwright_cache, "chromium-1208/chrome-linux64/chrome", ELF_X64)
        add_browser(self.cfg.playwright_cache, ".links/abc", b"/home/somebody/project/node_modules")
        self.assertEqual(self.run_check().exit_code, 0)
        call, = self.sent()
        with tarfile.open(call["stdin"]) as tar:
            names = tar.getnames()
        self.assertIn("ms-playwright/chromium-1208/chrome-linux64/chrome", names)
        self.assertEqual([name for name in names if "/." in name], [])

    def test_browsers_of_macos_are_not_sent_and_show_says_so(self) -> None:
        add_browser(self.cfg.playwright_cache, "chromium-1208/chrome-mac-arm64/Chromium", MACH_O)
        self.assertEqual(self.run_check().exit_code, 0)
        self.assertEqual(self.sent(), [])
        with self.assertLogs(buildbox.log, "WARNING") as logs:
            buildbox.show(self.cfg)
        self.assertIn("chromium-1208", "\n".join(logs.output))


class LinuxBrowsersTest(unittest.TestCase):
    """scripts/linux_browsers.py with a stand-in for the Playwright of a project."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def project(self, name: str, program: str, start: bytes = ELF_X64, code: int = 0) -> Path:
        """A project whose Playwright puts one browser into the cache and notes how it was called."""
        project = self.tmp / name
        path = project / program
        path.parent.mkdir(parents=True)
        (project / "browser").write_bytes(start)
        path.write_text('#!/bin/sh\nd="$PLAYWRIGHT_BROWSERS_PATH/chromium-1"\nmkdir -p "$d"\n'
                        f'cp "{project}/browser" "$d/{name}"\nchmod 755 "$d/{name}"\n'
                        f'echo "{name} $* $PLAYWRIGHT_HOST_PLATFORM_OVERRIDE gc=$PLAYWRIGHT_SKIP_BROWSER_GC'
                        f' skip=$PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD" >> {self.tmp}/calls\nexit {code}\n')
        path.chmod(0o755)
        return project

    def test_a_project_may_be_named_from_the_current_folder(self) -> None:
        self.project("py", ".venv/bin/playwright")
        done = self.run_script("py")
        self.assertEqual(done.returncode, 0, done.stderr)

    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "HOME": str(self.tmp), "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1"}
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, cwd=self.tmp, capture_output=True, text=True,
                              timeout=60)

    def test_every_project_downloads_linux_browsers_into_one_cache(self) -> None:
        projects = [self.project("py", ".venv/bin/playwright"), self.project("js", "node_modules/.bin/playwright")]
        done = self.run_script(*map(str, projects))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.tmp / "calls").read_text().splitlines(),
                         [f"{name} install chromium ubuntu24.04-x64 gc=1 skip=" for name in ("py", "js")])
        self.assertEqual(buildbox.browser_cache_problem(self.tmp / ".cache" / "ms-playwright-linux"), "")

    def test_failures_have_their_codes(self) -> None:
        (self.tmp / "empty").mkdir()
        self.assertEqual(self.run_script(str(self.tmp / "empty")).returncode, 2)
        self.assertEqual(self.run_script(str(self.project("bad", ".venv/bin/playwright", code=1))).returncode, 1)
        self.assertEqual(self.run_script(str(self.project("mac", ".venv/bin/playwright", MACH_O))).returncode, 1)


if __name__ == "__main__":
    unittest.main()
