#!/usr/bin/env python3
"""Tiny status dashboard for the 2.2" 320x240 TFT HAT.

Buttons: Up/Left = previous page, Down/Right = next page,
         Enter = toggle auto-rotate (on the Power page: hold 2 s to reboot),
         Esc = back to the first page.
Stop it with Ctrl-C, or `sudo systemctl stop pi-dash` when run as the service.
Run as root (needs /dev/fb1, /dev/tty1 and exclusive access to the buttons):
    sudo python3 dash.py
"""
import fcntl
import os
import selectors
import signal
import socket
import subprocess
import time

import evdev
from evdev import ecodes
from PIL import Image, ImageChops, ImageDraw, ImageFont

FB = "/dev/fb1"
TTY = "/dev/tty1"
W, H = 320, 240
KDSETMODE, KD_TEXT, KD_GRAPHICS = 0x4B3A, 0, 1
AUTO_SECS = 5

# button@<gpio in hex> -> physical position on the HAT
BUTTON_NAMES = {"button@4": "L-top", "button@11": "L-bottom", "button@5": "R1",
                "button@18": "R2", "button@16": "R3", "button@17": "R4"}

FONT_DIR = "/usr/share/fonts/truetype/dejavu/"
F_HUGE = ImageFont.truetype(FONT_DIR + "DejaVuSansMono-Bold.ttf", 44)
F_BIG =ImageFont.truetype(FONT_DIR + "DejaVuSans-Bold.ttf", 22)
F_MED = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 17)
F_SMALL = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 12)
F_MONO = ImageFont.truetype(FONT_DIR + "DejaVuSansMono.ttf", 15)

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

def page_system(d, st):
    rows = [("Host", socket.gethostname()), ("IP", ip_addr()),
            ("Uptime", uptime()), ("Kernel", os.uname().release.split("+")[0])]
    for i, (k, v) in enumerate(rows):
        y = 48 + i * 40
        d.text((14, y), k, font=F_MED, fill=DIM)
        d.text((100, y), v, font=F_MED, fill=FG)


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


REBOOT_HOLD = 2.0  # seconds Enter must be held on the Power page


def interfaces():
    """[(name, state, ipv4 or '')] for every interface except lo."""
    out = subprocess.run(["ip", "-br", "-4", "addr"], capture_output=True, text=True).stdout
    addrs = {l.split()[0]: l.split()[2].split("/")[0] for l in out.splitlines() if len(l.split()) > 2}
    rows = []
    for name in sorted(os.listdir("/sys/class/net")):
        if name != "lo":
            rows.append((name, read(f"/sys/class/net/{name}/operstate", "?"), addrs.get(name, "")))
    return rows


def page_power(d, st):
    for i, (name, state, ip) in enumerate(interfaces()[:4]):
        y = 44 + i * 24
        up = state == "up"
        d.ellipse((14, y + 5, 24, y + 15), fill=OK if up and ip else WARN if up else BAD)
        d.text((32, y), name, font=F_MED, fill=FG)
        d.text((306, y), ip or state, font=F_MED, fill=FG if ip else DIM, anchor="ra")
    held = time.time() - st["hold"] if st["hold"] else 0
    d.text((W // 2, 158), "Hold ⏎ for 2 s to reboot", font=F_MED,
           fill=WARN if held else DIM, anchor="mm")
    bar(d, 40, 176, 240, 14, held / REBOOT_HOLD, WARN)


PAGES = [("System", page_system), ("CPU", page_cpu), ("Memory", page_memory),
         ("Buttons", page_input), ("IR Remote", page_ir), ("Power", page_power)]
POWER_PAGE = len(PAGES) - 1


def render_message(text):
    img = Image.new("RGB", (W, H), BG)
    ImageDraw.Draw(img).text((W // 2, H // 2), text, font=F_BIG, fill=WARN, anchor="mm")
    return img


def render(page, st):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title, fn = PAGES[page]
    d.rectangle((0, 0, W, 34), fill=(25, 32, 45))
    d.text((12, 5), title, font=F_BIG, fill=FG)
    for i in range(len(PAGES)):  # page dots
        x = W - 16 - (len(PAGES) - 1 - i) * 16
        d.ellipse((x - 4, 13, x + 4, 21), fill=ACCENT if i == page else DIM)
    fn(d, st)
    if page == POWER_PAGE:
        hint = "▲▼ page   hold ⏎ reboot   esc home"
    else:
        hint = "▲▼ page   ⏎ auto" + (" (on)" if st["auto"] else "") + "   esc home"
    d.text((W // 2, H - 4), hint, font=F_SMALL, fill=DIM, anchor="mb")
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


def main():
    fb = os.open(FB, os.O_RDWR)
    devs = find_inputs()
    print("inputs:", ", ".join(d.name for d in devs), flush=True)
    sel = selectors.DefaultSelector()
    for dev in devs:
        dev.grab()  # keep button presses away from the login prompt
        sel.register(dev, selectors.EVENT_READ)

    st = {"cpu": 0.0, "events": [], "auto": False, "ir": IrLog(), "hold": None}
    cpu = Cpu()
    page, running = 0, True
    last_flip = last_stats = 0.0

    def stop(signum, _):
        nonlocal running
        print(f"quit: signal {signum}", flush=True)
        running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    try:
        while running:
            now = time.time()
            if now - last_stats >= 1:
                st["cpu"], last_stats = cpu.usage(), now
            if st["auto"] and not st["hold"] and now - last_flip >= AUTO_SECS:
                page, last_flip = (page + 1) % len(PAGES), now
            if st["hold"] and now - st["hold"] >= REBOOT_HOLD:
                print("reboot: requested from the Power page", flush=True)
                os.pwrite(fb, to_rgb565(render_message("Rebooting…")), 0)
                subprocess.run(["systemctl", "reboot"])
                break
            set_console_mode(KD_GRAPHICS)  # re-assert: getty may reset tty1 at boot
            os.pwrite(fb, to_rgb565(render(page, st)), 0)

            # redraw quickly while Enter is held so the progress bar moves
            for key, _ in sel.select(timeout=0.05 if st["hold"] else 1.0):
                dev = key.fileobj
                for ev in dev.read():
                    if ev.type == ecodes.EV_MSC and ev.code == ecodes.MSC_SCAN:
                        st["ir"].frame(ev.value)
                    elif ev.type == ecodes.EV_KEY and ev.code == ecodes.KEY_ENTER and ev.value == 0:
                        st["hold"] = None  # released early: cancel reboot
                    elif ev.type == ecodes.EV_KEY and ev.value == 1:
                        name = ecodes.KEY.get(ev.code, str(ev.code))
                        name = name[0] if isinstance(name, list) else name
                        st["events"].append((time.time(),
                            f"{BUTTON_NAMES.get(dev.name, dev.name)} {name[4:]}"))
                        if ev.code != ecodes.KEY_ENTER:
                            st["hold"] = None
                        if ev.code in (ecodes.KEY_UP, ecodes.KEY_LEFT):
                            page = (page - 1) % len(PAGES)
                        elif ev.code in (ecodes.KEY_DOWN, ecodes.KEY_RIGHT):
                            page = (page + 1) % len(PAGES)
                        elif ev.code == ecodes.KEY_ENTER and page == POWER_PAGE:
                            st["hold"] = time.time()
                        elif ev.code == ecodes.KEY_ENTER:
                            st["auto"], last_flip = not st["auto"], time.time()
                        elif ev.code == ecodes.KEY_ESC:
                            page, last_flip = 0, time.time()
                del st["events"][:-50]
    finally:
        for dev in devs:
            try:
                dev.ungrab()
            except OSError:
                pass
        set_console_mode(KD_TEXT)  # hand the screen back to the console
        os.close(fb)


if __name__ == "__main__":
    main()
