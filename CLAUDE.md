# steely

Status dashboard (`pi-dash/dash.py`) for a Raspberry Pi 3B with a Lonten 2.2" 320x240
TFT HAT: 6 buttons plus an IR receiver. Pin map and hardware background are in
README.md; bring-up details (overlays, panel init, IR, radio) in docs/hardware.md.

## Working on the Pi

- Access: `ssh pi@steely.local` (mDNS; the DHCP address changes, it has been .63 and .77). Raspberry Pi OS trixie, and `pi` has passwordless sudo.
- Edit code here, never on the Pi. `./deploy.sh` rsyncs `pi-dash/` and `pi-setup/` to
  `~` on the Pi and restarts the `pi-dash` service. Use `./deploy.sh --setup` after
  changing anything in `pi-setup/`.
- `make` lists shortcuts (deploy, web, logs, status, update, reboot, shot). `make deploy`
  runs `make check` (syntax of the Python and shell scripts) first.
- `setup.sh` must stay safe to re-run. Anything installed or configured on the Pi by hand
  also goes into `pi-setup/`, so a fresh Pi can be rebuilt from this repo.
- `pip install` is blocked by a hook. Dependencies come from Debian packages: install
  them with `apt` and add them to `setup.sh`.
- Logs: `journalctl -u pi-dash`. The app prints why it quits or fails. In read-only
  mode the journal is in RAM, so logs from before the last reboot are gone.
- When waiting for a reboot, poll until `/proc/uptime` is small. Don't use a fixed sleep.
- `pkill -f` is blocked by a hook, because its pattern also matches the shell running it.
  Use `systemctl` or `pkill -x`.

## Read-only root (overlayroot, managed with `pictl`)

- The Pi normally runs read-only for power-cut safety: `/` is a RAM overlay, the SD card's
  root is at `/media/root-ro` (read-only), and every write to `/` is lost at reboot.
  The boot partition `/boot/firmware` is always read-only (`ro` in fstab, even in writable
  mode). Use `sudo pictl boot-rw` / `boot-ro` around a manual change. `setup.sh` and
  `pictl update`, `chroot` and `edit` handle it themselves.
  Check with `pictl mode`, which prints `<now> <next boot>`, each `ro` or `rw`.
- `./deploy.sh` already handles this: in read-only mode it also writes the files to
  `/media/root-ro`, so a deploy persists.
- `setup.sh` refuses to run in read-only mode. To change the system (apt, config files):
  `sudo pictl disable && sudo reboot`, make the change, then `sudo pictl enable && sudo reboot`.
  `sudo pictl update` runs apt upgrades without leaving read-only mode.
- Don't test persistence by writing to `/` in read-only mode: it looks fine until the
  next reboot.
- `overlayroot-chroot` only binds /proc, /run and /sys. Go through `pictl chroot` /
  `pictl update`, which also bind /dev and the boot partition, so kernel and firmware
  updates reach the real boot partition.

## Checking UI changes without looking at the panel

- Render offline: `import dash` on the Pi, then
  `dash.render(page, dash.make_state()).save("/tmp/x.png")`. Copy the PNG back with
  scp and view it.
- Screenshot the live panel: read 153600 bytes from `/dev/fb1` and open them with
  `Image.frombytes("RGB", (320, 240), data, "raw", "BGR;16")`.
- Button behaviour can only be tested on the device: ask the user to press buttons.

## dash.py

- Pages: `PAGES = [(title, draw_fn, items)]`; items is a list or a function of `st`. Items
  are `Action` (run by holding Enter for 2 s), `Choice` (a setting edited with Enter, R3/R4
  and Enter/Esc) or `Toggle` (a checkbox, Enter flips it). Settings are saved to
  `/var/lib/pi-dash/settings.json`, and written through to the SD card in read-only mode.
  New settings go into `settings_items()`, new actions into `power_items()`.
- Keys: R1/R2 (`KEY_UP`/`KEY_DOWN`, printed ✕ ▼ on the HAT) change page, R3/R4
  (`KEY_LEFT`/`KEY_RIGHT`, printed ■ ●; on-screen hints use these symbols) move
  between items, Enter selects, Esc cancels or goes home. Buttons never quit the app.
- The BLE scanner (bleak) runs on its own asyncio loop in a thread, and only while the
  BLE page is showing.
- `wifiprov.py`: WiFi credentials over BLE. A BlueZ GATT server and advertisement through
  dbus_fast on its own asyncio loop, only while switched on from the WiFi page. The page
  that talks to it is `web/steely-wifi.html` (`./deploy.sh --web` publishes it to rpi6).
  The service and characteristic UUIDs are in both files and must match. Test the GATT
  side without a phone by calling the exported characteristics with `busctl call`.
- Joining a network can drop the Pi off the network you're using. Only test it with the
  user, who can watch the HAT.

## Gotchas (each cost real debugging time)

- Display: the panel stays white with the stock ILI9341 drivers. It only works through
  `mipi-dbi-spi` with the init sequence in `pi-setup/make-panel-bin.py`. MISO isn't
  wired, so nothing can be read back from the panel.
- Pillow can read RGB565 but not write it. `to_rgb565()` packs the frames itself.
- The DRM pipe for `/dev/fb1` stays off until a client uses it. `fbcon=map:1` in
  cmdline.txt puts the console on the panel at boot.
- The console font is 6x8 (`console-6x8.psf`, set through console-setup in `setup.sh`).
  setfont refuses tty1 while pi-dash runs (graphics mode), so stop pi-dash to try a font.
- Remounting `/media/root-ro` read-only after replacing files on it can fail with "busy":
  the overlay still caches the old files. `pictl` drops the caches and retries
  (`lower_ro`), so remount through pictl.
- Open `/dev/tty1` with `O_NOCTTY` only. Otherwise it becomes the service's controlling
  terminal, and getty's vhangup() SIGHUPs the app at boot. systemd logs that as a clean
  stop.
- `ir-keytable -a` applies every matching line in rc_maps.cfg, not just the first. That's
  why the gpio-ir overlay uses `rc-map-name=rc-empty`.
- The onboard WiFi is dead in hardware (`mmc1: Failed to initialize`), while Bluetooth
  works. The network goes through a USB dongle (`wlan0`, RTL8188EU). Don't change
  networking without a way back: the Power page can reboot the Pi from the HAT.

## Cards

@CARDS.md
