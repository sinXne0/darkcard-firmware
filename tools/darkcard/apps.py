"""Original DarkCard tools. No code from RaspyJack or any other firmware."""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import time
from pathlib import Path

from PIL import Image

from ui import (
    BAR, CYAN, DIM, GREEN, H, PANEL_HI, RED, WHITE, W,
    App, base_frame, font, menu_index, run, text_block,
)

HOME = Path(os.environ.get("HOME", "/home/kali"))
DATA = HOME / ".local/share/darkcard"
PICS = HOME / "Pictures/darkcard"
DATA.mkdir(parents=True, exist_ok=True)
PICS.mkdir(parents=True, exist_ok=True)


def rows(d, items: list[str], selected: int, start: int = BAR + 6,
         end: int = H - 6, size: int = 9) -> None:
    step = size + 4
    visible = max(1, (end - start) // step)
    base = max(0, min(selected - visible + 1, len(items) - visible))
    for i, item in enumerate(items[base:base + visible], start=base):
        y = start + (i - base) * step
        if i == selected:
            d.rectangle((2, y - 1, W - 3, y + size + 1), fill=PANEL_HI)
            d.text((6, y), item, font=font(size, bold=True), fill=GREEN)
        else:
            d.text((6, y), item, font=font(size), fill=WHITE)


# ── Wi-Fi recon ───────────────────────────────────────────────────────────────
class WifiRecon(App):
    title = "DARKCARD // WIFI"
    subtitle = "passive"

    def __init__(self, screen=None, keys=None):
        super().__init__(screen, keys)
        self.networks: list[tuple[str, str, str, str, str]] | None = None
        self.selected = 0
        self.detail = False
        self.status = "scanning ..."

    def rescan(self):
        self.status = "scanning ..."
        out = run(["iw", "dev"], timeout=5)
        ifaces = re.findall(r"Interface\s+(\S+)", out)
        if not ifaces:
            self.networks = []
            self.status = "no Wi-Fi interface (USB adapter?)"
            return
        iface = ifaces[0]
        scan = run(["iw", "dev", iface, "scan"], timeout=18)
        found = []
        cur: dict = {}
        for line in scan.splitlines() + ["BSS END"]:
            line = line.strip()
            if line.startswith("BSS "):
                if cur.get("ssid"):
                    found.append((cur.get("ssid", ""), cur.get("bssid", ""),
                                  cur.get("sig", "?"), cur.get("chan", "?"),
                                  cur.get("sec", "open")))
                cur = {"bssid": line.split()[1].rstrip("(")}
            elif line.startswith("SSID:"):
                cur["ssid"] = line[5:].strip()
            elif line.startswith("signal:"):
                cur["sig"] = line.split()[1]
            elif line.startswith("freq:"):
                freq = int(line.split()[1])
                cur["chan"] = str((freq - 2407) // 5 if freq < 5000 else (freq - 5000) // 5)
            elif "RSN:" in line or "WPA:" in line:
                cur["sec"] = "WPA2" if "RSN:" in line else "WPA"
        self.networks = found
        self.status = f"{len(found)} networks  [{iface}]"

    def tick(self):
        if self.networks is None:
            self.rescan()

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        d.text((6, H - 13), self.status, font=font(8), fill=CYAN)
        if self.networks is None:
            d.text((8, BAR + 20), "scanning ...", font=font(10), fill=WHITE)
            return img
        if self.detail and self.networks:
            ssid, bssid, sig, chan, sec = self.networks[self.selected]
            text_block(d, f"SSID : {ssid}\nBSSID: {bssid}\nSIGNAL: {sig} dBm\nCHAN : {chan}\nAUTH : {sec}\n\nup/down: move\nok/esc: back\nr: rescan",
                       8, BAR + 10, W - 16, size=9)
            return img
        if not self.networks:
            d.text((8, BAR + 20), "no networks found", font=font(10), fill=WHITE)
            return img
        rows(d, [f"{n[0][:22]:22} {n[2]:>6} ch{n[3]:<3} {n[4]}" for n in self.networks],
             self.selected, end=H - 18, size=8)
        return img

    def on_key(self, key):
        if key == "r":
            self.rescan()
        elif key == "ok":
            if self.networks:
                self.detail = True
        elif key in ("esc", "bs"):
            if self.detail:
                self.detail = False
                return True
            return False
        elif self.networks:
            idx = menu_index(key, len(self.networks), self.selected)
            if idx is not None:
                self.selected = idx
        return True


# ── Bluetooth recon ───────────────────────────────────────────────────────────
class BluetoothRecon(App):
    title = "DARKCARD // BLUETOOTH"
    subtitle = "LE scan"

    def __init__(self, screen=None, keys=None):
        super().__init__(screen, keys)
        self.devices: list[tuple[str, str]] | None = None
        self.selected = 0
        self.detail = False
        self.status = "scanning ..."

    def rescan(self):
        run(["bluetoothctl", "power", "on"], timeout=6)
        out = run(["timeout", "14", "bluetoothctl", "scan", "le"], timeout=18)
        found = {}
        for mac, name in re.findall(r"Device\s+([0-9A-Fa-f:]{17})\s*(.*)", out):
            found[mac] = name.strip() or "(unknown)"
        self.devices = sorted(found.items())
        self.status = f"{len(self.devices)} devices"

    def tick(self):
        if self.devices is None:
            self.rescan()

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        d.text((6, H - 13), self.status, font=font(8), fill=CYAN)
        if self.detail and self.devices:
            mac, name = self.devices[self.selected]
            info = run(["timeout", "6", "bluetoothctl", "info", mac], timeout=8)
            text_block(d, f"{name}\n{mac}\n\n{info[:400]}", 8, BAR + 8, W - 16, size=8)
            return img
        if not self.devices:
            d.text((8, BAR + 20), "scanning / no devices", font=font(10), fill=WHITE)
            return img
        rows(d, [f"{name[:26]:26} {mac}" for name, mac in self.devices],
             self.selected, end=H - 18, size=8)
        return img

    def on_key(self, key):
        if key == "r":
            self.rescan()
        elif key == "ok":
            if self.devices:
                self.detail = True
        elif key in ("esc", "bs"):
            if self.detail:
                self.detail = False
                return True
            return False
        elif self.devices:
            idx = menu_index(key, len(self.devices), self.selected)
            if idx is not None:
                self.selected = idx
        return True


# ── IR toolkit ────────────────────────────────────────────────────────────────
class IRToolkit(App):
    title = "DARKCARD // IR"
    subtitle = "tx/rx"
    ITEMS = ["Capture 5s", "Replay last", "Saved signals", "Clear saved"]

    def __init__(self, screen=None, keys=None):
        super().__init__(screen, keys)
        self.selected = 0
        self.status = self.find_devices()
        self.store = DATA / "ir.json"
        self.signals = json.loads(self.store.read_text()) if self.store.exists() else {}

    def find_devices(self) -> str:
        devs = sorted(str(p) for p in Path("/dev").glob("lirc*"))
        self.rx = devs[0] if devs else None
        self.tx = devs[1] if len(devs) > 1 else devs[0] if devs else None
        return f"rx:{self.rx or '-'} tx:{self.tx or '-'}"

    def capture(self):
        if not self.rx:
            self.status = "no LIRC device"
            return
        proc = subprocess.Popen(["timeout", "5", "mode2", "-d", self.rx],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            out, _ = proc.communicate(timeout=7)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        values = [int(x) for x in re.findall(r"^\s*(?:pulse|space)\s+(\d+)", out, re.M)]
        if values:
            name = f"sig{len(self.signals) + 1}"
            self.signals[name] = values[:512]
            self.store.write_text(json.dumps(self.signals))
            self.status = f"saved {name} ({len(values)} pulses)"
        else:
            self.status = f"nothing captured: {out[:40]}"

    def replay(self, values=None):
        values = values or (next(iter(self.signals.values())) if self.signals else [])
        if not values or not self.tx:
            self.status = "nothing to send / no TX"
            return
        try:
            fd = os.open(self.tx, os.O_WRONLY)
            os.write(fd, b"".join(struct.pack("<i", v) for v in values))
            os.close(fd)
            self.status = f"sent {len(values)} pulses"
        except OSError as exc:
            self.status = f"TX failed: {exc}"

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        rows(d, self.ITEMS, self.selected, start=BAR + 10, end=H - 28)
        d.text((6, H - 22), self.status, font=font(8), fill=CYAN)
        d.text((6, H - 12), f"saved: {len(self.signals)}", font=font(8), fill=DIM)
        return img

    def on_key(self, key):
        if key in ("esc", "bs"):
            return False
        idx = menu_index(key, len(self.ITEMS), self.selected)
        if idx is not None:
            self.selected = idx
        if key == "ok":
            if self.selected == 0:
                self.capture()
            elif self.selected == 1:
                self.replay()
            elif self.selected == 2:
                self.status = ", ".join(self.signals) or "none"
            elif self.selected == 3:
                self.signals.clear()
                self.store.unlink(missing_ok=True)
                self.status = "cleared"
        return True


# ── GPIO / Grove / Cap ────────────────────────────────────────────────────────
class GPIOTools(App):
    title = "DARKCARD // I/O"
    subtitle = "bus scan"
    TABS = ["I2C", "GPIO", "DEV", "CAP"]

    def __init__(self, screen=None, keys=None):
        super().__init__(screen, keys)
        self.tab = 0
        self.scroll = 0
        self.out = ""
        self.refresh()

    def refresh(self):
        if self.tab == 0:
            self.out = run(["i2cdetect", "-y", "1"], timeout=8) or "i2c bus unavailable"
        elif self.tab == 1:
            self.out = run(["gpioinfo"], timeout=8)
            if not self.out:
                self.out = "\n".join(str(p) for p in sorted(Path("/sys/class/gpio").glob("gpio*"))[:20])
        elif self.tab == 2:
            devs = list(Path("/dev").glob("spidev*")) + list(Path("/dev").glob("tty*"))
            self.out = "\n".join(str(p) for p in devs[:40])
        else:
            self.out = run(["pinctrl", "get", "12"], timeout=5) + "\n" + \
                       run(["pinctrl", "get", "13"], timeout=5)
        self.scroll = 0

    def lines(self):
        return self.out.splitlines() or [""]

    def draw(self):
        img, d = base_frame(self.title, " ".join(self.TABS))
        for i, t in enumerate(self.TABS):
            d.text((6 + i * 58, BAR + 3), t, font=font(8, bold=i == self.tab),
                   fill=GREEN if i == self.tab else DIM)
        lines = self.lines()[self.scroll:self.scroll + 8]
        text_block(d, "\n".join(lines), 6, BAR + 20, W - 12, size=8, leading=1)
        d.text((6, H - 11), f"r: refresh  lines: {len(self.lines())}", font=font(7), fill=CYAN)
        return img

    def on_key(self, key):
        if key in ("esc", "bs"):
            return False
        if key in ("left", "h", "pgup"):
            self.tab = (self.tab - 1) % len(self.TABS)
            self.refresh()
        elif key in ("right", "l", "pgdn"):
            self.tab = (self.tab + 1) % len(self.TABS)
            self.refresh()
        elif key in ("up", "down"):
            self.scroll = max(0, self.scroll + (-1 if key == "up" else 1))
        elif key == "r":
            self.refresh()
        return True


# ── Field utilities ───────────────────────────────────────────────────────────
class FieldUtilities(App):
    title = "DARKCARD // FIELD"
    subtitle = "utils"
    ITEMS = ["Network", "Files", "Notes", "Screenshot"]

    def __init__(self, screen=None, keys=None):
        super().__init__(screen, keys)
        self.selected = 0
        self.mode = "menu"
        self.scroll = 0
        self.note = (DATA / "notes.txt")
        self.buffer = self.note.read_text() if self.note.exists() else ""
        self.path = HOME

    def network_text(self):
        return "\n".join([
            run(["ip", "-brief", "addr"], timeout=5),
            run(["ip", "route"], timeout=5),
            run(["iw", "dev"], timeout=5),
        ])

    def listing(self):
        try:
            items = sorted(p.name for p in self.path.iterdir())
        except OSError:
            items = []
        return items

    def screenshot(self):
        fb = os.environ.get("DARKCARD_FB", "/dev/fb0")
        raw = Path(fb).read_bytes()[:W * H * 2]
        img = Image.frombytes("RGB", (W, H), self._to_rgb(raw))
        out = PICS / f"shot-{int(time.time())}.png"
        img.save(out)
        return str(out)

    @staticmethod
    def _to_rgb(raw: bytes) -> bytes:
        out = bytearray()
        for i in range(0, len(raw) - 1, 2):
            v = struct.unpack_from("<H", raw, i)[0]
            out += bytes(((v >> 11) * 255 // 31, ((v >> 5) & 63) * 255 // 63, (v & 31) * 255 // 31))
        return bytes(out)

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        if self.mode == "menu":
            rows(d, self.ITEMS, self.selected, start=BAR + 16, end=H - 10)
        elif self.mode == "network":
            text_block(d, self.network_text()[self.scroll * 60:][:700], 6, BAR + 8, W - 12, size=8, leading=1)
            d.text((6, H - 11), "up/down scroll  esc back", font=font(7), fill=CYAN)
        elif self.mode == "files":
            rows(d, self.listing(), self.selected, end=H - 10, size=9)
            d.text((6, H - 11), str(self.path)[:44], font=font(7), fill=CYAN)
        elif self.mode == "notes":
            text_block(d, self.buffer[-260:], 6, BAR + 8, W - 12, size=8, leading=1)
            d.text((6, H - 11), "type  ok:newline  bs  esc:save", font=font(7), fill=CYAN)
        return img

    def on_key(self, key):
        if self.mode == "menu":
            if key in ("esc", "bs"):
                return False
            idx = menu_index(key, len(self.ITEMS), self.selected)
            if idx is not None:
                self.selected = idx
            if key == "ok":
                choice = self.ITEMS[self.selected].lower()
                if choice == "screenshot":
                    self.status_note = self.screenshot()
                else:
                    self.mode = choice
                    self.scroll = 0
                    self.selected = 0
            return True

        if key in ("esc", "bs"):
            if self.mode == "notes":
                self.note.write_text(self.buffer)
            self.mode = "menu"
            self.selected = 0
            return True
        if self.mode == "network":
            if key in ("up", "down"):
                self.scroll = max(0, self.scroll + (-1 if key == "up" else 1))
        elif self.mode == "files":
            items = self.listing()
            idx = menu_index(key, len(items), self.selected)
            if idx is not None:
                self.selected = idx
            if key == "ok" and items:
                target = self.path / items[self.selected]
                if target.is_dir():
                    self.path = target
                    self.selected = 0
        elif self.mode == "notes":
            if key == "ok":
                self.buffer += "\n"
            elif key == "bs":
                self.buffer = self.buffer[:-1]
            elif len(key) == 1:
                self.buffer += key
        elif self.mode == "screenshot":
            self.status_note = self.screenshot()
            self.mode = "menu"
        return True


# ── Camera / microphone ───────────────────────────────────────────────────────
class CameraMic(App):
    title = "DARKCARD // MEDIA"
    subtitle = "capture"
    ITEMS = ["Photo", "Audio 5s", "Gallery", "Status"]

    def __init__(self, screen=None, keys=None):
        super().__init__(screen, keys)
        self.selected = 0
        self.status = "ready"

    def photo(self):
        out = PICS / f"img-{int(time.time())}.jpg"
        attempts = [
            ["libcamera-still", "-o", str(out), "--timeout", "1200"],
            ["rpicam-still", "-o", str(out), "--timeout", "1200"],
            ["ffmpeg", "-y", "-f", "v4l2", "-i", "/dev/video0", "-frames:v", "1", str(out)],
        ]
        for cmd in attempts:
            result = run(cmd, timeout=20)
            if out.exists():
                self.status = f"saved {out.name}"
                return
        self.status = f"no camera backend: {result[:40]}"

    def audio(self):
        out = PICS / f"audio-{int(time.time())}.wav"
        result = run(["timeout", "9", "arecord", "-d", "5", "-f", "cd", str(out)], timeout=12)
        self.status = f"saved {out.name}" if out.exists() else f"audio: {result[:40]}"

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        rows(d, self.ITEMS, self.selected, start=BAR + 10, end=H - 30)
        d.text((6, H - 22), self.status[:48], font=font(8), fill=CYAN)
        files = sorted(p.name for p in PICS.iterdir())[:2]
        d.text((6, H - 11), "files: " + ", ".join(files)[:44], font=font(7), fill=DIM)
        return img

    def on_key(self, key):
        if key in ("esc", "bs"):
            return False
        idx = menu_index(key, len(self.ITEMS), self.selected)
        if idx is not None:
            self.selected = idx
        if key == "ok":
            if self.selected == 0:
                self.photo()
            elif self.selected == 1:
                self.audio()
            elif self.selected == 2:
                self.status = f"{len(list(PICS.iterdir()))} files in ~/Pictures/darkcard"
            else:
                self.status = f"fb={os.environ.get('DARKCARD_FB', '/dev/fb0')}"
        return True


TOOLS = {
    "wifi": WifiRecon,
    "bluetooth": BluetoothRecon,
    "ir": IRToolkit,
    "io": GPIOTools,
    "field": FieldUtilities,
    "media": CameraMic,
}
