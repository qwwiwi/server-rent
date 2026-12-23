#!/usr/bin/env bash
# Run after all tests: Next may replace generated files in the checkout.
set -u
exit_unavailable=80  # Keep in sync with backend_full.py and buildbox.py.
output=$(mktemp "${TMPDIR:-/tmp}/buildbox-build.XXXXXX") || exit 1
run_build() {
  env -i PATH="$PATH" HOME="$HOME" DOTENV_CONFIG_PATH=/dev/null \
    DATABASE_URL=postgresql://build-fake@build.invalid/build \
    REDIS_URL=redis://build.invalid:6379 AUTH_SECRET=build-fake-not-a-real-auth-secret \
    NODE_OPTIONS=--max-old-space-size=6144 NEXT_TELEMETRY_DISABLED=1 \
    python3 -I -c '
import subprocess
import sys

unavailable = int(sys.argv[1])
status = subprocess.call(["npm", "run", "build"])
if status < 0:
    print(f"npm terminated by signal {-status}", file=sys.stderr)
    sys.exit(unavailable)
sys.exit(2 if status == unavailable else status)
' "$exit_unavailable" 2>&1 | tee "$output"
  local status=("${PIPESTATUS[@]}")
  (( status[1] == 0 )) || exit 1
  return "${status[0]}"
}

network_reason='ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|unable to get local issuer'
font_fetch='^[[:space:]]*(next/font failed to fetch (https?://)?fonts\.(googleapis|gstatic)\.com([/?][^[:space:]]*)?|Failed to fetch `[^`]+` from Google Fonts\.?)[[:space:]]*$'
request_failure="failed, reason: ([[:alnum:]_-]+ )?($network_reason)( [^[:space:]]+)?[[:space:]]*$"
font_fetch+="|^[[:space:]]*(FetchError: )?request to https?://fonts\.(googleapis|gstatic)\.com/[^[:space:]]+ $request_failure"
package_fetch="^[[:space:]]*npm (ERR!|error) network request to https?://[^[:space:]]+\.tgz $request_failure"
font_header='^[[:space:]]*`next/font` error:[[:space:]]*$'
npm_network_details="^[[:space:]]*npm (ERR!|error) (code ($network_reason)[[:space:]]*$|network (This is a problem related to network connectivity\.|In most cases you are behind a proxy or have bad network settings\.|If you are behind a proxy.*|.*npm help config|[[:space:]]*$)|A complete log of this run can be found in:)"
code_error='error([[:space:][:punct:]]|$)|module not found|cannot find module|circular import|compilation failed|failed to compile|failed to (collect page data|prerender|fetch|download)|fetch failed'

has_code_error() {
  local allowed="$font_fetch|$package_fetch"
  # Next prints this compiler heading before its own next/font diagnostic.
  if grep -Eiq "$font_header" "$output" && grep -Eiq "$font_fetch" "$output"; then
    allowed+="|$font_header|^[[:space:]]*Failed to compile\.[[:space:]]*$"
  fi
  if grep -Eiq "$package_fetch" "$output"; then
    allowed+="|$npm_network_details"
  fi
  grep -Eiv "$allowed" "$output" | grep -Ei "$code_error" >/dev/null
}

rc=0
run_build || rc=$?
(( rc != 0 )) || exit 0
has_code_error && exit 1
if (( rc == 1 )) && grep -Eiq "$font_fetch" "$output"; then
  echo 'build: font network access failed; retrying once'
  rc=0
  run_build || rc=$?
  (( rc != 0 )) || exit 0
  has_code_error && exit 1
fi
# npm may relay a signal from its build subprocess as a shell exit and diagnostic.
if (( rc == exit_unavailable )) ||
   { (( rc == 137 )) && grep -Eq '^Killed[[:space:]]*$' "$output"; } ||
   { (( rc == 143 )) && grep -Eq '^Terminated[[:space:]]*$' "$output"; }; then
  echo "build unavailable: interrupted (rc=$rc)"
  exit "$exit_unavailable"
fi
if (( rc == 1 )) && grep -Eiq "$font_fetch|$package_fetch" "$output"; then
  echo 'build unavailable: network access failed'
  exit "$exit_unavailable"
fi
exit 1
