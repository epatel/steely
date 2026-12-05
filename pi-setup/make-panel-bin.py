#!/usr/bin/env python3
"""Write the init sequence for the HAT's panel in panel-mipi-dbi's firmware format.

    python3 make-panel-bin.py /lib/firmware/panel.bin

The stock ILI9341 drivers (pitft22 overlay, fbtft ili9341) leave this panel
white, so the panel gets this minimal MIPI DCS sequence instead.
"""
import sys

DELAY = "delay"
SEQUENCE = [
    (0x01, []),        # SWRESET
    (DELAY, 150),
    (0x11, []),        # SLPOUT
    (DELAY, 150),
    (0x3A, [0x55]),    # COLMOD: 16 bpp RGB565
    (0x36, [0xE8]),    # MADCTL: MY|MX|MV|BGR = landscape, rotated 180°
    (0x29, []),        # DISPON
    (DELAY, 20),
]


def build():
    out = bytearray(b"MIPI DBI" + bytes(7) + bytes([1]))  # magic + format version 1
    for cmd, arg in SEQUENCE:
        if cmd == DELAY:
            out += bytes([0x00, 1, arg])                   # command 0 = delay in ms
        else:
            out += bytes([cmd, len(arg)]) + bytes(arg)
    return bytes(out)


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "panel.bin"
    with open(path, "wb") as f:
        f.write(build())
    print(f"wrote {path}")
