# Hardware notes

How the HAT and the Pi were brought up, and what was found along the way. The pin table
and a short overview are in the [README](../README.md#the-hat). Everything here was
worked out by probing on 2026-12-05.

## The board

- Raspberry Pi 3B, Raspberry Pi OS trixie, reached as `pi@steely.local`. `pi` has
  passwordless sudo through `/etc/sudoers.d/010_pi-nopasswd`.
- HAT: sold as "Lonten 2.2 inch 320x240 TFT ... Buttons IR Sensor". It looks like a clone
  of the Adafruit PiTFT 2.2. It has no HAT EEPROM, and MISO isn't wired, so nothing can
  be read back from the panel.

## Display

The `pitft22` overlay and the fbtft `ili9341` driver both leave the panel white. What works
is the generic `mipi-dbi-spi` driver (from `pi-setup/config-tft.txt`):

```
dtparam=spi=on
dtoverlay=mipi-dbi-spi,spi0-0,speed=32000000,write-only
dtparam=width=320,height=240,dc-gpio=25
```

The driver reads its init sequence from `/lib/firmware/panel.bin`, which
`pi-setup/make-panel-bin.py` writes:

| Command | Argument | Purpose |
|---|---|---|
| `0x01` SWRESET | – | then 150 ms delay |
| `0x11` SLPOUT | – | then 150 ms delay |
| `0x3A` COLMOD | `0x55` | 16 bpp RGB565 |
| `0x36` MADCTL | `0xE8` | landscape, rotated 180° |
| `0x29` DISPON | – | then 20 ms delay |

No reset or backlight pin is needed. The panel shows up as `/dev/fb1`. Its DRM pipe stays
off until a client opens it, so `fbcon=map:1` in `cmdline.txt` puts the console there at
boot.

## Buttons

Six `gpio-key` overlays, active low with the Pi's internal pull-ups. Each one gives its own
input device, named `button@<gpio>`:

| Button | GPIO | Keycode |
|---|---|---|
| Left top | 4 | 28 `KEY_ENTER` |
| Left bottom | 17 | 1 `KEY_ESC` |
| R1 ✕ | 5 | 103 `KEY_UP` |
| R2 ▼ | 24 | 108 `KEY_DOWN` |
| R3 ■ | 22 | 105 `KEY_LEFT` |
| R4 ● | 23 | 106 `KEY_RIGHT` |

## IR receiver

- GPIO 26 with the `gpio-ir` overlay; it shows up as `rc0` / input device `gpio_ir_recv`.
- Tested with an RC-5 remote, which gave scancodes `0xa01`, `0xa02`, `0xa05` and `0xa08`.
- The overlay uses `rc-map-name=rc-empty`. With its default map, the RC-6 MCE keymap
  loads as well, because `ir-keytable -a` applies every matching line in
  `/etc/rc_maps.cfg`, not just the first.
- `setup.sh` puts `gpio_ir_recv * /etc/rc_keymaps/hat-rc5.toml` first in
  `/etc/rc_maps.cfg`. That file only enables the RC-5 protocol and has no keymap, so
  `dash.py` gets raw scancodes.

## Radio

- The onboard WiFi (BCM43430 on SDIO, `mmc1` / `3f300000.mmcnr`) is dead in hardware.
  Every boot logs `mmc1: Failed to initialize a non-removable card`. Power-cycling WL_ON
  and rebinding the driver didn't help.
- Bluetooth on the same chip works. A BLE scan saw 19 devices. Pi OS soft-blocks `hci0`
  with rfkill by default; `setup.sh` lifts the block, and systemd-rfkill keeps it lifted
  across boots.
- The network goes through a USB dongle: RTL8188EU, driver `rtl8xxxu`, interface `wlan0`.
