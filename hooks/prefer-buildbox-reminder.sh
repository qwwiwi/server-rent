#!/usr/bin/env bash
# Claude Code PreToolUse(Bash) hook: a reminder before a full check on a rented server.
# When the command runs `buildbox.py run` with `--check` ending in `-full`, it prints a checklist
# ONCE per session (marker file in $TMPDIR) as additionalContext for the model. Never blocks:
# it exits 0 whatever happens (bad input, no python3, unwritable marker folder).
#
# Settings (done by the owner, not by this repository):
#   {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
#     "command": "bash <repo>/hooks/prefer-buildbox-reminder.sh"}]}]}}
set -euo pipefail

main() {
  command -v python3 >/dev/null 2>&1 || return 0
  local input session marker
  input=$(cat)
  # One line per value: the session id, then 1 when the command is a full check run.
  local parsed
  parsed=$(printf '%s' "$input" | python3 -c '
import json, re, shlex, sys

try:
    data = json.load(sys.stdin)
    command = data["tool_input"]["command"]
    session = str(data.get("session_id") or "nosession")
except (ValueError, KeyError, TypeError):
    print("nosession")
    print(0)
    raise SystemExit
session = re.sub(r"[^A-Za-z0-9_.-]", "_", session)[:64]
try:
    words = shlex.split(command, posix=True)
except ValueError:
    words = command.split()
hit = False
for index, word in enumerate(words):
    if not word.endswith("buildbox.py") or "run" not in words[index + 1:]:
        continue
    # Only a start of the script: first word, after an interpreter or after a shell operator.
    before = words[index - 1].rsplit("/", 1)[-1] if index else ""
    if index and not (before.startswith("python") or before in (";", "&&", "||", "|")):
        continue
    rest = words[index + 1:]
    for position, item in enumerate(rest):
        value = None
        if item == "--check" and position + 1 < len(rest):
            value = rest[position + 1]
        elif item.startswith("--check="):
            value = item[len("--check="):]
        if value is not None and value.endswith("-full"):
            hit = True
print(session)
print(1 if hit else 0)
') || return 0
  session=$(printf '%s\n' "$parsed" | sed -n 1p)
  [[ $(printf '%s\n' "$parsed" | sed -n 2p) == 1 ]] || return 0
  marker="${TMPDIR:-/tmp}/buildbox-reminder-$session"
  marker=${marker//\/\//\/}
  [[ ! -e $marker ]] || return 0
  # No marker, no way to say "once": stay silent rather than repeat the reminder on every call.
  : > "$marker" 2>/dev/null || return 0
  # shellcheck disable=SC2016 # the backticks are text for the model, not shell
  python3 -c '
import json
text = """buildbox: a full check on a rented server. Before it:
1. The affected tests are green on THIS commit (pass them with --affected-green).
2. The branch is frozen: no commits while the run is going (the run checks one commit).
3. After the run delete the server: `buildbox.py show`, then `buildbox.py delete NAME`.
   An idle server is paid until the reaper takes it."""
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}))
'
}

main || true
exit 0
