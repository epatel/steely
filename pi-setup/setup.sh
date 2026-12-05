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

echo "== packages"
DEBIAN_FRONTEND=noninteractive apt-get install -y \
    python3-pil python3-evdev python3-bleak fonts-dejavu-core ir-keytable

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

echo "== pi-dash service"
sed "s|/home/pi/pi-dash|$APP_DIR|g" "$APP_DIR/pi-dash.service" \
    > /etc/systemd/system/pi-dash.service
systemctl daemon-reload
systemctl enable pi-dash.service

echo "done; reboot to apply boot config (sudo reboot)"
