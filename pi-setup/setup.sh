#!/bin/sh
# Set up a Raspberry Pi (OS trixie) for the Lonten 2.2" TFT HAT and pi-dash.
# Run on the Pi, as root, with pi-dash/ next to this pi-setup/ directory:
#     sudo ./pi-setup/setup.sh
# Safe to run again. Reboot afterwards for config.txt/cmdline.txt changes.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
APP_DIR=$(cd "$HERE/../pi-dash" && pwd)
BOOT=/boot/firmware
STAMP=$(date +%Y%m%d-%H%M%S)

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
if findmnt -no FSTYPE / | grep -q '^overlay$'; then
    echo "root is a read-only overlay: changes would be lost at reboot." >&2
    echo "run 'sudo pictl disable && sudo reboot', run setup again, then 'sudo pictl enable && sudo reboot'" >&2
    exit 1
fi

# The boot partition is read-only (fstab); writable only while this script runs.
mount -o remount,rw "$BOOT"
trap 'sync; mount -o remount,ro "$BOOT" || echo "warning: $BOOT is still read-write" >&2' EXIT

echo "== packages"
DEBIAN_FRONTEND=noninteractive apt-get install -y \
    python3-pil python3-evdev python3-bleak fonts-dejavu-core ir-keytable overlayroot

echo "== panel init firmware"
python3 "$HERE/make-panel-bin.py" /lib/firmware/panel.bin

echo "== $BOOT/config.txt"
cp "$BOOT/config.txt" "$BOOT/config.txt.bak-$STAMP"
# drop any earlier copy of our block, then append the current one
sed -i '/^# >>> pi-dash TFT HAT >>>$/,/^# <<< pi-dash TFT HAT <<<$/d' "$BOOT/config.txt"
cat "$HERE/config-tft.txt" >> "$BOOT/config.txt"

echo "== $BOOT/cmdline.txt (console on the TFT)"
if ! grep -q 'fbcon=map:' "$BOOT/cmdline.txt"; then
    cp "$BOOT/cmdline.txt" "$BOOT/cmdline.txt.bak-$STAMP"
    sed -i '1 s/$/ fbcon=map:1/' "$BOOT/cmdline.txt"
fi

echo "== console font: 6x8 (53x30 on the panel; the kernel's own smallest is 8x8, 40x30)"
install -m 644 "$HERE/console-6x8.psf" /usr/share/consolefonts/steely-6x8.psf
sed -i '/^FONT=/d' /etc/default/console-setup
echo 'FONT="steely-6x8.psf"' >> /etc/default/console-setup
setupcon --save-only  # the copy in /etc/console-setup that console-setup.service loads at boot

echo "== IR: enable RC-5 at boot (no keymap)"
install -m 644 "$HERE/hat-rc5.toml" /etc/rc_keymaps/hat-rc5.toml
if ! grep -q 'hat-rc5.toml' /etc/rc_maps.cfg; then
    cp /etc/rc_maps.cfg "/etc/rc_maps.cfg.bak-$STAMP"
    sed -i '1i gpio_ir_recv\t*\t/etc/rc_keymaps/hat-rc5.toml' /etc/rc_maps.cfg
fi

echo "== Bluetooth: lift the default soft block (systemd-rfkill keeps it across boots)"
for r in /sys/class/rfkill/rfkill*; do
    if [ "$(cat "$r/type")" = bluetooth ]; then echo 0 > "$r/soft"; fi
done

echo "== pictl (read-only overlay control; 'sudo pictl enable' turns the overlay on)"
install -m 755 "$HERE/pictl" /usr/local/bin/pictl

echo "== /etc/fstab: mount $BOOT read-only"
if ! grep -qE "^[^#]*[[:space:]]$BOOT[[:space:]]+vfat[[:space:]]+[^[:space:]]*\bro\b" /etc/fstab; then
    cp /etc/fstab "/etc/fstab.bak-$STAMP"
    sed -i -E "s|^([^#][^[:space:]]*[[:space:]]+$BOOT[[:space:]]+vfat[[:space:]]+)([^[:space:]]+)|\1\2,ro|" /etc/fstab
fi
grep -E "[[:space:]]$BOOT[[:space:]]" /etc/fstab

echo "== pi-dash service"
sed "s|/home/pi/pi-dash|$APP_DIR|g" "$APP_DIR/pi-dash.service" \
    > /etc/systemd/system/pi-dash.service
systemctl daemon-reload
systemctl enable pi-dash.service

echo "done; reboot to apply boot config (sudo reboot)"
echo "for power-cut safety afterwards: sudo pictl enable && sudo reboot"
