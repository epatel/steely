#!/usr/bin/env python3
"""Tiny status dashboard for the 2.2" 320x240 TFT HAT.

Buttons: R1/R2 (right, top two: ✕ ▼)    = previous/next page
         R3/R4 (right, bottom two: ■ ●) = previous/next item, or change a value while editing
         Enter (left top)          = edit a value / save it; hold 2 s to run an action
         Esc (left bottom)         = cancel editing, else back to the first page
Stop it with Ctrl-C, or `sudo systemctl stop pi-dash` when run as the service.
Run as root (needs /dev/fb1, /dev/tty1 and exclusive access to the buttons):
    sudo python3 dash.py
"""
import asyncio
import fcntl
import json
import re
import os
import selectors
import signal
import socket
import subprocess
import textwrap
import threading
import time

import evdev
from evdev import ecodes
from PIL import Image, ImageChops, ImageDraw, ImageFont

from wifiprov import PAGE_URL, WifiProvisioner, wifi_link

FB = "/dev/fb1"
TTY = "/dev/tty1"
W, H = 320, 240
KDSETMODE, KD_TEXT, KD_GRAPHICS = 0x4B3A, 0, 1

# button@<gpio in hex> -> physical position on the HAT
BUTTON_NAMES = {"button@4": "L-top", "button@11": "L-bottom", "button@5": "R1",
                "button@18": "R2", "button@16": "R3", "button@17": "R4"}

FONT_DIR = "/usr/share/fonts/truetype/dejavu/"
F_HUGE = ImageFont.truetype(FONT_DIR + "DejaVuSansMono-Bold.ttf", 44)
F_BIG =ImageFont.truetype(FONT_DIR + "DejaVuSans-Bold.ttf", 22)
F_MED = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 17)
F_SMALL = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 12)
F_MONO = ImageFont.truetype(FONT_DIR + "DejaVuSansMono.ttf", 15)
F_TINY = ImageFont.truetype(FONT_DIR + "DejaVuSansMono.ttf", 11)

BG, FG, DIM, ACCENT = (12, 16, 24), (230, 235, 240), (120, 130, 145), (70, 160, 255)
OK, WARN, BAD = (80, 200, 120), (240, 190, 60), (235, 80, 70)


# ---------- system stats (straight from /proc and /sys) ----------

def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


class Cpu:
    def __init__(self):
        self.prev = self._sample()

    @staticmethod
    def _sample():
        vals = list(map(int, read("/proc/stat").split("\n")[0].split()[1:]))
        idle = vals[3] + vals[4]
        return idle, sum(vals)

    def usage(self):
        idle, total = self._sample()
        pidle, ptotal = self.prev
        self.prev = idle, total
        dt = total - ptotal
        return 0.0 if dt <= 0 else 100.0 * (1 - (idle - pidle) / dt)


def meminfo():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0])  # kB
    return m


def ip_addr():
    out = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    return out[0] if out else "no network"


def uptime():
    s = int(float(read("/proc/uptime", "0").split()[0]))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    return (f"{d}d " if d else "") + f"{h}h {s // 60}m"


# ---------- RGB888 -> RGB565 little-endian (Pillow can unpack it but not pack it) ----------
# Bit fields don't overlap, so adding the per-channel lookups never saturates.
_HI_R = [(v >> 3) << 3 for v in range(256)]
_HI_G = [v >> 5 for v in range(256)]
_LO_G = [((v >> 2) & 7) << 5 for v in range(256)]
_LO_B = [v >> 3 for v in range(256)]


def to_rgb565(img):
    r, g, b = img.split()
    hi = ImageChops.add(r.point(_HI_R), g.point(_HI_G))
    lo = ImageChops.add(g.point(_LO_G), b.point(_LO_B))
    return Image.merge("LA", (lo, hi)).tobytes()  # interleaved lo,hi bytes


# ---------- drawing helpers ----------

def bar(d, x, y, w, h, frac, color):
    frac = max(0.0, min(1.0, frac))
    d.rounded_rectangle((x, y, x + w, y + h), 4, fill=(35, 42, 55))
    if frac > 0:
        d.rounded_rectangle((x, y, x + max(8, int(w * frac)), y + h), 4, fill=color)


def level(frac, warn=0.7, bad=0.9):
    return BAD if frac >= bad else WARN if frac >= warn else OK


def labeled_bar(d, y, label, value_txt, frac, color):
    d.text((14, y), label, font=F_MED, fill=DIM)
    d.text((306, y), value_txt, font=F_MED, fill=FG, anchor="ra")
    bar(d, 14, y + 24, 292, 14, frac, color)


# ---------- pages ----------

_fs_cache = (0.0, None)


def fs_mode():
    """(now, next_boot), each "ro" or "rw", from `pictl mode`; None without pictl.
    Cached for 2 s: it is asked for several times per frame."""
    global _fs_cache
    t, mode = _fs_cache
    if time.time() - t > 2:
        try:
            out = subprocess.run(["pictl", "mode"], capture_output=True, text=True, timeout=5)
            mode = tuple(out.stdout.split()) if out.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            mode = None
        _fs_cache = (time.time(), mode if mode and len(mode) == 2 else None)
    return _fs_cache[1]


def page_system(d, st):
    mode = fs_mode()
    root = "unknown"
    if mode:
        root = "read-only" if mode[0] == "ro" else "writable"
        if mode[1] != mode[0]:
            root += f" → {'read-only' if mode[1] == 'ro' else 'writable'} at boot"
    rows = [("Host", socket.gethostname()), ("IP", ip_addr()),
            ("Uptime", uptime()), ("Kernel", os.uname().release.split("+")[0]), ("Root", root)]
    for i, (k, v) in enumerate(rows):
        y = 44 + i * 34
        d.text((14, y), k, font=F_MED, fill=DIM)
        col = OK if v == "read-only" else WARN if k == "Root" else FG
        d.text((100, y), v, font=F_MED, fill=col)


def page_cpu(d, st):
    cpu = st["cpu"]
    temp = int(read("/sys/class/thermal/thermal_zone0/temp", "0")) / 1000
    freq = int(read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "0")) // 1000
    load = " ".join(read("/proc/loadavg").split()[:3])
    labeled_bar(d, 46, "Usage", f"{cpu:.0f} %", cpu / 100, level(cpu / 100))
    labeled_bar(d, 100, "Temp", f"{temp:.1f} °C", temp / 85, level(temp / 85, 0.75, 0.9))
    d.text((14, 160), "Load", font=F_MED, fill=DIM)
    d.text((306, 160), load, font=F_MED, fill=FG, anchor="ra")
    d.text((14, 186), "Clock", font=F_MED, fill=DIM)
    d.text((306, 186), f"{freq} MHz", font=F_MED, fill=FG, anchor="ra")


def page_memory(d, st):
    m = meminfo()
    used = m["MemTotal"] - m["MemAvailable"]
    swap_used = m["SwapTotal"] - m["SwapFree"]
    vfs = os.statvfs("/")
    dtot = vfs.f_blocks * vfs.f_frsize
    dused = dtot - vfs.f_bavail * vfs.f_frsize
    mb = lambda kb: f"{kb // 1024}"
    labeled_bar(d, 44, "RAM", f"{mb(used)} / {mb(m['MemTotal'])} MB",
                used / m["MemTotal"], level(used / m["MemTotal"]))
    sfrac = swap_used / m["SwapTotal"] if m["SwapTotal"] else 0
    labeled_bar(d, 100, "Swap", f"{mb(swap_used)} / {mb(m['SwapTotal'])} MB", sfrac, level(sfrac))
    labeled_bar(d, 156, "Disk /", f"{dused / 1e9:.1f} / {dtot / 1e9:.1f} GB",
                dused / dtot, level(dused / dtot, 0.8, 0.95))


def page_input(d, st):
    d.text((14, 42), "Press a button on the HAT", font=F_SMALL, fill=DIM)
    for i, (t, txt) in enumerate(reversed(st["events"][-8:])):
        age = time.time() - t
        col = FG if i == 0 else DIM
        d.text((14, 62 + i * 20), f"{txt:<22}", font=F_MONO, fill=col)
        d.text((306, 62 + i * 20), f"{age:4.0f}s", font=F_MONO, fill=col, anchor="ra")


IR_GAP = 0.2  # RC-5 repeats a held key every ~114 ms; a longer gap means a new press


class IrLog:
    def __init__(self):
        self.last = None      # last scancode
        self.t = 0.0          # time of last frame
        self.frames = 0       # frames in the current press (>1 = held)
        self.seen = {}        # scancode -> number of presses, in first-seen order

    def frame(self, code):
        now = time.time()
        if code == self.last and now - self.t < IR_GAP:
            self.frames += 1
        else:
            self.frames = 1
            self.seen[code] = self.seen.get(code, 0) + 1
        self.last, self.t = code, now


def page_ir(d, st):
    ir = st["ir"]
    if ir.last is None:
        d.text((W // 2, 110), "Point an RC-5 remote", font=F_MED, fill=DIM, anchor="mm")
        d.text((W // 2, 134), "at the HAT and press a key", font=F_MED, fill=DIM, anchor="mm")
        return
    fresh = time.time() - ir.t < 0.5
    d.text((W // 2, 66), f"0x{ir.last:x}", font=F_HUGE, fill=ACCENT if fresh else FG, anchor="mm")
    # RC-5 scancode from the kernel: address in bits 8-12, command in bits 0-6
    detail = f"addr {ir.last >> 8 & 0x1f}  ·  cmd {ir.last & 0x7f}"
    if ir.frames > 1:
        detail += f"  ·  held ×{ir.frames}"
    d.text((W // 2, 102), detail, font=F_MED, fill=DIM, anchor="mm")
    d.line((14, 120, 306, 120), fill=(35, 42, 55))
    codes = list(ir.seen.items())[-8:]  # 2 columns x 4 rows
    for i, (code, n) in enumerate(codes):
        x, y = 14 + (i // 4) * 156, 128 + (i % 4) * 20
        col = FG if code == ir.last else DIM
        d.text((x, y), f"0x{code:<5x}", font=F_MONO, fill=col)
        d.text((x + 132, y), f"×{n}", font=F_MONO, fill=col, anchor="ra")


# ---------- BLE scanner (bleak runs on its own asyncio loop in a thread) ----------

# Bluetooth SIG company IDs, to label devices that don't advertise a name
COMPANIES = {0x004C: "Apple", 0x0006: "Microsoft", 0x0075: "Samsung", 0x00E0: "Google",
             0x0087: "Garmin", 0x0157: "Huami", 0x038F: "Xiaomi", 0x0059: "Nordic",
             0x02E5: "Espressif", 0x0171: "Amazon", 0x01DA: "Logitech", 0x000F: "Broadcom"}
BLE_MAX_AGE = 60  # forget devices not heard from for this long (except the one being viewed)
BLE_HISTORY = 60  # seconds of RSSI kept per device for the detail graph


class BleScanner:
    def __init__(self):
        # address -> {"name", "mfr", "rssi", "tx", "seen", "first", "history": [(t, rssi)]}
        self.devices = {}
        self.lock = threading.Lock()
        self.error = ""
        self.hidden = 0  # devices left out of the last snapshot by the Apple filter
        self.running = False
        self._scanner = None
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def _found(self, dev, adv):
        now = time.time()
        mfr = ""
        if adv.manufacturer_data:
            cid = next(iter(adv.manufacturer_data))
            mfr = COMPANIES.get(cid, f"mfr 0x{cid:04x}")
        with self.lock:
            d = self.devices.setdefault(dev.address, {"name": "", "mfr": "", "tx": None,
                                                      "first": now, "history": []})
            d["name"] = adv.local_name or d["name"]
            d["mfr"] = mfr or d["mfr"]
            d["tx"] = adv.tx_power if adv.tx_power is not None else d["tx"]
            d["rssi"], d["seen"] = adv.rssi, now
            d["history"].append((now, adv.rssi))
            while d["history"] and now - d["history"][0][0] > BLE_HISTORY:
                d["history"].pop(0)

    async def _start(self):
        from bleak import BleakScanner  # imported lazily: only needed on this page
        try:
            subprocess.run(["bluetoothctl", "power", "on"], capture_output=True, timeout=5)
            self._scanner = BleakScanner(detection_callback=self._found)
            await self._scanner.start()
            self.error = ""
        except Exception as e:  # adapter off/blocked, bluetoothd down, ...
            self._scanner, self.error = None, str(e) or type(e).__name__
            print(f"ble: {self.error}", flush=True)

    async def _stop(self):
        if self._scanner:
            try:
                await self._scanner.stop()
            except Exception:
                pass
            self._scanner = None

    def start(self):
        if not self.running:
            self.running = True
            asyncio.run_coroutine_threadsafe(self._start(), self._loop)

    def stop(self):
        if self.running:
            self.running = False
            asyncio.run_coroutine_threadsafe(self._stop(), self._loop)

    def snapshot(self, keep=None, hide_apple=False):
        """[(address, label, rssi, age)] strongest first. Drops stale devices, except
        `keep` (the device whose detail view is open). With hide_apple, leaves out
        unnamed Apple devices (Find My, Continuity, AirPods... beacons that rotate their
        address every few minutes and flood the list); named ones stay."""
        now = time.time()
        with self.lock:
            for a in [a for a, d in self.devices.items()
                      if now - d["seen"] > BLE_MAX_AGE and a != keep]:
                del self.devices[a]
            rows = [(a, d["name"] or d["mfr"], d["rssi"], now - d["seen"])
                    for a, d in self.devices.items()
                    if not (hide_apple and a != keep and not d["name"] and d["mfr"] == "Apple")]
            self.hidden = len(self.devices) - len(rows)
        return sorted(rows, key=lambda r: -r[2])

    def device(self, addr):
        with self.lock:
            d = self.devices.get(addr)
            return None if d is None else dict(d, history=list(d["history"]))


def ble_step(st, step):
    """Move the selection to the previous/next device in the list as last drawn."""
    rows = st["ble_rows"]
    if rows:
        i = rows.index(st["ble_addr"]) if st["ble_addr"] in rows else 0
        st["ble_addr"] = rows[max(0, min(len(rows) - 1, i + step))]


BLE_ROWS = 7


def page_ble(d, st):
    if st["ble_detail"]:
        return page_ble_detail(d, st)
    ble = st["ble"]
    rows = ble.snapshot(hide_apple=st["settings"]["ble_apple"] == "hide")
    st["ble_rows"] = [r[0] for r in rows]
    if st["ble_addr"] not in st["ble_rows"]:  # nothing selected yet, or it went away
        st["ble_addr"] = rows[0][0] if rows else None
    selected = st["ble_rows"].index(st["ble_addr"]) if rows else 0
    hidden = f" · {ble.hidden} Apple hidden" if ble.hidden else ""
    status = ble.error[:40] if ble.error else f"{len(rows)} devices{hidden}"
    d.text((14, 40), status, font=F_SMALL, fill=BAD if ble.error else DIM)
    if rows:
        d.text((306, 40), st["ble_addr"], font=F_SMALL, fill=DIM, anchor="ra")
    first = max(0, min(selected - BLE_ROWS // 2, len(rows) - BLE_ROWS))
    for i, (addr, name, rssi, age) in enumerate(rows[first:first + BLE_ROWS]):
        y = 58 + i * 22
        sel = addr == st["ble_addr"]
        if sel:
            d.rounded_rectangle((8, y - 1, W - 8, y + 20), 5, fill=(30, 45, 70))
        col = FG if sel else DIM if age > 10 else (200, 205, 215)
        d.text((14, y + 10), (name or addr)[:17], font=F_MONO, fill=col, anchor="lm")
        frac = (rssi + 100) / 60  # -100 dBm .. -40 dBm
        bar(d, 190, y + 5, 64, 10, frac, level(1 - frac, 0.5, 0.75))
        d.text((306, y + 10), f"{rssi}", font=F_MONO, fill=col, anchor="rm")


def page_ble_detail(d, st):
    addr = st["ble_addr"]
    hide = st["settings"]["ble_apple"] == "hide"
    st["ble_rows"] = [r[0] for r in st["ble"].snapshot(keep=addr, hide_apple=hide)]  # keeps R3/R4 stepping live
    dev = st["ble"].device(addr)
    if dev is None:
        d.text((W // 2, 120), "Device no longer heard", font=F_MED, fill=DIM, anchor="mm")
        return
    now = time.time()
    age = now - dev["seen"]
    d.text((14, 40), (dev["name"] or dev["mfr"] or "Unnamed device")[:24], font=F_MED, fill=FG)
    if dev["name"] and dev["mfr"]:
        d.text((306, 42), dev["mfr"], font=F_SMALL, fill=DIM, anchor="ra")
    d.text((14, 62), addr, font=F_MONO, fill=DIM)
    heard = "now" if age < 2 else f"{age:.0f}s ago"
    d.text((306, 62), f"heard {heard}", font=F_SMALL, fill=FG if age < 10 else WARN, anchor="ra")

    # current signal, large, coloured like the list bars
    frac = (dev["rssi"] + 100) / 60
    col = DIM if age > 10 else level(1 - frac, 0.5, 0.75)
    d.text((14, 82), f"{dev['rssi']}", font=F_HUGE, fill=col)
    d.text((14 + d.textlength(f"{dev['rssi']}", font=F_HUGE) + 6, 108), "dBm", font=F_MED, fill=DIM)
    if dev["tx"] is not None:
        d.text((306, 92), f"TX power {dev['tx']} dBm", font=F_SMALL, fill=DIM, anchor="ra")
    seen = now - dev["first"]
    seen = f"{seen:.0f} s" if seen < 60 else f"{seen / 60:.0f} min"
    d.text((306, 110), f"seen for {seen}", font=F_SMALL,
           fill=DIM, anchor="ra")

    # last BLE_HISTORY seconds of RSSI, -100 dBm at the bottom, -30 dBm at the top
    x0, y0, x1, y1 = 40, 136, 306, 202
    d.rectangle((x0, y0, x1, y1), outline=(35, 42, 55))
    to_y = lambda r: y1 - (max(-100, min(-30, r)) + 100) / 70 * (y1 - y0)
    for r in (-90, -70, -50):
        d.line((x0, to_y(r), x1, to_y(r)), fill=(28, 34, 46))
        d.text((x0 - 4, to_y(r)), str(r), font=F_SMALL, fill=DIM, anchor="rm")
    pts = [(x1 - (now - t) / BLE_HISTORY * (x1 - x0), to_y(r)) for t, r in dev["history"]]
    if len(pts) > 1:
        d.line(pts, fill=ACCENT, width=2)
    for p in pts[-1:]:
        d.ellipse((p[0] - 3, p[1] - 3, p[0] + 3, p[1] + 3), fill=ACCENT)
    d.text((x0, y1 + 2), f"-{BLE_HISTORY}s", font=F_SMALL, fill=DIM)
    d.text((x1, y1 + 2), "now", font=F_SMALL, fill=DIM, anchor="ra")


# ---------- settings (kept across restarts) ----------

SETTINGS_FILE = "/var/lib/pi-dash/settings.json"
# auto: auto-rotate interval in seconds, 0 = off
# loop: titles of the pages auto-rotate shows; None = all but NOT_IN_LOOP
# ble_apple: "hide" or "show" unnamed Apple devices on the BLE page
DEFAULT_SETTINGS = {"auto": 0, "loop": None, "ble_apple": "hide"}
NOT_IN_LOOP = ("Settings", "Power")


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE) as f:
            s.update(json.load(f))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, SETTINGS_FILE)
    except OSError as e:
        print(f"settings: {e}", flush=True)
        return
    mode = fs_mode()
    if mode and mode[0] == "ro":  # RAM overlay: write it through to the SD card too
        threading.Thread(target=subprocess.run, daemon=True,
                         args=(["pictl", "persist", SETTINGS_FILE],),
                         kwargs={"capture_output": True}).start()


# ---------- page items: actions (hold Enter) and choices (edit with R3/R4) ----------

HOLD_SECS = 2.0


class Action:
    """Run by holding Enter. Normal actions (reboot, shut down) show `message` and run
    `cmd` as the app's last act. Background actions run `cmd` as a Task while the
    dashboard shows its output, then return to the dashboard. Actions with `fn` call
    fn(st) inside the app instead."""

    def __init__(self, label, cmd=None, message=None, background=False, fn=None):
        self.label, self.cmd, self.message, self.background = label, cmd, message, background
        self.fn = fn


class Task:
    """A background command (e.g. pictl update) whose output is shown full-screen."""

    def __init__(self, action):
        self.label, self.start, self.end, self.rc = action.label, time.time(), None, None
        self.lines = []
        self.proc = subprocess.Popen(action.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, text=True, errors="replace")
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            line = line.rstrip()
            if line:
                self.lines = (self.lines + [line])[-200:]
                print(f"task: {line}", flush=True)  # full output in journalctl -u pi-dash
        self.rc, self.end = self.proc.wait(), time.time()
        print(f"task: {self.label} exited {self.rc}", flush=True)

    @property
    def done(self):
        return self.rc is not None

    def summary(self):
        """(text, colour, follow-up hint) once the task has finished."""
        if self.rc != 0:
            return f"Failed (exit {self.rc})", BAD, "Check: journalctl -u pi-dash"
        # Always suggest a reboot: the update goes to the SD card underneath the RAM
        # overlay, and running programs keep the old versions until the next boot.
        counts = [m for l in self.lines if (m := re.match(r"(\d+) upgraded, (\d+) newly installed", l))]
        if not counts:
            return "Done", OK, "Reboot to use the updates"
        up, new = counts[-1].groups()  # the upgrade's line comes after apt update's
        kernel = any(re.search(r"linux-image|raspi-firmware|initramfs", l) for l in self.lines)
        return (f"Done: {up} upgraded, {new} new", OK,
                "Reboot to use the new kernel" if kernel and up != "0" else "Reboot to use the updates")


def render_task(task):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 34), fill=(25, 32, 45))
    d.text((12, 5), task.label, font=F_BIG, fill=FG)
    secs = int((task.end or time.time()) - task.start)
    d.text((W - 12, 17), f"{secs // 60}:{secs % 60:02d}", font=F_MED, fill=DIM, anchor="rm")
    for i, line in enumerate(task.lines[-11:]):  # live output
        d.text((8, 40 + i * 14), line[:46], font=F_TINY, fill=DIM)
    if task.done:
        text, col, hint = task.summary()
        d.rectangle((0, 194, W, H), fill=BG)
        d.text((W // 2, 204), text, font=F_MED, fill=col, anchor="mm")
        d.text((W // 2, H - 4), hint + ("   " if hint else "") + "⏎/esc close",
               font=F_SMALL, fill=DIM, anchor="mb")
    else:
        d.text((W // 2, H - 4), "Running… don't unplug", font=F_SMALL, fill=WARN, anchor="mb")
    return img


class Choice:
    def __init__(self, key, label, options):
        self.key, self.label, self.options = key, label, options  # options: [(value, text)]

    def index(self, settings):
        values = [v for v, _ in self.options]
        return values.index(settings[self.key]) if settings[self.key] in values else 0


class Toggle:
    """A checkbox: is `value` in the list settings[key]? Enter flips it."""

    def __init__(self, key, value, label):
        self.key, self.value, self.label = key, value, label

    def checked(self, settings):
        titles = settings[self.key]
        if titles is None:  # never changed: the default rotation
            titles = [t for t, _, _ in PAGES if t not in NOT_IN_LOOP]
        return self.value in titles


def draw_items(d, st, items, y0, row_h=30, rows=None):
    """Draw items from y0 down. With `rows`, show at most that many, scrolled so the
    selected item is visible, with ▲/▼ marks when there is more above/below."""
    ui = st["ui"]
    first = 0
    if rows and len(items) > rows:
        first = max(0, min(ui["sel"] - rows // 2, len(items) - rows))
        if first > 0:
            d.text((W - 4, y0), "▲", font=F_SMALL, fill=DIM, anchor="rt")
        if first + rows < len(items):
            d.text((W - 4, y0 + rows * row_h - 4), "▼", font=F_SMALL, fill=DIM, anchor="rb")
        items = items[first:first + rows]
    for i, item in enumerate(items, first):
        y = y0 + (i - first) * row_h
        selected = i == ui["sel"]
        if selected:
            d.rounded_rectangle((8, y, W - 8, y + row_h - 4), 6, fill=(30, 45, 70))
            if isinstance(item, Action) and ui["hold"]:  # hold progress fills the row
                frac = min(1.0, (time.time() - ui["hold"]) / HOLD_SECS)
                d.rounded_rectangle((8, y, 8 + max(12, int((W - 16) * frac)), y + row_h - 4),
                                    6, fill=(120, 90, 20))
        ty = y + (row_h - 4) // 2
        if isinstance(item, Toggle):  # checkbox on the left, label after it
            on = item.checked(st["settings"])
            d.rounded_rectangle((18, ty - 8, 34, ty + 8), 3, outline=ACCENT if on else DIM,
                                fill=ACCENT if on else None, width=2)
            if on:
                d.text((26, ty), "✓", font=F_SMALL, fill=BG, anchor="mm")
            d.text((44, ty), item.label, font=F_MED, fill=FG if selected else DIM, anchor="lm")
            continue
        d.text((18, ty), item.label, font=F_MED, fill=FG if selected else DIM, anchor="lm")
        if isinstance(item, Choice):
            editing = selected and ui["edit"] is not None
            idx = ui["edit"] if editing else item.index(st["settings"])
            text = item.options[idx][1]
            d.text((W - 18, ty), f"◀ {text} ▶" if editing else text, font=F_MED,
                   fill=ACCENT if editing else FG, anchor="rm")
        elif selected:
            d.text((W - 18, ty), "hold ⏎", font=F_SMALL, fill=DIM, anchor="rm")


def interfaces():
    """[(name, state, ipv4 or '')] for every interface except lo."""
    out = subprocess.run(["ip", "-br", "-4", "addr"], capture_output=True, text=True).stdout
    addrs = {l.split()[0]: l.split()[2].split("/")[0] for l in out.splitlines() if len(l.split()) > 2}
    rows = []
    for name in sorted(os.listdir("/sys/class/net")):
        if name != "lo":
            rows.append((name, read(f"/sys/class/net/{name}/operstate", "?"), addrs.get(name, "")))
    return rows


AUTO_ROTATE = Choice("auto", "Auto-rotate pages", [(0, "Off"), (5, "5 s"), (10, "10 s"), (30, "30 s")])
BLE_APPLE = Choice("ble_apple", "BLE: Apple beacons", [("hide", "Hide"), ("show", "Show")])


def settings_items(st):
    """Auto-rotate interval, the BLE Apple filter, then a checkbox per page: is it in
    the rotation?"""
    return [AUTO_ROTATE, BLE_APPLE] + [Toggle("loop", title, title) for title, _, _ in PAGES]


def loop_pages(settings):
    """Indexes of the pages auto-rotate shows."""
    titles = settings["loop"]
    if titles is None:
        titles = [t for t, _, _ in PAGES if t not in NOT_IN_LOOP]
    return [i for i, (t, _, _) in enumerate(PAGES) if t in titles]


def next_in_loop(page, settings):
    """The next page in the rotation after `page`, or None if no pages are in it."""
    pages = loop_pages(settings)
    return next((p for p in pages if p > page), pages[0]) if pages else None

REBOOT = Action("Reboot", ["systemctl", "reboot"], ("Rebooting…", ""))
SHUTDOWN = Action("Shut down", ["systemctl", "poweroff"],
                  ("Shutting down…", "Unplug when the green LED stops"))
MAKE_RO = Action("Make read-only", ["sh", "-c", "pictl enable && systemctl reboot"],
                 ("Rebooting read-only…", "Safe to unplug once it is back"))
MAKE_RW = Action("Make writable", ["sh", "-c", "pictl disable && systemctl reboot"],
                 ("Rebooting writable…", "Changes persist until made read-only"))
UPDATE = Action("Update system", ["pictl", "update"], background=True)


def power_items(st=None):
    """Reboot, Shut down, and (if pictl exists) Update system and a switch to the
    other filesystem mode."""
    mode = fs_mode()
    if not mode:
        return [REBOOT, SHUTDOWN]
    return [REBOOT, SHUTDOWN, UPDATE, MAKE_RW if mode[1] == "ro" else MAKE_RO]


RECEIVE_WIFI = Action("Receive over Bluetooth", fn=lambda st: st["wifi"].start())


def wifi_items(st):
    return [] if st["wifi"].active else [RECEIVE_WIFI]


def page_wifi(d, st):
    wp = st["wifi"]
    if wp.active:
        return draw_provisioning(d, wp)
    link = wifi_link()
    rows = [("Network", link[0] if link else "not connected"),
            ("Signal", f"{link[1]} %" if link else "–"), ("IP", ip_addr())]
    for i, (k, v) in enumerate(rows):
        d.text((14, 44 + i * 28), k, font=F_MED, fill=DIM)
        d.text((110, 44 + i * 28), v[:20], font=F_MED, fill=FG if link else WARN)
    d.text((14, 134), "Set a new network from a phone or laptop:", font=F_SMALL, fill=DIM)
    d.text((14, 150), "start receiving, then open the page shown.", font=F_SMALL, fill=DIM)
    draw_items(d, st, wifi_items(st), 176)


def draw_provisioning(d, wp):
    c, s = W // 2, wp.state
    if s == "starting":
        d.text((c, 120), "Starting Bluetooth…", font=F_MED, fill=DIM, anchor="mm")
    elif s == "error":
        d.text((c, 100), "Bluetooth failed", font=F_BIG, fill=BAD, anchor="mm")
        d.text((c, 136), wp.error[:44], font=F_SMALL, fill=DIM, anchor="mm")
    elif s == "confirm":
        d.text((c, 62), "Join this network?", font=F_MED, fill=DIM, anchor="mm")
        d.text((c, 100), wp.ssid[:20], font=F_BIG, fill=FG, anchor="mm")
        d.text((c, 134), f"password: {len(wp.psk)} characters" if wp.psk else "open network, no password",
               font=F_SMALL, fill=DIM, anchor="mm")
        d.text((c, 176), "⏎ join        esc reject", font=F_MED, fill=ACCENT, anchor="mm")
    elif s == "connecting":
        d.text((c, 92), "Connecting to", font=F_MED, fill=DIM, anchor="mm")
        d.text((c, 124), wp.ssid[:20], font=F_BIG, fill=FG, anchor="mm")
        d.text((c, 160), "this can take a minute", font=F_SMALL, fill=DIM, anchor="mm")
    else:  # waiting, connected, failed, rejected: still accepting (new) credentials
        if s == "connected":
            d.text((c, 52), f"Joined {wp.ssid[:22]}", font=F_MED, fill=OK, anchor="mm")
            d.text((c, 76), f"{wp.ip or 'no address yet'}" + (f" · {wp.saved}" if wp.saved else ""),
                   font=F_SMALL, fill=WARN if wp.saved else FG, anchor="mm")
        elif s == "failed":
            d.text((c, 52), f"Could not join {wp.ssid[:16]}", font=F_MED, fill=BAD, anchor="mm")
            for i, line in enumerate(textwrap.wrap(wp.error, 46)[:2]):
                d.text((c, 72 + i * 15), line, font=F_SMALL, fill=DIM, anchor="mm")
        elif s == "rejected":
            d.text((c, 52), f"Rejected {wp.ssid[:22]}", font=F_MED, fill=WARN, anchor="mm")
        else:
            d.text((c, 52), "Waiting for WiFi details", font=F_MED, fill=FG, anchor="mm")
        d.line((14, 96, 306, 96), fill=(35, 42, 55))
        d.text((c, 114), "In Chrome or Edge, open", font=F_SMALL, fill=DIM, anchor="mm")
        d.text((c, 136), PAGE_URL, font=F_SMALL, fill=ACCENT, anchor="mm")
        d.text((c, 158), f"and connect to “{wp.name}”", font=F_SMALL, fill=DIM, anchor="mm")
        left = wp.left()
        d.text((c, 196), f"Bluetooth on · {left // 60}:{left % 60:02d} left", font=F_SMALL,
               fill=DIM, anchor="mm")


def page_settings(d, st):
    items = settings_items(st)
    n = 2  # the choices (interval, BLE filter), always shown
    draw_items(d, st, items[:n], 40, row_h=28)
    d.text((14, 100), "Pages in the rotation", font=F_SMALL, fill=DIM)
    ui = st["ui"]
    sel = ui["sel"] - n if ui["sel"] >= n else -1  # no checkbox selected while on a choice
    draw_items(d, dict(st, ui=dict(ui, sel=sel)), items[n:], 116, row_h=26, rows=4)


def page_power(d, st):
    for i, (name, state, ip) in enumerate(interfaces()[:2]):
        y = 40 + i * 24
        up = state == "up"
        d.ellipse((14, y + 5, 24, y + 15), fill=OK if up and ip else WARN if up else BAD)
        d.text((32, y), name, font=F_MED, fill=FG)
        d.text((306, y), ip or state, font=F_MED, fill=FG if ip else DIM, anchor="ra")
    draw_items(d, st, power_items(), 88, row_h=28)
    mode = fs_mode()
    if mode:
        now_txt = "read-only" if mode[0] == "ro" else "writable"
        d.text((W // 2, 209), f"Root filesystem: {now_txt}", font=F_SMALL,
               fill=OK if mode[0] == "ro" else WARN, anchor="mm")


# (title, draw function, items)
PAGES = [("System", page_system, []), ("CPU", page_cpu, []), ("Memory", page_memory, []),
         ("Buttons", page_input, []), ("IR Remote", page_ir, []), ("BLE", page_ble, []),
         ("WiFi", page_wifi, wifi_items), ("Settings", page_settings, settings_items),
         ("Power", page_power, power_items)]
BLE_PAGE = [p[0] for p in PAGES].index("BLE")
WIFI_PAGE = [p[0] for p in PAGES].index("WiFi")


def page_items(page, st):
    """A page's items; a callable entry is called with st (the list depends on state)."""
    items = PAGES[page][2]
    return items(st) if callable(items) else items


def render_message(title, sub=""):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((W // 2, H // 2 - (12 if sub else 0)), title, font=F_BIG, fill=WARN, anchor="mm")
    if sub:
        d.text((W // 2, H // 2 + 20), sub, font=F_MED, fill=FG, anchor="mm")
    return img


def hint_for(st, page, items):
    ui = st["ui"]
    if ui["edit"] is not None:
        return "■● change    ⏎ save    esc cancel"
    if page == BLE_PAGE and st["ble_detail"]:
        return "✕▼ page    ■● device    esc back"
    if page == BLE_PAGE:
        return "✕▼ page   ■● select   ⏎ details"
    if page == WIFI_PAGE and st["wifi"].active:
        return {"confirm": "credentials are only used after ⏎",
                "connecting": "please wait"}.get(st["wifi"].state, "✕▼ page    esc stop")
    if not items:
        return "✕▼ page    esc home"
    if isinstance(items[ui["sel"]], Action):
        return "✕▼ page   ■● item   hold ⏎ run"
    if isinstance(items[ui["sel"]], Toggle):
        return "✕▼ page   ■● item   ⏎ on/off"
    return "✕▼ page   ■● item   ⏎ edit"


def render(page, st):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title, fn, _ = PAGES[page]
    items = page_items(page, st)
    d.rectangle((0, 0, W, 34), fill=(25, 32, 45))
    d.text((12, 5), title, font=F_BIG, fill=FG)
    for i in range(len(PAGES)):  # page dots
        x = W - 14 - (len(PAGES) - 1 - i) * 14
        d.ellipse((x - 4, 13, x + 4, 21), fill=ACCENT if i == page else DIM)
    fn(d, st)
    d.text((W // 2, H - 4), hint_for(st, page, items), font=F_SMALL, fill=DIM, anchor="mb")
    return img


# ---------- main loop ----------

def set_console_mode(mode):
    """Switch tty1 between text and graphics. Opened fresh each time with
    O_NOCTTY: as a boot service, holding tty1 open would make it our
    controlling terminal and getty's vhangup() would SIGHUP us."""
    try:
        fd = os.open(TTY, os.O_RDWR | os.O_NOCTTY)
        try:
            fcntl.ioctl(fd, KDSETMODE, mode)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"console mode: {e}", flush=True)


def find_inputs():
    devs = []
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        if dev.name.startswith("button@") or dev.name == "gpio_ir_recv":
            devs.append(dev)
        else:
            dev.close()
    return devs


def key_name(code):
    name = ecodes.KEY.get(code, str(code))
    return (name[0] if isinstance(name, list) else name).removeprefix("KEY_")


def make_state(settings=None):
    """The app state that render() and the pages read. main() uses it, and so can an
    offline render: dash.render(page, dash.make_state()).save("/tmp/x.png").
    Pass `settings` to render with those instead of the saved ones."""
    return {"cpu": 0.0, "events": [], "ir": IrLog(),
            "settings": dict(DEFAULT_SETTINGS, **settings) if settings else load_settings(),
            # sel: selected item on the current page; edit: option index being edited;
            # hold: when Enter went down on an action
            "ui": {"sel": 0, "edit": None, "hold": None},
            # ble_addr: selected device (follows the device as the list re-sorts);
            # ble_detail: its detail view is open; ble_rows: list order as last drawn
            "ble": BleScanner(), "ble_addr": None, "ble_detail": False, "ble_rows": [],
            "task": None,  # running/finished background Task, shown instead of the pages
            "wifi": WifiProvisioner()}  # receives WiFi credentials over BLE (WiFi page)


def main():
    fb = os.open(FB, os.O_RDWR)
    devs = find_inputs()
    print("inputs:", ", ".join(d.name for d in devs), flush=True)
    sel = selectors.DefaultSelector()
    for dev in devs:
        dev.grab()  # keep button presses away from the login prompt
        sel.register(dev, selectors.EVENT_READ)

    st = make_state()
    ui = st["ui"]
    cpu = Cpu()
    page, running = 0, True
    last_input = last_stats = 0.0

    def stop(signum, _):
        nonlocal running
        print(f"quit: signal {signum}", flush=True)
        running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def go(new_page):
        nonlocal page
        page = new_page % len(PAGES)
        ui.update(sel=0, edit=None, hold=None)
        if page == BLE_PAGE:  # only scan while the page is showing
            st.update(ble_addr=None, ble_detail=False)
            st["ble"].start()
        else:
            st["ble"].stop()
        if page != WIFI_PAGE:  # leaving the page switches provisioning off
            st["wifi"].stop()

    try:
        while running:
            now = time.time()
            st["wifi"].tick()
            items = page_items(page, st)
            if now - last_stats >= 1:
                st["cpu"], last_stats = cpu.usage(), now
            auto = st["settings"]["auto"]
            busy = (ui["edit"] is not None or ui["hold"] or st["ble_detail"] or st["task"]
                    or st["wifi"].active)
            if auto and not busy and now - last_input >= auto:
                nxt = next_in_loop(page, st["settings"])
                if nxt is not None and nxt != page:
                    go(nxt)
                last_input, items = now, page_items(page, st)
            if ui["hold"] and now - ui["hold"] >= HOLD_SECS:
                action = items[ui["sel"]]
                ui["hold"] = None
                print(f"power: {action.label}", flush=True)
                if action.fn:
                    action.fn(st)
                elif action.background:
                    st["task"] = Task(action)
                else:
                    os.pwrite(fb, to_rgb565(render_message(*action.message)), 0)
                    subprocess.run(action.cmd)
                    break
            set_console_mode(KD_GRAPHICS)  # re-assert: getty may reset tty1 at boot
            frame = render_task(st["task"]) if st["task"] else render(page, st)
            os.pwrite(fb, to_rgb565(frame), 0)

            # redraw quickly while Enter is held (progress bar) or a task runs (output)
            timeout = (0.05 if ui["hold"] else
                       0.5 if (st["task"] and not st["task"].done) or st["wifi"].active else 1.0)
            for key, _ in sel.select(timeout=timeout):
                dev = key.fileobj
                for ev in dev.read():
                    if ev.type == ecodes.EV_MSC and ev.code == ecodes.MSC_SCAN:
                        st["ir"].frame(ev.value)
                        continue
                    if ev.type != ecodes.EV_KEY:
                        continue
                    if ev.value == 0:  # release
                        if ev.code == ecodes.KEY_ENTER:
                            ui["hold"] = None  # let go early: cancel the action
                        continue
                    if ev.value != 1:
                        continue
                    if st["task"]:  # task screen: ignore buttons until done, then close
                        if st["task"].done and ev.code in (ecodes.KEY_ENTER, ecodes.KEY_ESC):
                            st["task"] = None
                        continue
                    last_input = time.time()
                    st["events"].append((last_input,
                                         f"{BUTTON_NAMES.get(dev.name, dev.name)} {key_name(ev.code)}"))
                    items = page_items(page, st)
                    item = items[ui["sel"]] if items else None
                    if ev.code != ecodes.KEY_ENTER:
                        ui["hold"] = None
                    wp = st["wifi"]
                    if page == WIFI_PAGE and wp.active and ev.code in (ecodes.KEY_ENTER, ecodes.KEY_ESC):
                        if wp.state == "confirm":  # credentials are in: Enter joins, Esc rejects
                            wp.accept() if ev.code == ecodes.KEY_ENTER else wp.reject()
                        elif ev.code == ecodes.KEY_ESC and wp.state != "connecting":
                            wp.stop()
                        continue
                    if wp.state == "connecting" and ev.code in (ecodes.KEY_UP, ecodes.KEY_DOWN):
                        continue  # stay until the join has finished

                    if ev.code in (ecodes.KEY_UP, ecodes.KEY_DOWN):        # R1/R2: pages
                        go(page + (1 if ev.code == ecodes.KEY_DOWN else -1))
                    elif ev.code in (ecodes.KEY_LEFT, ecodes.KEY_RIGHT):   # R3/R4: items/values
                        step = 1 if ev.code == ecodes.KEY_RIGHT else -1
                        if ui["edit"] is not None:
                            ui["edit"] = max(0, min(len(item.options) - 1, ui["edit"] + step))
                        elif items:
                            ui["sel"] = (ui["sel"] + step) % len(items)
                        elif page == BLE_PAGE:
                            ble_step(st, step)
                    elif ev.code == ecodes.KEY_ENTER:
                        if isinstance(item, Action):
                            ui["hold"] = last_input
                        elif isinstance(item, Choice) and ui["edit"] is None:
                            ui["edit"] = item.index(st["settings"])
                        elif isinstance(item, Choice):
                            st["settings"][item.key] = item.options[ui["edit"]][0]
                            save_settings(st["settings"])
                            ui["edit"] = None
                        elif isinstance(item, Toggle):
                            titles = [PAGES[i][0] for i in loop_pages(st["settings"])]
                            if item.value in titles:
                                titles.remove(item.value)
                            else:
                                titles.append(item.value)
                            st["settings"][item.key] = titles
                            save_settings(st["settings"])
                        elif page == BLE_PAGE and st["ble_addr"]:
                            st["ble_detail"] = True
                    elif ev.code == ecodes.KEY_ESC:
                        if ui["edit"] is not None:
                            ui["edit"] = None
                        elif page == BLE_PAGE and st["ble_detail"]:
                            st["ble_detail"] = False  # back to the list
                        else:
                            go(0)
                del st["events"][:-50]
    finally:
        for dev in devs:
            try:
                dev.ungrab()
            except OSError:
                pass
        st["ble"].stop()
        st["wifi"].stop()
        set_console_mode(KD_TEXT)  # hand the screen back to the console
        os.close(fb)


if __name__ == "__main__":
    main()
