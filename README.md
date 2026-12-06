# steely

Status dashboard for a Raspberry Pi 3B (Raspberry Pi OS trixie) with a
**Lonten 2.2" 320x240 TFT HAT** (6 buttons + IR receiver).

<img src="docs/panel.png" width="480" alt="The Power page on the panel: network interfaces, then Reboot, Shut down, Update system and Make writable, with the root filesystem shown as read-only">

*The Power page, as dash.py draws it on the panel.*

```
pi-dash/    the app (dash.py, wifiprov.py) and its systemd unit
pi-setup/   everything the Pi needs outside the app; setup.sh applies it
web/        steely-wifi.html, the Web Bluetooth page for setting the WiFi network
deploy.sh   rsync to the Pi and restart (or --setup to run setup.sh, --web to publish the page)
Makefile    shortcuts for the common actions: run `make` to list them
```

## Usage

`make` lists the shortcuts: `make deploy`, `make web`, `make logs`, `make status`,
`make update`, `make reboot` (waits until the Pi is back), `make shot` (panel screenshot
to shot.png) and more. They wrap `deploy.sh` and ssh:

```sh
./deploy.sh --setup        # first time on a fresh Pi, then: ssh pi@<host> sudo reboot
./deploy.sh                # after changing the app
PI=pi@otherhost ./deploy.sh
./deploy.sh --web          # publish web/steely-wifi.html to rpi6 (WEB=host WEB_ROOT=dir to change)
```

### Read-only mode

To survive power cuts, the Pi runs with a read-only root (`overlayroot`): writes go
to RAM and are lost at reboot. The boot partition is mounted read-only too. `pi-setup/pictl` (installed to `/usr/local/bin`)
manages it:

```sh
pictl status                       # read-only or writable, now and at next boot
sudo pictl enable && sudo reboot   # read-only from next boot
sudo pictl disable && sudo reboot  # writable from next boot (needed for setup.sh)
sudo pictl update                  # apt upgrade onto the SD card while read-only
sudo pictl boot-rw / boot-ro       # make /boot/firmware writable for a manual edit, then protect it again
sudo pictl persist /etc/netplan    # copy files or directories from the live root onto the SD card
sudo pictl edit /boot/firmware/config.txt   # does the boot-rw/boot-ro itself
```

The Power page on the HAT can also switch modes (*Make read-only* / *Make
writable*), and the System page shows the current mode. `deploy.sh` writes through
to the SD card in read-only mode, so deploys persist. Settings are written
through to the SD card too.

### Controls

On the HAT:

| Button | Normal | While editing a value |
|---|---|---|
| R1 ✕ / R2 ▼ (right, top two) | previous / next page | cancel edit, change page |
| R3 ■ / R4 ● (right, bottom two) | previous / next item | decrease / increase |
| Enter (left top) | edit a value; hold 2 s to run an action | save |
| Esc (left bottom) | back to the first page | cancel |

Pages: System, CPU, Memory, Buttons, IR Remote, BLE (live scan of nearby
Bluetooth LE devices, strongest first; only scans while shown; R3/R4 select a
device, Enter opens its detail view with a 60 s signal graph, Esc goes back), WiFi (see
below), Settings (auto-rotate interval and
checkboxes for which pages it rotates through, saved in `/var/lib/pi-dash/settings.json`) and Power (network interfaces,
Reboot, Shut down, Update system, switch read-only/writable). Update system runs
`pictl update` in the background and shows its output and a summary on the screen, which always suggests a reboot (running programs keep the old versions until then). Stop the dashboard with `sudo systemctl stop pi-dash`.
Logs: `journalctl -u pi-dash`.

### Setting the WiFi network over Bluetooth

1. On the HAT, go to the **WiFi** page and hold ⏎ on *Receive over Bluetooth*. steely
   advertises over Bluetooth LE for 5 minutes (counted from the last activity), until Esc,
   or until you leave the page.
2. In Chrome or Edge (desktop or Android; not Safari or iOS), open
   <https://rpi6.memention.net/steely-wifi.html>, press *Connect to steely*, pick a
   network from the list steely sees and type its password.
3. The HAT asks *Join this network?*: ⏎ joins, Esc rejects. The page shows the result.

Joining adds a NetworkManager profile `ble-<ssid>` and keeps the others. If it fails
(wrong password, out of range), the new profile is deleted and steely returns to a
network it knows. In read-only mode the network config is written through to the SD card
(`pictl persist /etc/netplan /etc/NetworkManager/system-connections`).

The credentials travel over BLE without encryption, so someone close by could sniff them.
They are only accepted while receiving is switched on from the HAT, and only used after
a button press on the HAT.

## The HAT

No HAT EEPROM, and MISO isn't wired, so everything was found by probing.

| Part | Connection |
|---|---|
| Display | SPI0 CE0, D/C = GPIO 25, no reset/backlight pin |
| Left top / bottom button | GPIO 4 (Enter) / GPIO 17 (Esc) |
| Right buttons, top → bottom, as printed on the HAT | GPIO 5 (✕), 24 (▼), 22 (■), 23 (●); keycodes UP, DOWN, LEFT, RIGHT |
| IR receiver | GPIO 26, RC-5 |

Buttons are active low and use the Pi's internal pull-ups. The full bring-up notes (overlays, panel
init sequence, IR keymap, radio) are in [docs/hardware.md](docs/hardware.md).

The panel stays white with the stock ILI9341 drivers (`pitft22` overlay,
fbtft `ili9341`). It works with `mipi-dbi-spi` and the minimal init sequence
in `pi-setup/make-panel-bin.py`, and shows up as `/dev/fb1`. The DRM pipe is
only enabled once something uses it, which is why the console is mapped
there with `fbcon=map:1`.

The kernel's smallest built-in font is 8x8, which gives 40x30 on the panel.
`setup.sh` has console-setup load `pi-setup/console-6x8.psf` instead, for 53x30.
console-setup loads it early in boot, so the first kernel lines still use 8x8.
While the dashboard runs, tty1 is in graphics mode and setfont skips it.
`pi-setup/make-console-font.py` builds the font from the kernel's `font_6x8.c`.

Pillow can read RGB565 but not write it, so `dash.py` packs the frames itself.

## License

MIT, see [LICENSE](LICENSE).

Except `pi-setup/console-6x8.psf`: its glyphs come from the Linux kernel's
`lib/fonts/font_6x8.c` and are GPL-2.0.
