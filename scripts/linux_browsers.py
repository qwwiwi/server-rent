#!/usr/bin/env python3
"""Fill the browser cache of the build servers on a computer that is not Linux.

Usage: linux_browsers.py [--cache FOLDER] [--browser NAME ...] PROJECT [PROJECT ...]

The Playwright CDN does not answer from the default location of the servers, so a server gets its
browsers from this host (`playwright_cache` of the config). The cache of macOS holds browsers for
macOS, useless there. This script lets the Playwright installed in each project (its `.venv` or
`node_modules`) download the browsers of Ubuntu 24.04 x86-64 into a cache of their own; every
project gets the versions its own Playwright asks for. Nothing downloaded is started here.
Run it again after a Playwright update.

Exit codes: 0 done; 1 a download failed or the cache is not usable; 2 a project has no Playwright.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path

import buildbox

PLATFORM = "ubuntu24.04-x64"  # image_id and CPU of order_body in buildbox.py
PROGRAMS = (".venv/bin/playwright", "node_modules/.bin/playwright")
log = logging.getLogger("linux-browsers")


def programs_of(project: Path) -> list[Path]:
    """The Playwright command lines installed in a project (a Python one, a Node one or both)."""
    return [project / name for name in PROGRAMS if (project / name).exists()]


def main(argv: list[str] | None = None) -> int:
    """Download for every project, then look at what is in the cache."""
    logging.basicConfig(level=logging.INFO, format="linux-browsers: %(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("projects", nargs="+", type=Path, help="folders of projects with Playwright installed")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "ms-playwright-linux")
    parser.add_argument("--browser", action="append", help="chromium (default), firefox, webkit")
    args = parser.parse_args(argv)
    cache = args.cache.expanduser().resolve()
    env = {**os.environ, "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE": PLATFORM, "PLAYWRIGHT_BROWSERS_PATH": str(cache),
           "PLAYWRIGHT_SKIP_BROWSER_GC": "1"}  # the browsers of the other projects stay
    env.pop("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", None)
    for project in (path.expanduser().resolve() for path in args.projects):
        programs = programs_of(project)
        if not programs:
            log.error("%s: no %s; install the dependencies of the project first", project, " and no ".join(PROGRAMS))
            return 2
        for program in programs:
            log.info("%s: %s", project, " ".join(args.browser or ["chromium"]))
            done = subprocess.run([str(program), "install", *(args.browser or ["chromium"])], env=env,
                                  cwd=project, check=False)
            if done.returncode:
                log.error("%s ended with %s", program, done.returncode)
                return 1
    if problem := buildbox.browser_cache_problem(cache):
        log.error("%s", problem)
        return 1
    log.info("ready; in config.toml: playwright_cache = \"%s\"", cache)
    return 0


if __name__ == "__main__":
    sys.exit(main())
