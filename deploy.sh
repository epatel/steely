#!/bin/sh
# Copy pi-dash (and the setup files) to the Pi and restart the dashboard.
#     ./deploy.sh                # sync + restart service
#     ./deploy.sh --setup        # sync + run pi-setup/setup.sh (first time / after setup changes)
# Override the target with PI=user@host ./deploy.sh
#
# When the Pi runs the read-only overlay (pictl), the files are also written to the
# real root under /media/root-ro so the deploy survives a reboot.
set -eu
PI=${PI:-pi@192.168.68.63}
cd "$(dirname "$0")"

# --delete: both directories belong to this repo, so files removed here go there too
rsync -a --delete --exclude __pycache__ pi-dash pi-setup "$PI":
ssh "$PI" '
    if [ "$(pictl mode 2>/dev/null | cut -d" " -f1)" = ro ]; then
        echo "read-only overlay: persisting to /media/root-ro$HOME"
        sudo pictl rw >/dev/null
        sudo rsync -a --delete --exclude __pycache__ ~/pi-dash ~/pi-setup "/media/root-ro$HOME/"
        status=$?
        sudo pictl ro >/dev/null
        exit $status
    fi'
if [ "${1:-}" = "--setup" ]; then
    ssh -t "$PI" 'sudo ./pi-setup/setup.sh'
else
    ssh "$PI" 'sudo systemctl restart pi-dash && systemctl is-active pi-dash'
fi
