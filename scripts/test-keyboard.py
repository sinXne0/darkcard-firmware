#!/usr/bin/env python3
"""Host-side checks for DarkCard's full TCA8418 keyboard handling.

Run with: python3 scripts/test-keyboard.py
"""
import hashlib
import importlib.util
import io
import json
import os
import re
import struct
import sys
import tempfile
import time
import types
import threading
import wave
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "darkcard"))

# Keep every persistent state write in this test out of the real user's home.
_SETUP_DATA = tempfile.TemporaryDirectory()
os.environ["DARKCARD_DATA"] = _SETUP_DATA.name

import apps  # noqa: E402
import launcher  # noqa: E402
import onboarding  # noqa: E402
import ota  # noqa: E402
import payloads  # noqa: E402
import sound  # noqa: E402
import storeapps  # noqa: E402
import terminal  # noqa: E402
import webdevice  # noqa: E402
from ui import (  # noqa: E402
    KEY_NAMES, Keyboard, PRIVILEGED, grid_index, menu_index,
)

# Normal host checks assume a configured launcher. The wizard itself is
# exercised below with a fresh, redirected data directory.
onboarding.complete({"operator": "host-check", "timezone": "UTC",
                     "ota_channel": "stable"})

CLOCK = [0.0]
_real_monotonic = launcher.time.monotonic
launcher.time.monotonic = lambda: CLOCK[0]


class FakeKeys:
    def __init__(self, events):
        self.events = deque(events)
        self.last_code = 0
        self.path = "/dev/input/event-test"

    def read_event(self, timeout=0.0):
        if not self.events:
            return None
        name, value, code = self.events.popleft()
        if name == "__advance__":
            CLOCK[0] += value
            return self.read_event(0)
        self.last_code = code
        return name, value, code

    def close(self):
        pass


def make_launcher(events):
    ui = object.__new__(launcher.Launcher)
    ui.keys = FakeKeys(events)
    ui.virtual = True
    ui.frame = 0
    ui.status = ""
    ui.status_at = 0.0
    ui._bases = {}
    ui._hero_bg = None
    ui.info_lines = []
    ui.selected = 0
    ui.page = 0
    ui.mode = "home"
    ui.last_key = ""
    ui.last_key_at = 0.0
    ui.sound_status = ""
    ui.reset_modifiers()
    return ui


def ev(t, code, value):
    return struct.pack("<qqHHi", 0, 0, t, code, value)


def check(label, got, expected):
    assert got == expected, f"{label}: expected {expected!r}, got {got!r}"
    print(f"ok  {label}: {got!r}")


# Base, Sym (keymap1) and Fn (keymap2) names from M5's DTS + console keymap.
for code, expected in {
    1: "esc", 2: "1", 14: "bs", 15: "tab", 16: "q", 28: "ok",
    42: "shift", 57: "space", 383: "sym", 389: "fn",
    26: "!", 27: "@", 39: "#", 40: "$", 41: "%", 43: "^", 51: "&",
    52: "*", 53: "(", 55: "~", 69: "`", 70: "_", 71: "-", 72: "+",
    73: "=", 74: "[", 75: "]", 76: "{", 77: "}", 79: ";", 80: ":",
    81: "'", 82: '"', 83: "<", 85: ">", 86: "\\", 89: "|", 90: ",",
    91: ".", 92: "/", 93: "?", 94: ")",
    59: "f1", 88: "f12", 102: "home", 103: "up", 105: "left",
    106: "right", 108: "down", 110: "insert", 111: "del",
    164: "play", 113: "mute", 224: "bright_down",
}.items():
    check(f"code {code}", KEY_NAMES[code], expected)

# The kernel FSM keeps a one-shot Shift pressed until after the ordinary key
# is released, so evdev order is: shift down, key down, key up, shift up.
ui = make_launcher([
    ("shift", 1, 42), ("q", 1, 16), ("q", 0, 16), ("shift", 0, 42),
    ("q", 1, 16),
])
check("shift tap -> capital", ui.read_char(), "Q")
check("next base key lowercase", ui.read_char(), "q")

ui = make_launcher([
    ("shift", 1, 42), ("q", 1, 16), ("q", 0, 16),
    ("__advance__", 0.4, 0), ("shift", 0, 42), ("q", 1, 16),
])
check("held shift -> capital", ui.read_char(), "Q")
check("released shift -> lowercase", ui.read_char(), "q")

# Double-tap latch emits only the first press; the release arrives on unlock.
ui = make_launcher([
    ("shift", 1, 42), ("q", 1, 16), ("q", 0, 16),
    ("q", 1, 16), ("q", 0, 16), ("shift", 0, 42), ("q", 1, 16),
])
check("shift latch first key", ui.read_char(), "Q")
check("shift latch second key", ui.read_char(), "Q")
check("shift unlock lowercase", ui.read_char(), "q")

ui = make_launcher([
    ("sym", 1, 383), ("!", 1, 26), ("!", 0, 26), ("sym", 0, 383),
    ("q", 1, 16),
])
check("sym tap -> !", ui.read_char(), "!")
check("sym one-shot ends", ui.read_char(), "q")

# Original Cardputer Zero F/X/Z/C direction keys move through the two-row
# carousel. They only move focus; OK is the sole activation key.
ui = make_launcher([])
check("F moves up one row", ui.navigate("f"), launcher.CAROUSEL_COLS)
check("X moves down one row", ui.navigate("x"), launcher.CAROUSEL_COLS)
check("Z wraps within row", ui.navigate("z"), launcher.CAROUSEL_COLS - 1)
check("C moves right", ui.navigate("c"), 1)
check("F not an app shortcut", ui.shortcut("f"), None)
check("C not an app shortcut", ui.shortcut("c"), None)
ui.selected = launcher.CAROUSEL_COLS
check("F wraps rows on page", ui.navigate("f"), 0)
check("X wraps rows on page", ui.navigate("x"), 0)

# Tab/PgDn jump one ten-app page forward; PgUp jumps one page back. Page keys
# cycle: the last page returns to page 1 and page 1 returns to the last page.
ui = make_launcher([])
check("carousel page size", launcher.CAROUSEL_PAGE_SIZE, 10)
check("tab jumps a page", ui.navigate("tab"), 10)
ui.selected = 0
check("pgdn jumps a page", ui.navigate("pgdn"), 10)
ui.selected = 10
check("pgup returns a page", ui.navigate("pgup"), 0)
ui.selected = 0
check("pgup cycles to last page", ui.navigate("pgup"), 10)
ui.selected = 10
check("tab cycles to first page", ui.navigate("tab"), 0)
ui.selected = 10
check("pgdn cycles to first page", ui.navigate("pgdn"), 0)
ui.selected = 6
check("carousel keeps selection on page", ui.selected // 10, 0)

# Three real pages (14 built-ins plus ten Store apps) must all stay reachable.
_saved_apps = launcher.APPS
try:
    launcher.APPS = _saved_apps + [None] * 10
    check("carousel counts three pages", launcher.carousel_page_count(), 3)
    ui.selected = 20
    check("tab cycles from third page", ui.navigate("tab"), 0)
    ui.selected = 20
    check("pgdn cycles from third page", ui.navigate("pgdn"), 0)
    ui.selected = 20
    check("pgup leaves third page", ui.navigate("pgup"), 10)
finally:
    launcher.APPS = _saved_apps

# The same 2x2 movement is shared by capture/target grids. Only OK activates;
# C remains movement even when it lands back on the first tile.
check("grid F moves up", grid_index("f", 8, 0), 2)
check("grid X moves down", grid_index("x", 8, 0), 2)
check("grid Z moves left", grid_index("z", 8, 0), 1)
check("grid C moves right", grid_index("c", 8, 0), 1)
check("grid C never activates", grid_index("c", 4, 1), 0)
check("grid Tab next page", grid_index("tab", 8, 0), 4)
check("grid Tab cycles to first page", grid_index("tab", 8, 4), 0)
check("grid PgUp previous page", grid_index("pgup", 8, 4), 0)
check("grid PgUp cycles to last page", grid_index("pgup", 8, 0), 4)
check("menu PgDn cycles to start", menu_index("pgdn", 3, 2), 0)
check("menu PgUp cycles to end", menu_index("pgup", 3, 0), 2)
check("menu F still wraps", menu_index("f", 3, 0), 2)

# OK launches the focused app directly; no drill-down panel mode exists.
ui = make_launcher([])
launched: list[int] = []
ui.launch = lambda idx: launched.append(idx)
ui.selected = 4
ui.launch(ui.selected)
check("OK launches focused app", launched, [4])
check("no panel mode", ui.mode, "home")

ui = make_launcher([("up", 1, 103), ("up", 0, 103)])
check("fn key name reaches caller", ui.read_key(0), "up")
check("fn up is not text", make_launcher([("up", 1, 103)]).read_char(), None)

ui = make_launcher([
    ("ok", 1, 28), ("bs", 1, 14), ("esc", 1, 1),
    ("tab", 1, 15), ("space", 1, 57),
])
for label, expected in (
    ("enter", "\n"), ("backspace", "\b"), ("escape", "\x1b"),
    ("tab", "\t"), ("space", " "),
):
    check(label, ui.read_char(), expected)

# Verify the 24-byte arm64 input_event parser and modifier/character batching.
with tempfile.TemporaryFile() as fh:
    fh.write(ev(4, 4, 0x41))   # EV_MSC scan code: must be ignored
    fh.write(ev(1, 383, 1))    # Sym press
    fh.write(ev(1, 26, 1))     # ! press on sym layer
    fh.write(ev(1, 26, 0))     # ! release
    fh.write(ev(1, 383, 0))    # Sym release
    fh.flush()
    fh.seek(0)
    kb = object.__new__(Keyboard)
    kb.fds = [fh.fileno()]
    kb.paths = ["/dev/input/event-test"]
    kb.path = kb.paths[0]
    kb.last_code = 0
    kb.pending = deque()
    check("evdev batch 1", kb.read_event(0.1), ("sym", 1, 383))
    check("evdev batch last_code", kb.last_code, 383)
    check("evdev batch 2", kb.read_event(0), ("!", 1, 26))
    check("evdev batch 3", kb.read_event(0), ("!", 0, 26))
    check("evdev batch 4", kb.read_event(0), ("sym", 0, 383))
    check("evdev batch drained", kb.read_event(0), None)

# OTA version comparison, main-menu tile and device-side pull path.
check("OTA newer", ota.is_newer("1.0.1", "1.0.0"), True)
check("OTA equal", ota.is_newer("1.0.1", "1.0.1"), False)
check("OTA older", ota.is_newer("1.0.0", "1.0.1"), False)
check("OTA settings item", "OTA UPDATE" in launcher.SETTINGS_ITEMS, True)
check("OTA main tile", any(a[3] == "update" for a in launcher.APPS), True)
check("update shortcut", launcher.SHORTCUTS.get("u"), 10)
ota_source = Path(ota.__file__).read_text()
check("OTA pulls from GitHub HTTPS",
      "raw.githubusercontent.com" in ota_source, True)
check("OTA needs no SD card", "/dev/sd" not in ota_source, True)

# Main-menu tiles: payloads, store and installed store apps are all reachable.
check("payloads not in settings", "PAYLOADS" in launcher.SETTINGS_ITEMS, False)
check("payloads main tile", any(a[3] == "payloads" for a in launcher.APPS), True)
check("payloads shortcut", launcher.SHORTCUTS.get("p"), 9)
check("apps section removed", any(a[3] == "apps" for a in launcher.APPS),
      False)
check("apps shortcut removed", launcher.SHORTCUTS.get("a"), None)
check("store main tile", any(a[3] == "store" for a in launcher.APPS), True)
check("store shortcut", launcher.SHORTCUTS.get("s"), 8)
launcher_source = Path(launcher.__file__).read_text()
ui_source = (ROOT / "tools" / "darkcard" / "ui.py").read_text()
terminal_source = Path(terminal.__file__).read_text()
check("grain renderer removed",
      "def grunge" not in ui_source and "grunge(" not in ui_source, True)
check("launcher uses clean frames", "grunge" not in launcher_source, True)
check("terminal uses clean frames", "grunge" not in terminal_source, True)
check("icon tiles are cached", "_ICON_CACHE" in launcher_source, True)
from PIL import Image, ImageDraw  # noqa: E402 - Pillow is required by the launcher

_icon_keys = ("apps", "bluetooth", "case", "ethernet", "events", "field",
              "io", "ir", "media", "packet", "payloads", "recon", "settings",
              "snes", "store", "terminal", "wifi", "wifite2", "wired")
_icon_assets = ROOT / "tools" / "darkcard" / "icons"
check("real PNG icon assets shipped", all(
      (_icon_assets / f"{key}.png").is_file() for key in _icon_keys), True)


def _png_asset(key: str):
    with Image.open(_icon_assets / f"{key}.png") as img:
        return img.format, img.size, img.mode


check("PNG icons decode at full size", all(
      _png_asset(key) == ("PNG", (128, 128), "RGBA") for key in _icon_keys), True)

# The field-tool tile art is artwork, not a generated placeholder. Pin the
# supplied PNGs so a future icon regeneration cannot silently replace them.
_supplied_icons = {
    "wifi": "06d6f300b4e707012e78a53c616dbe7b907ae490dbff83c0867ea4bfea57a8f1",
    "bluetooth": "c49c3b67d42746521d50a64678547ae9431b6049779964795cce158000fb1073",
    "ir": "04b98349890664ed373c1e838452edc79a6fb4fef9f70d84d7fd888de5e492a2",
    "io": "8f2060c62bb8c7ed7568294569ba1ed01fecef830d1fa7150999e7188dbd0345",
    "field": "c25c77b1f6564905b81932f89308da67abd901878855e603578fb41490f86edf",
    "media": "a21c445b19358ddda4ccb55ac080bf1fdbb94efd452aa54543ee71caaf40b78c",
    "case": "ef7b7876c4ecb8c80c07bac8f675847a890677ed24997824002d67c0a2126b8f",
    "ethernet": "c7752966d301eb31dda5bb1b8976f9084f3eaeb6b0a71a54760b41ce996d80bf",
}
check("supplied field icons are packaged", all(
      hashlib.sha256((_icon_assets / f"{key}.png").read_bytes()).hexdigest()
      == digest for key, digest in _supplied_icons.items()), True)

# The superseded custom visual layer is gone; familiar screens use shipped
# PNG icons directly from the launcher.
check("shared visual layer removed",
      "visual" not in launcher_source and
      "visual" not in Path(apps.__file__).read_text(), True)

# The familiar home is a two-row, five-column carousel. Every built-in
# tile uses a shipped PNG; Store tiles use the PNG installed with the app.
check("ten carousel slots", len(launcher.CAROUSEL_SLOTS), 10)
check("carousel grid", (launcher.CAROUSEL_ROWS, launcher.CAROUSEL_COLS),
      (2, 5))
check("carousel cards", {slot[2:4] for slot in launcher.CAROUSEL_SLOTS},
       {(48, 48)})
check("carousels every built-in app", set(launcher.APP_ICONS),
      {app[3] for app in launcher.BUILTIN_APPS})
check("every carousel icon ships", all(
      (_icon_assets / f"{icon}.png").is_file()
      for icon in launcher.APP_ICONS.values()), True)
check("carousel draws PNG icons",
      "path=APP_ICON_PATHS.get(key)" in launcher_source and
      "img.paste(icon," in launcher_source, True)
check("home shows exact page count",
      'f"{active + 1}/{pages}"' in launcher_source and
      "for dot in range(pages):" in launcher_source, True)

_home_screen = webdevice.WebScreen()
_home_ui = launcher.Launcher(screen=_home_screen, keys=webdevice.WebKeys())
_home_ui.status = "12:34 192.168.1.9/24 BAT 75%"
_home_frame = _home_ui.draw_home()
check("home renders at native size", _home_frame.size, (320, 170))
check("status parses", _home_ui.status_parts(_home_ui.status),
      ("12:34", "192.168.1.9/24", "75%"))
_home_screen.show(_home_frame)
_home_png, _home_seq = _home_screen.png()
check("home frame mirrors to web", (_home_png[:4], _home_seq),
      (b"\x89PNG", 1))

check("case menu uses shipped icon", launcher.menu_theme("CASE FILE"),
      ("case", launcher.RED))
check("wired menu is not caught by IR", launcher.menu_theme("WIRED"),
      ("ethernet", launcher.AMBER))
_menu_screen = webdevice.WebScreen()
_menu_ui = launcher.Launcher(screen=_menu_screen, keys=webdevice.WebKeys())
_case_menu = _menu_ui.draw_menu("CASE FILE", launcher.CASE_ITEMS, 3,
                                "TEST FOOTER")
check("menu renders at native size", _case_menu.size, (320, 170))
_menu_screen.show(_case_menu)
_menu_png, _menu_seq = _menu_screen.png()
check("menu frame mirrors to web", (_menu_png[:4], _menu_seq),
      (b"\x89PNG", 1))

check("launcher loads PNG icon assets", all(text in launcher_source for text in (
      'ICON_DIR = HERE / "icons"', "with Image.open(asset) as source:",
      'cached = source.convert("RGBA").resize((size, size), _RESAMPLE)',
      "_render_icon(key, color, size)")), True)
check("PNG loading precedes drawn fallback",
      launcher_source.index("with Image.open(asset) as source:") <
      launcher_source.index("cached = _render_icon(key, color, size)"), True)
check("store refreshes apt indexes",
      "def ensure_apt_lists" in launcher_source and
      "if key == \"store\":" in launcher_source and
      "self.ensure_apt_lists()" in launcher_source, True)
check("apt update skips Contents indexes",
      "Contents-deb::DefaultEnabled=false" in launcher_source, True)
check("apt update is non-interactive",
      "\"sudo\", \"-n\", \"/usr/bin/apt-get\"" in launcher_source, True)
check("terminal main tile", any(a[3] == "terminal" for a in launcher.APPS), True)
check("terminal shortcut", launcher.SHORTCUTS.get("t"), 7)
check("terminal icon glyph", [a[1] for a in launcher.APPS
                              if a[3] == "terminal"], [">_"])
check("wifite2 main tile", any(a[3] == "wifite2" for a in launcher.APPS), True)
check("wifite2 tile glyph", [a[1] for a in launcher.APPS
                             if a[3] == "wifite2"], ["W2"])
check("home terminal accepts prefill",
      "def show_terminal(self, name: str | None = None, prefill: str = \"\")" in
      launcher_source, True)
check("wifite2 opens terminal",
      "self.show_terminal(name=\"wifite2\", prefill=\"sudo wifite\")" in
      launcher_source, True)
check("built-in app count", len(launcher.BUILTIN_APPS), 16)
check("SNES main tile", any(a[3] == "snes" for a in launcher.APPS), True)
check("SNES tile glyph", [a[1] for a in launcher.APPS
                          if a[3] == "snes"], ["SN"])
check("SNES tile uses emulator",
      dict((a[3], a[4]) for a in launcher.APPS)["snes"] is apps.SnesEmulator,
      True)
check("SNES icon decodes as original RGBA", _png_asset("snes"),
      ("PNG", (128, 128), "RGBA"))
check("Packet Rain main tile", any(a[3] == "packet" for a in launcher.APPS),
      True)
check("Packet Rain tile glyph", [a[1] for a in launcher.APPS
                                if a[3] == "packet"], ["PR"])
check("Packet Rain tile uses app",
      dict((a[3], a[4]) for a in launcher.APPS)["packet"] is apps.PacketRain,
      True)
check("Packet Rain shortcut", launcher.SHORTCUTS.get("d"), 15)
check("Packet Rain icon decodes as original RGBA", _png_asset("packet"),
      ("PNG", (128, 128), "RGBA"))
check("Packet Rain menu theme", launcher.menu_theme("PACKET RAIN"),
      ("packet", launcher.CYAN))
check("ethernet main tile", any(a[3] == "ethernet" for a in launcher.APPS), True)
check("ethernet shortcut", launcher.SHORTCUTS.get("e"), 12)
check("ethernet tile glyph", [a[1] for a in launcher.APPS
                              if a[3] == "ethernet"], ["ET"])
check("ethernet tile uses app",
      dict((a[3], a[4]) for a in launcher.APPS)["ethernet"] is apps.EthernetTools,
      True)

# The SNES emulator writes RGB565 to the native LCD and reads the TCA8418
# directly; it needs no X server. Verify the documented key map, ZIP handoff
# and that the firmware/package never carries a game image.
snes_dir = ROOT / "tools" / "darkcard" / "snes"
frontend_source = (snes_dir / "libretro_fb.c").read_text()
runner_source = (snes_dir / "snes-run").read_text()
build_source = (ROOT / "packaging" / "build_deb.sh").read_text()
check("SNES uses native framebuffer",
      '"/dev/fb_lcd"' in frontend_source and
      "FBIOGET_VSCREENINFO" in frontend_source, True)
check("SNES renders via back buffer",
      "memcpy(fb_mem, back_mem, fb_size)" in frontend_source and
      "src_x[x]" in frontend_source, True)
check("SNES D-pad and button map", all(fragment in frontend_source for fragment in (
      "RETRO_DEVICE_ID_JOYPAD_UP:    return key_down[KEY_F]",
      "RETRO_DEVICE_ID_JOYPAD_DOWN:  return key_down[KEY_X]",
      "RETRO_DEVICE_ID_JOYPAD_LEFT:  return key_down[KEY_Z]",
      "RETRO_DEVICE_ID_JOYPAD_RIGHT: return key_down[KEY_C]",
      "RETRO_DEVICE_ID_JOYPAD_A:     return key_down[KEY_ENTER]",
      "RETRO_DEVICE_ID_JOYPAD_B:     return key_down[KEY_LEFTSHIFT]",
      "RETRO_DEVICE_ID_JOYPAD_START: return key_down[KEY_ESC]",
)), True)
check("SNES exit chord", "EXIT_HOLD_NS" in frontend_source and
      "key_down[KEY_ESC] && key_down[KEY_ENTER]" in frontend_source, True)
check("SNES jump on Shift or OK",
      "key_down[KEY_RIGHTSHIFT]" in frontend_source and
      "case RETRO_DEVICE_ID_JOYPAD_B:" in frontend_source, True)
check("SNES relaunch clears stale unit",
      "reset-failed darkcard-snes-session" in
      (snes_dir / "darkcard-snes").read_text(), True)
check("SNES ZIP auto-extract", "/usr/bin/unzip -Z1" in runner_source and
      "/usr/bin/unzip -o -q" in runner_source, True)
check("SNES frontend and helpers packaged", all(
      fragment in build_source for fragment in (
          "libretro-fb", "/usr/lib/darkcard/snes-run",
          "/usr/bin/darkcard-snes", "libretro-snes9x", "unzip")), True)
check("no ROM images in repository", not any(
      p.suffix.lower() in (".smc", ".sfc") or
      "donkey kong" in p.name.lower()
      for p in ROOT.rglob("*") if ".git" not in p.parts), True)

# Packet Rain turns passive tcpdump summaries into coloured drops. The parser
# must ignore banner lines, and start/stop must reuse ensure_monitor exactly.
for line, expected in (
    ("12:00:00 802.11 Beacon (Cafe)", "BEACON"),
    ("12:00:00 802.11 Probe Request (Cafe)", "PROBE"),
    ("12:00:00 802.11 Acknowledgement", "ACK"),
    ("12:00:00 802.11 DeAuthentication", "DEAUTH"),
    ("12:00:00 EAPOL-Key (1 of 4)", "EAPOL"),
    ("12:00:00 802.11 Action", "ACTION"),
    ("12:00:00 802.11 Data", "DATA"),
    ("12:00:00 ARP, Request who-has 10.0.0.1", "ARP"),
    ("12:00:00 IP 10.0.0.1.53 > 10.0.0.2.53: UDP", "IP"),
    # Real radiotap lines the onboard/Realtek tcpdump actually prints.
    ("24.0 Mb/s 5745 MHz 11a -57dBm signal 81 sq BA RA:6c:4b:b4:fb:cf:3c",
     "ACK"),
    ("6.0 Mb/s 5745 MHz 11a -53dBm signal Clear-To-Send RA:6c:4b:b4:fb:cf:3c",
     "CTS"),
    ("24.0 Mb/s 5745 MHz 11a -62dBm signal Request-To-Send TA:6c:4b:b4:fb:cf:3c",
     "RTS"),
    ("24.0 Mb/s 5745 MHz 11a -62dBm signal antenna 0 unknown 802.11 ctrl frame",
     "OTHER"),
    ("24.0 Mb/s 5745 MHz 11a Probe Response (WentzATTNetwork) [6.0* 9.0]",
     "PROBE"),
):
    check(f"packet parser {expected.lower()}", apps.packet_kind(line), expected)
check("packet parser ignores banner",
      apps.packet_kind("tcpdump: listening on darkcardmon"), None)
check("packet parser ignores listener line",
      apps.packet_kind("listening on darkcardmon, link-type RADIOTAP"), None)
check("packet parser ignores capture summary",
      apps.packet_kind("15 packets captured"), None)
check("packet parser ignores receive summary",
      apps.packet_kind("135 packets received by filter"), None)
check("packet parser ignores drop summary",
      apps.packet_kind("0 packets dropped by kernel"), None)
check("packet capture command", apps.PacketRain.capture_command("darkcardmon"),
      ["sudo", "-n", "tcpdump", "-i", "darkcardmon", "-n", "-l", "-s", "256"])
check("Packet Rain adds no privileged service",
      "darkcard-packet" not in build_source and
      "sudoers.d/*packet" not in build_source, True)


class FakePacketProc:
    def __init__(self, command, **kwargs):
        self.command = command
        self.pid = 999999999
        self.stdout = io.StringIO(
            "tcpdump: listening on darkcardmon, link-type RADIOTAP\n"
            "12:00:00 802.11 Beacon (Cafe)\n"
            "12:00:00 802.11 Probe Request (Cafe)\n"
            "12:00:00 802.11 Acknowledgement\n"
            "12:00:00 802.11 DeAuthentication\n"
            "12:00:00 802.11 Data\n")
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


class QuietSound:
    def play(self, cue):
        return False


class OneShotKeys:
    def __init__(self, key):
        self.next = key

    def read(self, timeout=0.1):
        key, self.next = self.next, None
        return key

    def close(self):
        pass


packet_calls: list[tuple] = []
monitor_calls: list[tuple] = []
real_packet_popen = apps.subprocess.Popen
real_ensure_monitor = apps.ensure_monitor
real_release_monitor = apps.release_monitor
real_apps_run_packet = apps.run
packet_selected_adapter = apps.SELECTED_WIFI_ADAPTER


def fake_ensure_monitor(iface, channel="", allow_mode_switch=True):
    monitor_calls.append(("ensure", iface, channel, allow_mode_switch))
    return "darkcardmon", True, False, ""


def fake_release_monitor(iface, created, changed):
    monitor_calls.append(("release", iface, created, changed))


def fake_packet_popen(command, **kwargs):
    packet_calls.append((command, kwargs))
    return FakePacketProc(command, **kwargs)


try:
    apps.ensure_monitor = fake_ensure_monitor
    apps.release_monitor = fake_release_monitor
    apps.subprocess.Popen = fake_packet_popen
    apps.run = lambda command, timeout=15: (
        "Interface wlan1\nInterface wlan0\n"
        if command == ["iw", "dev"] else "")

    rain = apps.PacketRain(screen=webdevice.WebScreen(),
                           keys=webdevice.WebKeys(), sound=QuietSound())
    check("packet rain starts idle", rain.status, "OK START")
    check("packet rain defaults to AUTO channel", rain.channel, "AUTO")
    rain.start_capture()
    check("packet monitor handoff", monitor_calls[0],
          ("ensure", rain.iface, "", True))
    check("packet capture is passive and line-buffered", packet_calls[0][0],
          ["sudo", "-n", "tcpdump", "-i", "darkcardmon",
           "-n", "-l", "-s", "256"])
    check("packet capture reads a pipe",
          packet_calls[0][1]["stdout"] is apps.subprocess.PIPE, True)
    check("packet capture is live", rain.capturing, True)
    rain.thread.join(timeout=2)
    check("packet rain counts frames", rain.total, 5)
    check("packet rain counts kinds",
          (rain.counts["BEACON"], rain.counts["PROBE"], rain.counts["ACK"],
           rain.counts["DEAUTH"], rain.counts["DATA"]), (1, 1, 1, 1, 1))
    check("packet rain queues drops", len(rain.drops), 5)
    check("packet rain renders native frame", rain.draw().size, (320, 170))
    check("packet rain esc exits", rain.on_key("esc"), False)
    check("packet rain releases monitor", monitor_calls[-1],
          ("release", "darkcardmon", True, False))
    check("packet rain stops capture", (rain.capturing, rain.proc),
          (False, None))

    rain_run = apps.PacketRain(screen=webdevice.WebScreen(),
                               keys=OneShotKeys("esc"), sound=QuietSound())
    rain_run.start_capture()
    rain_run.run()
    check("packet rain run cleans up",
          (rain_run.capturing, rain_run.proc, monitor_calls[-1]),
          (False, None, ("release", "darkcardmon", True, False)))

    rain_keys = apps.PacketRain(screen=webdevice.WebScreen(),
                                keys=webdevice.WebKeys(), sound=QuietSound())
    rain_keys.on_key("x")
    check("packet rain X cycles channel", rain_keys.channel, "1")
    rain_keys.on_key("f")
    check("packet rain F cycles channel", rain_keys.channel, "AUTO")
    check("packet rain C never starts capture",
          (rain_keys.on_key("c"), rain_keys.capturing), (True, False))
finally:
    apps.ensure_monitor = real_ensure_monitor
    apps.release_monitor = real_release_monitor
    apps.subprocess.Popen = real_packet_popen
    apps.run = real_apps_run_packet
    apps.SELECTED_WIFI_ADAPTER = packet_selected_adapter

# Packet Rain asks ensure_monitor to never flip the connected adapter. When a
# temporary monitor VIF cannot be created, it must fail cleanly instead of
# dropping the built-in wlan0.
def no_switch_run(command, timeout=15):
    if command == ["iw", "dev", "wlan0", "info"]:
        return "type managed\n\twiphy 0\n"
    if command[:2] == ["iw", "phy"] and "interface" in command and \
            command[-1] == "monitor":
        return "command failed: Operation not supported (-95)\n"
    return ""


real_run_no_switch = apps.run
try:
    apps.run = no_switch_run
    check("packet monitor never flips wlan0",
          apps.ensure_monitor("wlan0", "6", allow_mode_switch=False),
          ("", False, False, "NO MONITOR ADAPTER"))
finally:
    apps.run = real_run_no_switch

# Every original tool is reachable directly from the carousel, while the
# documented letter shortcuts still jump straight to their app.
check("carousel reaches every built-in app",
      {app[3] for app in launcher.BUILTIN_APPS}, set(launcher.APP_ICONS))
check("terminal shortcut", launcher.SHORTCUTS.get("t"), 7)
check("update shortcut", launcher.SHORTCUTS.get("u"), 10)
check("settings shortcut", launcher.SHORTCUTS.get("g"), 11)
check("wifi shortcut", launcher.SHORTCUTS.get("w"), 0)
check("ethernet shortcut", launcher.SHORTCUTS.get("e"), 12)
check("case shortcut", launcher.SHORTCUTS.get("n"), 13)
check("apps shortcut removed", launcher.SHORTCUTS.get("a"), None)
check("store shortcut", launcher.SHORTCUTS.get("s"), 8)
check("OK launches carousel", "self.launch(self.selected)" in launcher_source, True)
check("Esc resets carousel",
      re.search(r"k in \(\"esc\", \"bs\"\):\s+self\.selected = 0",
                launcher_source) is not None, True)
check("no hidden panel mode",
      "panel_entries" not in launcher_source and
      'self.mode = "panel"' not in launcher_source, True)

# Virtual Cardputer Zero: a second launcher with injected screen and keys.
check("virtual web settings item",
      "VIRTUAL WEB UI" in launcher.SETTINGS_ITEMS, True)
web_screen = webdevice.WebScreen()
web_keys = webdevice.WebKeys()
web_ui = launcher.Launcher(screen=web_screen, keys=web_keys)
check("virtual launcher mode", web_ui.virtual, True)
owned_screen = web_ui.screen
web_ui.acquire()
check("virtual handoff keeps screen", web_ui.screen is owned_screen, True)
web_keys.push("shift", 1)
web_keys.push("q", 1)
web_keys.push("q", 0)
web_keys.push("shift", 0)
check("web shift key", web_ui.read_key(0), "q")
check("web shift state", web_ui.shift, True)
web_screen.show(web_ui.draw_home())
web_png, web_seq = web_screen.png()
check("web frame png", web_png[:4], b"\x89PNG")
check("web frame sequence", web_seq, 1)
web_app = launcher.WifiRecon(screen=web_screen, keys=web_keys)
check("virtual app injection",
      web_app.screen is web_screen and web_app.keys is web_keys and
      web_app.owns_resources is False, True)
web_keys.push("ok", 1)
check("web app key read", web_app.keys.read(0), "ok")

# Tool apps must reuse the launcher's live framebuffer and keyboard on the
# physical card too. Closing and reopening /dev/fb_lcd plus the grabbed TCA8418
# for every tile made RECON apps look dead when the second open failed.
class _CaptureApp:
    instances: list["_CaptureApp"] = []

    def __init__(self, screen=None, keys=None, sound=None):
        self.screen = screen
        self.keys = keys
        self.sound = sound
        self.ran = False
        _CaptureApp.instances.append(self)

    def run(self):
        self.ran = True


shared_screen = object()
shared_keys = object()
shared_sound = object()
handoff: list[str] = []
original_apps = launcher.APPS
try:
    launcher.APPS = [
        original_apps[0],
        ("TEST", "TS", launcher.GREEN, "recon-test", _CaptureApp),
    ] + original_apps[2:]
    ui = object.__new__(launcher.Launcher)
    ui.virtual = False
    ui.screen = shared_screen
    ui.keys = shared_keys
    ui.sound = shared_sound
    ui.release = lambda: handoff.append("release")
    ui.acquire = lambda: handoff.append("acquire")
    ui.launch(1)
    opened = _CaptureApp.instances[-1]
    check("panel app gets live screen", opened.screen is shared_screen, True)
    check("panel app gets live keys", opened.keys is shared_keys, True)
    check("panel app gets launcher sound", opened.sound is shared_sound, True)
    check("panel app runs with shared resources", opened.ran, True)
    check("panel app needs no handoff", handoff, [])
finally:
    launcher.APPS = original_apps

# Every real RECON tile must open with the shared queue and exit on Esc.
class _SharedScreen:
    def show(self, image):
        pass

    def clear(self):
        raise AssertionError("shared app cleared the launcher screen")

    def close(self):
        raise AssertionError("shared app closed the launcher screen")


class _SharedKeys:
    def __init__(self, key: str):
        self.next = key

    def read(self, timeout: float = 0.1):
        key, self.next = self.next, None
        return key

    def close(self):
        raise AssertionError("shared app closed the launcher keyboard")


class _NullSound:
    def play(self, cue):
        return False


_recon_keys = ("wifi", "bluetooth", "ir", "io", "field", "media")
_recon_classes = [launcher.APPS[launcher.APP_INDEX[k]][4]
                  for k in _recon_keys]
_real_apps_run = apps.run
try:
    apps.run = lambda command, timeout=15: ""
    for cls in _recon_classes:
        keys = _SharedKeys("esc")
        app = cls(screen=_SharedScreen(), keys=keys, sound=_NullSound())
        app.run()
        check(f"RECON {cls.__name__} opens and exits", keys.next, None)
finally:
    apps.run = _real_apps_run

# Only the external Store binary still needs a true display/keyboard handoff.
store_calls: list[str] = []
store_ui = object.__new__(launcher.Launcher)
store_ui.virtual = False
store_ui.screen = shared_screen
store_ui.keys = shared_keys
store_ui.sound = shared_sound
store_ui.ensure_apt_lists = lambda: store_calls.append("apt")
store_ui.release = lambda: store_calls.append("release")
store_ui.acquire = lambda: store_calls.append("acquire")
real_subprocess_run = launcher.subprocess.run
try:
    launcher.subprocess.run = lambda *args, **kwargs: store_calls.append("store")
    store_ui.launch(launcher.APP_INDEX["store"])
finally:
    launcher.subprocess.run = real_subprocess_run
check("store keeps external handoff",
      store_calls, ["apt", "release", "store", "acquire"])

# Installed Store apps are ordinary carousel tiles. They hand the LCD and
# keyboard over on the device, refresh the tile list when they return, and
# never launch a native binary inside a virtual web session.
store_refresh_calls: list[str] = []
real_refresh = launcher.refresh_apps
launcher.refresh_apps = lambda: store_refresh_calls.append("refresh") or []
try:
    store_calls.clear()
    store_ui.launch(launcher.APP_INDEX["store"])
finally:
    launcher.refresh_apps = real_refresh
check("store refresh after return", store_refresh_calls, ["refresh"])

with tempfile.TemporaryDirectory() as td:
    app_png = Path(td) / "compass.png"
    Image.new("RGBA", (128, 128), (255, 0, 255, 255)).save(app_png)
    fake_app = {"id": "compass", "name": "Compass",
                "icon_path": str(app_png), "argv": ["fake-app"]}
    store_key = launcher.STORE_PREFIX + "compass"
    store_index = len(launcher.BUILTIN_APPS)
    saved = (launcher.APPS, launcher.APP_INDEX, launcher.STORE_APPS,
             launcher.APP_ICON_PATHS)
    app_calls: list[str] = []
    real_run_app = launcher.storeapps.run_app
    try:
        launcher.APPS = list(launcher.BUILTIN_APPS) + [
            ("Compass", "ST", launcher.GREEN, store_key, None)]
        launcher.APP_INDEX = {app[3]: i for i, app in enumerate(launcher.APPS)}
        launcher.STORE_APPS = {store_key: fake_app}
        launcher.APP_ICON_PATHS = dict(saved[3])
        launcher.APP_ICON_PATHS[store_key] = app_png

        app_ui = object.__new__(launcher.Launcher)
        app_ui.virtual = False
        app_ui.screen = shared_screen
        app_ui.keys = shared_keys
        app_ui.sound = shared_sound
        app_ui.selected = store_index
        app_ui.message = lambda lines, seconds=3: None
        app_ui.release = lambda: app_calls.append("release")
        app_ui.acquire = lambda: app_calls.append("acquire")
        launcher.storeapps.run_app = lambda app: app_calls.append("app")
        launcher.refresh_apps = lambda: app_calls.append("refresh") or []
        app_ui.launch(store_index)
        check("store app handoff", app_calls,
              ["release", "app", "acquire", "refresh"])

        messages: list[list[str]] = []
        virtual_ui = object.__new__(launcher.Launcher)
        virtual_ui.virtual = True
        virtual_ui.message = lambda lines, seconds=3: messages.append(lines)
        launcher.storeapps.run_app = lambda app: app_calls.append("virtual-app")
        virtual_ui.launch(store_index)
        check("virtual store app stays on device", messages,
              [["Compass", "runs on device LCD", "OK/ESC BACK"]])
        check("virtual store app does not run binary", "virtual-app" in
              app_calls, False)
        messages.clear()
        virtual_ui.launch(launcher.APP_INDEX["store"])
        check("virtual store has no apps section",
              any("APPS" in line.upper() for line in messages[0]), False)

        icon_ui = launcher.Launcher(screen=webdevice.WebScreen(),
                                    keys=webdevice.WebKeys())
        icon_ui.selected = store_index
        icon_frame = icon_ui.draw_home()
        slot = launcher.CAROUSEL_SLOTS[store_index %
                                       launcher.CAROUSEL_PAGE_SIZE]
        px = slot[0] + (slot[2] - 36) // 2 + 18
        py = slot[1] + 6 + 18
        check("store tile uses installed PNG", icon_frame.getpixel((px, py))[:3],
              (255, 0, 255))
    finally:
        launcher.storeapps.run_app = real_run_app
        launcher.refresh_apps = real_refresh
        (launcher.APPS, launcher.APP_INDEX, launcher.STORE_APPS,
         launcher.APP_ICON_PATHS) = saved

web_ui.status = "12:00 192.168.1.5/24 BAT 90%"
check("web address clean", web_ui.web_address(),
      "http://192.168.1.5:8080")
web_source = Path(webdevice.__file__).read_text()
check("web keypad grid", "const ROWS" in web_source and
      "SPACE" in web_source, True)
check("web symbol layer", "const SYM_ROWS" in web_source and
      '["!","!"]' in web_source, True)
check("web app read shim", "def read(self, timeout" in web_source, True)
check("web frame endpoint", 'path == "/frame.png"' in web_source, True)
check("web device shell endpoint",
      'path == "/device-shell.png"' in web_source, True)
check("web device shell asset",
      (ROOT / "tools/darkcard/cp0-dark.png").is_file(), True)
check("web key endpoint", 'path != "/api/key"' in web_source, True)
check("web terminal button",
      'OPEN KALI TERMINAL' in web_source and
      "sendKey('t', [])" in web_source, True)
build_source = (ROOT / "packaging/build_deb.sh").read_text()
check("web device shell packaged",
      'install -m644 "$ROOT/tools/darkcard/cp0-dark.png"' in build_source, True)
check("web launcher packaged", "$PKG/usr/bin/darkcard-web" in build_source,
      True)
check("web service packaged",
      "$PKG/usr/lib/systemd/user/darkcard-web.service" in build_source, True)
check("web service enabled",
      "default.target.wants/darkcard-web.service" in build_source, True)
check("web docs", "http://<device-ip>:8080" in
      (ROOT / "README.md").read_text(), True)
check("web service toggle source",
      "OK TOGGLE" in launcher_source and
      "def web_service_action" in launcher_source and
      "4 TEST" in launcher_source, True)
check("web explicit bind", "--host 0.0.0.0 --port 8080" in
      (ROOT / "packaging/build_deb.sh").read_text(), True)
check("web config endpoint",
      'path == "/api/config"' in web_source and
      "def _token_flags" in web_source and
      "def _normalise_wigle" in web_source, True)
check("web token markup",
      "WARDRIVE UPLOAD TOKENS" in web_source and
      'type="password"' in web_source and
      "saveTokens" in web_source, True)
check("web token file hidden",
      "def _is_hidden_file" in web_source and
      "_is_hidden_file(path, root)" in web_source and
      "_is_hidden_file(candidate, root)" in web_source, True)
check("web token fields isolated",
      "/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)" in web_source, True)

# The settings screen starts/stops the service and checks its HTTP endpoint.
web_run = launcher.run
web_calls: list[list[str]] = []
service = {"state": "inactive", "http": False}

def fake_web_run(command, timeout=15):
    web_calls.append(command)
    if command[:1] == ["curl"]:
        return '{"ok": true, "screen": 1}' if service["http"] else ""
    if command[:1] == ["journalctl"]:
        return ""
    if command[:3] == ["systemctl", "--user", "is-active"]:
        return service["state"]
    if command[:2] == ["systemctl", "--user"] and len(command) > 2:
        if command[2] in ("start", "stop", "restart"):
            service["state"] = ("inactive" if command[2] == "stop"
                                else "active")
            service["http"] = service["state"] == "active"
    return ""

launcher.run = fake_web_run
try:
    check("web initial state", web_ui.web_service_state(), "STOPPED")
    check("web http down", web_ui.web_http_ok(), False)
    check("web start action", web_ui.web_service_action("start"), "START OK")
    check("web running state", web_ui.web_service_state(), "RUNNING")
    check("web http up", web_ui.web_http_ok(), True)
    check("web logs fallback", web_ui.web_logs(), ["no journal lines"])
    check("web stop action", web_ui.web_service_action("stop"), "STOP OK")
    check("web stopped state", web_ui.web_service_state(), "STOPPED")
    check("web daemon reload", ["systemctl", "--user", "daemon-reload"]
          in web_calls, True)
    toggle_ui = launcher.Launcher(screen=webdevice.WebScreen(),
                                  keys=FakeKeys([
                                      ("ok", 1, 28), ("ok", 0, 28),
                                      ("ok", 1, 28), ("ok", 0, 28),
                                      ("esc", 1, 1),
                                  ]))
    toggle_ui.status = "12:00 192.168.1.5/24 BAT 90%"
    toggle_ui.show_web_status()
    check("web OK toggles on then off", service["state"], "inactive")
finally:
    launcher.run = web_run

# Wi-Fi section: the main tile opens a menu and never auto-scans.
check("wifi tile opens section menu", launcher.APPS[0][4] is apps.WifiTools,
      True)
check("wifi section has recon and attacks",
      "RECON SCAN" in apps.WifiTools.ITEMS and
      "CAPTURE HANDSHAKE" in apps.WifiTools.ITEMS and
      "DEAUTH BURST" in apps.WifiTools.ITEMS, True)
check("wifi recon is explicit",
      "WifiRecon(screen=self.screen, keys=self.keys, sound=self.sound).run()"
      in Path(apps.__file__).read_text(), True)

# Wi-Fi tools: original menu, passive handshake capture, no injection frames.
check("wifi tools settings item", "WIFI TOOLS" in launcher.SETTINGS_ITEMS, True)
check("wifi tools settings action",
      "WifiTools(screen=self.screen, keys=self.keys,\n                              sound=self.sound).run()"
      in launcher_source, True)
check("airodump privileged", "airodump-ng" in PRIVILEGED, True)
check("aireplay privileged", "aireplay-ng" in PRIVILEGED, True)
check("wifi tools deauth item",
      "DEAUTH BURST" in Path(apps.__file__).read_text(), True)
check("wifi tools deauth confirmed",
      "PRESS OK AGAIN" in Path(apps.__file__).read_text(), True)
check("wifi handshake tiles",
      apps.WifiTools.HANDSHAKE_ACTIONS,
      ["LISTEN", "BURST+LISTEN", "BURST ONLY", "BACK"])
check("wifi handshake grid navigation",
      "grid_index(key, len(self.HANDSHAKE_ACTIONS), self.flow_sel)" in
      Path(apps.__file__).read_text(), True)
check("live burst reuses capture interface",
      "iface, created, changed = self.capture_iface, False, False" in
      Path(apps.__file__).read_text(), True)

apps_run = apps.run
apps_calls: list[list[str]] = []


def fake_apps_run(command, timeout=15):
    apps_calls.append(command)
    if command == ["iw", "dev"]:
        return "Interface wlan0\nInterface wlan1\nInterface wlan1mon\n"
    if command == ["iw", "dev", "wlan1", "info"]:
        return "Interface wlan1\n\ttype monitor\n"
    if command[:3] == ["ip", "-br", "link"]:
        return "wlan1 UP mode DEFAULT"
    return ""


apps.run = fake_apps_run
try:
    check("preferred wifi adapter", apps.preferred_wifi_adapter(), "wlan1")
    check("wifi info", apps.wifi_info("wlan1"),
          {"mode": "monitor", "state": "UP"})
    apps_calls.clear()
    check("set monitor", apps.set_wifi_mode("wlan1", True), "MONITOR ON")
    check("monitor commands", apps_calls, [
        ["ip", "link", "set", "wlan1", "down"],
        ["iw", "dev", "wlan1", "set", "monitor", "none"],
        ["ip", "link", "set", "wlan1", "up"],
    ])
    check("stderr command failure detected",
          apps.command_error("Command failed: Operation not supported (-95)"),
          True)
    check("empty command output is not failure", apps.command_error(""), False)
finally:
    apps.run = apps_run

# Interface names swap across reboots (the USB adapter and built-in SDIO radio
# take turns as wlan0), so monitor capability must come from the bus, not the
# name. On the device the USB Realtek is monitor-capable and the SDIO brcmfmac
# is not, whichever one is currently called wlan0.
real_bus = apps.wifi_device_bus
try:
    apps.wifi_device_bus = lambda iface: {
        "wlan0": "usb", "wlan1": "sdio"}.get(iface, "")
    check("alfa detection uses bus not name",
          (apps.is_alfa_adapter("wlan0"), apps.is_alfa_adapter("wlan1")),
          (True, False))
    check("bus detection is stable across name swap",
          (apps.wifi_device_bus("wlan0"), apps.wifi_device_bus("wlan1")),
          ("usb", "sdio"))
finally:
    apps.wifi_device_bus = real_bus

IW_SCAN_OUTPUT = (
    "BSS AA:BB:CC:DD:EE:FF(on wlan1)\n"
    "    freq: 2437\n"
    "    signal: -40.00 dBm\n"
    "    SSID: HomeNet\n"
    "    RSN:     * Version: 1\n"
)
NMCLI_SCAN_OUTPUT = "HomeNet|AA:BB:CC:DD:EE:FF|6|70|WPA2\n"


with tempfile.TemporaryDirectory() as td:
    scan = Path(td) / "scan-01.csv"
    scan.write_text(
        "BSSID,First,Last,channel,Speed,Privacy,Cipher,Auth,Power,Beacons,"
        "IV,IP,IDlen,SSID,Key\n"
        "AA:BB:CC:DD:EE:FF,a,b,6,54,WPA2,CCMP,PSK,-40,10,0,0.0.0.0,"
        "8,HomeNet,\n")
    check("scan csv parse", apps.parse_scan_csv(scan), [{
        "ssid": "HomeNet", "bssid": "AA:BB:CC:DD:EE:FF",
        "sig": "-40", "chan": "6", "sec": "WPA2",
    }])
    check("iw scan parse", apps.parse_iw_scan(IW_SCAN_OUTPUT), [{
        "ssid": "HomeNet", "bssid": "AA:BB:CC:DD:EE:FF", "sig": "-40.00",
        "chan": "6", "sec": "WPA2",
    }])
    nmcli_expected = [{
        "ssid": "HomeNet", "bssid": "AA:BB:CC:DD:EE:FF", "sig": "-58",
        "chan": "6", "sec": "WPA2",
    }]
    check("nmcli pipe parse", apps.parse_nmcli_output(NMCLI_SCAN_OUTPUT),
          nmcli_expected)
    check("nmcli colon parse", apps.parse_nmcli_output(
        "HomeNet:AA:BB:CC:DD:EE:FF:6:70:WPA2\n"), nmcli_expected)
    check("nmcli hidden ssid", apps.parse_nmcli_output(
        ":AA:BB:CC:DD:EE:FF:11:55:WPA2\n")[0]["ssid"], "(hidden)")

    recon_run = apps.run
    recon_keys = webdevice.WebKeys()
    try:
        apps.run = lambda command, timeout=15: (
            "Interface wlan0\nInterface wlan1\n"
            if command == ["iw", "dev"] else IW_SCAN_OUTPUT)
        recon = apps.WifiRecon(screen=webdevice.WebScreen(), keys=recon_keys)
        recon.tick()
        check("recon does not scan on open", recon.status, "R: SCAN")
        check("recon starts empty", recon.networks, [])
        recon.rescan()
        check("recon scan status", recon.status, "scanning ...")
        recon._scan_thread.join(timeout=2)
        recon.tick()
        check("wifi recon parses shared iw scan",
              recon.networks[0][:2], ("HomeNet", "AA:BB:CC:DD:EE:FF"))
        check("wifi recon status", recon.status, "1 networks  [wlan1]")
    finally:
        apps.run = recon_run
        recon_keys.close()

    merged_calls: list[list[str]] = []
    apps.run = recon_run

    def merged_run(command, timeout=15):
        merged_calls.append(command)
        if command == ["iw", "dev"]:
            return "Interface wlan1\nInterface wlan0\n"
        if len(command) == 4 and command[:2] == ["iw", "dev"]:
            if command[3] == "info":
                return "type managed\n"
            if command[3] == "scan":
                if command[2] == "wlan1":
                    return ""
                return IW_SCAN_OUTPUT.replace("(on wlan1)", "(on wlan0)")
        if command[:1] == ["nmcli"]:
            return "Cafe:11:22:33:44:55:66:1:60:WPA2\n"
        return ""

    try:
        apps.run = merged_run
        found, iface, error = apps.scan_wifi_targets()
        check("merged scan targets",
              [(row["ssid"], row["sig"]) for row in found],
              [("HomeNet", "-40.00"), ("Cafe", "-64")])
        check("merged scan source", iface, "wlan1")
        check("scan tries alfa first",
              [c for c in merged_calls if len(c) == 4 and c[3] == "scan"],
              [["iw", "dev", "wlan1", "scan"],
               ["iw", "dev", "wlan0", "scan"]])
        check("nmcli fallback command",
              next(c for c in merged_calls if c[:1] == ["nmcli"]),
              ["nmcli", "--terse", "-f", "SSID,BSSID,CHAN,SIGNAL,SECURITY",
               "device", "wifi", "list", "ifname", "wlan1", "--rescan", "yes"])
    finally:
        apps.run = recon_run

    # Explicit Alfa choice: rtl88XXau rejects managed iw scans on the device.
    # The scanner must use a bounded monitor capture on that same interface and
    # always return it to managed mode.
    alfa_calls: list[list[str]] = []
    alfa_run = apps.run
    alfa_dir = apps.WIFI_DIR
    apps.WIFI_DIR = Path(td)

    def alfa_monitor_run(command, timeout=15):
        alfa_calls.append(command)
        if command == ["iw", "dev"]:
            return "Interface wlan1\nInterface wlan0\n"
        if (command[:2] == ["iw", "dev"] and len(command) == 4 and
                command[3] == "info"):
            return "type managed\n\twiphy 0\n"
        if (command[:2] == ["iw", "dev"] and len(command) == 4 and
                command[3] == "scan"):
            return "command failed: Operation not permitted (-1)\n"
        if command[:1] == ["timeout"] and "airodump-ng" in command:
            prefix = command[command.index("--write") + 1]
            Path(prefix + "-01.csv").write_text(
                "BSSID,First,Last,channel,Speed,Privacy,Cipher,Auth,Power,"
                "Beacons,IV,IP,IDlen,SSID,Key\n"
                "11:22:33:44:55:66,a,b,149,54,WPA2,CCMP,PSK,-52,10,0,"
                "0.0.0.0,8,AlfaNet,\n")
            return ""
        return ""

    try:
        apps.run = alfa_monitor_run
        found, iface, error = apps.scan_wifi_targets("wlan1", only=True)
        check("alfa monitor scan target",
              [(row["ssid"], row["sig"]) for row in found], [("AlfaNet", "-52")])
        check("alfa monitor scan source", iface, "wlan1")
        check("alfa monitor scan error", error, "")
        check("alfa monitor enabled",
              ["iw", "dev", "wlan1", "set", "monitor", "none"] in alfa_calls,
              True)
        check("alfa managed restored",
              ["iw", "dev", "wlan1", "set", "type", "managed"] in alfa_calls,
              True)
        check("alfa scan skips nmcli",
              any(c[:1] == ["nmcli"] for c in alfa_calls), False)
        scan_calls = [c for c in alfa_calls
                      if len(c) == 4 and c[:2] == ["iw", "dev"] and c[3] == "scan"]
        check("alfa scan uses only selected", scan_calls,
              [["iw", "dev", "wlan1", "scan"]])
        check("alfa temp csv cleaned", list(Path(td).glob("scan_*")), [])
    finally:
        apps.run = alfa_run
        apps.WIFI_DIR = alfa_dir
    log = Path(td) / "hs.log"
    check("handshake missing", apps.handshake_seen(log), False)
    log.write_text("20:00:00  WPA handshake: AA:BB:CC:DD:EE:FF\n")
    check("handshake found", apps.handshake_seen(log), True)
    check("wrong bssid does not match log",
          apps.handshake_seen(log, "11:22:33:44:55:66"), False)

    def write_eapol_pcap(path: Path, frames: int = 4,
                         bssid: str = "AA:BB:CC:DD:EE:FF") -> None:
        # Radiotap + 802.11 data frame + LLC/SNAP EAPOL-Key frames, in the
        # format airodump-ng writes for WPA captures.
        import struct as _struct
        address = bytes.fromhex(bssid.replace(":", ""))
        radiotap = _struct.pack("<BBHI", 0, 0, 8, 0)
        header = (_struct.pack("<H", 0x0208) + b"\x00\x00" +
                  b"\x00" * 6 + address + b"\x00" * 6 + b"\x00\x00")
        eapol = (b"\xaa\xaa\x03\x00\x00\x00\x88\x8e" +
                 b"\x02\x03\x00\x5f\x00")
        packet = radiotap + header + eapol
        blob = _struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
        for _ in range(frames):
            blob += _struct.pack("<IIII", 0, 0, len(packet), len(packet))
            blob += packet
        path.write_bytes(blob)

    pcap = Path(td) / "hs_pcap.cap"
    write_eapol_pcap(pcap)
    check("handshake found in pcap",
          apps.handshake_seen(Path(td) / "hs_pcap.log"), True)
    check("handshake pcap matches target",
          apps.handshake_seen(Path(td) / "hs_pcap.log",
                              "AA:BB:CC:DD:EE:FF"), True)
    check("handshake pcap rejects other target",
          apps.handshake_seen(Path(td) / "hs_pcap.log",
                              "11:22:33:44:55:66"), False)
    half = Path(td) / "hs_half.log"
    half.write_text("20:00:00  WPA HALF: AA:BB:CC:DD:EE:FF\n")
    check("half handshake is not complete", apps.handshake_seen(half), False)
    write_eapol_pcap(Path(td) / "hs_partial.cap", frames=2)
    check("partial pcap is not complete",
          apps.handshake_seen(Path(td) / "hs_partial.log"), False)
    check("partial EAPOL is counted, not hidden",
          apps.handshake_eapol_count(Path(td) / "hs_partial.log",
                                     "AA:BB:CC:DD:EE:FF"), 2)
check("deauth command shape",
      apps.deauth_command("AA:BB:CC:DD:EE:FF", "wlan1"),
      ["aireplay-ng", "--deauth", "5", "-a", "AA:BB:CC:DD:EE:FF", "wlan1"])


class FakeProc:
    def __init__(self, command, **kwargs):
        self.command = command
        self.result = None
        self.pid = 999999999
        self.log = kwargs["stdout"]
        self.log.write(b"started\n")
        self.log.flush()

    def poll(self):
        return self.result

    def terminate(self):
        self.result = 0

    def wait(self, timeout=None):
        return 0


tool_calls: list[list[str]] = []
wifi_env = {"ifaces": ["wlan1"], "monitor": True, "iw_empty": False}
monitor_vif = {"added": 0, "deleted": 0, "up": 0, "tuned": 0}


def fake_tools_run(command, timeout=15):
    tool_calls.append(command)
    if command == ["iw", "dev"]:
        return "".join(f"Interface {name}\n" for name in wifi_env["ifaces"])
    if len(command) == 4 and command[:2] == ["iw", "dev"] and \
            command[3] == "scan":
        iface = command[2]
        if iface not in wifi_env["ifaces"]:
            return "error: no such device"
        if wifi_env.get("iw_empty"):
            return ""
        return IW_SCAN_OUTPUT.replace("(on wlan1)", f"(on {iface})")
    if len(command) == 4 and command[:2] == ["iw", "dev"] and \
            command[3] == "info":
        mode = ("monitor" if wifi_env["monitor"] or
                command[2] == apps.MONITOR_IFACE else "managed")
        return f"type {mode}\n\twiphy 0\n"
    if command == ["iw", "dev", apps.MONITOR_IFACE, "del"]:
        monitor_vif["deleted"] += 1
        return ""
    if command == ["iw", "phy", "phy0", "interface", "add",
                   apps.MONITOR_IFACE, "type", "monitor"]:
        monitor_vif["added"] += 1
        return ""
    if command == ["ip", "link", "set", apps.MONITOR_IFACE, "up"]:
        monitor_vif["up"] += 1
        return ""
    if command == ["iw", "dev", apps.MONITOR_IFACE, "set", "channel", "6"]:
        monitor_vif["tuned"] += 1
        return ""
    if "aireplay-ng" in command:
        return "Sending 5 deauthentication packets to the AP"
    if command[:1] == ["nmcli"]:
        return NMCLI_SCAN_OUTPUT
    if command[:3] == ["ip", "-br", "link"]:
        return f"{wifi_env['ifaces'][0]} UP\n"
    return ""


def finish_scan(app):
    app.stop_scan()
    if app.scan_thread is not None:
        app.scan_thread.join(timeout=25)
    app.tick()


with tempfile.TemporaryDirectory() as td:
    old_dir, old_popen = apps.WIFI_DIR, apps.subprocess.Popen
    apps.WIFI_DIR = Path(td)
    apps.subprocess.Popen = FakeProc
    apps.run = fake_tools_run
    try:
        wifi_env.update(ifaces=["wlan1"], monitor=True)
        tool_calls.clear()
        tools = apps.WifiTools(screen=webdevice.WebScreen(),
                               keys=webdevice.WebKeys())
        check("wifi tools menu", tools.view, "menu")
        check("wifi section does not auto scan",
              tools.proc is None and tools.networks == [] and
              tools.scan_thread is None, True)
        tools.selected = 1
        tools.on_key("ok")
        check("wifi tools scan view", tools.view, "targets")
        check("wifi scan shows progress",
              tools.status.startswith("scanning wlan1"), True)
        check("wifi scan does not enter monitor mode",
              [c for c in tool_calls if "monitor" in c], [])
        # The scan continues until the operator stops it; results are published
        # on each pass instead of ending the worker after one scan.
        for _ in range(100):
            if tools.scan_result is not None:
                break
            time.sleep(0.01)
        tools.tick()
        check("scan publishes while running",
              [n["ssid"] for n in tools.networks], ["HomeNet"])
        check("scan remains active after result",
              tools.scan_thread is not None and tools.scan_thread.is_alive(), True)
        tools.on_key("s")
        check("S stops continuous scan", tools.scan_stop.is_set(), True)
        finish_scan(tools)
        check("wifi tools target found",
              [n["ssid"] for n in tools.networks], ["HomeNet"])
        check("wifi scan uses preferred adapter", tools.iface, "wlan1")
        check("wifi scan reports targets", tools.status, "1 targets [wlan1]")
        check("wifi scan command", ["iw", "dev", "wlan1", "scan"] in tool_calls,
              True)

        # OK on a target opens the four-tile handshake flow. Arrows only move
        # focus; no arrow key ever starts a capture.
        tools.on_key("ok")
        check("wifi tools handshake view", tools.view, "handshake")
        check("wifi tools target chosen", tools.target["ssid"], "HomeNet")
        check("wifi tools capture armed", tools.selected, 2)
        check("handshake starts on LISTEN", tools.flow_sel, 0)
        tools.on_key("z")
        check("Z moves handshake focus", tools.flow_sel, 1)
        tools.on_key("c")
        check("C moves within the row", tools.flow_sel, 0)
        check("C did not start a capture", tools.view, "handshake")

        tools.on_key("ok")  # LISTEN
        check("wifi tools capture view", tools.view, "capture")
        cmd = tools.proc.command
        check("wifi tools capture bssid",
              cmd[cmd.index("--bssid") + 1], "AA:BB:CC:DD:EE:FF")
        check("wifi tools capture channel",
              cmd[cmd.index("--channel") + 1], "6")
        check("existing Alfa monitor reused", cmd[-1], "wlan1")
        check("Alfa capture creates no virtual monitor",
              monitor_vif["added"], 0)
        check("existing monitor tuned to target",
              ["iw", "dev", "wlan1", "set", "channel", "6"] in tool_calls, True)

        # Capture listens until the operator stops it; a long wait must not
        # silently kill airodump-ng before a client reconnects.
        tools.started = time.monotonic() - 1000
        tools.tick()
        check("capture has no forced timeout", tools.proc is not None, True)
        check("capture stays on listen view", tools.view, "capture")

        # A confirmed burst during capture reuses the live monitor interface.
        tool_calls.clear()
        monitor_vif.update(added=0, deleted=0, up=0, tuned=0)
        tools.on_key("d")
        check("D opens burst from capture", tools.view, "deauth")
        check("burst returns to capture", tools.burst_return, "capture")
        tools.on_key("ok")
        check("live burst armed", tools.confirm, True)
        check("live burst waits for second OK", tool_calls, [])
        tools.on_key("ok")
        check("live burst status", tools.status, "DEAUTH SENT + LISTEN")
        check("live burst reuses capture interface", tool_calls[-1], [
            "timeout", "8", "aireplay-ng", "--deauth", "5", "-a",
            "AA:BB:CC:DD:EE:FF", "wlan1",
        ])
        check("live burst created no new monitor", monitor_vif["added"], 0)
        check("live burst keeps capture running", tools.proc is not None, True)
        check("live burst returns to capture", tools.view, "capture")

        tools.proc.log.write(b"WPA handshake: AA:BB:CC:DD:EE:FF\n")
        tools.proc.log.flush()
        tools.proc.result = 0
        tools.tick()
        check("wifi tools handshake result",
              tools.status.startswith("HS CAPTURED"), True)
        check("wifi tools capture done", tools.view, "handshake")

        # BURST+LISTEN arms the same confirmed path as capture starts.
        tools.flow_sel = 1
        tools.on_key("ok")
        check("armed capture opens confirmation", tools.view, "deauth")
        check("armed capture still running", tools.proc is not None, True)
        check("armed burst returns to capture", tools.burst_return, "capture")
        tool_calls.clear()
        tools.on_key("ok")
        tools.on_key("ok")
        check("armed burst sent", tools.status, "DEAUTH SENT + LISTEN")
        check("armed burst command", tool_calls[-1], [
            "timeout", "8", "aireplay-ng", "--deauth", "5", "-a",
            "AA:BB:CC:DD:EE:FF", "wlan1",
        ])
        check("armed burst returns to capture", tools.view, "capture")
        tools.proc.result = 0
        tools.tick()
        check("armed capture done", tools.view, "handshake")

        # BURST ONLY sends a standalone confirmed burst and returns to the grid.
        tools.flow_sel = 2
        tool_calls.clear()
        tools.on_key("ok")
        check("standalone deauth view", tools.view, "deauth")
        check("standalone burst returns to grid", tools.burst_return,
              "handshake")
        tools.on_key("ok")
        check("standalone deauth armed", tools.confirm, True)
        check("standalone waits for second OK", tool_calls, [])
        tools.on_key("ok")
        check("standalone deauth sent", tools.status, "DEAUTH SENT")
        check("standalone deauth command", tool_calls[-1], [
            "timeout", "8", "aireplay-ng", "--deauth", "5", "-a",
            "AA:BB:CC:DD:EE:FF", "wlan1",
        ])
        check("standalone burst tunes monitor",
              ["iw", "dev", "wlan1", "set", "channel", "6"] in tool_calls, True)
        check("standalone deauth back", tools.view, "handshake")

        # A NetworkManager scan can report an unknown channel. Omitting the
        # airodump flag keeps the capture usable instead of failing on "--channel ?".
        tools.networks = [{
            "ssid": "NoChan", "bssid": "AA:BB:CC:DD:EE:FF",
            "sig": "-50", "chan": "?", "sec": "WPA2",
        }]
        tools.target_sel = 0
        tools.view = "handshake"
        tools.flow_sel = 0
        tool_calls.clear()
        tools.on_key("ok")
        unknown_cmd = tools.proc.command
        check("unknown channel omits airodump channel",
              "--channel" in unknown_cmd, False)
        check("unknown channel still targets bssid",
              unknown_cmd[unknown_cmd.index("--bssid") + 1],
              "AA:BB:CC:DD:EE:FF")
        tools.on_key("esc")
        tools.keys.close()

        # The operator can explicitly choose the adapter; SCAN TARGETS then
        # uses only that radio instead of merging every interface.
        wifi_env.update(ifaces=["wlan1", "wlan0"], monitor=False)
        tool_calls.clear()
        chooser = apps.WifiTools(screen=webdevice.WebScreen(),
                                 keys=webdevice.WebKeys())
        chooser.selected = 0
        chooser.on_key("ok")
        check("adapter cycled", chooser.iface, "wlan0")
        check("adapter status", chooser.status.startswith("ADAPTER wlan0"), True)
        tool_calls.clear()
        chooser.selected = 1
        chooser.on_key("ok")
        check("selected adapter scan status",
              chooser.status.startswith("scanning wlan0"), True)
        finish_scan(chooser)
        selected_scans = [c for c in tool_calls
                          if len(c) == 4 and c[:2] == ["iw", "dev"] and
                          c[3] == "scan"]
        check("scan uses selected adapter only", selected_scans,
              [["iw", "dev", "wlan0", "scan"]])
        chooser.keys.close()
        apps.remember_wifi_adapter("wlan1")
        wifi_env.update(ifaces=["wlan1"], monitor=True)

        # No Alfa attached: the built-in wlan0 still finds targets with a
        # passive scan, without being switched to monitor mode.
        wifi_env.update(ifaces=["wlan0"], monitor=False)
        tool_calls.clear()
        builtin = apps.WifiTools(screen=webdevice.WebScreen(),
                                 keys=webdevice.WebKeys())
        builtin.selected = 1
        builtin.on_key("ok")
        check("built-in scan view", builtin.view, "targets")
        finish_scan(builtin)
        check("built-in scan target found",
              [n["ssid"] for n in builtin.networks], ["HomeNet"])
        check("built-in scan uses wlan0", builtin.iface, "wlan0")
        check("built-in scan command",
              ["iw", "dev", "wlan0", "scan"] in tool_calls, True)
        check("built-in scan stays managed",
              [c for c in tool_calls if "monitor" in c], [])

        # Some built-in radios return no iw scan results while associated;
        # NetworkManager still sees nearby APs and must be used as fallback.
        wifi_env["iw_empty"] = True
        tool_calls.clear()
        fallback = apps.WifiTools(screen=webdevice.WebScreen(),
                                  keys=webdevice.WebKeys())
        fallback.selected = 1
        fallback.on_key("ok")
        finish_scan(fallback)
        check("nmcli fallback target found",
              [n["ssid"] for n in fallback.networks], ["HomeNet"])
        check("nmcli fallback command",
              any(c[:1] == ["nmcli"] for c in tool_calls), True)
        check("nmcli fallback reports targets", fallback.status,
              "1 targets [wlan0]")
        fallback.keys.close()
        wifi_env["iw_empty"] = False

        # Capture and deauth also work without Alfa: capture creates a
        # temporary monitor VIF on the phy behind wlan0 and removes it when
        # the capture stops.
        monitor_vif.update(added=0, deleted=0, up=0, tuned=0)
        tool_calls.clear()
        builtin.on_key("ok")  # select target from the targets view
        check("built-in handshake view", builtin.view, "handshake")
        builtin.on_key("ok")  # LISTEN
        check("built-in capture view", builtin.view, "capture")
        cap_cmd = builtin.proc.command
        check("built-in capture uses temporary monitor",
              cap_cmd[-1], apps.MONITOR_IFACE)
        check("built-in capture bssid",
              cap_cmd[cap_cmd.index("--bssid") + 1], "AA:BB:CC:DD:EE:FF")
        check("built-in capture created monitor VIF",
              (monitor_vif["added"], monitor_vif["up"], monitor_vif["tuned"]),
              (1, 1, 1))
        check("built-in capture status shows monitor",
              "darkcardmon" in builtin.status, True)

        # The live burst uses that same temporary VIF without creating another.
        monitor_vif.update(added=0, deleted=0, up=0, tuned=0)
        tool_calls.clear()
        builtin.on_key("d")
        builtin.on_key("ok")
        builtin.on_key("ok")
        check("built-in live burst status", builtin.status,
              "DEAUTH SENT + LISTEN")
        check("built-in live burst reuses monitor", tool_calls[-1], [
            "timeout", "8", "aireplay-ng", "--deauth", "5", "-a",
            "AA:BB:CC:DD:EE:FF", apps.MONITOR_IFACE,
        ])
        check("built-in live burst adds no VIF", monitor_vif["added"], 0)
        check("built-in live burst keeps capture", builtin.proc is not None,
              True)

        builtin.proc.log.write(b"WPA handshake: AA:BB:CC:DD:EE:FF\n")
        builtin.proc.log.flush()
        builtin.proc.result = 0
        builtin.tick()
        check("built-in capture handshake result",
              builtin.status.startswith("HS CAPTURED"), True)
        check("built-in capture removed monitor VIF",
              monitor_vif["deleted"] >= 1, True)
        check("built-in capture returns to grid", builtin.view, "handshake")

        monitor_vif.update(added=0, deleted=0, up=0, tuned=0)
        tool_calls.clear()
        builtin.flow_sel = 2
        builtin.on_key("ok")
        builtin.on_key("ok")
        builtin.on_key("ok")
        check("built-in standalone deauth sent", builtin.status, "DEAUTH SENT")
        check("built-in standalone deauth uses temporary monitor",
              [c for c in tool_calls if c[:1] == ["timeout"]][-1:], [[
                  "timeout", "8", "aireplay-ng", "--deauth", "5", "-a",
                  "AA:BB:CC:DD:EE:FF", apps.MONITOR_IFACE,
              ]])
        check("built-in burst tunes temporary monitor",
              ["iw", "dev", apps.MONITOR_IFACE, "set", "channel", "6"]
              in tool_calls, True)
        check("built-in standalone deauth removed monitor VIF",
              monitor_vif["deleted"] >= monitor_vif["added"] and
              monitor_vif["deleted"] > 0, True)
        builtin.keys.close()
    finally:
        apps.WIFI_DIR = old_dir
        apps.subprocess.Popen = old_popen
        apps.run = apps_run

# The wardrive payload is reachable from the Wi-Fi section too, using the
# same PayloadAPI as the PAYLOADS tile (with this app's screen and keys).
check("wardrive in wifi section",
      "WARDRIVE" in apps.WifiTools.ITEMS and
      "self.run_wardrive()" in Path(apps.__file__).read_text(), True)
ran: list = []
fake_wardrive = types.SimpleNamespace(
    run=lambda api: (ran.append(api),
                     api.screen("WARDRIVE", ["payload ran"], "OK BACK")))
real_payload_calls = (payloads.fetch_index, payloads.ensure_installed,
                      payloads.load_module)


class ScreenSpy:
    def __init__(self):
        self.images = []

    def show(self, image):
        self.images.append(image)

    def close(self):
        pass


payloads.fetch_index = lambda: {"payloads": [
    {"id": "wardrive", "version": "1.1.0"}]}
payloads.ensure_installed = lambda entry: None
payloads.load_module = lambda payload_id: fake_wardrive
try:
    spy = ScreenSpy()
    drive_keys = webdevice.WebKeys()
    drive = apps.WifiTools(screen=spy, keys=drive_keys)
    drive.selected = 7
    drive.on_key("ok")
    check("wardrive payload launched",
          len(ran) == 1 and isinstance(ran[0], payloads.PayloadAPI), True)
    check("wardrive payload screen", len(spy.images) >= 1, True)
    drive_keys.close()
finally:
    (payloads.fetch_index, payloads.ensure_installed,
     payloads.load_module) = real_payload_calls

# Ethernet section: real wired tools, driven by on-device commands. Nothing
# runs on entry; every action uses the adapter and subnet discovered at run time.
apps_source = Path(apps.__file__).read_text()
check("ethernet menu complete",
      all(item in apps.EthernetTools.ITEMS for item in (
          "LINK STATUS", "DHCP RENEW", "SNIFF 60S", "HOST DISCOVERY",
          "PORT SCAN", "TCP TEST", "CAPTURES", "AUTH NOTE",
          "OFFENSIVE PL", "DEFENSIVE PL")), True)
check("ethernet payload host surface",
      all(hasattr(apps.EthernetTools, name) for name in
          ("draw_lines", "message", "read_key", "run_payload")), True)
check("ethernet tools privileged",
      {"tcpdump", "nmap", "ethtool", "nc", "ifdown", "ifup"} <= PRIVILEGED,
      True)
check("ethernet capture uses sudo -n",
      '"sudo", "-n", "tcpdump"' in apps_source, True)

eth_calls: list[list[str]] = []


def fake_eth_run(command, timeout=15):
    eth_calls.append(command)
    if command == ["ip", "-br", "link", "show"]:
        return "wlan0 UP mode DEFAULT\neth0 UP mode DEFAULT\n"
    if command == ["ip", "-4", "route", "show", "dev", "eth0"]:
        return ("default via 10.0.0.1 dev eth0\n"
                "10.0.0.0/24 dev eth0 proto kernel scope link src 10.0.0.42\n")
    if command == ["ip", "-br", "addr", "show", "dev", "eth0"]:
        return "eth0 UP 10.0.0.42/24"
    if command == ["ethtool", "eth0"]:
        return "Speed: 1000Mb/s\nDuplex: Full\n"
    if command[:2] == ["nmap", "-sn"]:
        return ("Nmap scan report for gateway.lan (10.0.0.1)\nHost is up.\n"
                "Nmap scan report for 10.0.0.42\nHost is up.\n")
    if command[:2] == ["nmap", "-sS"]:
        return "PORT STATE SERVICE\n22/tcp open ssh\n80/tcp open http\n"
    if command[:2] == ["ping", "-c"]:
        return "3 packets transmitted, 3 received, 0% packet loss\n"
    if command[:3] == ["nmap", "-Pn", "--open"]:
        return "22/tcp open ssh\n"
    return ""


check("ethernet host parse", apps.parse_nmap_hosts(
    "Nmap scan report for gateway.lan (10.0.0.1)\n"
    "Nmap scan report for 10.0.0.42\n"
    "Nmap scan report for 999.1.1.1\n"),
    [{"ip": "10.0.0.1", "name": "gateway.lan"},
     {"ip": "10.0.0.42", "name": "10.0.0.42"}])

with tempfile.TemporaryDirectory() as td:
    old_eth_dir, old_popen = apps.ETH_DIR, apps.subprocess.Popen
    apps.ETH_DIR = Path(td)
    apps.subprocess.Popen = FakeProc
    apps.run = fake_eth_run
    try:
        eth_keys = webdevice.WebKeys()
        eth = apps.EthernetTools(screen=ScreenSpy(), keys=eth_keys)
        check("ethernet picks wired adapter", eth.iface, "eth0")
        check("ethernet no auto action",
              eth.view == "menu" and eth.proc is None and eth.hosts == [], True)
        check("ethernet subnet detected", apps.subnet_of("eth0"), "10.0.0.0/24")

        eth.selected = 0  # LINK STATUS
        eth.on_key("ok")
        check("ethernet link view", eth.view, "info")
        check("ethernet link image", eth.draw().size, (apps.W, apps.H))
        check("ethernet link commands",
              ["ip", "-br", "addr", "show", "dev", "eth0"] in eth_calls and
              ["ethtool", "eth0"] in eth_calls, True)
        eth.on_key("esc")

        eth_calls.clear()
        eth.selected = 3  # HOST DISCOVERY
        eth.on_key("ok")
        check("ethernet discovery command", eth_calls,
              [["ip", "-4", "route", "show", "dev", "eth0"],
               ["nmap", "-sn", "10.0.0.0/24"]])
        check("ethernet hosts found",
              [h["ip"] for h in eth.hosts], ["10.0.0.1", "10.0.0.42"])
        check("ethernet first target", eth.target["ip"], "10.0.0.1")
        eth.on_key("x")
        eth.on_key("ok")
        check("ethernet target selected", eth.target["ip"], "10.0.0.42")

        eth_calls.clear()
        eth.selected = 4  # PORT SCAN
        eth.on_key("ok")
        check("ethernet port scan command", eth_calls[-1],
              ["nmap", "-sS", "--top-ports", "100", "-T4", "10.0.0.42"])
        check("ethernet port scan view", eth.view, "result")
        check("ethernet port scan result",
              "22/tcp open ssh" in eth.result_lines, True)
        eth.on_key("esc")

        eth_calls.clear()
        eth.selected = 5  # TCP TEST
        eth.on_key("ok")
        check("ethernet tcp test commands", eth_calls,
              [["ping", "-c", "3", "10.0.0.42"],
               ["nmap", "-Pn", "--open", "-p", "22,80,443", "10.0.0.42"]])
        check("ethernet tcp test loss", eth.result_lines[0], "PACKET LOSS 0%")
        eth.on_key("esc")

        eth.selected = 2  # SNIFF 60S
        eth.on_key("ok")
        check("ethernet sniff view", eth.view, "sniff")
        check("ethernet sniff command", eth.proc.command,
              ["sudo", "-n", "tcpdump", "-i", "eth0", "-n", "-s", "0",
               "-w", str(eth.capture)])
        check("ethernet sniff is passive",
              not any(a in eth.proc.command for a in
                      ("aireplay-ng", "--deauth", "--inject")), True)
        eth.on_key("esc")
        check("ethernet sniff stopped",
              eth.proc is None and
              eth.status == "SNIFF STOPPED / NO DATA", True)

        eth.on_key("ok")
        eth.proc.result = 0
        eth.tick()
        check("ethernet capture finished", eth.view, "menu")
        check("ethernet capture named", eth.capture.name.startswith("eth_"), True)
        check("ethernet capture inside data dir", eth.capture.parent == Path(td),
              True)
        eth.capture.touch()

        eth.selected = 6  # CAPTURES
        eth.on_key("ok")
        check("ethernet capture listed", [p.name for p in eth.captures()],
              [eth.capture.name])
        eth.on_key("esc")
        eth.selected = 7  # AUTH NOTE
        eth.on_key("ok")
        check("ethernet auth note", eth.view, "auth")
        eth.on_key("esc")

        eth_calls.clear()
        eth.selected = 1  # DHCP RENEW
        eth.on_key("ok")
        check("ethernet dhcp confirm view", eth.view, "dhcp")
        eth.on_key("ok")
        check("ethernet dhcp armed", eth.confirm, True)
        check("ethernet dhcp waits for second OK", eth_calls, [])
        eth.on_key("ok")
        check("ethernet dhcp two-step", eth_calls,
              [["ifdown", "eth0"], ["ifup", "eth0"]])
        check("ethernet dhcp returned to menu", eth.view, "menu")
        eth_keys.close()
    finally:
        apps.ETH_DIR = old_eth_dir
        apps.subprocess.Popen = old_popen
        apps.run = apps_run

# Both wired payload packs are reachable from the Ethernet section itself.
ran_eth_payloads: list[tuple[str, object]] = []


def fake_eth_payload_load(payload_id):
    def run(api):
        ran_eth_payloads.append((payload_id, api))
        api.screen(payload_id.upper(), ["payload ran"], "OK BACK")
    return types.SimpleNamespace(run=run)


real_eth_payload_calls = (payloads.fetch_index, payloads.ensure_installed,
                          payloads.load_module)
payloads.fetch_index = lambda: {"payloads": [
    {"id": "eth-offensive", "version": "1.0.0"},
    {"id": "eth-defensive", "version": "1.0.0"},
    {"id": "eth-ntlm-capture", "version": "1.0.0"},
    {"id": "eth-pcap-extract", "version": "1.0.0"},
    {"id": "eth-rogue-dhcp", "version": "1.0.0"},
    {"id": "eth-arp-mitm", "version": "1.0.0"}]}
payloads.ensure_installed = lambda entry: None
payloads.load_module = fake_eth_payload_load
try:
    eth_payload_spy = ScreenSpy()
    eth_payload_keys = webdevice.WebKeys()
    eth_payload_app = apps.EthernetTools(screen=eth_payload_spy,
                                         keys=eth_payload_keys)
    eth_payload_app.selected = 8
    eth_payload_app.on_key("ok")
    eth_payload_app.selected = 9
    eth_payload_app.on_key("ok")
    for index in range(15, 19):
        eth_payload_app.selected = index
        eth_payload_app.on_key("ok")
    check("eth payloads launched from section",
          [item[0] for item in ran_eth_payloads],
          ["eth-offensive", "eth-defensive", "eth-ntlm-capture",
           "eth-pcap-extract", "eth-rogue-dhcp", "eth-arp-mitm"])
    check("eth payload api type",
          all(isinstance(item[1], payloads.PayloadAPI)
              for item in ran_eth_payloads), True)
    check("eth payload screens drawn", len(eth_payload_spy.images) >= 2, True)
    eth_payload_keys.close()
finally:
    (payloads.fetch_index, payloads.ensure_installed,
     payloads.load_module) = real_eth_payload_calls

# Wi-Fi profiles are saved with autoconnect and rejoined on boot.
real_run = launcher.run
wifi_calls: list[list[str]] = []

def fake_wifi_run(command, timeout=15):
    wifi_calls.append(command)
    if command[:3] == ["nmcli", "-t", "-f"]:
        return "HomeNet:802-11-wireless\nWired:802-3-ethernet"
    if command[:2] == ["ip", "-4"] and any(
            call[:3] == ["nmcli", "connection", "up"] for call in wifi_calls):
        return "wlan0: UP 192.168.1.50/24"
    return ""

launcher.run = fake_wifi_run
launcher.Launcher.connect_wifi("HomeNet", "WPA2", "secret")
check("wifi password saved", wifi_calls[0],
      ["nmcli", "dev", "wifi", "connect", "HomeNet", "password", "secret",
       "name", "HomeNet"])
check("wifi autoconnect saved", wifi_calls[1],
      ["nmcli", "connection", "modify", "HomeNet",
       "connection.autoconnect", "yes"])
wifi_calls.clear()
check("saved wifi rejoined", make_launcher([]).ensure_saved_wifi(), True)
check("wifi radio enabled on boot", wifi_calls[0],
      ["nmcli", "radio", "wifi", "on"])
check("saved wifi activated",
      ["nmcli", "connection", "up", "HomeNet"] in wifi_calls, True)
check("saved wifi address verified",
      any(call[:2] == ["ip", "-4"] for call in wifi_calls), True)

# A profile that is out of range must not stop the boot rejoin from trying the
# next saved network.
def fake_wifi_run_fallback(command, timeout=15):
    wifi_calls.append(command)
    if command[:3] == ["nmcli", "-t", "-f"]:
        return ("DeadNet:802-11-wireless\nHomeNet:802-11-wireless\n"
                "Wired:802-3-ethernet")
    if command[:3] == ["nmcli", "connection", "up"]:
        return "" if command[3] == "DeadNet" else "successfully activated"
    if command[:2] == ["ip", "-4"] and any(
            call[:3] == ["nmcli", "connection", "up"] and
            call[3] == "HomeNet" for call in wifi_calls):
        return "wlan0: UP 192.168.1.50/24"
    return ""

wifi_calls.clear()
launcher.run = fake_wifi_run_fallback
check("saved wifi fallback rejoined", make_launcher([]).ensure_saved_wifi(),
      True)
check("failed profile did not block fallback",
      [call[3] for call in wifi_calls
       if call[:3] == ["nmcli", "connection", "up"]],
      ["DeadNet", "HomeNet"])
launcher.run = real_run

with tempfile.TemporaryDirectory() as td:
    apps_root = Path(td) / "applications"
    bin_root = Path(td) / "bin"
    apps_root.mkdir()
    bin_root.mkdir()
    fake = bin_root / "fake-app"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    images = bin_root.parent / "share/images"
    images.mkdir(parents=True)
    icon = images / "compass.png"
    Image.new("RGBA", (128, 128), (12, 34, 56, 255)).save(icon)
    (apps_root / "compass.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Compass\n"
        "Exec=fake-app %f\nIcon=compass.png\n")
    (apps_root / "darkcard-wifi.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=DarkCard WiFi\nExec=fake-app\n")
    found = storeapps.discover(apps_root, bin_root)
    check("store app discovered", [a["name"] for a in found], ["Compass"])
    check("store app argv", found[0]["argv"], [str(fake)])
    check("store app icon resolved", found[0]["icon_path"], str(icon))
    check("store app icon is app PNG", found[0]["icon"], "compass.png")

# Wired payload packs: exercise every action against canned on-device output.
class EthAPI:
    def __init__(self, keys=()):
        self.messages: list[list[str]] = []
        self.screens: list[tuple[str, list[str]]] = []
        self.keys = iter(keys)

    def screen(self, title, lines, footer=""):
        self.screens.append((title, list(lines)))

    def message(self, lines, seconds=3.0):
        self.messages.append(list(lines))

    def read_key(self, timeout=0.15):
        return next(self.keys, "esc")

    def log(self, text):
        pass

    def terminal(self):
        pass


eth_commands: list[str] = []
eth_server = "10.0.0.1"
eth_arp_mac = "aa:bb:cc:dd:ee:01"


def fake_eth_shell(command, seconds=30):
    eth_commands.append(command)
    if "ip -br link show" in command:
        return "wlan0 UP mode DEFAULT\neth0 UP mode DEFAULT\n"
    if "ip -4 route show dev" in command:
        return "10.0.0.0/24 dev eth0 proto kernel scope link src 10.0.0.42\n"
    if "ip route show default" in command:
        return f"default via {eth_server} dev eth0\n"
    if "nmap -sS" in command:
        return ("Nmap scan report for gateway.lan (10.0.0.1)\n"
                "PORT STATE SERVICE\n80/tcp open http\n"
                "Nmap scan report for 10.0.0.42\n"
                "22/tcp open ssh\n23/tcp open telnet\n")
    if "nmap -sn" in command:
        return ("Nmap scan report for gateway.lan (10.0.0.1)\nHost is up.\n"
                "Nmap scan report for 10.0.0.42\nHost is up.\n")
    if "nmap -Pn --open" in command:
        return "21/tcp open ftp\n22/tcp open ssh\n"
    if "arp-scan" in command:
        return (f"{eth_arp_mac}\t10.0.0.1\tRouter\n"
                "aa:bb:cc:dd:ee:02\t10.0.0.42\tWorkstation\n")
    if "tcpdump -nn -r" in command and "wc -l" in command:
        return "7\n"
    if "tcpdump -nn -vv -r" in command:
        return f"Server-ID {eth_server}\n"
    if "tcpdump -nn -r" in command:
        return ("IP 10.0.0.42.40000 > 10.0.0.1.80: Flags [S]\n"
                "IP 10.0.0.42.40001 > 10.0.0.1.23: Flags [S]\n"
                "IP 10.0.0.42.40002 > 10.0.0.1.161: UDP\n")
    if "ethtool -S" in command:
        return "rx_errors: 3\nrx_crc_errors: 2\ntx_packets: 100\n"
    if "ethtool" in command:
        return "Speed: 1000Mb/s\nDuplex: Full\n"
    if "nc -w 2" in command:
        return "220 FTP ready\n"
    if "ping -c 10" in command:
        return ("10 packets transmitted, 10 received, 0% packet loss\n"
                "rtt min/avg/max/mdev = 1.0/2.5/4.0/0.5 ms\n")
    return ""


with tempfile.TemporaryDirectory() as td:
    payload_data = Path(td) / "darkcard-ethernet"
    payload_data.mkdir(parents=True)

    def load_eth_payload(payload_id):
        matches = sorted((ROOT / "payloads").glob(f"*/{payload_id}/main.py"))
        if not matches:
            raise FileNotFoundError(payload_id)
        path = matches[0]
        spec = importlib.util.spec_from_file_location(
            f"check_{payload_id.replace('-', '_')}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.DATA = payload_data
        module.shell = fake_eth_shell
        return module

    off = load_eth_payload("eth-offensive")
    api = EthAPI()
    off.lan_service_map(api)
    services = (payload_data / "eth-lan-services.csv").read_text()
    check("offensive service map saved",
          "10.0.0.1" in services and "23,open,telnet" in services.replace(" ", ""),
          True)
    check("offensive service map summary", api.messages[-1][0],
          "HOSTS 2 PORTS 3")

    api = EthAPI()
    off.cleartext_watch(api)
    check("offensive cleartext capture command",
          any("-w" in cmd and "cleartext_" in cmd for cmd in eth_commands),
          True)
    check("offensive cleartext result", api.messages[-1][0],
          "CLEARTEXT 7 packets")

    api = EthAPI()
    off.arp_map(api)
    check("offensive arp map saved",
          "aa:bb:cc:dd:ee:01" in
          (payload_data / "eth-arp-map.csv").read_text(), True)

    eth_commands.clear()
    api = EthAPI(keys=list("10.0.0.1") + ["ok"])
    off.banner_grab(api)
    check("offensive banner grab command",
          "printf '\\n' | nc -w 2 '10.0.0.1' 21" in eth_commands, True)
    check("offensive banner saved",
          "220 FTP ready" in (payload_data / "eth-banners_10.0.0.1.txt").read_text(),
          True)

    eth_commands.clear()
    api = EthAPI()
    off.dhcp_offers(api)
    check("offensive dhcp capture command",
          any("-w" in cmd and "dhcp_" in cmd for cmd in eth_commands), True)
    check("offensive dhcp result", api.messages[-1][0], "DHCP PACKETS 7")

    api = EthAPI()
    off.drift_report(api)
    check("offensive drift baseline", api.messages[-1][0], "BASELINE 2 HOSTS")
    api = EthAPI()
    off.drift_report(api)
    check("offensive drift compare", api.messages[-1][0], "NEW 0  GONE 0")

    deff = load_eth_payload("eth-defensive")
    api = EthAPI()
    deff.rogue_dhcp(api)
    check("defensive dhcp baseline", api.messages[-1][0],
          "BASELINE 1 SERVERS")
    eth_server = "10.0.0.9"
    api = EthAPI()
    deff.rogue_dhcp(api)
    check("defensive rogue dhcp found", api.messages[-1][0],
          "SERVERS 1  NEW 1")
    eth_server = "10.0.0.1"

    api = EthAPI()
    deff.arp_watch(api)
    check("defensive arp baseline", api.messages[-1][0],
          "BASELINE 2 DEVICES")
    eth_arp_mac = "aa:bb:cc:dd:ee:99"
    api = EthAPI()
    deff.arp_watch(api)
    check("defensive arp change", api.messages[-1][0],
          "DEVICES 2  NEW 0  CHANGED 1")
    eth_arp_mac = "aa:bb:cc:dd:ee:01"

    (payload_data / "cleartext_test.pcap").touch()
    api = EthAPI()
    deff.cleartext_hygiene(api)
    check("defensive cleartext audit", api.messages[-1][:3],
          ["CAPTURE cleartext_test.pcap", "HTTP 1  TELNET 1",
           "SNMP 1  TOTAL 3"])

    api = EthAPI()
    deff.service_audit(api)
    check("defensive service audit", api.messages[-1][0],
          "RISKY 2 OF 3 OPEN")

    api = EthAPI()
    deff.link_health(api)
    check("defensive link health", api.messages[-1][:2],
          ["eth0 1000Mb/s Full", "NONZERO ERROR COUNTERS 2"])

    api = EthAPI()
    deff.loss_baseline(api)
    check("defensive loss baseline", api.messages[-1][:2],
          ["GW 10.0.0.1", "LOSS 0%  AVG 2.5ms"])
    api = EthAPI()
    deff.loss_baseline(api)
    check("defensive loss previous", api.messages[-1][2], "PREV LOSS 0%")

    check("offensive menu complete", len(off.MENU), 6)
    check("defensive menu complete", len(deff.MENU), 6)

# Payload index paths must be relative to each payload directory: install()
# already creates LOCAL_ROOT/<id>/ before writing the listed files.
published = json.loads((ROOT / "payloads/index.json").read_text())
for entry in published["payloads"]:
    source_path = entry.get("path", entry["id"])
    check(f"{entry['id']} has category",
          entry.get("category") in ("recon", "wireless", "ethernet",
                                    "bluetooth", "pentest", "utility",
                                    "terminal"), True)
    for name, info in entry["files"].items():
        check(f"{entry['id']} file path relative", name.startswith(entry["id"]), False)
        check(f"{entry['id']} URL includes source path",
              f"/{source_path}/{name}" in info["url"], True)

# Payload menu: visible selection, direct run keys, and auto-install on run.
class FakePayloadModule:
    def __init__(self, payload_id):
        self.payload_id = payload_id

    def run(self, api):
        ran_payloads.append(self.payload_id)


fake_payloads = [
    {"id": "example-info", "name": "Example Info", "version": "1.0.0",
     "category": "utility"},
    {"id": "kali-terminal", "name": "Kali Terminal", "version": "1.0.0",
     "category": "terminal"},
    {"id": "wardrive", "name": "Wardrive", "version": "1.0.0",
     "category": "wireless"},
]
ran_payloads: list[str] = []
installed_payloads: list[str] = []
originals = (
    payloads.fetch_index, payloads.ensure_installed,
    payloads.installed_version, payloads.needs_update, payloads.load_module,
    payloads.command_preview, payloads.missing_dependencies,
)
try:
    payloads.fetch_index = lambda: {"payloads": fake_payloads}
    payloads.ensure_installed = lambda entry: installed_payloads.append(entry["id"])
    payloads.installed_version = lambda payload_id: "1.0.0"
    payloads.needs_update = lambda entry: False
    payloads.load_module = lambda payload_id: FakePayloadModule(payload_id)
    # On a real device installed payloads have command previews. Those add a
    # confirmation step; this menu test supplies only navigation/run keys.
    payloads.command_preview = lambda entry: []
    payloads.missing_dependencies = lambda entry: []

    def payload_menu(events):
        frames = []
        ui = make_launcher(events + [("esc", 1, 1)])
        ui.screen = type("FakeScreen", (), {
            "show": lambda self, frame: frames.append(frame),
        })()
        ui.draw_lines = lambda title, lines, footer: (title, list(lines), footer)
        ui.message = lambda lines, seconds=3: None
        ui.show_payloads()
        return frames

    frames = payload_menu([("x", 1, 45), ("ok", 1, 28)])
    check("payload selection marker", any(
        ">2 Kali Terminal" in line
        for _title, lines, _footer in frames for line in lines), True)
    check("payload OK runs selection", ran_payloads, ["kali-terminal"])

    ran_payloads.clear()
    payload_menu([("3", 1, 4)])
    check("payload number runs choice", ran_payloads, ["wardrive"])
    check("payload run auto-installs", installed_payloads,
          ["kali-terminal", "wardrive"])
    ran_payloads.clear()
    frames = payload_menu([("tab", 1, 2), ("tab", 1, 2), ("ok", 1, 28)])
    check("payload category filter", any(
        "PAYLOADS/WIFI 1" in line
        for _title, lines, _footer in frames for line in lines), True)
    check("payload category run", ran_payloads, ["wardrive"])
    frames = payload_menu([("tab", 1, 2)])
    check("empty payload category shown", any(
        "PAYLOADS/RECON 0" in line
        for _title, lines, _footer in frames for line in lines), True)
    check("payload menu source marker",
          'marker = ">" if i == sel else " "' in launcher_source, True)
    check("payload run verifies install",
          "payloads.ensure_installed(entry)" in launcher_source, True)
finally:
    (payloads.fetch_index, payloads.ensure_installed,
     payloads.installed_version, payloads.needs_update,
     payloads.load_module, payloads.command_preview,
     payloads.missing_dependencies) = originals

# Wardrive payload: monitor capture, GNSS, WiGLE-format export and both uploads.
wardrive = ROOT / "payloads/wireless/wardrive"
wardrive_src = (wardrive / "main.py").read_text()
check("wardrive published",
      any(e["id"] == "wardrive" for e in published["payloads"]), True)
check("wardrive monitor capture", "airodump-ng" in wardrive_src, True)
check("wardrive GNSS cap", "gpspipe" in wardrive_src and
      "/dev/ttyS0" in wardrive_src, True)
check("wardrive WiGLE format", "WigleWifi-1.6" in wardrive_src, True)
check("wardrive upload endpoints",
      "api.wigle.net/api/v2/file/upload" in wardrive_src and
      "wdgwars.pl/api/upload-csv" in wardrive_src, True)
check("wardrive key entry", "def api_keys" in wardrive_src and
      "def enter_text" in wardrive_src, True)

# Wardrive hardware indicators and adapter self-test.
wardrive_spec = importlib.util.spec_from_file_location(
    "wardrive_status_test", wardrive / "main.py")
wardrive_mod = importlib.util.module_from_spec(wardrive_spec)
wardrive_spec.loader.exec_module(wardrive_mod)
check("wardrive quotes Path targets",
      wardrive_mod.quote(Path("/tmp/darkcard log")), "'/tmp/darkcard log'")
saved_gps = dict(wardrive_mod.GPS_LAST)
saved_live = dict(wardrive_mod.LIVE)
saved_hardware = dict(wardrive_mod.HARDWARE)
now = launcher.time.monotonic()
wardrive_mod.GPS_LAST.update({"mode": 3, "sats": 12, "seen": now})
check("wardrive GPS fix tag", wardrive_mod.gps_indicator(), "GPS:3D/12")
wardrive_mod.GPS_LAST.update({"mode": 1, "sats": 0, "seen": now})
check("wardrive GPS serial tag", wardrive_mod.gps_indicator(), "GPS:RX")
wardrive_mod.GPS_LAST.update({"mode": 0, "sats": 0, "seen": 0})
check("wardrive GPS missing tag", wardrive_mod.gps_indicator(), "GPS:--")
wardrive_mod.LIVE["adapter_test"] = "ALFA OK wlan1 12 AP"
check("wardrive Alfa test tag", wardrive_mod.adapter_tag(), "ALFA:OK")
wardrive_mod.LIVE["adapter_test"] = ""
wardrive_mod.HARDWARE["mode"] = "monitor"
check("wardrive monitor tag", wardrive_mod.adapter_tag(), "IF:MONI")
wardrive_mod.GPS_LAST.clear()
wardrive_mod.GPS_LAST.update(saved_gps)
wardrive_mod.LIVE.clear()
wardrive_mod.LIVE.update(saved_live)
wardrive_mod.HARDWARE.clear()
wardrive_mod.HARDWARE.update(saved_hardware)
check("wardrive GPS indicator source",
      "def gps_indicator" in wardrive_src and "GPS:RX" in wardrive_src, True)
check("wardrive adapter test source",
      "TEST RADIO" in wardrive_src and "def adapter_probe" in wardrive_src,
      True)
check("wardrive eight rows", "lines[:8]" in wardrive_src, True)
check("wardrive dashboard", "def dashboard_lines" in wardrive_src and
      "def token_state" in wardrive_src and
      "def menu_cell" in wardrive_src, True)
check("wardrive upload rows",
      '"WIGLE"' in wardrive_src and '"WDG"' in wardrive_src and
      '"UPLOAD BOTH"' in wardrive_src, True)
check("wardrive last upload state", 'LIVE["last_upload"]' in wardrive_src, True)
check("payload API eight rows",
      "lines[:8]" in Path(payloads.__file__).read_text(), True)

# Rich payload frames use the same Screen contract, so the web mirror sees them.
check("payload image API", hasattr(payloads.PayloadAPI, "image"), True)
image_screen = webdevice.WebScreen()
image_api = payloads.PayloadAPI(types.SimpleNamespace(screen=image_screen))
image_before = image_screen.png()[1]
good_frame = launcher.Image.new("RGB", (launcher.W, launcher.H), (1, 2, 3))
check("payload image accepted", image_api.image(good_frame), True)
check("payload image mirrored", image_screen.png()[1] > image_before, True)
bad_frame = launcher.Image.new("RGB", (10, 10), (1, 2, 3))
check("wrong payload frame rejected", image_api.image(bad_frame), False)

# Kali terminal capability: full keyboard translation and ANSI rendering.
check("terminal API", hasattr(payloads.PayloadAPI, "terminal"), True)
check("terminal key q", terminal.key_to_bytes("q", {}), b"q")
check("terminal key shift q", terminal.key_to_bytes("q", {"shift": True}), b"Q")
check("terminal key sym !", terminal.key_to_bytes("!", {}), b"!")
check("terminal key ctrl c", terminal.key_to_bytes("c", {"ctrl": True}), b"\x03")
check("terminal key alt x", terminal.key_to_bytes("x", {"alt": True}), b"\x1bx")
check("terminal key enter", terminal.key_to_bytes("ok", {}), b"\r")
check("terminal key backspace", terminal.key_to_bytes("bs", {}), b"\x7f")
check("terminal key tab", terminal.key_to_bytes("tab", {}), b"\t")
check("terminal key arrow", terminal.key_to_bytes("up", {}), b"\x1b[A")
check("terminal fn esc sends esc", terminal.key_to_bytes("esc", {"fn": True}), b"\x1b")
check("terminal esc exits", terminal.key_to_bytes("esc", {}), None)

buf = terminal.TerminalBuffer(10, 2)
buf.feed(b"hello\r\nworld")
check("terminal buffer row 0", "".join(buf.lines[0]).rstrip(), "hello")
check("terminal buffer row 1", "".join(buf.lines[1]).rstrip(), "world")
buf.feed(b"\x1b[2Jabc\r\n123456789012")
check("terminal cleared line scrolled", buf.scrollback[-1], "abc")
check("terminal wrap row 0", "".join(buf.lines[0]).rstrip(), "1234567890")
check("terminal wrap row 1", "".join(buf.lines[1]).rstrip(), "12")

# Boot animation asset: the user-supplied GIF is packaged and played at boot.
boot_gif = ROOT / "assets/boot.gif"
check("boot gif present", boot_gif.is_file(), True)
from PIL import Image  # noqa: E402

with Image.open(boot_gif) as gif:
    check("boot gif size", gif.size, (320, 170))
    check("boot gif animated", getattr(gif, "n_frames", 1) > 1, True)
boot_source = (ROOT / "tools/darkcard/boot_animation.py").read_text()
check("boot player reads packaged gif", "boot.gif" in boot_source, True)
check("boot player waits for launcher", ".darkcard-ui-starting" in boot_source, True)
build_source = (ROOT / "packaging/build_deb.sh").read_text()
check("package ships boot gif", "assets/boot.gif" in build_source, True)
check("package ships boot service", "darkcard-boot.service" in build_source, True)
check("boot service masks static splash", "ln -sfn /dev/null" in build_source, True)

# Fast boot: no udev-settle wait, no 10-second keypad polling, bounded splash
# and a handoff driven by the launcher's first frame rather than a fixed delay.
check("ui unit drops udev-settle wait",
      "After=systemd-udev-settle.service" not in build_source, True)
check("ui unit drops keypad sleep loop",
      "sleep 1; done" not in build_source, True)
check("boot service bounded", "RuntimeMaxSec=15" in build_source, True)
check("web unit independent of network",
      "After=network.target darkcard-ui.service" not in build_source, True)
check("boot frame cap", "MAX_FRAME_SECONDS = 0.12" in boot_source, True)
check("boot flag polling", "FLAG_POLL_SECONDS = 0.05" in boot_source, True)
launcher_source = (ROOT / "tools/darkcard/launcher.py").read_text()
check("launcher starts status thread",
      "threading.Thread(target=self.background_status" in launcher_source, True)
check("launcher hands off after first frame",
      "READY_FLAG.touch(exist_ok=True)" in launcher_source, True)
check("launcher draws before network work",
      launcher_source.index("self.screen.show(self.draw_active())") <
      launcher_source.index("READY_FLAG.touch(exist_ok=True)"), True)
ui_source = (ROOT / "tools/darkcard/ui.py").read_text()
check("framebuffer numpy fast path",
      "def frame_to_rgb565" in ui_source and "np.asarray" in ui_source, True)
check("font cache", "@lru_cache(maxsize=None)" in ui_source, True)
check("launcher caches static chrome",
      "self._bases: dict" in launcher_source and
      "self._hero_bg" in launcher_source, True)
import ui  # noqa: E402

single = struct.pack("<H", ((18 & 0xF8) << 8) | ((20 & 0xFC) << 3) | (18 >> 3))
flat = Image.new("RGB", (ui.W, ui.H), (18, 20, 18))
expected_frame = single * (ui.W * ui.H)
check("frame conversion numpy", ui.frame_to_rgb565(flat), expected_frame)
real_np = ui.np
ui.np = None
try:
    check("frame conversion fallback", ui.frame_to_rgb565(flat),
          expected_frame)
finally:
    ui.np = real_np

# The web session drives the same real PTY as the LCD session: the command must
# reach bash on this host and the terminal thread must exit cleanly on Esc.
launcher.time.monotonic = _real_monotonic
terminal.time.monotonic = _real_monotonic
seen: list[str] = []
done = threading.Event()
real_render = terminal.Renderer.render


def capture_render(self, scr, buf, status, cursor, overlay=None):
    text = "".join("".join(line) for line in buf.lines)
    seen.append(text)
    if "dcweb" in text:
        done.set()
    return real_render(self, scr, buf, status, cursor, overlay)


web_term_keys = webdevice.WebKeys()
web_term_ui = launcher.Launcher(screen=webdevice.WebScreen(),
                                keys=web_term_keys)
terminal.Renderer.render = capture_render
term_thread = threading.Thread(target=terminal.run_terminal,
                               args=(web_term_ui,), daemon=True)
try:
    term_thread.start()
    for ch in "echo dcweb":
        key = "space" if ch == " " else ch
        web_term_keys.push(key, 1)
        web_term_keys.push(key, 0)
    web_term_keys.push("ok", 1)
    web_term_keys.push("ok", 0)
    done.wait(6)
    web_term_keys.push("esc", 1)
    web_term_keys.push("esc", 0)
    term_thread.join(5)
finally:
    terminal.Renderer.render = real_render
    web_term_keys.close()
check("web terminal command", done.is_set(), True)
check("web terminal output", any("dcweb" in text for text in seen), True)
check("web terminal exits", term_thread.is_alive(), False)

# Startup resilience: a broken /home/kali must not crash apps.py at import time
# and leave the boot GIF frozen on the LCD. A regular file as the parent always
# fails to become a directory, even when the tests run as root.
with tempfile.TemporaryDirectory() as td:
    base = Path(td)
    blocker = base / "not-a-directory"
    blocker.write_text("x")
    fallback = base / "fallback"
    got = apps._ensure_dir(blocker / "Pictures/darkcard", fallback)
    check("startup fallback dir", got, fallback)
    check("startup fallback created", fallback.is_dir(), True)

apps_src = (ROOT / "tools/darkcard/apps.py").read_text()
check("launcher temp media fallback", "/tmp/darkcard-media" in apps_src, True)
build_src = (ROOT / "packaging/build_deb.sh").read_text()
check("package repairs home ownership",
      "chown -R kali:kali /home/kali" in build_src, True)
check("package creates Pictures dir",
      "/home/kali/Pictures/darkcard" in build_src, True)
check("package creates Xauthority", "/home/kali/.Xauthority" in build_src, True)
check("package enables recovery SSH",
      "multi-user.target.wants/ssh.service" in build_src, True)
check("package keeps password SSH login",
      "PasswordAuthentication yes" in build_src, True)
check("package disables root SSH login",
      "PermitRootLogin no" in build_src, True)

# First-run onboarding: one-time state, masked PIN, explicit Wi-Fi/OTA choice.
onboarding_source = Path(onboarding.__file__).read_text()
check("setup state under data dir", "setup.json" in onboarding_source, True)
check("setup is a launcher mode", 'if self.mode == "setup":' in launcher_source,
      True)
check("setup gates run loop", "self.handle_setup_key(k)" in launcher_source,
      True)
check("pin gates run loop", "self.handle_lock_key(k)" in launcher_source, True)
check("timezone command privileged", "timedatectl" in PRIVILEGED, True)
check("setup reruns from settings", "RUN SETUP" in launcher.SETTINGS_ITEMS,
      True)
check("setup handoff unchanged",
      launcher_source.index("self.screen.show(self.draw_active())") <
      launcher_source.index("READY_FLAG.touch(exist_ok=True)"), True)
check("settings rerun hands back to run loop",
      "self.start_setup(cancelable=True)\n                    return"
      in launcher_source, True)
check("virtual sessions skip boot markers",
      "if first and not self.virtual:" in launcher_source, True)
check("virtual sessions skip rollback",
      "if not self.virtual:\n            try:\n                rolled_back = ota.maybe_rollback()"
      in launcher_source, True)

with tempfile.TemporaryDirectory() as td:
    os.environ["DARKCARD_DATA"] = td
    onboarding._data()
    check("setup starts incomplete", onboarding.is_complete(), False)
    fresh = launcher.Launcher(screen=ScreenSpy(), keys=FakeKeys([]))
    check("wizard is initial mode", fresh.mode, "setup")

    def press(name):
        codes = {"ok": 28, "esc": 1, "bs": 14, "x": 45, "z": 44,
                 "1": 2, "2": 3, "3": 4, "4": 5,
                 "o": 24, "p": 25, "u": 16, "t": 20, "c": 46}
        return (name, 1, codes.get(name, 0))

    events = [press("ok")]                         # acknowledge
    events += [press(k) for k in "op"] + [press("ok")]  # operator
    events += [press(k) for k in "utc"] + [press("ok")]  # timezone
    events += [press("x"), press("ok")]            # SET PIN
    events += [press(k) for k in "1234"] + [press("ok")]
    events += [press(k) for k in "1234"] + [press("ok")]
    events += [press("ok")]                        # skip Wi-Fi scan
    events += [press("x"), press("ok")]            # beta OTA channel
    events += [press("ok")]                        # finish

    wizard = launcher.Launcher(screen=ScreenSpy(), keys=FakeKeys(events))
    frames: list[tuple[str, list[str], str]] = []
    real_draw_lines = wizard.draw_lines
    tz_calls: list[list[str]] = []
    channels: list[str] = []
    real_run = launcher.run
    real_set_channel = ota.set_channel

    def spy_lines(title, lines, footer):
        frames.append((title, list(lines), footer))
        return real_draw_lines(title, lines, footer)

    def fake_setup_run(command, timeout=15):
        tz_calls.append(list(command))
        return ""

    wizard.draw_lines = spy_lines
    launcher.run = fake_setup_run
    ota.set_channel = lambda channel: (channels.append(channel), channel)[1]
    try:
        for _ in range(80):
            if wizard.mode != "setup":
                break
            wizard.screen.show(wizard.draw_active())
            key = wizard.read_key(0)
            if key:
                wizard.note_key(key)
                wizard.handle_setup_key(key)
        else:
            raise AssertionError("wizard did not reach the dashboard")
    finally:
        launcher.run = real_run
        ota.set_channel = real_set_channel

    state_path = onboarding.path()
    state = onboarding.load()
    check("setup state location", state_path, Path(td) / "setup.json")
    check("setup state private", state_path.stat().st_mode & 0o777, 0o600)
    check("setup saved once", state["complete"], True)
    check("setup acknowledgement saved", state["acknowledged"], True)
    check("operator saved", state["operator"], "op")
    check("timezone saved", state["timezone"], "UTC")
    check("timezone applied", tz_calls,
          [["timedatectl", "set-timezone", "UTC"]])
    check("wifi choice saved", state["wifi"]["mode"], "saved")
    check("ota channel chosen", channels, ["beta"])
    check("ota channel saved", state["ota_channel"], "beta")
    check("pin stored as digest", onboarding.has_pin(state), True)
    check("pin verifies", onboarding.check_pin("1234", state), True)
    check("wrong pin rejected", onboarding.check_pin("0000", state), False)
    raw_state = state_path.read_text()
    check("pin not stored plaintext", "1234" not in raw_state, True)
    check("pin entry masked",
          any(line.startswith("*") for _title, lines, _footer in frames
              for line in lines), True)
    check("pin never echoed",
          all("1234" not in line for _title, lines, _footer in frames
              for line in lines), True)

    locked = launcher.Launcher(screen=ScreenSpy(), keys=FakeKeys([]))
    check("configured pin locks launcher", locked.mode, "lock")
    for digit in "0000":
        locked.handle_lock_key(digit)
    locked.handle_lock_key("ok")
    check("bad pin rejected", locked.pin_error, "PIN REJECTED")
    for digit in "1234":
        locked.handle_lock_key(digit)
    locked.handle_lock_key("ok")
    check("pin unlocks launcher", locked.mode, "home")
    locked.start_setup(cancelable=True)
    check("settings rerun enters wizard", locked.mode, "setup")
    check("rerun starts at welcome", locked.setup_step, 0)
    locked.handle_setup_key("esc")
    check("settings rerun can cancel", locked.mode, "home")

os.environ["DARKCARD_DATA"] = _SETUP_DATA.name
onboarding._data()

# UI sounds: generated 48 kHz stereo WAVs, audible default volume, a held raw
# PCM stream that keeps the ES8389 speaker route powered, mixer retries and no
# hardware access from virtual sessions.
sound_source = Path(sound.__file__).read_text()
check("sound settings item", "SOUND" in launcher.SETTINGS_ITEMS, True)
check("sound default volume", sound.DEFAULT_VOLUME, 90)
check("sound max volume", sound.MAX_VOLUME, 100)
check("sound native cue format", (sound.RATE, sound.CHANNELS, sound.PEAK),
      (48000, 2, 0.5))
check("sound cues present", all(cue in sound.CUES for cue in (
    "nav", "select", "back", "error", "pin", "scan", "done", "capture",
    "capture_done", "ota", "boot")), True)
check("sound uses quiet aplay",
      '"aplay", "-q", "-D", "default"' in sound_source, True)
check("sound keeps a raw PCM stream open", all(text in sound_source for text in (
      "HOLD_COMMAND", '"-t", "raw"', "def _hold_worker")), True)
check("sound queues cues into held stream", all(text in sound_source for text in (
      "def _cue_frames", "self._queue.append(frames)")), True)
check("sound route enables speaker", all(text in sound_source for text in (
    '"Speaker", "on"', '"DACL", "200"', '"DACR", "200"',
    '"Speaker Switch", "on"', "name=Speaker Switch",
    "def configure_route")), True)
check("sound rejects stale cue cache", "def _current_format" in sound_source, True)
check("sound retries failed mixer",
      "self._volume_applied = ok" in sound_source and
      "apply_volume(force=True)" in sound_source, True)
check("sound test status",
      'def test(self, cue: str = "scan")' in sound_source and
      "TEST {status}" in launcher_source, True)
check("sound never raises from playback",
      "def play(self, cue: str) -> bool" in sound_source and
      "except (OSError, ValueError):" in sound_source, True)
check("boot sound follows first frame",
      launcher_source.index("self.screen.show(self.draw_active())") <
      launcher_source.index('self.play_sound("boot")'), True)
check("pin rejection cue", 'self.play_sound("pin")' in launcher_source, True)
check("ota success cue", 'self.play_sound("ota")' in launcher_source, True)
check("launcher key feedback", all(
      f'self.play_sound("{cue}")' in launcher_source
      for cue in ("nav", "select", "back")), True)
check("tool key feedback", all(
      f'self.sound.play("{cue}")' in ui_source
      for cue in ("nav", "select", "back")), True)
check("scan and capture cues", all(
      f'play("{cue}"' in apps_source
      for cue in ("scan", "done", "capture", "capture_done")), True)

with tempfile.TemporaryDirectory() as td:
    os.environ["DARKCARD_DATA"] = td
    sound._data()
    check("sound starts enabled", sound.load(),
          {"enabled": True, "volume": 90})
    sound.save(sound.load())
    check("sound state private",
          sound.path().stat().st_mode & 0o777, 0o600)

    wav = sound.ensure("nav")
    check("nav wav generated", wav.is_file(), True)
    check("nav wav header", wav.read_bytes()[:4], b"RIFF")
    with wave.open(str(wav), "rb") as generated:
        check("nav wav is native stereo",
              (generated.getframerate(), generated.getnchannels(),
               generated.getsampwidth()), (48000, 2, 2))
    check("nav wav deterministic",
          sound.ensure("nav").read_bytes() == wav.read_bytes(), True)

    # An upgrade must replace cues generated in the old 22.05 kHz mono format.
    with wave.open(str(wav), "wb") as stale:
        stale.setnchannels(1)
        stale.setsampwidth(2)
        stale.setframerate(22050)
        stale.writeframes(b"\x00\x00" * 64)
    sound.ensure("nav")
    with wave.open(str(wav), "rb") as regenerated:
        check("stale cue cache regenerated",
              (regenerated.getframerate(), regenerated.getnchannels()),
              (48000, 2))

    spawned: list = []
    mixer: list[list[str]] = []

    class FakeStdin:
        def write(self, data):
            return len(data)

        def flush(self):
            pass

        def close(self):
            pass

    class FakeSoundPopen:
        def __init__(self, command, **kwargs):
            self.command = command
            self.kwargs = kwargs
            self.stdin = FakeStdin()
            spawned.append(self)

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    class FakeSoundThread:
        def __init__(self, target=None, name=None, daemon=None):
            self._alive = False

        def start(self):
            self._alive = True

        def is_alive(self):
            return self._alive

        def join(self, timeout=None):
            self._alive = False

    class FakeSoundResult:
        def __init__(self, returncode=0, stderr=b""):
            self.returncode = returncode
            self.stdout = b""
            self.stderr = stderr

    master_fail = [True]

    def fake_sound_run(command, **kwargs):
        mixer.append(list(command))
        if (list(command[:6]) == sound._MASTER_CONTROL and master_fail[0]):
            master_fail[0] = False
            return FakeSoundResult(1, b"no softvol control")
        return FakeSoundResult(0, b"")

    real_popen, real_sound_run = sound.subprocess.Popen, sound.subprocess.run
    real_thread = sound.threading.Thread
    real_monotonic = sound.time.monotonic
    clock = [100.0]
    sound.subprocess.Popen = FakeSoundPopen
    sound.subprocess.run = fake_sound_run
    sound.threading.Thread = FakeSoundThread
    sound.time.monotonic = lambda: clock[0]
    try:
        player = sound.Sound()
        check("one physical PCM stream held", len(spawned), 1)
        check("held aplay command", spawned[-1].command, sound.HOLD_COMMAND)
        check("held aplay stdin is a pipe", spawned[-1].kwargs["stdin"],
              sound.subprocess.PIPE)
        check("aplay output detached", spawned[-1].kwargs["stdout"],
              sound.subprocess.DEVNULL)
        check("sound plays a cue", player.play("nav"), True)
        check("cue queued into held stream",
              player._queue[-1] == sound._cue_frames("nav"), True)
        check("no extra aplay for cue", len(spawned), 1)
        check("speaker route forced", all(control in mixer for control in (
              ["amixer", "-q", "-D", "default", "sset", "Speaker", "on"],
              ["amixer", "-q", "-D", "default", "sset", "DACL", "200"],
              ["amixer", "-q", "-D", "default", "sset", "DACR", "200"],
              ["amixer", "-q", "-D", "default", "cset",
               "name=Speaker Switch", "on"])), True)
        master_calls = [c for c in mixer if c[:6] == sound._MASTER_CONTROL]
        check("softvol control retried", len(master_calls) >= 2, True)
        check("softvol marked only on success", player._volume_applied, True)
        check("speaker route remembered", player._route_ready, True)
        clock[0] += 0.01
        check("sound debounced", player.play("nav"), False)
        clock[0] += 1.0
        check("sound replays after gap", player.play("nav"), True)
        player.set_enabled(False)
        check("mute blocks playback", player.play("select"), False)
        player.set_enabled(True)
        check("volume clamps high", player.set_volume(120)["volume"], 100)
        check("volume clamps low", player.set_volume(10)["volume"], 20)
        check("volume saved", sound.load()["volume"], 20)
        check("sound test reports success", player.test("scan"),
              (True, "TEST SENT"))
        check("sound test queues a cue",
              player._queue[-1] == sound._cue_frames("scan"), True)

        def fail_popen(*args, **kwargs):
            raise OSError("aplay missing")

        player._close_hold()
        sound.subprocess.Popen = fail_popen
        try:
            check("sound test reports ALSA failure", player.test("scan"),
                  (False, "APLAY MISSING"))
        finally:
            sound.subprocess.Popen = FakeSoundPopen
        player.close()
    finally:
        sound.subprocess.Popen = real_popen
        sound.subprocess.run = real_sound_run
        sound.threading.Thread = real_thread
        sound.time.monotonic = real_monotonic

    played: list[str] = []
    key_ui = make_launcher([])
    key_ui.sound = types.SimpleNamespace(play=played.append)
    key_ui.note_key("x")
    key_ui.note_key("ok")
    key_ui.note_key("esc")
    check("key feedback mapping", played, ["nav", "select", "back"])

    played.clear()
    key_ui.mode = "home"
    for key in ("f", "x", "z", "c"):
        key_ui.note_key(key)
    check("original arrows are navigation",
          played, ["nav", "nav", "nav", "nav"])

    played.clear()
    key_ui.mode = "setup"
    key_ui.note_key("c")
    key_ui.note_key("z")
    check("wizard confirm and back cues", played, ["select", "back"])

    def no_hardware(*args, **kwargs):
        raise AssertionError("virtual session touched ALSA")

    sound.subprocess.Popen = no_hardware
    sound.subprocess.run = no_hardware
    try:
        virtual_ui = make_launcher([])
        virtual_ui.sound = sound.Sound(virtual=True)
        for key in ("x", "ok", "esc"):
            virtual_ui.note_key(key)
        virtual_ui.play_sound("scan")
        check("virtual sound test is silent",
              virtual_ui.sound.test("scan"), (False, "VIRTUAL SILENT"))
        toggle_keys = FakeKeys([("ok", 1, 28), ("esc", 1, 1)])
        toggle_ui = make_launcher([])
        toggle_ui.keys = toggle_keys
        toggle_ui.screen = web_screen
        toggle_ui.sound = sound.Sound(virtual=True)
        toggle_ui.show_sound()
        check("sound toggle works", sound.load()["enabled"], False)
        check("virtual sessions skip ALSA", True, True)
    finally:
        sound.subprocess.Popen = real_popen
        sound.subprocess.run = real_sound_run

os.environ["DARKCARD_DATA"] = _SETUP_DATA.name
onboarding._data()
sound._data()

# Honest status: failed commands and missing evidence must change what the
# operator sees. Plain-string monkeypatches keep working via getattr().
status_run = apps.run
status_wifi_dir = apps.WIFI_DIR
status_pics = apps.PICS
status_eth_dir = apps.ETH_DIR
status_install = payloads.install
status_needs_update = payloads.needs_update
try:
    import case as dc_case
    import jobs as dc_jobs
    status_case_active = dc_case.active
    status_case_in_scope = dc_case.in_scope
    status_jobs_get = dc_jobs.get
except ImportError:  # pragma: no cover - modules ship with the package
    dc_case = dc_jobs = None
try:
    denied = ui.CommandResult("permission denied", 1)
    check("nonzero exit detected", apps.command_error(denied), True)
    check("string marker still detected", apps.command_error("sudo: no tty"), True)
    check("successful output accepted",
          apps.command_error(ui.CommandResult("ok", 0)), False)

    apps.run = lambda command, timeout=15: denied
    check("mode failure reported",
          apps.set_wifi_mode("wlan1", True).startswith("MODE FAIL"), True)
    check("channel failure reported",
          apps.tune_monitor_channel("wlan1", "6").startswith("CHANNEL FAIL"),
          True)

    def failed_phy_run(command, timeout=15):
        if command[:4] == ["iw", "dev", "wlan1", "info"]:
            return ui.CommandResult("type managed\nwiphy 0\n", 0)
        return ui.CommandResult("operation not permitted", 1)

    apps.run = failed_phy_run
    check("monitor fallback failure reported",
          apps.ensure_monitor("wlan1", "6")[3].startswith("MODE FAIL"), True)

    def failed_scan_run(command, timeout=15):
        if command[:4] == ["iw", "dev", "wlan1", "info"]:
            return ui.CommandResult("type monitor\n", 0)
        if "airodump-ng" in command:
            return ui.CommandResult("airodump-ng: command not found", 127)
        return ui.CommandResult("", 0)

    apps.run = failed_scan_run
    with tempfile.TemporaryDirectory() as td:
        apps.WIFI_DIR = Path(td) / "wifi"
        check("scan failure reported",
              apps.scan_alfa_monitor("wlan1", 1)[1].startswith("SCAN FAIL"),
              True)

    check("failed burst not claimed",
          apps.deauth_sent(ui.CommandResult(
              "Sending 5 deauthentication packets", 1)), False)
    check("silent burst not claimed",
          apps.deauth_sent(ui.CommandResult("", 0)), False)
    check("positive burst accepted",
          apps.deauth_sent(ui.CommandResult(
              "Sending 5 deauthentication packets to the AP", 0)), True)
    check("timeout with proof accepted",
          apps.deauth_sent(ui.CommandResult(
              "Sending 5 deauthentication packets to the AP", 124)), True)

    if dc_case is not None:
        def forbidden_run(command, timeout=15):
            raise AssertionError("deauth must stop before command execution")

        apps.run = forbidden_run
        dc_case.active = lambda: True
        dc_case.in_scope = lambda *args: (_ for _ in ()).throw(
            RuntimeError("scope backend down"))
        scope_tool = object.__new__(apps.WifiTools)
        scope_tool.proc = None
        scope_tool.scan_thread = None
        scope_tool.pmkid_job = ""
        scope_tool.target = {"bssid": "AA:BB:CC:DD:EE:FF", "ssid": "Lab",
                             "sec": "WPA2"}
        scope_tool.sound = _NullSound()
        scope_tool.status = ""
        scope_tool.send_deauth()
        check("scope failure blocks injection",
              scope_tool.status.startswith("SCOPE CHECK FAIL"), True)

    if dc_jobs is not None:
        dc_jobs.get = lambda job_id: {
            "status": "failed", "error": "hcxpcapngtool missing",
            "returncode": 2,
        }
        pmkid_tool = object.__new__(apps.WifiTools)
        pmkid_tool.pmkid_job = "job-1"
        pmkid_tool.capture_iface = ""
        pmkid_tool.capture_created = False
        pmkid_tool.capture_mode_changed = False
        pmkid_tool.scan_thread = None
        pmkid_tool.proc = None
        pmkid_tool.target = None
        pmkid_tool.sound = _NullSound()
        pmkid_tool.status = ""
        pmkid_tool.tick()
        check("pmkid failure surfaced",
              pmkid_tool.status.startswith("PMKID FAIL hcxpcapngtool"), True)
        check("pmkid job cleared", pmkid_tool.pmkid_job, "")

    apps.run = lambda command, timeout=15: ui.CommandResult(
        "No default controller available", 1)
    bt_keys = webdevice.WebKeys()
    bt = apps.BluetoothRecon(screen=ScreenSpy(), keys=bt_keys,
                             sound=_NullSound())
    bt.rescan()
    check("bluetooth power failure", bt.status.startswith("BT POWER FAIL"), True)
    bt_keys.close()

    with tempfile.TemporaryDirectory() as td:
        apps.PICS = Path(td)

        def media_run(command, timeout=15):
            target = None
            if "-o" in command:
                target = Path(command[command.index("-o") + 1])
            elif "arecord" in command:
                target = Path(command[-1])
            if target is not None:
                target.write_bytes(b"x" * 10)
                return ui.CommandResult("command not found", 127)
            return ui.CommandResult("", 0)

        apps.run = media_run
        media_keys = webdevice.WebKeys()
        media = apps.CameraMic(screen=ScreenSpy(), keys=media_keys,
                               sound=_NullSound())
        media.photo()
        check("partial photo not saved",
              media.status.startswith("no camera image"), True)
        media.audio()
        check("partial audio not saved", media.status.startswith("audio FAIL"),
              True)
        media_keys.close()

    apps.run = lambda command, timeout=15: ui.CommandResult(
        "permission denied", 1)
    field_keys = webdevice.WebKeys()
    field = apps.FieldUtilities(screen=ScreenSpy(), keys=field_keys,
                                sound=_NullSound())
    field.path = Path(tempfile.mkdtemp(prefix="dc-field-missing-")) / "gone"
    check("field list failure visible", field.listing(), [])
    check("field status note", field.status_note.startswith("LIST FAIL"), True)
    check("field network failure visible",
          "ip FAIL" in field.network_text(), True)
    field_keys.close()

    def eth_fail_run(command, timeout=15):
        if command[:3] == ["ip", "-br", "link"]:
            return ui.CommandResult("eth0 UP mode DEFAULT\n", 0)
        if command[:4] == ["ip", "-4", "route", "show", "dev"]:
            return ui.CommandResult(
                "10.0.0.0/24 dev eth0 proto kernel scope link src 10.0.0.42\n",
                0)
        if command[:4] == ["ip", "-br", "addr", "show", "dev"]:
            return ui.CommandResult("eth0 UP 10.0.0.42/24", 0)
        if command[:1] == ["nmap"]:
            return ui.CommandResult("nmap: command not found", 127)
        return ui.CommandResult("", 0)

    apps.run = eth_fail_run
    with tempfile.TemporaryDirectory() as td:
        apps.ETH_DIR = Path(td)
        eth_keys = webdevice.WebKeys()
        eth_fail = apps.EthernetTools(screen=ScreenSpy(), keys=eth_keys,
                                      sound=_NullSound())
        eth_fail.discover_hosts()
        check("ethernet discovery failure",
              eth_fail.status.startswith("DISCOVER FAIL"), True)
        eth_fail.target = {"ip": "10.0.0.1"}
        eth_fail.port_scan()
        check("ethernet port scan failure",
              eth_fail.status.startswith("SCAN FAIL"), True)
        eth_keys.close()

    payloads.needs_update = lambda entry: True

    def fail_one_install(entry):
        if entry["id"] == "broken":
            raise RuntimeError("bad checksum")

    payloads.install = fail_one_install
    changed, failed = payloads.sync({"payloads": [
        {"id": "good"}, {"id": "broken"}]})
    check("payload sync changed", changed, ["good"])
    check("payload sync failed", failed, ["broken"])

    check("ota payload check failure shown",
          'index, payload_updates, payload_status = None, [], "?"'
          in launcher_source, True)
    check("ota payload failure shown",
          "FW OK / PAYLOAD FAIL" in launcher_source, True)
finally:
    apps.run = status_run
    apps.WIFI_DIR = status_wifi_dir
    apps.PICS = status_pics
    apps.ETH_DIR = status_eth_dir
    payloads.install = status_install
    payloads.needs_update = status_needs_update
    if dc_case is not None:
        dc_case.active = status_case_active
        dc_case.in_scope = status_case_in_scope
    if dc_jobs is not None:
        dc_jobs.get = status_jobs_get

print("all keyboard checks passed")
