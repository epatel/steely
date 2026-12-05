#!/bin/sh
# Copy pi-dash (and the setup files) to the Pi and restart the dashboard.
#     ./deploy.sh                # sync + restart service
#     ./deploy.sh --setup        # sync + run pi-setup/setup.sh (first time / after setup changes)
# Override the target with PI=user@host ./deploy.sh
set -eu
PI=${PI:-pi@192.168.68.63}
cd "$(dirname "$0")"

rsync -a --exclude __pycache__ pi-dash pi-setup "$PI":
if [ "${1:-}" = "--setup" ]; then
    ssh -t "$PI" 'sudo ./pi-setup/setup.sh'
else
    ssh "$PI" 'sudo systemctl restart pi-dash && systemctl is-active pi-dash'
fi
