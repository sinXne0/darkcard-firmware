#!/usr/bin/env python3
"""DarkCard's own full-screen launcher.

Replaces the stock APPLaunch grid with an original 320x170 dark UI. It draws
straight to the ST7789 framebuffer, reads the TCA8418 keypad via evdev, and
can hand the display over to the official cardputer.cc AppStore binary.
"""

from __future__ import annotations

import datetime
import math
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from ui import (  # noqa: E402
    AMBER, BAR, CYAN, DEBUG_LOG, DIM, GREEN, H, PANEL, PANEL_HI, PURPLE,
    RED, SELECT, WHITE, W, Keyboard, Screen, debug, font, menu_index, run,
)

from apps import (  # noqa: E402
    BluetoothRecon, CameraMic, EthernetTools, FieldUtilities, GPIOTools,
    IRToolkit, WifiRecon, WifiTools,
)
import onboarding  # noqa: E402
import ota  # noqa: E402
import payloads  # noqa: E402
import sound as soundfx  # noqa: E402
import storeapps  # noqa: E402
import visual  # noqa: E402

BG = (10, 11, 10)
PANEL2 = PANEL_HI
GREEN2 = DIM
SOFT = (150, 153, 142)
READY_FLAG = Path("/tmp/.darkcard-ui-starting")
STATUS_INTERVAL = 8.0

APPS = [
    # The WIFI tile is a recon/attack section, not an instant scan. Opening it
    # shows an explicit menu; scanning only happens when the user asks for it.
    ("WIFI", "W", GREEN, "wifi", WifiTools),
    ("BLUETOOTH", "BT", CYAN, "bluetooth", BluetoothRecon),
    ("IR TOOLKIT", "IR", RED, "ir", IRToolkit),
    ("GPIO / CAP", "IO", AMBER, "io", GPIOTools),
    ("FIELD UTILS", "FL", PURPLE, "field", FieldUtilities),
    ("CAM / MIC", "CM", WHITE, "media", CameraMic),
    ("TERMINAL", ">_", GREEN, "terminal", None),
    ("APP STORE", "ST", GREEN, "store", None),
    ("APPS", "AP", AMBER, "apps", None),
    ("PAYLOADS", "PL", PURPLE, "payloads", None),
    ("UPDATE", "UP", CYAN, "update", None),
    ("SETTINGS", "GE", SOFT, "settings", None),
    ("ETHERNET", "ET", AMBER, "ethernet", EthernetTools),
    ("CASE FILE", "CF", RED, "case", None),
]
CASE_ITEMS = [
    "START CASE", "STOP CASE", "STATUS", "ADD SCOPE", "NOTE",
    "IMPORT FILE", "JOBS", "REPORT MD", "REPORT HTML", "REPORT PDF",
    "BUNDLE", "DIAGNOSTICS", "PLAYBOOKS", "BACK",
]
SETTINGS_ITEMS = [
    "WIFI SCAN + CONNECT", "WIFI STATUS", "WIFI TOOLS", "SYSTEM INFO",
    "KEYBOARD TEST", "OTA UPDATE", "VIRTUAL WEB UI", "SOUND", "RUN SETUP",
    "BACK",
]
# Number row plus letters that do not collide with F/X/Z/C navigation.
SHORTCUTS = {
    "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6, "8": 7,
    "9": 8, "0": 9, "w": 0, "b": 1, "r": 2, "o": 3, "t": 6, "s": 7,
    "a": 8, "p": 9, "u": 10, "g": 11, "e": 12, "n": 13,
}
# Prefer the memorable letter shortcut on the tile; number keys still work.
SHORT_LABELS = {idx: key.upper() for key, idx in SHORTCUTS.items()
                if key.isalpha()}
MENU_THEMES = (
    (("CASE", "SCOPE", "PLAYBOOK"), "case", RED),
    (("WIFI",), "wifi", GREEN),
    (("BLUETOOTH",), "bluetooth", CYAN),
    (("IR",), "ir", RED),
    (("GPIO", "I/O"), "io", AMBER),
    (("FIELD",), "field", PURPLE),
    (("CAM", "MIC", "MEDIA"), "media", WHITE),
    (("ETHERNET", "WIRED"), "ethernet", AMBER),
    (("SETTINGS", "SETUP"), "settings", SOFT),
    (("OTA", "UPDATE"), "settings", CYAN),
    (("TERMINAL",), "terminal", GREEN),
    (("APPS",), "apps", AMBER),
    (("PAYLOAD",), "payloads", PURPLE),
    (("STORE",), "store", GREEN),
    (("RECON",), "recon", GREEN),
    (("EVENTS",), "events", RED),
)


def menu_theme(title: str) -> tuple[str, tuple[int, int, int]]:
    """Pick a shipped PNG icon and accent for a launcher menu."""
    upper = str(title).upper()
    for needles, icon, color in MENU_THEMES:
        for needle in needles:
            # Word boundaries stop "IR" from stealing the WIRED menu.
            pattern = rf"(?<![A-Z]){re.escape(needle)}(?![A-Z])"
            if re.search(pattern, upper):
                return icon, color
    return "apps", SOFT


# Phone-style icon pages: four large tiles per page, paged with Tab/PgUp/PgDn.
# F/X move rows and Z/C move columns inside a page; OK opens the focused tile
# and Esc backs out. Every tile points at the original DarkCard apps.
APP_INDEX = {key: i for i, (_l, _g, _c, key, _cls) in enumerate(APPS)}
DASHBOARD = [
    # label, glyph, color, panel key, shortcut hint, contained app keys
    ("EVENTS", "EV", RED, "events", "N CASE", ("case",)),
    ("PAYLOADS", "PL", PURPLE, "payloads", "P PAYLOAD", ("payloads",)),
    ("RECON", "RC", GREEN, "recon", "W/BT/IR",
     ("wifi", "bluetooth", "ir", "io", "field", "media")),
    ("WIRED", "ET", AMBER, "wired", "E ETH", ("ethernet",)),
    ("SETTINGS", "GE", SOFT, "settings", "G SET  U UPD",
     ("settings", "update")),
    ("TERMINAL", ">_", GREEN, "terminal", "T SHELL", ("terminal",)),
    ("APPS", "AP", AMBER, "apps", "A INSTALLED", ("apps",)),
    ("STORE", "ST", GREEN, "store", "S DOWNLOAD", ("store",)),
]
PANEL_COLS = 2
PANEL_ROWS = 2
PANEL_PAGE_SIZE = PANEL_COLS * PANEL_ROWS
PANEL_PAGES = (len(DASHBOARD) + PANEL_PAGE_SIZE - 1) // PANEL_PAGE_SIZE
STORE_BIN = "/usr/share/APPLaunch/bin/M5CardputerZero-AppStore"
# The official Store delegates dependency resolution to apt-get. The shipped
# image has no package indexes, so a fresh install would fail with
# "E: Unable to satisfy dependencies" before apt ever sees the network.
APT_PACKAGES = Path("/var/lib/apt/lists")
APT_LIST_MAX_AGE = 12 * 3600
APT_UPDATE = [
    "sudo", "-n", "/usr/bin/apt-get",
    "-o", "Acquire::IndexTargets::deb::Contents-deb::DefaultEnabled=false",
    "-o", "Acquire::Languages=none", "update", "-qq",
]

try:  # Pillow >= 9.1
    _RESAMPLE = Image.Resampling.LANCZOS
except AttributeError:  # pragma: no cover - older host Pillow
    _RESAMPLE = Image.LANCZOS

_ICON_CACHE: dict[tuple[str, tuple[int, int, int], int], Image.Image] = {}
_SUMMARY_CACHE: dict[str, tuple[float, str]] = {}
ICON_DIR = HERE / "icons"


def _dim(color: tuple[int, int, int], factor: int = 3) -> tuple[int, int, int]:
    return tuple(max(0, channel * factor // 5) for channel in color)


def _render_icon(key: str, color: tuple[int, int, int], size: int) -> Image.Image:
    """Fallback badge when a shipped PNG icon is unavailable.

    Normal installs use the real 128x128 PNG art in ``icons/``; this keeps the
    launcher usable if someone runs it straight from a partial source tree.
    """
    scale = 4
    img = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    q = lambda value: value * scale  # noqa: E731 - local scale helper
    solid = color + (255,)
    muted = _dim(color) + (255,)

    if key == "events":
        d.rounded_rectangle((q(3), q(9), q(31), q(29)), radius=q(3),
                            outline=solid, width=q(2))
        d.polygon([(q(3), q(9)), (q(12), q(9)), (q(15), q(13)),
                   (q(31), q(13)), (q(31), q(28)), (q(3), q(28))],
                  fill=muted)
        d.line((q(8), q(18), q(25), q(18)), fill=solid, width=q(1))
        d.line((q(8), q(23), q(21), q(23)), fill=solid, width=q(1))
    elif key == "payloads":
        d.polygon([(q(19), q(3)), (q(7), q(19)), (q(16), q(19)),
                   (q(13), q(31)), (q(27), q(14)), (q(18), q(14))],
                  fill=solid)
    elif key == "recon":
        d.arc((q(4), q(4), q(30), q(30)), start=205, end=335,
              fill=solid, width=q(2))
        d.arc((q(9), q(9), q(25), q(25)), start=205, end=335,
              fill=muted, width=q(2))
        d.ellipse((q(15), q(15), q(19), q(19)), fill=solid)
        d.line((q(17), q(17), q(29), q(6)), fill=solid, width=q(2))
    elif key == "wired":
        d.rounded_rectangle((q(11), q(4), q(23), q(15)), radius=q(2),
                            outline=solid, width=q(2))
        for px in (14, 17, 20):
            d.line((q(px), q(15), q(px), q(24)), fill=solid, width=q(2))
        d.line((q(6), q(24), q(28), q(24)), fill=muted, width=q(2))
        d.line((q(6), q(24), q(6), q(29)), fill=muted, width=q(2))
        d.line((q(28), q(24), q(28), q(29)), fill=muted, width=q(2))
    elif key == "settings":
        d.ellipse((q(9), q(9), q(25), q(25)), outline=solid, width=q(2))
        d.ellipse((q(14), q(14), q(20), q(20)), fill=muted)
        for angle in range(0, 360, 45):
            rad = math.radians(angle)
            x1 = q(17 + 10 * math.cos(rad))
            y1 = q(17 + 10 * math.sin(rad))
            x2 = q(17 + 14 * math.cos(rad))
            y2 = q(17 + 14 * math.sin(rad))
            d.line((x1, y1, x2, y2), fill=solid, width=q(2))
    elif key == "terminal":
        d.line((q(18), q(10), q(8), q(17), q(18), q(24)), fill=solid,
               width=q(3), joint="curve")
        d.line((q(20), q(25), q(29), q(25)), fill=solid, width=q(3))
    elif key == "apps":
        for x in (4, 19):
            for y in (4, 19):
                d.rounded_rectangle((q(x), q(y), q(x + 11), q(y + 11)),
                                    radius=q(2), outline=solid, width=q(2))
    elif key == "store":
        d.polygon([(q(6), q(12)), (q(28), q(12)), (q(25), q(30)),
                   (q(9), q(30))], outline=solid)
        d.arc((q(11), q(4), q(23), q(18)), start=180, end=360,
              fill=muted, width=q(2))
        d.line((q(12), q(18), q(12), q(24)), fill=muted, width=q(1))
        d.line((q(22), q(18), q(22), q(24)), fill=muted, width=q(1))
    else:
        d.rounded_rectangle((q(5), q(5), q(29), q(29)), radius=q(4),
                            outline=solid, width=q(2))
        d.line((q(11), q(17), q(23), q(17)), fill=solid, width=q(2))
    return img.resize((size, size), _RESAMPLE)


def icon_for(key: str, color: tuple[int, int, int], size: int = 34) -> Image.Image:
    """Return a cached tile icon scaled from its shipped PNG asset."""
    cache_key = (key, color, size)
    cached = _ICON_CACHE.get(cache_key)
    if cached is None:
        asset = ICON_DIR / f"{key}.png"
        try:
            with Image.open(asset) as source:
                cached = source.convert("RGBA").resize((size, size), _RESAMPLE)
        except (OSError, ValueError):
            cached = _render_icon(key, color, size)
        _ICON_CACHE[cache_key] = cached
    return cached


class Launcher:
    def __init__(self, screen=None, keys=None) -> None:
        # The web virtual device injects an in-memory screen and key queue so it
        # can run the exact same launcher without touching the physical LCD or
        # stealing the TCA8418 from the on-device session.
        self.virtual = screen is not None or keys is not None
        self.screen = screen or Screen()
        self.keys = keys or Keyboard()
        # Virtual sessions run the same feedback code but never touch ALSA.
        self.sound = soundfx.Sound(virtual=self.virtual)
        self.sound_status = ""
        self.selected = 0
        self.page = 0
        self.mode = "home"
        self.panel_item = 0
        self.setting_sel = 0
        self.frame = 0
        self.status = "initialising"
        self.status_at = 0.0
        self._bases: dict[str, Image.Image] = {}
        self._hero_bg: Image.Image | None = None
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
        # First-run setup is part of the launcher, not a blocking pre-script:
        # the wizard's first screen is a normal frame so the boot GIF handoff
        # still happens as soon as something is drawn. A configured PIN gates
        # both the LCD and virtual sessions with the same masked prompt.
        setup_state = onboarding.load()
        self.setup_values = self.setup_defaults(setup_state)
        self.setup_step = 0
        self.setup_sel = 0
        self.setup_error = ""
        self.setup_cancelable = False
        self.pin_value = ""
        self.pin_error = ""
        if not setup_state.get("complete"):
            self.mode = "setup"
        elif onboarding.has_pin(setup_state):
            self.mode = "lock"

    # -- first-run setup --------------------------------------------------
    @staticmethod
    def setup_defaults(state: dict | None = None) -> dict:
        state = state or {}
        pin = state.get("pin")
        wifi = state.get("wifi") if isinstance(state.get("wifi"), dict) else {}
        return {
            "operator": str(state.get("operator", "")),
            "timezone": str(state.get("timezone", "UTC") or "UTC"),
            "pin": dict(pin) if isinstance(pin, dict) else None,
            "wifi": {"mode": str(wifi.get("mode", "saved")),
                     "ssid": str(wifi.get("ssid", ""))},
            "ota_channel": str(state.get("ota_channel", "stable") or "stable"),
        }

    def start_setup(self, cancelable: bool = False) -> None:
        """Enter (or re-enter) the wizard from boot or Settings -> RUN SETUP."""
        self.setup_values = self.setup_defaults(onboarding.load())
        self.setup_step = 0
        self.setup_sel = 0
        self.setup_error = ""
        # First boot has no previous dashboard to return to. A manual rerun
        # from Settings can be cancelled at the welcome screen with Esc.
        self.setup_cancelable = bool(cancelable)
        self.mode = "setup"

    def apply_timezone(self, zone: str) -> str:
        """Set the card's timezone through passwordless sudo."""
        result = run(["timedatectl", "set-timezone", zone], timeout=15)
        if result.startswith("error:"):
            raise RuntimeError(result)
        return result

    def draw_setup(self) -> Image.Image:
        step = self.setup_step
        if step == 0:
            footer = ("OK ACKNOWLEDGE  ESC CANCEL" if self.setup_cancelable
                      else "OK ACKNOWLEDGE")
            return self.draw_lines("FIRST RUN", [
                "DARKCARD ZERO // SETUP",
                "AUTHORISED USE ONLY",
                "I accept responsibility for",
                "work under my authorised scope.",
                "OK ACKNOWLEDGE",
            ], footer)
        if step in (1, 2):
            label = "OPERATOR NAME" if step == 1 else "TIMEZONE"
            return self.draw_lines("FIRST RUN", [
                "DARKCARD ZERO // SETUP",
                label,
                self.setup_error[:38] or "OK EDIT  ESC BACK",
            ], "OK EDIT  ESC BACK")
        if step == 3:
            title = "SETUP // UI PIN"
            items = ["NO PIN", "SET PIN"]
            footer = "FX MOVE OK SELECT ESC BACK"
        elif step == 4:
            title = "SETUP // WIFI"
            items = ["SKIP - SAVED NETWORKS", "SCAN + CONNECT"]
            footer = "FX MOVE OK SELECT ESC BACK"
        elif step == 5:
            title = "SETUP // OTA"
            items = ["STABLE", "BETA"]
            footer = "FX MOVE OK SELECT ESC BACK"
        else:
            pin = "SET" if onboarding.has_pin(self.setup_values) else "NONE"
            wifi = self.setup_values.get("wifi") or {}
            ssid = str(wifi.get("ssid", ""))
            wifi_text = (f"{wifi.get('mode', 'saved')} {ssid[:12]}").strip()
            return self.draw_lines("SETUP DONE", [
                f"OP {self.setup_values.get('operator', '')[:24]}",
                f"TZ {self.setup_values.get('timezone', 'UTC')[:24]}",
                f"PIN {pin}  WIFI {wifi_text[:20]}",
                f"OTA {self.setup_values.get('ota_channel', 'stable')}",
                "OK FINISH  ESC BACK",
            ], "OK FINISH  ESC BACK")
        img = self.draw_menu(title, items, self.setup_sel, footer)
        if self.setup_error:
            d = ImageDraw.Draw(img)
            d.text((8, H - 24), self.setup_error[:42], font=font(8), fill=RED)
        return img

    def setup_prompt_text(self, step: int) -> None:
        """Open a text prompt from OK so the first typed key is never lost."""
        if step == 1:
            value = self.text_entry("OPERATOR NAME")
            if value is None:
                self.setup_step = 0
                return
            self.setup_values["operator"] = (value.strip() or "operator")[:32]
            self.setup_step = 2
            self.setup_error = ""
            self.setup_prompt_text(2)
            return
        if step == 2:
            raw = self.text_entry("TIMEZONE (BLANK=UTC)")
            if raw is None:
                self.setup_step = 1
                return
            zone = onboarding.canonical_timezone(raw or "UTC")
            if not zone:
                self.setup_step = 2
                self.setup_error = "UNKNOWN TIMEZONE"
                return
            try:
                self.apply_timezone(zone)
            except Exception as exc:
                self.setup_step = 2
                self.setup_error = str(exc)[:38] or "TIMEZONE FAILED"
                return
            self.setup_values["timezone"] = zone
            self.setup_step = 3
            self.setup_sel = 0
            self.setup_error = ""

    def handle_setup_key(self, key: str) -> None:
        """Advance the one-time wizard; OK goes forward, Esc goes back."""
        step = self.setup_step
        self.setup_error = ""
        if step == 0:
            if key in ("ok", "c", "l"):
                self.setup_prompt_text(1)
            elif self.setup_cancelable and key in ("esc", "bs", "z"):
                self.mode = "home"
            else:
                self.setup_error = "OK TO ACKNOWLEDGE"
            return
        if step in (1, 2):
            if key in ("ok", "c", "l"):
                self.setup_prompt_text(step)
            elif key in ("esc", "bs", "z"):
                self.setup_step = step - 1
            return
        count = 2
        idx = menu_index(key, count, self.setup_sel)
        if idx is not None:
            self.setup_sel = idx
            return
        if key in ("esc", "bs", "z"):
            self.setup_step = max(0, step - 1)
            self.setup_sel = 0
            return
        if key not in ("ok", "c", "l"):
            return
        if step == 3:
            if self.setup_sel == 0:
                self.setup_values["pin"] = None
                self.setup_step = 4
                self.setup_sel = 0
                return
            first = self.text_entry("NEW UI PIN 4-8", mask=True)
            if first is None:
                return
            if not onboarding.valid_pin(first):
                self.setup_error = "PIN MUST BE 4-8 DIGITS"
                return
            again = self.text_entry("CONFIRM UI PIN", mask=True)
            if again is None:
                return
            if first != again:
                self.setup_error = "PINS DO NOT MATCH"
                return
            self.setup_values["pin"] = onboarding.hash_pin(first)
            self.setup_step = 4
            self.setup_sel = 0
            return
        if step == 4:
            if self.setup_sel == 0:
                self.setup_values["wifi"] = {"mode": "saved", "ssid": ""}
            else:
                ssid = self.wifi_scan_connect()
                self.setup_values["wifi"] = {
                    "mode": "connect" if ssid else "scan",
                    "ssid": ssid or "",
                }
            self.setup_step = 5
            self.setup_sel = 0
            return
        if step == 5:
            channel = "stable" if self.setup_sel == 0 else "beta"
            try:
                ota.set_channel(channel)
            except Exception as exc:
                self.setup_error = str(exc)[:38] or "CHANNEL FAILED"
                return
            self.setup_values["ota_channel"] = channel
            self.setup_step = 6
            self.setup_sel = 0
            return
        onboarding.complete(self.setup_values)
        self.play_sound("done")
        self.mode = "lock" if onboarding.has_pin(self.setup_values) else "home"
        self.pin_value = ""
        self.pin_error = ""

    def draw_lock(self) -> Image.Image:
        img, d = self.base("UI LOCK")
        d.text((8, BAR + 12), "UI PIN REQUIRED", font=font(12, bold=True),
               fill=GREEN)
        cursor = "_" if (self.frame // 3) % 2 else " "
        d.text((8, BAR + 36), "*" * len(self.pin_value) + cursor,
               font=font(14), fill=WHITE)
        if self.pin_error:
            d.text((8, BAR + 58), self.pin_error[:38], font=font(9), fill=RED)
        self.footer(d, "DIGITS PIN  OK UNLOCK  ESC CLEAR")
        return img

    def handle_lock_key(self, key: str) -> None:
        """Accept the optional setup PIN without ever echoing it."""
        if key.isdigit() and len(self.pin_value) < onboarding.PIN_MAX:
            self.pin_value += key
            self.pin_error = ""
            return
        if key == "bs":
            self.pin_value = self.pin_value[:-1]
            self.pin_error = ""
            return
        if key == "esc":
            self.pin_value = ""
            self.pin_error = ""
            return
        if key not in ("ok", "c", "l"):
            return
        state = onboarding.load()
        if onboarding.check_pin(self.pin_value, state):
            self.mode = "home"
            self.pin_value = ""
            self.pin_error = ""
        else:
            self.pin_value = ""
            self.pin_error = "PIN REJECTED"
            self.play_sound("pin")

    # -- resource handoff -------------------------------------------------
    def release(self) -> None:
        """Give up the framebuffer and keyboard for an external binary.

        DarkCard apps now receive the launcher's already-open resources, so only
        the official Store binary (a separate process outside this UI) needs a
        handoff. Reopening /dev/fb_lcd and the grabbed TCA8418 for every tile
        made panel apps look dead whenever the second open failed.
        """
        if self.virtual:
            return
        try:
            self.keys.close()
        except Exception:
            pass
        try:
            self.screen.close()
        except Exception:
            pass

    def acquire(self) -> None:
        if self.virtual:
            return
        self.screen = Screen()
        self.keys = Keyboard()

    # -- status -----------------------------------------------------------
    def refresh_status(self) -> None:
        ip = run(["ip", "-4", "-brief", "addr"], timeout=4)
        m = re.search(r"\b(10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)\S*", ip)
        ipaddr = m.group(0).split("/", 1)[0] if m else "no ip"
        cap = ""
        for p in Path("/sys/class/power_supply").glob("*/capacity"):
            try:
                cap = p.read_text().strip() + "%"
                break
            except OSError:
                pass
        clock = datetime.datetime.now().strftime("%H:%M")
        self.status = f"{clock} {ipaddr} BAT {cap or '--'}"

    # -- remembered Wi-Fi --------------------------------------------------
    @staticmethod
    def connect_wifi(ssid: str, security: str,
                     password: str | None = None) -> str:
        """Connect and persist the profile with autoconnect enabled."""
        command = ["nmcli", "dev", "wifi", "connect", ssid]
        if password:
            command += ["password", password]
        command += ["name", ssid]
        result = run(command, timeout=30)
        run(["nmcli", "connection", "modify", ssid,
             "connection.autoconnect", "yes"], timeout=10)
        return result

    def ensure_saved_wifi(self) -> bool:
        """Rejoin a saved network on boot; never wait for the user to reconnect."""
        run(["nmcli", "radio", "wifi", "on"], timeout=8)
        ip = run(["ip", "-4", "-brief", "addr"], timeout=4)
        if re.search(r"\b(10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)\S*", ip):
            return True
        profiles = run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"],
                       timeout=10)
        for line in profiles.splitlines():
            parts = line.split(":", 1)
            if len(parts) != 2 or parts[1] != "802-11-wireless":
                continue
            run(["nmcli", "connection", "up", parts[0]], timeout=25)
            ip = run(["ip", "-4", "-brief", "addr"], timeout=4)
            if re.search(
                    r"\b(10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)\S*",
                    ip):
                return True
        return False

    # -- App Store prerequisites ------------------------------------------
    @staticmethod
    def apt_lists_fresh() -> bool:
        packages = [p for p in APT_PACKAGES.glob("*_Packages") if p.is_file()]
        if len(packages) < 4:  # main, contrib, non-free, non-free-firmware
            return False
        return time.time() - min(p.stat().st_mtime for p in packages) < APT_LIST_MAX_AGE

    def ensure_apt_lists(self) -> None:
        """Give the official Store the package indexes it needs for deps."""
        if self.apt_lists_fresh():
            return
        self.screen.show(self.draw_lines(
            "APP STORE",
            ["refreshing package", "indexes - please wait", "up to 2 minutes"],
            "DO NOT POWER OFF",
        ))
        try:
            subprocess.run(APT_UPDATE, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not self.apt_lists_fresh():
            self.screen.show(self.draw_lines(
                "APP STORE",
                ["index refresh failed", "check wifi and retry"],
                "OK/ESC: continue",
            ))
            time.sleep(1.5)

    # -- low-level drawing ------------------------------------------------
    def base(self, title: str) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        # Cache the clean chrome once per title and only repaint the title
        # text. No grain or scanlines: they only make the native LCD look soft.
        cached = self._bases.get(title)
        if cached is None:
            cached = Image.new("RGB", (W, H), BG)
            cd = ImageDraw.Draw(cached)
            cd.rectangle((0, 0, W, BAR), fill=PANEL)
            cd.rectangle((0, BAR - 1, W, BAR - 1), fill=GREEN2)
            cd.rectangle((0, H - 12, W, H), fill=PANEL)
            self._bases[title] = cached
        img = cached.copy()
        d = ImageDraw.Draw(img)
        d.text((6, 2), title, font=font(12, bold=True), fill=GREEN)
        return img, d

    def footer(self, d: ImageDraw.ImageDraw, text: str) -> None:
        modes = "".join(s for s, on in (
            ("S", self.shift), ("Y", self.sym), ("F", self.fn)) if on)
        if modes:
            text = f"{text} [{modes}]"
        if self.last_key and time.monotonic() - self.last_key_at < 1.5:
            text = f"{text}  KEY:{self.last_key.upper()}"
        d.text((6, H - 11), text[:52], font=font(9), fill=SOFT)

    def play_sound(self, cue: str) -> None:
        """Emit a cue when a sound player is available (tests may omit one)."""
        player = getattr(self, "sound", None)
        if player is not None:
            player.play(cue)

    def note_key(self, key: str) -> None:
        self.last_key = key
        self.last_key_at = time.monotonic()
        debug(f"note_key {key}")
        # Every ordinary key reaches here once via read_key(); the run loop's
        # second note_key() call is absorbed by the player's debounce. This
        # gives full navigation feedback without instrumenting every menu.
        # F/X/Z/C stay original arrows: on the dashboard and in panel lists the
        # horizontal keys are navigation, not confirm/back.
        if key in ("esc", "bs"):
            self.play_sound("back")
        elif key in ("ok", "enter"):
            self.play_sound("select")
        elif getattr(self, "mode", "home") in ("home", "panel"):
            self.play_sound("nav")
        elif key in ("c", "l"):
            self.play_sound("select")
        elif key in ("z", "h"):
            self.play_sound("back")
        else:
            self.play_sound("nav")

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
            # evdev value 2 is auto-repeat; never treat it as a new press.
            if pressed not in (0, 1):
                continue
            if name in ("sym", "shift", "fn"):
                self.update_modifier(name, bool(pressed))
                continue
            if not pressed:
                continue
            self.note_key(name)
            return name

    # -- home screen ------------------------------------------------------
    def home_background(self) -> Image.Image:
        """Clean, cached chrome for the phone-style launcher."""
        if self._hero_bg is None:
            cached = Image.new("RGB", (W, H), BG)
            cd = ImageDraw.Draw(cached)
            cd.rectangle((0, 0, W, BAR), fill=PANEL)
            cd.rectangle((0, BAR - 1, W, BAR - 1), fill=GREEN2)
            cd.rectangle((0, H - 12, W, H), fill=PANEL)
            cd.line((6, BAR, W - 6, BAR), fill=DIM)
            self._hero_bg = cached
        return self._hero_bg.copy()

    @staticmethod
    def panel_summary(key: str) -> str:
        """Short cached panel summary; never starts a scan or network job."""
        now = time.monotonic()
        cached = _SUMMARY_CACHE.get(key)
        if cached is not None and now - cached[0] < STATUS_INTERVAL:
            return cached[1]
        if key == "events":
            try:
                import case
                import jobs
                if not case.current():
                    value = "NO CASE / JOBS 0"
                else:
                    active = sum(1 for job in jobs.all()
                                 if job.get("status") in ("queued", "running"))
                    value = f"CASE ON / JOBS {active}"
            except Exception:
                value = "CASE + JOBS"
        else:
            value = {
                "payloads": "RUN/INSTALL/SEARCH",
                "recon": "SCAN ON DEMAND",
                "wired": "LINK/NMAP/CAPTURE",
                "settings": "WIFI/WEB/OTA",
                "terminal": "REAL KALI PTY",
                "apps": "INSTALLED STORE APPS",
                "store": "OFFICIAL APP STORE",
            }.get(key, "OPEN TOOL")
        _SUMMARY_CACHE[key] = (now, value)
        return value

    def draw_page_dots(self, d: ImageDraw.ImageDraw) -> None:
        """Phone-style page indicator between the title bar and the tiles."""
        span = (PANEL_PAGES - 1) * 8
        for page in range(PANEL_PAGES):
            x = W // 2 - span // 2 + page * 8
            y = BAR + 2
            if page == self.page:
                d.rounded_rectangle((x - 4, y, x + 4, y + 4), radius=2,
                                    fill=GREEN)
            else:
                d.ellipse((x - 2, y + 1, x + 2, y + 5), fill=DIM)

    def dashboard(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        # Phone-style pages: four large icon tiles per page. F/X still move
        # rows, Z/C still move columns, and OK opens the focused tile.
        x0, y0 = 6, BAR + 8
        pw, ph, gap = 148, 60, 6
        start = self.page * PANEL_PAGE_SIZE
        page_items = enumerate(DASHBOARD[start:start + PANEL_PAGE_SIZE], start)
        for i, (label, _glyph, color, key, hint, _apps) in page_items:
            offset = i - start
            col, row = offset % PANEL_COLS, offset // PANEL_COLS
            x = x0 + col * (pw + gap)
            y = y0 + row * (ph + gap)
            active = self.mode == "home" and i == self.selected
            d.rounded_rectangle(
                (x, y, x + pw, y + ph), radius=7,
                fill=SELECT if active else PANEL2,
                outline=color if active else DIM,
                width=2 if active else 1,
            )
            icon = icon_for(key, color if active else _dim(color))
            img.paste(icon, (x + 10, y + 13), icon)
            d.text((x + 55, y + 10), label, font=font(11, bold=True),
                   fill=GREEN if active else WHITE)
            d.text((x + 55, y + 27), hint[:23], font=font(8),
                   fill=CYAN if active else SOFT)
            d.text((x + 55, y + 43), self.panel_summary(key)[:23],
                   font=font(7), fill=WHITE if active else SOFT)
            if active:
                d.rounded_rectangle((x + pw - 25, y + 5, x + pw - 7, y + 17),
                                    radius=4, fill=color)
                d.text((x + pw - 22, y + 6), "OK", font=font(7, bold=True),
                       fill=BG)

    def draw_home(self) -> Image.Image:
        img = self.home_background()
        d = ImageDraw.Draw(img)
        d.text((6, 2), "DARKCARD", font=font(12, bold=True), fill=GREEN)
        self.draw_page_dots(d)
        self.dashboard(img, d)
        sbox = d.textbbox((0, 0), self.status, font=font(8))
        d.text((W - 6 - (sbox[2] - sbox[0]), 4), self.status,
               font=font(8), fill=CYAN)
        online = self.status not in ("initialising", "") and "no ip" not in self.status
        link = "LINK UP" if online else "LINK DOWN"
        self.footer(d, f"{link}  FXZC GRID  TAB PAGE  OK OPEN  ESC BACK")
        return img

    def draw_panel_menu(self) -> Image.Image:
        """Single-column drill-down for a focused dashboard panel."""
        label, _glyph, _color, _key, _hint, apps = DASHBOARD[self.selected]
        entries = [f"{SHORT_LABELS.get(APP_INDEX[k], '?')} {APPS[APP_INDEX[k]][0]}"
                   for k in apps]
        return self.draw_menu(f"{label} // {len(entries)}", entries,
                              self.panel_item, "FXZC MOVE  OK OPEN  ESC BACK")

    def draw_active(self) -> Image.Image:
        if self.mode == "setup":
            return self.draw_setup()
        if self.mode == "lock":
            return self.draw_lock()
        if self.mode == "panel":
            return self.draw_panel_menu()
        return self.draw_home()

    # -- generic screens --------------------------------------------------
    def draw_lines(self, title: str, lines: list[str], footer: str) -> Image.Image:
        img, d = self.base(title)
        for i, line in enumerate(lines[:8]):
            d.text((8, BAR + 7 + i * 15), line[:42], font=font(10),
                   fill=GREEN if i == 0 else WHITE)
        self.footer(d, footer)
        return img

    def draw_menu(self, title: str, items: list[str], selected: int,
                  footer: str, visible: int = 7) -> Image.Image:
        """Scrolling icon menu for the larger tool sections."""
        icon, accent = menu_theme(title)
        img, d = visual.menu_frame(title, items, selected,
                                   visible=visible, icon=icon, accent=accent)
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
            f"DARKCARD {ota.current_version()}",
            f"kernel : {run(['uname','-r'], timeout=4)}",
            f"uptime : {run(['uptime','-p'], timeout=4)}",
            f"ip     : {run(['ip','-4','-brief','addr'], timeout=4)[:38]}",
            f"mem    : {memory}",
            "tools  : 6 + store apps",
            f"fb     : {getattr(self.screen, 'path', '/dev/fb_lcd')}",
            f"kbd    : {getattr(self.keys, 'path', 'unknown')}",
        ]
        self.message(lines, seconds=30)

    # -- OTA update --------------------------------------------------------
    def show_ota(self) -> None:
        """Pull signed firmware and payload updates over Wi-Fi, no SD card."""
        channel = ""
        manifest: dict = {}
        current = available = notes = signed = ""
        firmware_update = pending = False
        index = None
        payload_updates: list = []

        def recheck() -> bool:
            nonlocal channel, manifest, current, available, firmware_update
            nonlocal notes, signed, index, payload_updates, pending
            self.message(["CHECKING GITHUB...", "device pull / wifi"], seconds=1)
            channel = ota.get_channel()
            try:
                manifest = ota.fetch_manifest()
                current = ota.current_version()
                available = manifest["version"]
                firmware_update = ota.is_newer(available, current)
                notes = manifest.get("notes", "")
                signed = ota.signature_status(manifest)
            except Exception as exc:
                self.play_sound("error")
                self.message(["OTA CHECK FAILED", str(exc)[:38],
                              f"channel {channel}"], seconds=6)
                return False
            try:
                index = payloads.fetch_index()
                payload_updates = [e for e in index.get("payloads", [])
                                   if payloads.needs_update(e)]
            except Exception:
                index, payload_updates = None, []
            pending = firmware_update or bool(payload_updates)
            return True

        if not recheck():
            return
        while True:
            lines = [
                f"DEVICE PULL / {channel.upper()}",
                f"fw {current} -> {available}",
                f"{signed}  payloads {len(payload_updates)}",
                notes[:36] if notes else "package update",
                "OK INSTALL" if pending else "UP TO DATE",
            ]
            self.screen.show(self.draw_lines(
                "OTA UPDATE", lines, "1 CHANNEL OK INSTALL/CHECK ESC BACK"))
            k = self.read_key(0.15)
            if k in ("esc", "bs", "z"):
                return
            if k == "1":
                next_channel = "beta" if channel == "stable" else "stable"
                try:
                    ota.set_channel(next_channel)
                    self.message([f"CHANNEL {next_channel.upper()}",
                                  "rechecking..."], seconds=2)
                except Exception as exc:
                    self.play_sound("error")
                    self.message(["CHANNEL FAILED", str(exc)[:38]], seconds=4)
                    continue
                if not recheck():
                    return
                continue
            if not pending and k in ("ok", "c", "l"):
                if not recheck():
                    return
                continue
            if pending and k in ("ok", "c", "l"):
                installed = None
                if firmware_update:
                    self.message(["UPDATING FIRMWARE...", "do not power off"],
                                 seconds=1)
                    try:
                        installed = ota.update(manifest)
                    except Exception as exc:
                        self.play_sound("error")
                        self.message(["OTA FAILED", str(exc)[:38]], seconds=7)
                        return
                changed: list[str] = []
                if payload_updates:
                    self.message(["UPDATING PAYLOADS...",
                                  f"{len(payload_updates)} item(s)"], seconds=1)
                    changed = payloads.sync(index)
                if installed:
                    self.play_sound("ota")
                    self.screen.show(self.draw_lines(
                        "OTA COMPLETE",
                        [f"installed {installed}", f"payloads {len(changed)}"],
                        "restarting..." if not self.virtual
                        else "virtual session stays up"))
                    time.sleep(2)
                    if self.virtual:
                        # SystemExit would only kill the web launcher thread and
                        # leave the browser UI frozen with a live HTTP server.
                        self.message(["OTA COMPLETE", f"installed {installed}",
                                      "reload UI when ready"], seconds=4)
                        return
                    # darkcard-ui.service has Restart=always; exiting applies
                    # the new package without killing the updater mid-install.
                    raise SystemExit(0)
                self.message(["PAYLOADS UPDATED", ", ".join(changed)[:38] or "none"],
                             seconds=3)
                return

    # -- community payloads -------------------------------------------------
    def run_payload(self, entry: dict) -> None:
        """Install/update if needed, then hand the LCD to one payload."""
        name = str(entry.get("name", entry.get("id", "payload")))
        payload_id = str(entry.get("id", ""))
        self.current_payload_id = payload_id
        try:
            preview = payloads.command_preview(entry)
            missing = payloads.missing_dependencies(entry)
            if missing or preview:
                lines = [f"{name[:28]}", "PREVIEW:"]
                lines += [line[:38] for line in preview[:3]] or ["(no sample command)"]
                if missing:
                    lines.append(f"MISSING {','.join(missing)[:28]}")
                lines.append("OK RUN  ESC CANCEL")
                self.screen.show(self.draw_lines("PAYLOAD", lines[:8],
                                                 "OK RUN  ESC CANCEL"))
                while True:
                    key = self.read_key(0.15)
                    if key in ("esc", "bs", "z"):
                        return
                    if key in ("ok", "c", "l"):
                        break
                    self.frame += 1
        except Exception:
            pass
        try:
            payloads.ensure_installed(entry)
        except Exception as exc:
            self.message(["INSTALL FAILED", str(exc)[:38]], seconds=5)
            return
        try:
            payloads.mark_used(payload_id)
            module = payloads.load_module(entry["id"])
            module.run(payloads.PayloadAPI(self))
        except Exception as exc:
            self.message([f"PAYLOAD ERROR {name[:18]}", str(exc)[:38]], seconds=5)

    def show_payloads(self) -> None:
        """Browse payloads by category and run them from GitHub or local copy."""
        try:
            entries = payloads.fetch_index().get("payloads", [])
        except Exception as exc:
            debug(f"payload index unavailable: {exc}")
            entries = payloads.discover()
        sel = 0
        visible = 4
        query = ""
        favorites_only = False
        categories = [key for key, _label in payloads.CATEGORIES]
        cat_index = 0

        while True:
            category = categories[cat_index]
            label = payloads.category_label(category)
            shown = payloads.filter_entries(entries, query, favorites_only,
                                            category)
            if sel >= len(shown):
                sel = max(0, len(shown) - 1)
            lines = [f"PAYLOADS/{label} {len(shown)}"
                     + ("/FAV" if favorites_only else "")
                     + (f" '{query[:8]}'" if query else ""),
                     f"CAT {label}  TAB/G CHANGE  / FIND"]
            if shown:
                start = max(0, min(sel - visible + 1, len(shown) - visible))
                for offset in range(min(visible, len(shown) - start)):
                    i = start + offset
                    entry = shown[i]
                    pid = str(entry.get("id", ""))
                    name = str(entry.get("name", pid))
                    version = payloads.installed_version(pid)
                    if payloads.needs_update(entry):
                        state = "UPDATE"
                    elif version:
                        state = "READY"
                    else:
                        state = "GET"
                    star = "*" if payloads.is_favorite(pid) else ""
                    marker = ">" if i == sel else " "
                    lines.append(f"{marker}{i + 1} {name[:14]:14} {state}{star}")
                lines.append("OK/R/# RUN  F FAV  U INSTALL")
            else:
                lines.append("none in this category")
            self.screen.show(self.draw_lines(
                "PAYLOADS", lines[:8],
                "FX MOVE OK RUN TAB/G CAT / FIND U GET ESC BACK"))

            k = self.read_key(0.15)
            if k in ("esc", "bs", "z"):
                if query:
                    query = ""
                    sel = 0
                    continue
                return
            if k == "tab":
                cat_index = (cat_index + 1) % len(categories)
                sel = 0
                continue
            if k == "g":
                cat_index = (cat_index - 1) % len(categories)
                sel = 0
                continue
            if not entries:
                continue
            if k == "f":
                if shown:
                    payloads.toggle_favorite(str(shown[sel].get("id", "")))
                continue
            if k == "v":
                favorites_only = not favorites_only
                sel = 0
                continue
            if k == "/":
                query = self.text_entry("FILTER TEXT") or ""
                sel = 0
                continue
            idx = menu_index(k, len(shown), sel)
            if idx is not None:
                sel = idx
                continue
            if k in ("ok", "c", "l", "r") and shown:
                self.run_payload(shown[sel])
            elif k == "u" and shown:
                entry = shown[sel]
                name = str(entry.get("name", entry["id"]))
                self.message(["INSTALLING...", name[:38]], seconds=1)
                try:
                    payloads.install(entry)
                    self.message(["INSTALLED", name[:38]], seconds=2)
                except Exception as exc:
                    self.message(["FAILED", str(exc)[:38]], seconds=5)
            elif k and k.isdigit():
                number = int(k)
                index = number - 1 if number else 9
                if 0 <= index < len(shown):
                    sel = index
                    self.run_payload(shown[sel])

    # -- Kali terminal ------------------------------------------------------
    def show_terminal(self) -> None:
        """Open the real Kali shell on the LCD, like any other launcher app."""
        import terminal  # local import keeps startup light
        debug("launch terminal")
        name = "main"
        try:
            import case
            current = case.current()
            if current:
                name = re.sub(r"[^a-z0-9_-]+", "_",
                              str(current.get("name", "case")).lower())[:16] or "case"
        except Exception:
            pass
        try:
            terminal.run_terminal(self, name=name)
        except Exception as exc:
            debug(f"terminal failed: {exc}")
            self.message(["TERMINAL FAILED", str(exc)[:38]], seconds=5)

    # -- apps downloaded from the official store ---------------------------
    def show_apps(self) -> None:
        """List installed Store apps and launch the selected one directly."""
        apps = storeapps.discover()
        sel = 0
        while True:
            lines = [f"STORE APPS // {len(apps)} INSTALLED"]
            if apps:
                start = max(0, min(sel - 5, len(apps) - 6))
                end = min(len(apps), start + 6)
                for i in range(start, end):
                    marker = ">" if i == sel else " "
                    lines.append(f"{marker}{i + 1} {apps[i]['name'][:20]:20}")
                lines.append(f"showing {start + 1}-{end} of {len(apps)}")
            else:
                lines.append("none installed")
                lines.append("use APP STORE tile")
            self.screen.show(self.draw_lines(
                "APPS", lines, "FX MOVE  OK LAUNCH  ESC BACK"))

            k = self.read_key(0.15)
            if k in ("esc", "bs", "z"):
                return
            if not apps:
                continue
            idx = menu_index(k, len(apps), sel)
            if idx is not None:
                sel = idx
            elif k in ("ok", "c", "l"):
                app = apps[sel]
                if self.virtual:
                    self.message([f"{app['name'][:28]}",
                                  "runs on device LCD only",
                                  "OK/ESC BACK"], seconds=4)
                    continue
                self.message([f"LAUNCH {app['name'][:28]}", "handing over LCD"],
                             seconds=1)
                error = ""
                self.release()
                try:
                    storeapps.run_app(app)
                except Exception as exc:
                    error = str(exc)[:38]
                finally:
                    self.acquire()
                if error:
                    self.message(["APP FAILED", error], seconds=5)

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
        visible = 7
        start = max(0, min(self.setting_sel - visible + 1,
                           max(0, len(SETTINGS_ITEMS) - visible)))
        for offset, item in enumerate(SETTINGS_ITEMS[start:start + visible]):
            i = start + offset
            y = BAR + 10 + offset * 17
            if i == self.setting_sel:
                d.rectangle((5, y - 2, W - 5, y + 14), fill=SELECT)
                d.rectangle((5, y - 2, W - 5, y + 14), outline=GREEN)
            d.text((12, y), item, font=font(10, bold=i == self.setting_sel),
                   fill=GREEN if i == self.setting_sel else WHITE)
        self.footer(d, "FX/JK MOVE   OK SELECT   ESC/Z BACK")
        return img

    def web_address(self) -> str:
        if not self.status or "no ip" in self.status or self.status == "initialising":
            self.refresh_status()
        match = re.search(
            r"\b(10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)\S*",
            self.status)
        host = match.group(0).split("/", 1)[0] if match else "device-ip"
        return f"http://{host}:8080"

    def web_http_ok(self) -> bool:
        """Check the browser server from the card itself."""
        response = run([
            "curl", "-fsS", "--max-time", "3",
            "http://127.0.0.1:8080/api/status",
        ], timeout=5)
        return response.replace(" ", "").replace("\n", "").startswith(
            '{"ok":true')

    def web_logs(self) -> list[str]:
        """Last few user-unit journal lines, for on-device diagnosis."""
        raw = run(["journalctl", "--user", "-u", "darkcard-web.service",
                   "-n", "3", "--no-pager"], timeout=8)
        lines = [line.strip()[-38:] for line in raw.splitlines() if line.strip()]
        return lines[-2:] or ["no journal lines"]

    def web_service_state(self) -> str:
        """Read the user service state in launcher-friendly words."""
        active = run(["systemctl", "--user", "is-active",
                      "darkcard-web.service"], timeout=5).strip()
        if active == "active":
            return "RUNNING"
        if active in ("activating", "reloading"):
            return "STARTING"
        if active == "deactivating":
            return "STOPPING"
        return "STOPPED"

    def web_service_action(self, action: str) -> str:
        """Start, stop or restart the virtual web service on demand."""
        run(["systemctl", "--user", "daemon-reload"], timeout=5)
        result = run(["systemctl", "--user", action,
                      "darkcard-web.service"], timeout=10)
        if result.startswith("error:"):
            return result[:38]
        state = self.web_service_state()
        if action in ("start", "restart") and state != "RUNNING":
            return f"{action.upper()} FAILED {state}"
        if action == "stop" and state != "STOPPED":
            return "STOP FAILED " + state
        if action in ("start", "restart") and not self.web_http_ok():
            # systemd reports Type=simple as active before Python binds the
            # port. Retry once, then make the failure visible instead of
            # claiming the browser page is ready when it is not.
            run(["systemctl", "--user", "restart",
                 "darkcard-web.service"], timeout=10)
            if not self.web_http_ok():
                return f"{action.upper()} OK NO HTTP"
        return f"{action.upper()} OK"

    def show_web_status(self) -> None:
        """Settings switch plus local HTTP self-test for the web service."""
        run(["systemctl", "--user", "daemon-reload"], timeout=5)
        state = self.web_service_state()
        result = ""
        if state == "RUNNING":
            result = "HTTP OK" if self.web_http_ok() else "HTTP FAIL"
        detail: list[str] = []
        while True:
            state = self.web_service_state()
            lines = [
                "VIRTUAL CARDPUTER",
                self.web_address(),
                f"WEB SERVICE {state}",
                "1 START 2 STOP 3 RESTART",
                "4 TEST  OK TOGGLE",
            ]
            if result:
                lines.append(result[:38])
            lines.extend(detail[:2])
            self.screen.show(self.draw_lines(
                "VIRTUAL WEB UI", lines, "4 TEST  OK TOGGLE  ESC/Z BACK"))
            k = self.read_key(0.15)
            if k:
                self.note_key(k)
            if k in ("esc", "bs", "z"):
                return
            if k == "1":
                result = self.web_service_action("start")
                detail = []
            elif k == "2":
                result = self.web_service_action("stop")
                detail = []
            elif k in ("3", "r"):
                result = self.web_service_action("restart")
                detail = []
            elif k == "4":
                result = "HTTP OK" if self.web_http_ok() else "HTTP FAIL"
                detail = self.web_logs()
            elif k in ("ok", "c", "l"):
                result = self.web_service_action(
                    "stop" if state == "RUNNING" else "start")
                detail = []
            self.frame += 1

    # -- case file, evidence and jobs -------------------------------------
    def case_status_lines(self) -> list[str]:
        import case
        import jobs
        current = case.current()
        if not current:
            return ["NO ACTIVE CASE", "OPEN CASE FILE -> START CASE"]
        scope = current.get("scope") or {}
        entries = sum(len(v) for v in scope.values()
                      if isinstance(v, (list, tuple)))
        active = sum(1 for job in jobs.all()
                     if job.get("status") in ("queued", "running"))
        started = (current.get("started") or current.get("start")
                   or current.get("created") or "")
        return [
            f"CASE {str(current.get('name', ''))[:24]}",
            f"OP {str(current.get('operator', ''))[:24]}",
            f"SCOPE {entries} ENTRIES",
            f"JOBS ACTIVE {active}",
            f"START {str(started)[:19]}",
        ]

    def case_start(self) -> None:
        import case
        name = self.text_entry("CASE NAME")
        if name is None:
            return
        operator = self.text_entry("OPERATOR") or ""
        try:
            current = case.start(name or "FIELD CASE", operator, {})
            self.message([f"CASE {str(current.get('name', name))[:28]}",
                          "evidence tree ready",
                          "add scope before active work"], 4)
        except Exception as exc:
            self.message(["CASE START FAILED", str(exc)[:38]], 5)

    def case_add_scope(self) -> None:
        import case
        kinds = ["SSID", "BSSID", "IP", "MAC"]
        sel = 0
        while True:
            self.screen.show(self.draw_menu(
                "ADD SCOPE", kinds, sel, "FX MOVE OK SELECT ESC BACK"))
            k = self.read_key(0.15)
            idx = menu_index(k, len(kinds), sel)
            if idx is not None:
                sel = idx
            elif k in ("esc", "bs", "z"):
                return
            elif k in ("ok", "c", "l"):
                kind = kinds[sel].lower()
                value = self.text_entry(f"{kind.upper()} VALUE")
                if value is None or not value.strip():
                    continue
                try:
                    current = case.add_scope(kind, value.strip())
                    scope = current.get("scope") or {}
                    count = sum(len(v) for v in scope.values()
                                if isinstance(v, (list, tuple)))
                    self.message([f"SCOPE {kind.upper()} ADDED",
                                  f"TOTAL ENTRIES {count}"], 3)
                except Exception as exc:
                    self.message(["SCOPE FAILED", str(exc)[:38]], 5)
                return
            self.frame += 1

    def case_note(self) -> None:
        import case
        text = self.text_entry("NOTE TEXT")
        if not text:
            return
        try:
            case.notes(text)
            self.message(["NOTE SAVED", text[:38]], 3)
        except Exception as exc:
            self.message(["NOTE FAILED", str(exc)[:38]], 5)

    def case_import(self) -> None:
        import case
        name = self.text_entry("FILE PATH")
        if not name:
            return
        source = Path(name).expanduser()
        try:
            if not source.is_file():
                raise ValueError("file not found")
            entry = case.record("import", source)
            self.message(["EVIDENCE IMPORTED",
                          str(entry.get("name", source.name))[:38]], 4)
        except Exception as exc:
            self.message(["IMPORT FAILED", str(exc)[:38]], 5)

    def case_jobs(self) -> None:
        import jobs
        sel = 0
        while True:
            items = jobs.all()[-6:]
            lines = [f"JOBS // {len(items)}"]
            for i, job in enumerate(items):
                marker = ">" if i == sel else " "
                lines.append(f"{marker}{str(job.get('label',''))[:14]:14} "
                             f"{str(job.get('status',''))[:8]}")
            if not items:
                lines.append("no jobs yet")
            lines.append("1 OUTPUT 2 CANCEL 3 PRUNE")
            self.screen.show(self.draw_lines(
                "JOBS", lines[:8], "FX MOVE 1/2/3 ACTION  ESC BACK"))
            k = self.read_key(0.15)
            if k in ("esc", "bs", "z"):
                return
            if items:
                idx = menu_index(k, len(items), sel)
                if idx is not None:
                    sel = idx
                elif k == "1":
                    job_id = str(items[sel].get("id", ""))
                    self.message(jobs.output(job_id).splitlines()[-7:] or ["no output"],
                                 10)
                elif k == "2":
                    job_id = str(items[sel].get("id", ""))
                    self.message(["CANCELLED" if jobs.cancel(job_id)
                                  else "NOT RUNNING"], 3)
                elif k == "3":
                    jobs.prune()
                    self.message(["OLD JOBS PRUNED"], 2)
            self.frame += 1

    def case_report(self, fmt: str) -> None:
        import reports
        try:
            path = reports.build(fmt)
            self.message([f"REPORT {fmt.upper()} READY",
                          str(path)[:38]], 5)
        except Exception as exc:
            self.message(["REPORT FAILED", str(exc)[:38]], 5)

    def case_bundle(self) -> None:
        import case
        try:
            path = case.bundle()
            self.message(["EVIDENCE BUNDLE",
                          str(path)[:38]], 5)
        except Exception as exc:
            self.message(["BUNDLE FAILED", str(exc)[:38]], 5)

    def case_diagnostics(self) -> None:
        import diagnostics
        try:
            self.message(diagnostics.collect(self)[:7], 30)
        except Exception as exc:
            self.message(["DIAGNOSTICS FAILED", str(exc)[:38]], 5)

    def case_playbooks(self) -> None:
        import playbooks
        names = list(playbooks.PLAYBOOKS)
        sel = 0
        while True:
            self.screen.show(self.draw_menu(
                "PLAYBOOKS", names, sel, "FX MOVE OK RUN ESC BACK"))
            k = self.read_key(0.15)
            idx = menu_index(k, max(1, len(names)), sel)
            if idx is not None:
                sel = idx
            elif k in ("esc", "bs", "z"):
                return
            elif k in ("ok", "c", "l") and names:
                try:
                    results = playbooks.run(names[sel], launcher=self,
                                            confirm=True)
                    self.message(results[:7] or ["PLAYBOOK DONE"], 10)
                except Exception as exc:
                    self.message(["PLAYBOOK FAILED", str(exc)[:38]], 6)
            self.frame += 1

    def show_case(self) -> None:
        sel = 0
        while True:
            footer = "FX MOVE OK SELECT ESC BACK"
            try:
                footer = (self.case_status_lines()[0][:26] + "  " + footer)
            except Exception:
                pass
            self.screen.show(self.draw_menu(
                "CASE FILE", CASE_ITEMS, sel, footer))
            k = self.read_key(0.15)
            idx = menu_index(k, len(CASE_ITEMS), sel)
            if idx is not None:
                sel = idx
            elif k in ("esc", "bs", "z"):
                return
            elif k in ("ok", "c", "l"):
                choice = sel
                if choice == 0:
                    self.case_start()
                elif choice == 1:
                    import case
                    stopped = case.stop()
                    self.message(["CASE CLOSED",
                                  str((stopped or {}).get("name", ""))[:38]], 3)
                elif choice == 2:
                    self.message(self.case_status_lines(), 12)
                elif choice == 3:
                    self.case_add_scope()
                elif choice == 4:
                    self.case_note()
                elif choice == 5:
                    self.case_import()
                elif choice == 6:
                    self.case_jobs()
                elif choice == 7:
                    self.case_report("md")
                elif choice == 8:
                    self.case_report("html")
                elif choice == 9:
                    self.case_report("pdf")
                elif choice == 10:
                    self.case_bundle()
                elif choice == 11:
                    self.case_diagnostics()
                elif choice == 12:
                    self.case_playbooks()
                else:
                    return
            self.frame += 1

    def show_sound(self) -> None:
        """Settings switch for quiet, generated UI feedback."""
        while True:
            state = self.sound.state()
            enable = "ON" if state["enabled"] else "OFF"
            status = self.sound_status or "3 PLAYS TEST CUE"
            self.screen.show(self.draw_lines("SOUND", [
                "AUDIO FEEDBACK",
                f"SOUND {enable}",
                f"VOLUME {state['volume']}% SOFTVOL",
                f"TEST {status}",
                "OK TOGGLE  1 VOL-  2 VOL+",
                "3 TEST  ESC BACK",
            ], "OK TOGGLE  1/2 VOLUME  3 TEST  ESC BACK"))
            k = self.read_key(0.15)
            if k in ("esc", "bs", "z", "h"):
                return
            if k in ("ok", "c", "l"):
                enabled = not state["enabled"]
                self.sound.set_enabled(enabled)
                self.play_sound("select" if enabled else "back")
            elif k in ("1", "voldown"):
                self.sound.set_volume(state["volume"] - 10)
                self.play_sound("nav")
            elif k in ("2", "volup"):
                self.sound.set_volume(state["volume"] + 10)
                self.play_sound("nav")
            elif k == "3":
                _played, self.sound_status = self.sound.test("scan")
            self.frame += 1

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
                    WifiTools(screen=self.screen, keys=self.keys,
                              sound=self.sound).run()
                elif choice == 3:
                    self.show_system_info()
                elif choice == 4:
                    self.keyboard_test()
                elif choice == 5:
                    self.show_ota()
                elif choice == 6:
                    self.show_web_status()
                elif choice == 7:
                    self.show_sound()
                elif choice == 8:
                    # Hand control back to the run loop so the wizard (or the
                    # PIN lock it may create) actually gets drawn.
                    self.start_setup(cancelable=True)
                    return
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
            except (TypeError, ValueError):
                strength = 0
            if ssid not in found or strength > int(found[ssid][1] or 0):
                # Store the parsed number so duplicate/sort paths cannot crash
                # on nmcli's occasional '--' or malformed signal values.
                found[ssid] = (ssid, str(strength), security)
        return sorted(found.values(), key=lambda n: -int(n[1] or 0))[:8]

    def draw_networks(self, nets: list[tuple[str, str, str]], sel: int) -> Image.Image:
        img, d = self.base("WIFI SCAN")
        if not nets:
            d.text((8, BAR + 20), "No networks found", font=font(11), fill=WHITE)
        for i, (ssid, signal, security) in enumerate(nets):
            y = BAR + 5 + i * 15
            if i == sel:
                d.rectangle((4, y - 2, W - 4, y + 13), fill=SELECT)
                d.rectangle((4, y - 2, W - 4, y + 13), outline=GREEN)
            d.text((8, y), ssid[:18], font=font(10, bold=i == sel),
                   fill=GREEN if i == sel else WHITE)
            d.text((190, y), f"{signal:>3}%", font=font(10), fill=CYAN)
            d.text((228, y), ("SEC" if security and security != "--" else "OPEN"),
                   font=font(9), fill=AMBER if security and security != "--" else SOFT)
        self.footer(d, "FX/JK SELECT   OK CONNECT   ESC/Z BACK")
        return img

    def wifi_scan_connect(self) -> str | None:
        self.play_sound("scan")
        self.message(["SCANNING WIFI...", "please wait"], seconds=1)
        nets = self.wifi_scan()
        self.play_sound("done" if nets else "error")
        if not nets:
            self.message(["NO NETWORKS FOUND", "try again later"], seconds=3)
            return None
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
                password = None
                if secured:
                    password = self.text_entry(f"PASS: {ssid[:16]}", mask=True)
                    if password is None:
                        continue
                result = self.connect_wifi(ssid, security, password)
                self.message([f"CONNECT {ssid[:22]}", result[:80] or "done",
                              "saved / autoconnect on"], seconds=4)
                return ssid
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
        """Return an app index for number/letter shortcuts."""
        return SHORTCUTS.get(key)

    def panel_entries(self) -> list[int]:
        """App indices contained in the currently focused dashboard panel."""
        return [APP_INDEX[k] for k in DASHBOARD[self.selected][5]]

    @staticmethod
    def panel_for_app(key: str) -> int:
        """Keep the dashboard focus near a directly launched shortcut app."""
        for i, panel in enumerate(DASHBOARD):
            if key in panel[5]:
                return i
        return 0

    def open_panel(self) -> None:
        """Tile-grid OK: drill into the focused panel or open its only app."""
        entries = self.panel_entries()
        if len(entries) == 1:
            self.open_item(entries[0])
            return
        self.panel_item = 0
        self.mode = "panel"

    def open_item(self, index: int | None = None) -> None:
        """Open the selected app in a panel menu and restore home afterwards."""
        entries = self.panel_entries()
        if not entries:
            return
        if index is None:
            index = entries[self.panel_item % len(entries)]
        self.mode = "home"
        self.launch(index)

    def navigate(self, key: str) -> int | None:
        """D-pad movement: icon pages or entries inside an open panel."""
        if self.mode == "panel":
            count = len(self.panel_entries())
            if not count:
                return None
            if key in ("up", "k", "i", "f", "pgup", "left", "h", "z"):
                return (self.panel_item - 1) % count
            if key in ("down", "j", "m", "x", "right", "l", "c", "pgdn"):
                return (self.panel_item + 1) % count
            return None

        count = len(DASHBOARD)
        page = self.page
        col = self.selected % PANEL_COLS
        row = (self.selected % PANEL_PAGE_SIZE) // PANEL_COLS
        if key in ("tab", "pgdn"):
            page = (page + 1) % PANEL_PAGES
        elif key == "pgup":
            page = (page - 1) % PANEL_PAGES
        elif key in ("up", "k", "i", "f"):
            row = (row - 1) % PANEL_ROWS
        elif key in ("down", "j", "m", "x"):
            row = (row + 1) % PANEL_ROWS
        elif key in ("left", "h", "z"):
            col = (col - 1) % PANEL_COLS
        elif key in ("right", "l", "c"):
            col = (col + 1) % PANEL_COLS
        else:
            return None
        # Only the visible page is side state; the caller owns ``selected``.
        self.page = page
        index = page * PANEL_PAGE_SIZE + row * PANEL_COLS + col
        # Keep focus on a real tile if a future page is deliberately sparse.
        return min(index, min((page + 1) * PANEL_PAGE_SIZE, count) - 1)

    def launch(self, index: int) -> None:
        _label, _glyph, _color, key, cls = APPS[index]
        if key == "settings":
            self.show_settings()
            return
        if key == "payloads":
            self.show_payloads()
            return
        if key == "terminal":
            self.show_terminal()
            return
        if key == "apps":
            self.show_apps()
            return
        if key == "update":
            self.show_ota()
            return
        if key == "case":
            self.show_case()
            return
        if cls is not None:
            # Share the live LCD and keyboard on both the physical card and a
            # virtual web session. Apps with injected resources never close
            # them, so the launcher keeps ownership and can draw the next frame
            # immediately after the app returns.
            try:
                cls(screen=self.screen, keys=self.keys,
                    sound=self.sound).run()
            except Exception as exc:
                debug(f"app {key} failed: "
                      f"{type(exc).__name__}: {exc}")
                try:
                    self.message(["APP ERROR", str(exc)[:38],
                                  "OK/ESC BACK"], seconds=5)
                except Exception:
                    pass
            return
        if key == "store":
            if self.virtual:
                self.message(["STORE ON DEVICE",
                              "Use cardputer to install",
                              "apps, then reopen APPS",
                              "OK/ESC BACK"], seconds=4)
                return
            self.ensure_apt_lists()
            self.release()
            try:
                subprocess.run([STORE_BIN], cwd="/usr/share/APPLaunch",
                               timeout=3600)
            except Exception:
                pass
            finally:
                self.acquire()

    def background_status(self) -> None:
        """Network work must never delay the first frame or a keypress."""
        if not self.virtual:
            try:
                self.ensure_saved_wifi()  # rejoin remembered networks on boot
            except Exception as exc:
                debug(f"wifi rejoin failed: {exc}")
        while True:
            try:
                self.refresh_status()
                self.status_at = time.monotonic()
            except Exception as exc:
                debug(f"status refresh failed: {exc}")
            time.sleep(STATUS_INTERVAL)

    def run(self) -> None:
        threading.Thread(target=self.background_status,
                         name="darkcard-status", daemon=True).start()
        if not self.virtual:
            try:
                rolled_back = ota.maybe_rollback()
                if rolled_back:
                    debug(f"ota rollback applied: {rolled_back}")
            except Exception as exc:
                debug(f"ota rollback check failed: {exc}")
        try:
            first = True
            while True:
                self.screen.show(self.draw_active())
                if first and not self.virtual:
                    # Exact handoff: stop the boot GIF only after our first
                    # frame is on the LCD, not after a fixed timer.
                    try:
                        READY_FLAG.touch(exist_ok=True)
                    except OSError:
                        pass
                    try:
                        ota.mark_boot_ok()
                    except Exception as exc:
                        debug(f"ota boot marker failed: {exc}")
                    self.play_sound("boot")
                    first = False
                k = self.read_key(0.15)
                if k:
                    self.note_key(k)
                    if self.mode == "setup":
                        self.handle_setup_key(k)
                        continue
                    if self.mode == "lock":
                        self.handle_lock_key(k)
                        continue
                    idx = self.shortcut(k)
                    if idx is not None:
                        self.mode = "home"
                        self.panel_item = 0
                        self.selected = self.panel_for_app(APPS[idx][3])
                        self.page = self.selected // PANEL_PAGE_SIZE
                        self.launch(idx)
                        continue
                    if self.mode == "panel":
                        if k in ("esc", "bs"):
                            self.mode = "home"
                            self.panel_item = 0
                        elif k in ("ok", "enter"):
                            self.open_item()
                        else:
                            item = self.navigate(k)
                            if item is not None:
                                self.panel_item = item
                    else:
                        panel = self.navigate(k)
                        if panel is not None:
                            self.selected = panel
                            self.page = panel // PANEL_PAGE_SIZE
                        elif k in ("ok", "enter"):
                            self.open_panel()
                        elif k in ("esc", "bs"):
                            self.selected = 0
                            self.page = 0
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
    args = sys.argv[1:]
    try:
        Path(DEBUG_LOG).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        ui = Launcher()
        debug(f"start fb={ui.screen.path} keyboard={ui.keys.path} "
              f"paths={ui.keys.paths} args={args}")
        try:
            if "--terminal" in args:
                ui.show_terminal()
            else:
                ui.run()
        finally:
            try:
                ui.keys.close()
            except Exception:
                pass
            try:
                ui.screen.clear()
                ui.screen.close()
            except Exception:
                pass
    except Exception:
        import traceback
        debug("ERROR " + traceback.format_exc().replace("\n", " | "))
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
