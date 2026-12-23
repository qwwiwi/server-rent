"""Production build wrapper with a fake npm; no network or backend checkout needed."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "box" / "build.sh"


class BuildStepTest(unittest.TestCase):
    def run_build(self, mode):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            npm = root / "npm"
            npm.write_text('''#!/bin/bash
count=0
[ ! -f "$HOME/count" ] || read -r count < "$HOME/count"
count=$((count + 1))
printf '%s' "$count" > "$HOME/count"
[ "$1" = run ] && [ "$2" = build ] || exit 3
[ -z "${INHERITED_SECRET+x}" ] || exit 4
[ "$NODE_OPTIONS" = --max-old-space-size=6144 ] || exit 5
[ "$DATABASE_URL" = postgresql://build-fake@build.invalid/build ] || exit 6
case "$HOME" in *retry*)
  if [ "$count" = 1 ]; then echo 'next/font failed to fetch fonts.googleapis.com'; exit 1; fi ;;
  *package*) echo 'npm error network request to https://registry.npmjs.org/example/-/example.tgz failed, reason: getaddrinfo ENOTFOUND registry.npmjs.org'; exit 1 ;;
  *font*) printf '%s\n' 'Failed to compile.' './src/layout.tsx' '`next/font` error:' 'Failed to fetch `Inter` from Google Fonts.'; exit 1 ;;
  *type*) echo 'Type error: Property ECONNRESET does not exist on type Foo.'; exit 1 ;;
  *mixed*) printf '%s\n' 'next/font failed to fetch fonts.googleapis.com' 'Type error: Property ECONNRESET does not exist on type Foo.'; exit 1 ;;
  *runtime*) printf '%s\n' 'next/font failed to fetch fonts.googleapis.com' 'ReferenceError: invalid configuration'; exit 1 ;;
  *network*) echo 'fetch failed ENOTFOUND'; exit 1 ;;
  *unclear*) exit 125 ;;
  *reserved*) exit 80 ;;
  *killed*) echo 'Killed'; exit 137 ;;
  *signalexit*) exit 137 ;;
  *failure*) echo 'circular import'; exit 1 ;;
esac
''')
            npm.chmod(0o755)
            home = root / mode
            home.mkdir()
            env = dict(os.environ, HOME=str(home), PATH=f"{root}:/usr/bin:/bin", TMPDIR=str(root),
                       INHERITED_SECRET="must-not-reach-build")
            result = subprocess.run(["bash", str(SCRIPT)], cwd=root, env=env, text=True, capture_output=True)
            return result.returncode, result.stdout, (home / "count").read_text()

    def test_font_network_failure_retries_once(self):
        code, output, count = self.run_build("retry")
        self.assertEqual((code, count), (0, "2"))
        self.assertIn("font network access failed; retrying once", output)

    def test_package_download_failure_is_unavailable(self):
        code, output, count = self.run_build("package")
        self.assertEqual((code, count), (80, "1"))
        self.assertIn("build unavailable", output)

    def test_font_download_failure_is_unavailable_after_retry(self):
        code, output, count = self.run_build("font")
        self.assertEqual((code, count), (80, "2"))
        self.assertIn("build unavailable", output)

    def test_unspecific_network_failure_is_red(self):
        code, output, count = self.run_build("network")
        self.assertEqual((code, count), (1, "1"))
        self.assertNotIn("build unavailable", output)

    def test_killed_build_is_unavailable(self):
        code, output, count = self.run_build("killed")
        self.assertEqual((code, count), (80, "1"))
        self.assertIn("build unavailable", output)

    def test_type_error_with_network_word_is_red(self):
        code, output, count = self.run_build("type")
        self.assertEqual((code, count), (1, "1"))
        self.assertIn("Type error: Property ECONNRESET does not exist on type Foo.", output)

    def test_mixed_font_fetch_and_code_errors_are_red_without_retry(self):
        for mode in ("mixed", "runtime"):
            with self.subTest(mode=mode):
                code, output, count = self.run_build(mode)
                self.assertEqual((code, count), (1, "1"))
                self.assertNotIn("build unavailable", output)

    def test_unclear_and_reserved_npm_exits_are_red(self):
        for mode in ("unclear", "reserved", "signalexit"):
            with self.subTest(mode=mode):
                code, output, count = self.run_build(mode)
                self.assertEqual((code, count), (1, "1"))
                self.assertNotIn("build unavailable", output)

    def test_compilation_failure_is_red(self):
        code, output, count = self.run_build("failure")
        self.assertEqual((code, count), (1, "1"))
        self.assertIn("circular import", output)
