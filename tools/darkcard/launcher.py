#!/usr/bin/env python3
"""DarkCard's own full-screen launcher.

Replaces the stock APPLaunch grid with an original 320x170 dark UI. It draws
straight to the ST7789 framebuffer, reads the TCA8418 keypad via evdev, and
can hand the display over to the official cardputer.cc AppStore binary.
"""

from __future__ import annotations

import datetime
import re
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from ui import (  # noqa: E402
    BAR, CYAN, DEBUG_LOG, DIM, GREEN, H, PANEL, RED, WHITE, W,
    Keyboard, Screen, debug, font, menu_index, run,
)

from apps import (  # noqa: E402
    BluetoothRecon, CameraMic, FieldUtilities, GPIOTools, IRToolkit, WifiRecon,
)
import ota  # noqa: E402
import payloads  # noqa: E402

BG = (3, 8, 10)
PANEL2 = (10, 25, 26)
GREEN2 = (30, 160, 32)
AMBER = (255, 190, 80)
PURPLE = (190, 150, 255)
SOFT = (150, 175, 165)

APPS = [
    ("WIFI", "W", GREEN, "wifi", WifiRecon),
    ("BLUETOOTH", "BT", CYAN, "bluetooth", BluetoothRecon),
    ("IR TOOLKIT", "IR", RED, "ir", IRToolkit),
    ("GPIO / CAP", "IO", AMBER, "io", GPIOTools),
    ("FIELD UTILS", "FL", PURPLE, "field", FieldUtilities),
    ("CAM / MIC", "CM", WHITE, "media", CameraMic),
    ("APP STORE", "ST", GREEN, "store", None),
    ("PAYLOADS", "PL", PURPLE, "payloads", None),
    ("SETTINGS", "GE", CYAN, "settings", None),
]
SETTINGS_ITEMS = [
    "WIFI SCAN + CONNECT", "WIFI STATUS", "SYSTEM INFO", "KEYBOARD TEST",
    "OTA UPDATE", "BACK",
]
# Direct tile shortcuts: number row plus letters that do not collide with the
# original Cardputer Zero F/X/Z/C direction-key convention.
SHORTCUTS = {
    "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6, "8": 7,
    "9": 8, "w": 0, "b": 1, "r": 2, "o": 3, "s": 6, "p": 7, "g": 8,
}
STORE_BIN = "/usr/share/APPLaunch/bin/M5CardputerZero-AppStore"


class Launcher:
    def __init__(self) -> None:
        self.screen = Screen()
        self.keys = Keyboard()
        self.selected = 0
        self.frame = 0
        self.status = "initialising"
        self.status_at = 0.0
        self.info_lines: list[str] = []
        self.sym = False
        self.shift = False
        self.fn = False
        # The TCA8418 driver owns one-shot/double-tap-lock/hold semantics: it
        # emits a modifier press when a layer activates and the matching release
        # only when the layer deactivates. Follow those evdev states directly,
        # exactly like APPLaunch's libinput/xkbcommon path does.
        self.last_key = ""
        self.last_key_at = 0.0

    # -- resource handoff -------------------------------------------------
    def release(self) -> None:
        """Give up the framebuffer and keyboard so a child app can own them."""
        try:
            self.keys.close()
        except Exception:
            pass
        try:
            self.screen.close()
        except Exception:
            pass

    def acquire(self) -> None:
        self.screen = Screen()
        self.keys = Keyboard()

    # -- status -----------------------------------------------------------
    def refresh_status(self) -> None:
        ip = run(["ip", "-4", "-brief", "addr"], timeout=4)
        m = re.search(r"\b(10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)\S*", ip)
        ipaddr = m.group(0) if m else "no ip"
        cap = ""
        for p in Path("/sys/class/power_supply").glob("*/capacity"):
            try:
                cap = p.read_text().strip() + "%"
                break
            except OSError:
                pass
        clock = datetime.datetime.now().strftime("%H:%M")
        self.status = f"{clock} {ipaddr} BAT {cap or '--'}"

    # -- low-level drawing ------------------------------------------------
    def base(self, title: str) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, W, BAR), fill=PANEL)
        d.rectangle((0, BAR - 1, W, BAR - 1), fill=GREEN2)
        d.text((6, 2), title, font=font(12, bold=True), fill=GREEN)
        d.rectangle((0, H - 12, W, H), fill=PANEL)
        return img, d

    def footer(self, d: ImageDraw.ImageDraw, text: str) -> None:
        modes = "".join(s for s, on in (
            ("S", self.shift), ("Y", self.sym), ("F", self.fn)) if on)
        if modes:
            text = f"{text} [{modes}]"
        if self.last_key and time.monotonic() - self.last_key_at < 1.5:
            text = f"{text}  KEY:{self.last_key.upper()}"
        d.text((6, H - 11), text[:52], font=font(9), fill=SOFT)

    def note_key(self, key: str) -> None:
        self.last_key = key
        self.last_key_at = time.monotonic()
        debug(f"note_key {key}")

    def reset_modifiers(self) -> None:
        self.sym = self.shift = self.fn = False

    def update_modifier(self, name: str, pressed: bool) -> None:
        """Track the driver's authoritative layer state.

        Do not add a userspace timer here: the kernel FSM delays the release
        event for one-shot modifiers until the next ordinary key is released,
        and omits the second press for double-tap latch. Its evdev events are
        already the complete modifier state machine.
        """
        setattr(self, name, bool(pressed))

    def read_key(self, timeout: float = 0.15) -> str | None:
        """Return the next ordinary key press; handle modifiers/release events."""
        while True:
            event = self.keys.read_event(timeout)
            if event is None:
                return None
            timeout = 0  # drain the rest of this evdev batch without waiting
            name, pressed, code = event
            self.keys.last_code = code
            if name in ("sym", "shift", "fn"):
                self.update_modifier(name, bool(pressed))
                continue
            if not pressed:
                continue
            self.note_key(name)
            return name

    def matrix(self, d: ImageDraw.ImageDraw, x0: int, y0: int,
               x1: int, y1: int) -> None:
        # Crisp 2px dots instead of tiny antialiased glyphs.
        for x in range(x0, x1, 6):
            for y in range(y0, y1, 6):
                if (x // 6 + y // 6 + self.frame // 5) % 7 == 0:
                    d.rectangle((x, y, x + 1, y + 1), fill=(0, 60, 36))

    # -- home screen ------------------------------------------------------
    def hero(self, d: ImageDraw.ImageDraw) -> None:
        d.rectangle((0, BAR, 100, H - 12), fill=PANEL2)
        self.matrix(d, 3, BAR + 3, 97, H - 15)
        d.rectangle((2, BAR + 2, 98, H - 14), outline=DIM)
        d.text((10, BAR + 8), "DARK", font=font(20, bold=True), fill=GREEN)
        d.text((10, BAR + 29), "CARD", font=font(20, bold=True), fill=GREEN)
        d.line((10, BAR + 55, 90, BAR + 55), fill=GREEN2, width=2)
        d.text((10, BAR + 61), "v1.0 // KALI", font=font(10), fill=CYAN)
        d.text((10, BAR + 76), "CARDPUTER ZERO", font=font(9), fill=WHITE)
        d.text((10, BAR + 90), "AUTH USE ONLY", font=font(9), fill=RED)
        pulse = ">" if (self.frame // 4) % 2 else "+"
        d.text((10, H - 32), f"SYS {pulse} READY", font=font(10), fill=GREEN)

    def tiles(self, d: ImageDraw.ImageDraw) -> None:
        # Nine tiles fit as two columns x five shorter rows.
        x0, y0 = 106, BAR + 3
        tw, th, gap = 100, 24, 2
        for i, (label, glyph, color, key, _cls) in enumerate(APPS):
            col, row = i % 2, i // 2
            x = x0 + col * (tw + gap)
            y = y0 + row * (th + gap)
            active = i == self.selected
            if active:
                d.rectangle((x, y, x + tw, y + th), fill=(12, 45, 26))
                d.rectangle((x, y, x + tw, y + th), outline=GREEN, width=2)
            else:
                d.rectangle((x, y, x + tw, y + th), fill=PANEL2, outline=DIM)

            d.rectangle((x + 4, y + 3, x + 22, y + 21), outline=color)
            gf = font(11, bold=True)
            box = d.textbbox((0, 0), glyph, font=gf)
            gx = x + 13 - (box[2] - box[0]) // 2
            gy = y + 3 + (18 - (box[3] - box[1])) // 2 - 1
            d.text((gx, gy), glyph, font=gf, fill=color)
            d.text((x + 27, y + 3), label, font=font(9, bold=active),
                   fill=GREEN if active else WHITE)
            hint = "PRESS OK" if active else f"KEY {i + 1}"
            d.text((x + 27, y + 14), hint, font=font(8),
                   fill=CYAN if active else SOFT)

    def draw_home(self) -> Image.Image:
        img, d = self.base("DARKCARD")
        self.hero(d)
        self.tiles(d)
        sbox = d.textbbox((0, 0), self.status, font=font(9))
        d.text((W - 6 - (sbox[2] - sbox[0]), 3), self.status,
               font=font(9), fill=CYAN)
        self.footer(d, "FXZC/JKHL MOVE   OK OPEN   ESC BACK")
        return img

    # -- generic screens --------------------------------------------------
    def draw_lines(self, title: str, lines: list[str], footer: str) -> Image.Image:
        img, d = self.base(title)
        for i, line in enumerate(lines[:8]):
            d.text((8, BAR + 7 + i * 15), line[:42], font=font(10),
                   fill=GREEN if i == 0 else WHITE)
        self.footer(d, footer)
        return img

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.screen.show(self.draw_lines("DARKCARD", lines, "OK/ESC: continue"))
            if self.read_key(0.1) in ("ok", "esc", "bs"):
                break
            self.frame += 1

    # -- system info ------------------------------------------------------
    def show_system_info(self) -> None:
        memory = run(["free", "-h"], timeout=4).splitlines()
        memory = memory[1][:38] if len(memory) > 1 else "unavailable"
        lines = [
            "DARKCARD 1.0.0",
            f"kernel : {run(['uname','-r'], timeout=4)}",
            f"uptime : {run(['uptime','-p'], timeout=4)}",
            f"ip     : {run(['ip','-4','-brief','addr'], timeout=4)[:38]}",
            f"mem    : {memory}",
            "tools  : 6 original + store",
            f"fb     : {getattr(self.screen, 'path', '/dev/fb_lcd')}",
            f"kbd    : {getattr(self.keys, 'path', 'unknown')}",
        ]
        self.message(lines, seconds=30)

    # -- OTA update --------------------------------------------------------
    def show_ota(self) -> None:
        """Check GitHub for firmware and payload updates, then install them."""
        self.message(["CHECKING OTA...", "github/sinXne0/darkcard-firmware"],
                     seconds=1)
        try:
            manifest = ota.fetch_manifest()
            current = ota.current_version()
            available = manifest["version"]
            firmware_update = ota.is_newer(available, current)
            notes = manifest.get("notes", "")
        except Exception as exc:
            self.message(["OTA CHECK FAILED", str(exc)[:38]], seconds=6)
            return

        try:
            index = payloads.fetch_index()
            payload_updates = [e for e in index.get("payloads", [])
                               if payloads.needs_update(e)]
        except Exception:
            index, payload_updates = None, []

        pending = firmware_update or bool(payload_updates)
        while True:
            lines = [
                f"firmware: {current} -> {available}",
                notes[:38] if notes else "package update",
                f"payloads: {len(payload_updates)} update(s)",
                "OK UPDATE" if pending else "UP TO DATE",
            ]
            self.screen.show(self.draw_lines(
                "OTA UPDATE", lines, "OK UPDATE   ESC BACK" if pending
                else "ESC BACK"))
            k = self.read_key(0.15)
            if k in ("esc", "bs", "z"):
                return
            if pending and k in ("ok", "c", "l"):
                installed = None
                if firmware_update:
                    self.message(["UPDATING FIRMWARE...", "do not power off"],
                                 seconds=1)
                    try:
                        installed = ota.update(manifest)
                    except Exception as exc:
                        self.message(["OTA FAILED", str(exc)[:38]], seconds=7)
                        return
                changed: list[str] = []
                if payload_updates:
                    self.message(["UPDATING PAYLOADS...",
                                  f"{len(payload_updates)} item(s)"], seconds=1)
                    changed = payloads.sync(index)
                if installed:
                    self.screen.show(self.draw_lines(
                        "OTA COMPLETE",
                        [f"installed {installed}", f"payloads {len(changed)}"],
                        "restarting..."))
                    time.sleep(2)
                    # darkcard-ui.service has Restart=always; exiting applies
                    # the new package without killing the updater mid-install.
                    raise SystemExit(0)
                self.message(["PAYLOADS UPDATED", ", ".join(changed)[:38] or "none"],
                             seconds=3)
                return

    # -- community payloads -------------------------------------------------
    def show_payloads(self) -> None:
        """Browse and run PR-contributed payloads from GitHub."""
        try:
            index = payloads.fetch_index()
            entries = index.get("payloads", [])
        except Exception:
            entries = []
        sel = 0

        while True:
            lines = ["COMMUNITY PAYLOADS"]
            if entries:
                for i, entry in enumerate(entries[:5]):
                    pid = entry["id"]
                    version = payloads.installed_version(pid)
                    if payloads.needs_update(entry):
                        state = "UPDATE"
                    elif version:
                        state = "READY"
                    else:
                        state = "GET"
                    lines.append(f"{i + 1} {entry['name'][:19]:19} {state}")
            else:
                lines.append("none published / offline")
            self.screen.show(self.draw_lines(
                "PAYLOADS", lines,
                "FX MOVE  OK INSTALL  R RUN  ESC BACK"))

            k = self.read_key(0.15)
            if k in ("esc", "bs", "z"):
                return
            if entries:
                idx = menu_index(k, len(entries), sel)
                if idx is not None:
                    sel = idx
                elif k in ("ok", "c", "l"):
                    entry = entries[sel]
                    self.message(["INSTALLING...", entry["name"][:38]], seconds=1)
                    try:
                        payloads.install(entry)
                        self.message(["INSTALLED", entry["name"][:38]], seconds=2)
                    except Exception as exc:
                        self.message(["FAILED", str(exc)[:38]], seconds=5)
                elif k == "r":
                    entry = entries[sel]
                    try:
                        module = payloads.load_module(entry["id"])
                        module.run(payloads.PayloadAPI(self))
                    except Exception as exc:
                        self.message(["PAYLOAD ERROR", str(exc)[:38]], seconds=5)

    # -- keyboard test -----------------------------------------------------
    def keyboard_test(self) -> None:
        """Live echo of every key, including Sym/Fn/Shift layers."""
        text = ""
        cursor = "_" if (self.frame // 3) % 2 else " "
        while True:
            modes = " ".join(name for name, on in (
                ("SHIFT", self.shift), ("SYM", self.sym), ("FN", self.fn)) if on)
            lines = [
                "TYPE ANY KEY",
                text[:38] + cursor,
                f"MODE: {modes or 'base'}",
                f"LAST: {self.last_key or '--'} CODE: {getattr(self.keys, 'last_code', 0):#04x}",
                "OK SPACE  BS DEL  ESC EXIT",
            ]
            self.screen.show(self.draw_lines("KEYBOARD TEST", lines,
                                             "SYM=symbols  FN=arrows  SHIFT=caps"))
            ch = self.read_char()
            if ch == "\x1b":
                return
            if ch == "\n":
                text += " "
            elif ch == "\b":
                text = text[:-1]
            elif ch and ch != "\t" and len(text) < 70:
                text += ch
            self.frame += 1

    # -- settings ---------------------------------------------------------
    def draw_settings(self) -> Image.Image:
        img, d = self.base("SETTINGS")
        for i, item in enumerate(SETTINGS_ITEMS):
            y = BAR + 10 + i * 17
            if i == self.setting_sel:
                d.rectangle((5, y - 2, W - 5, y + 14), fill=(12, 45, 26))
                d.rectangle((5, y - 2, W - 5, y + 14), outline=GREEN)
            d.text((12, y), item, font=font(10, bold=i == self.setting_sel),
                   fill=GREEN if i == self.setting_sel else WHITE)
        self.footer(d, "FX/JK MOVE   OK SELECT   ESC/Z BACK")
        return img

    def show_settings(self) -> None:
        self.setting_sel = 0
        while True:
            self.screen.show(self.draw_settings())
            k = self.read_key(0.15)
            if k:
                self.note_key(k)
            idx = menu_index(k, len(SETTINGS_ITEMS), self.setting_sel)
            if idx is not None:
                self.setting_sel = idx
            elif k in ("esc", "bs", "z", "h"):
                return
            elif k in ("ok", "c", "l"):
                choice = self.setting_sel
                if choice == 0:
                    self.wifi_scan_connect()
                elif choice == 1:
                    self.wifi_status()
                elif choice == 2:
                    self.show_system_info()
                elif choice == 3:
                    self.keyboard_test()
                elif choice == 4:
                    self.show_ota()
                else:
                    return
            self.frame += 1

    def read_char(self) -> str | None:
        """Turn a driver-provided key name into a character.

        The TCA8418 driver already switches layers: Sym emits keymap1 codes
        (mapped to the blue printed symbols) and Fn emits keymap2 codes (F-keys
        and navigation). Shift is applied here because the driver leaves the
        base keymap selected for it.
        """
        k = self.read_key(0.12)
        if k is None:
            return None
        if k in ("ctrl", "alt"):
            return None
        if k == "ok":
            return "\n"
        if k == "bs":
            return "\b"
        if k == "esc":
            return "\x1b"
        if k == "tab":
            return "\t"
        if k == "space":
            return " "
        if len(k) == 1:
            # The driver holds KEY_LEFTSHIFT active for one-shot, hold and
            # double-tap latch, so its evdev press/release is the only state
            # needed here.
            return k.upper() if self.shift else k
        return None

    def text_entry(self, prompt: str, mask: bool = False) -> str | None:
        self.reset_modifiers()
        value = ""
        while True:
            shown = ("*" * len(value)) if mask else value
            cursor = "_" if (self.frame // 3) % 2 else " "
            self.screen.show(self.draw_lines(
                "INPUT", [prompt, shown + cursor], "OK SAVE   ESC CANCEL"))
            ch = self.read_char()
            if ch == "\n":
                return value
            if ch == "\x1b":
                return None
            if ch == "\b":
                value = value[:-1]
            elif ch and len(value) < 64:
                value += ch
            self.frame += 1

    def wifi_scan(self) -> list[tuple[str, str, str]]:
        raw = run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY",
                   "dev", "wifi", "list", "--rescan", "yes"], timeout=30)
        found: dict[str, tuple[str, str, str]] = {}
        for line in raw.splitlines():
            parts = line.split(":", 2)
            if len(parts) < 3 or not parts[0]:
                continue
            ssid, signal, security = parts[0], parts[1], parts[2]
            try:
                strength = int(signal)
            except ValueError:
                strength = 0
            if ssid not in found or strength > int(found[ssid][1] or 0):
                found[ssid] = (ssid, signal, security)
        return sorted(found.values(), key=lambda n: -int(n[1] or 0))[:8]

    def draw_networks(self, nets: list[tuple[str, str, str]], sel: int) -> Image.Image:
        img, d = self.base("WIFI SCAN")
        if not nets:
            d.text((8, BAR + 20), "No networks found", font=font(11), fill=WHITE)
        for i, (ssid, signal, security) in enumerate(nets):
            y = BAR + 5 + i * 15
            if i == sel:
                d.rectangle((4, y - 2, W - 4, y + 13), fill=(12, 45, 26))
            d.text((8, y), ssid[:18], font=font(10, bold=i == sel),
                   fill=GREEN if i == sel else WHITE)
            d.text((190, y), f"{signal:>3}%", font=font(10), fill=CYAN)
            d.text((228, y), ("SEC" if security and security != "--" else "OPEN"),
                   font=font(9), fill=AMBER if security and security != "--" else SOFT)
        self.footer(d, "FX/JK SELECT   OK CONNECT   ESC/Z BACK")
        return img

    def wifi_scan_connect(self) -> None:
        self.message(["SCANNING WIFI...", "please wait"], seconds=1)
        nets = self.wifi_scan()
        if not nets:
            self.message(["NO NETWORKS FOUND", "try again later"], seconds=3)
            return
        sel = 0
        while True:
            self.screen.show(self.draw_networks(nets, sel))
            k = self.read_key(0.15)
            if k:
                self.note_key(k)
            idx = menu_index(k, len(nets), sel)
            if idx is not None:
                sel = idx
            elif k in ("esc", "bs", "z", "h"):
                return
            elif k in ("ok", "c", "l"):
                ssid, _signal, security = nets[sel]
                secured = bool(security) and security != "--"
                result = ""
                if secured:
                    password = self.text_entry(f"PASS: {ssid[:16]}", mask=True)
                    if password is None:
                        continue
                    result = run(["nmcli", "dev", "wifi", "connect", ssid,
                                  "password", password], timeout=30)
                else:
                    result = run(["nmcli", "dev", "wifi", "connect", ssid],
                                 timeout=30)
                self.message([f"CONNECT {ssid[:22]}", result[:80] or "done"],
                             seconds=4)
                return
            self.frame += 1

    def wifi_status(self) -> None:
        scans = run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL",
                     "dev", "wifi", "list"], timeout=10)
        ip = run(["ip", "-4", "-brief", "addr"], timeout=4)
        lines = ["WIFI STATUS"]
        for line in scans.splitlines()[:3]:
            lines.append(line[:38])
        lines.append(f"ip: {ip[:38]}")
        self.message(lines, seconds=15)

    # -- navigation / actions --------------------------------------------
    def shortcut(self, key: str) -> int | None:
        """Return a tile index for number/letter shortcuts."""
        return SHORTCUTS.get(key)

    def navigate(self, key: str) -> int | None:
        """Move within the 2-column tile grid (vi keys + arrows)."""
        count = len(APPS)
        if key in ("up", "k", "i", "f", "pgup"):
            return (self.selected - 2) % count
        if key in ("down", "j", "m", "x", "pgdn"):
            return (self.selected + 2) % count
        if key in ("left", "h", "z", "right", "l", "c"):
            target = (self.selected // 2) * 2 + (1 - self.selected % 2)
            return target % count
        return None

    def launch(self, index: int) -> None:
        _label, _glyph, _color, key, cls = APPS[index]
        if key == "settings":
            self.show_settings()
            return
        if key == "payloads":
            self.show_payloads()
            return
        self.release()
        try:
            if cls is not None:
                try:
                    cls().run()
                except Exception:
                    pass
            elif key == "store":
                try:
                    subprocess.run([STORE_BIN], cwd="/usr/share/APPLaunch",
                                   timeout=3600)
                except Exception:
                    pass
        finally:
            self.acquire()

    def run(self) -> None:
        try:
            while True:
                now = time.monotonic()
                if now - self.status_at > 8:
                    self.refresh_status()
                    self.status_at = now
                self.screen.show(self.draw_home())
                k = self.read_key(0.15)
                if k:
                    self.note_key(k)
                    idx = self.shortcut(k)
                    if idx is not None:
                        self.selected = idx
                        self.launch(idx)
                        continue
                    idx = self.navigate(k)
                    if idx is not None:
                        self.selected = idx
                    elif k == "ok":
                        self.launch(self.selected)
                    elif k in ("esc", "bs"):
                        self.selected = 0
                self.frame += 1
        finally:
            try:
                self.keys.close()
            except Exception:
                pass
            try:
                self.screen.clear()
                self.screen.close()
            except Exception:
                pass


def main() -> int:
    try:
        Path(DEBUG_LOG).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        ui = Launcher()
        debug(f"start fb={ui.screen.path} keyboard={ui.keys.path} "
              f"paths={ui.keys.paths}")
        ui.run()
    except Exception:
        import traceback
        debug("ERROR " + traceback.format_exc().replace("\n", " | "))
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
