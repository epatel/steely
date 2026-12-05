"""Receive WiFi credentials over Bluetooth LE, sent from web/steely-wifi.html (Web Bluetooth).

The GATT service only exists while provisioning is switched on from the HAT (WiFi page,
hold Enter), for at most PROV_TIMEOUT seconds after the last activity. Credentials that
arrive are only used after someone presses Enter on the HAT.

    NETWORKS  read          JSON [[ssid, signal %, secured 0/1], ...] from the last WiFi scan
    CREDS     write         JSON {"ssid": "...", "psk": "..."} (psk "" for an open network)
    STATUS    read, notify  read: JSON {"state", "ssid", "ip", "error", "saved"}
                            notify: just the state word, so it fits a 20-byte notification;
                            the page reads the full status when it gets one

Joining uses `nmcli device wifi connect`, which adds a profile named "ble-<ssid>" and
keeps the other profiles. If joining fails, the new profile is deleted and NetworkManager
goes back to a network it knows. In read-only mode the network config is written through
to the SD card with `pictl persist`.

Runs BlueZ's D-Bus API through dbus_fast (a bleak dependency) on its own asyncio loop.
"""
import asyncio
import json
import re
import socket
import subprocess
import threading
import time

from dbus_fast.aio import MessageBus
from dbus_fast.constants import BusType, PropertyAccess
from dbus_fast.errors import DBusError
from dbus_fast.service import ServiceInterface, dbus_property, method

PAGE_URL = "rpi6.memention.net/steely-wifi.html"
PROV_TIMEOUT = 300
IFACE = "wlan0"
ADAPTER = "/org/bluez/hci0"
APP_PATH = "/net/memention/steely/wifi"
ADV_PATH = APP_PATH + "/adv"
# keep in step with web/steely-wifi.html
SERVICE_UUID = "f5a1c0de-57ee-4e1b-9c5a-1f1a00000000"
NETWORKS_UUID = "f5a1c0de-57ee-4e1b-9c5a-1f1a00000001"
CREDS_UUID = "f5a1c0de-57ee-4e1b-9c5a-1f1a00000002"
STATUS_UUID = "f5a1c0de-57ee-4e1b-9c5a-1f1a00000003"
NETWORK_DIRS = ["/etc/netplan", "/etc/NetworkManager/system-connections"]


# ---------- NetworkManager helpers ----------

def nm_fields(line):
    """Split a line of `nmcli -t` output: ':' separates fields, '\\:' is a literal colon."""
    return [f.replace("\\:", ":").replace("\\\\", "\\") for f in re.split(r"(?<!\\):", line)]


def nmcli(*args, timeout=30):
    try:
        return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def scan_networks(rescan="auto"):
    """[(ssid, signal, security)] strongest first, one entry per SSID, hidden ones left out.
    security is nmcli's text, e.g. "WPA2 WPA3", or "" for an open network."""
    out = nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                "ifname", IFACE, "--rescan", rescan).stdout
    best = {}
    for line in out.splitlines():
        f = nm_fields(line)
        if len(f) == 3 and f[0] and f[1].isdigit():
            ssid, sig, sec = f[0], int(f[1]), "" if f[2] in ("", "--") else f[2]
            if sig > best.get(ssid, (-1, 0))[0]:
                best[ssid] = (sig, sec)
    return sorted(((s, sig, sec) for s, (sig, sec) in best.items()), key=lambda n: -n[1])


_link_cache = (0.0, None)


def wifi_link():
    """(ssid, signal %) of the network wlan0 is on, or None. Cached for 3 s."""
    global _link_cache
    t, link = _link_cache
    if time.time() - t > 3:
        link = None
        out = nmcli("-t", "-f", "ACTIVE,SSID,SIGNAL", "device", "wifi", "list",
                    "ifname", IFACE, "--rescan", "no", timeout=5).stdout
        for line in out.splitlines():
            f = nm_fields(line)
            if len(f) == 3 and f[0] == "yes":
                link = (f[1], int(f[2]) if f[2].isdigit() else 0)
        _link_cache = (time.time(), link)
    return _link_cache[1]


def iface_ip():
    out = subprocess.run(["ip", "-4", "-br", "addr", "show", IFACE],
                         capture_output=True, text=True).stdout.split()
    return out[2].split("/")[0] if len(out) > 2 else ""


def profile_uuids(name):
    out = nmcli("-t", "-f", "UUID,NAME", "connection", "show").stdout
    return {f[0] for f in map(nm_fields, out.splitlines()) if len(f) == 2 and f[1] == name}


def active_uuids():
    out = nmcli("-t", "-f", "UUID,DEVICE", "connection", "show", "--active").stdout
    return {f[0] for f in map(nm_fields, out.splitlines()) if len(f) == 2 and f[1] == IFACE}


def persist_network():
    """Write the network config through to the SD card when the root is a RAM overlay.
    Returns '' on success, else why not."""
    mode = subprocess.run(["pictl", "mode"], capture_output=True, text=True).stdout.split()
    if not mode or mode[0] != "ro":
        return ""  # writable root: NetworkManager has already saved it
    r = subprocess.run(["pictl", "persist", *NETWORK_DIRS], capture_output=True, text=True)
    return "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[-60:] or f"exit {r.returncode}"


# ---------- BlueZ GATT objects ----------

class Characteristic(ServiceInterface):
    def __init__(self, uuid, flags, service, read=None, write=None):
        super().__init__("org.bluez.GattCharacteristic1")
        self._uuid, self._flags, self._service = uuid, flags, service
        self._read, self._write = read, write
        self._value = b""
        self._buf = b""
        self._notifying = False

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self._uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":
        return self._service

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return self._flags

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":
        return self._value

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        offset = options["offset"].value if "offset" in options else 0
        if self._read and offset == 0:  # a long read continues from the same snapshot
            self._snapshot = self._read()
        return getattr(self, "_snapshot", self._value)[offset:]

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        # long writes arrive as several calls with increasing offsets
        offset = options["offset"].value if "offset" in options else 0
        self._buf = self._buf[:offset] + bytes(value)
        self._write(self._buf)

    @method()
    def StartNotify(self):
        self._notifying = True

    @method()
    def StopNotify(self):
        self._notifying = False

    def notify(self, value):
        self._value = value
        if self._notifying:
            self.emit_properties_changed({"Value": value})


class Service(ServiceInterface):
    def __init__(self, uuid):
        super().__init__("org.bluez.GattService1")
        self._uuid = uuid

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self._uuid

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":
        return True


class Advertisement(ServiceInterface):
    def __init__(self, name):
        super().__init__("org.bluez.LEAdvertisement1")
        self._name = name

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> "s":
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def ServiceUUIDs(self) -> "as":
        return [SERVICE_UUID]

    @dbus_property(access=PropertyAccess.READ)
    def LocalName(self) -> "s":
        return self._name

    @dbus_property(access=PropertyAccess.READ)
    def Discoverable(self) -> "b":
        return True

    @method()
    def Release(self):
        pass


# ---------- the provisioning session ----------

class WifiProvisioner:
    """state: off, starting, error (Bluetooth failed), waiting, confirm (credentials in,
    waiting for Enter), connecting, connected, failed, rejected. Read by the UI thread;
    set from the UI thread, the asyncio thread and the join thread."""

    def __init__(self):
        self.state = "off"
        self.ssid = self.psk = self.ip = self.error = self.saved = ""
        self.until = 0.0
        self.networks = []
        self.name = socket.gethostname()
        self._gen = 0  # bumped by each start/stop, so leftover threads notice and quit
        self._bus = self._status = None
        self._lock = asyncio.Lock()
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()

    @property
    def active(self):
        return self.state != "off"

    def left(self):
        return max(0, int(self.until - time.time()))

    # --- called from the UI thread ---

    def start(self):
        if self.active:
            return
        self._gen += 1
        self.ssid = self.psk = self.ip = self.error = self.saved = ""
        self.until = time.time() + PROV_TIMEOUT
        self.state = "starting"
        asyncio.run_coroutine_threadsafe(self._start(self._gen), self._loop)
        threading.Thread(target=self._scan_loop, args=(self._gen,), daemon=True).start()

    def stop(self):
        if self.active:
            print("wifi: provisioning off", flush=True)
            self._gen += 1
            self.state, self.psk = "off", ""
            asyncio.run_coroutine_threadsafe(self._stop(), self._loop)

    def tick(self):
        """Stop when the time is up, unless someone is in the middle of something."""
        if self.state in ("waiting", "connected", "failed", "rejected") and time.time() > self.until:
            print("wifi: provisioning timed out", flush=True)
            self.stop()

    def accept(self):
        if self.state == "confirm":
            self._set("connecting")
            threading.Thread(target=self._join, args=(self.ssid, self.psk, self._gen),
                             daemon=True).start()

    def reject(self):
        if self.state == "confirm":
            print(f"wifi: rejected {self.ssid!r}", flush=True)
            self.psk = ""
            self._set("rejected")

    # --- internals ---

    def _set(self, state, **kw):
        self.state = state
        for k, v in kw.items():
            setattr(self, k, v)
        self.until = time.time() + PROV_TIMEOUT
        self._loop.call_soon_threadsafe(self._notify)

    def _notify(self):
        if self._status and self.active:
            self._status.notify(self.state.encode())

    def _status_json(self):
        return json.dumps({"state": self.state, "ssid": self.ssid, "ip": self.ip,
                           "error": self.error, "saved": self.saved}).encode()

    def _networks_json(self):
        out = []  # as many as fit in one 512-byte attribute value
        for ssid, sig, sec in self.networks:
            entry = [ssid, sig, int(bool(sec))]
            if len(json.dumps(out + [entry]).encode()) > 500:
                break
            out.append(entry)
        return json.dumps(out).encode()

    def _scan_loop(self, gen):
        while gen == self._gen:
            self.networks = scan_networks()
            for _ in range(20):
                if gen != self._gen:
                    return
                time.sleep(1)

    def _on_creds(self, buf):
        if self.state in ("confirm", "connecting"):
            raise DBusError("org.bluez.Error.InProgress", "busy")
        try:
            creds = json.loads(buf.decode())
            ssid, psk = str(creds["ssid"]), str(creds.get("psk", ""))
        except (ValueError, KeyError, TypeError):
            return  # first part of a long write; the rest is on its way
        if not 1 <= len(ssid.encode()) <= 32 or not (psk == "" or 8 <= len(psk) <= 63
                                                     or re.fullmatch(r"[0-9a-fA-F]{64}", psk)):
            self._set("failed", ssid=ssid[:32], error="SSID 1-32 bytes, password 8-63 characters")
            raise DBusError("org.bluez.Error.InvalidValueLength", "bad SSID or password")
        print(f"wifi: got credentials for {ssid!r}, waiting for Enter on the HAT", flush=True)
        self._set("confirm", ssid=ssid, psk=psk, error="", ip="", saved="")

    def _join(self, ssid, psk, gen):
        # The profile is built explicitly: `nmcli device wifi connect ... name X` fails with
        # "key-mgmt: property is missing" when a profile X already exists.
        name = f"ble-{ssid}"
        before = profile_uuids(name)
        sec = dict((s, x) for s, _, x in scan_networks(rescan="yes")).get(ssid, "")
        args = ["connection", "add", "type", "wifi", "ifname", IFACE, "con-name", name,
                "ssid", ssid, "connection.autoconnect", "yes"]
        if psk:  # WPA3-only networks need SAE; wpa-psk covers WPA2 and WPA2/WPA3 mixed
            mgmt = "sae" if "WPA3" in sec and not re.search(r"WPA[12]", sec) else "wpa-psk"
            args += ["wifi-sec.key-mgmt", mgmt, "wifi-sec.psk", psk]
        print(f"wifi: joining {ssid!r} ({sec or 'open'})", flush=True)
        r = nmcli(*args)
        new = re.search(r"\(([0-9a-f-]{36})\)", r.stdout)
        if r.returncode == 0 and new:
            r = nmcli("--wait", "60", "connection", "up", "uuid", new.group(1), timeout=90)
        if r.returncode == 0 and new:
            for uuid in before - active_uuids():  # older copies of this profile
                nmcli("connection", "delete", "uuid", uuid)
            err = persist_network()
            print(f"wifi: joined {ssid!r}; " + (f"NOT saved: {err}" if err else "saved"), flush=True)
            time.sleep(2)  # DHCP
            state, kw = "connected", {"ip": iface_ip(), "saved": "" if not err else f"not saved: {err}"}
        else:
            # nmcli ends with a "Hint: use journalctl ..." line; the reason is the Error: line
            lines = (r.stderr + "\n" + r.stdout).strip().splitlines()
            msg = next((l.removeprefix("Error: ") for l in lines if l.startswith("Error:")),
                       lines[-1] if lines else f"nmcli exit {r.returncode}")
            msg = msg.removeprefix("Connection activation failed: ")
            if psk and new and sec:
                # The scan just saw the network, so a failure here is most likely the
                # password. nmcli's reason for it varies ("base network connection was
                # interrupted", "network could not be found") and doesn't say that.
                msg = f"Probably a wrong password. ({msg})"
            print(f"wifi: joining {ssid!r} failed: {msg}", flush=True)
            for uuid in profile_uuids(name) - before:  # the profile this attempt added
                nmcli("connection", "delete", "uuid", uuid)
            nmcli("device", "connect", IFACE, timeout=60)  # back to a known network
            state, kw = "failed", {"error": msg}
        self.psk = ""
        if gen == self._gen:  # still the same session
            self._set(state, **kw)

    async def _start(self, gen):
        async with self._lock:
            if gen != self._gen:
                return  # stopped before it got going
            try:
                subprocess.run(["bluetoothctl", "power", "on"], capture_output=True, timeout=5)
                self._bus = bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
                svc = APP_PATH + "/service0"
                self._status = Characteristic(STATUS_UUID, ["read", "notify"], svc,
                                              read=self._status_json)
                bus.export(svc, Service(SERVICE_UUID))
                bus.export(svc + "/char0", Characteristic(NETWORKS_UUID, ["read"], svc,
                                                          read=self._networks_json))
                bus.export(svc + "/char1", Characteristic(CREDS_UUID, ["write"], svc,
                                                          write=self._on_creds))
                bus.export(svc + "/char2", self._status)
                bus.export(ADV_PATH, Advertisement(self.name))
                intro = await bus.introspect("org.bluez", ADAPTER)
                adapter = bus.get_proxy_object("org.bluez", ADAPTER, intro)
                await adapter.get_interface("org.bluez.GattManager1").call_register_application(
                    APP_PATH, {})
                await adapter.get_interface(
                    "org.bluez.LEAdvertisingManager1").call_register_advertisement(ADV_PATH, {})
                print(f"wifi: advertising as {self.name!r}", flush=True)
                if gen == self._gen:
                    self._set("waiting")
            except Exception as e:  # adapter off, bluetoothd down, ...
                print(f"wifi: bluetooth: {e!r}", flush=True)
                await self._disconnect()
                if gen == self._gen:
                    self.state, self.error = "error", str(e) or type(e).__name__

    async def _stop(self):
        async with self._lock:
            await self._disconnect()

    async def _disconnect(self):
        # BlueZ drops the app and the advertisement when their D-Bus client goes away
        if self._bus:
            self._bus.disconnect()
            try:
                await asyncio.wait_for(self._bus.wait_for_disconnect(), 3)
            except Exception:
                pass
        self._bus = self._status = None
