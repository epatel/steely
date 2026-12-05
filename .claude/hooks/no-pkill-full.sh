#!/bin/sh
# Block pkill -f / --full: the pattern also appears in the shell's own command line
# (the local bash -c, or the remote shell of `ssh host '...'`), so it kills itself.
command -v python3 >/dev/null || exit 0      # tool missing: do nothing, never block
exec python3 -I -c '
import json, re, sys
cmd = json.load(sys.stdin).get("tool_input", {}).get("command", "")
# pkill in command position (start, after ; & | ( or sudo, or opening a quoted remote
# command like ssh host '...'), followed in the same command by -f, --full or e.g. -9f.
# Prose that mentions "pkill -f" (a commit message) does not match.
full = (r"(?:^|[;&|\n(]|\bsudo|[\x27\x22])\s*pkill\b[^;&|\n]*?"
        r"\s(--full\b|-[A-Za-z0-9]*f[A-Za-z0-9]*\b)")
if re.search(full, cmd):
    print("pkill -f is blocked in this project: its pattern matches the shell running it "
          "(including the remote shell of an ssh command) and kills that too. "
          "Use systemctl for the service, or pkill -x <process name>.", file=sys.stderr)
    sys.exit(2)
'
