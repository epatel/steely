#!/usr/bin/env python3
"""Turn the Linux kernel's 6x8 font into a PSF2 console font with a Unicode table.

    curl -O https://raw.githubusercontent.com/torvalds/linux/master/lib/fonts/font_6x8.c
    python3 make-console-font.py font_6x8.c console-6x8.psf

The kernel on the Pi has only 8x8 and 8x16 built in. 8x8 gives 40x30 on the panel;
6x8 gives 53x30. setup.sh installs the result for console-setup. The output is
committed, so this only needs to run again to change the font. The glyphs come
from the kernel and are GPL-2.0 (see README).
"""
import re
import struct
import sys

W, H = 6, 8

# Code page 437 glyphs below 0x20, and 0x7F: codecs' cp437 treats them as controls.
LOW = "\0☺☻♥♦♣♠•◘○◙♂♀♪♫☼►◄↕‼¶§▬↨↑↓→←∟↔▲▼"
EXTRA = {0x07: "●", 0xFE: "◼", 0x20: " "}  # near enough, for systemd's ● and such


def unicode_for(code):
    if code < 0x20:
        chars = [LOW[code]] if code else []
    elif code == 0x7F:
        chars = ["⌂"]
    else:
        chars = [bytes([code]).decode("cp437")]
    return chars + list(EXTRA.get(code, ""))


def main(src, dst):
    data = [int(x, 16) for x in re.findall(r"^\s*(0x[0-9a-fA-F]{2}),", open(src).read(), re.M)]
    assert len(data) == 256 * H, f"expected {256 * H} bytes of glyphs, found {len(data)}"
    header = struct.pack("<8I", 0x864AB572, 0, 32, 0x01, 256, H, H, W)  # 0x01: has a Unicode table
    table = b"".join(b"".join(c.encode() for c in unicode_for(i)) + b"\xff" for i in range(256))
    with open(dst, "wb") as f:
        f.write(header + bytes(data) + table)


if __name__ == "__main__":
    main(*sys.argv[1:3])
