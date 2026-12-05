#!/bin/sh
# Block pip installs, locally or over ssh: dependencies come from Debian packages
# (apt, listed in pi-setup/setup.sh). Matches pip/pip3, python -m pip and uv pip.
command -v python3 >/dev/null || exit 0      # tool missing: do nothing, never block
exec python3 -I -c '
import json, re, sys
cmd = json.load(sys.stdin).get("tool_input", {}).get("command", "")
# in command position (start, after ; & | ( or sudo, or opening a quoted remote command
# like ssh host '...'), so prose that mentions "pip install" (a commit message) does not match
pip = (r"(?:^|[;&|\n(]|\bsudo|[\x27\x22])\s*"
       r"(pip[0-9.]*|python[0-9.]*\s+-m\s+pip|uv\s+pip)\s+install\b")
if re.search(pip, cmd):
    print("pip install is blocked in this project: dependencies come from Debian packages. "
          "Use apt (python3-<name>) and add the package to pi-setup/setup.sh.", file=sys.stderr)
    sys.exit(2)
'
