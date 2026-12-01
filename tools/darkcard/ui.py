"""Minimal framebuffer UI framework for DarkCard tools.

Original code written for DarkCard. It draws to the Cardputer Zero's ST7789
framebuffer and reads the TCA8418 keyboard through Linux evdev, with no
dependency on any other project's tool code.
"""

from __future__ import annotations

import datetime
import glob
import os
import select
import struct
import subprocess
import time
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Callable

import sound as ui_sound

from PIL import Image, ImageDraw, ImageFont

try:
    import numpy as np
except ImportError:  # pragma: no cover - runtime package installs numpy
    np = None

W, H = 320, 170
BAR = 18
FB_PATH = "/dev/fb0"

# Muted charcoal / phosphor palette. These are deliberately low-saturation:
# the LCD should read like worn terminal hardware, not a toy menu.
BG = (10, 11, 10)
PANEL = (18, 20, 18)
PANEL_HI = (27, 31, 27)
SELECT = (28, 36, 29)
GREEN = (142, 170, 126)
DIM = (55, 66, 54)
CYAN = (104, 143, 137)
WHITE = (194, 196, 182)
RED = (176, 91, 76)
AMBER = (176, 141, 84)
PURPLE = (135, 117, 151)

# Familiar shell palette: charcoal cards, green selection, yellow wordmark and
# a cool blue accent on the focused card.
STOCK_BG = (0, 0, 0)
STOCK_BAR = (34, 34, 34)
STOCK_CARD = (34, 34, 34)
STOCK_BORDER = (68, 68, 68)
STOCK_SIDE_BORDER = (34, 34, 34)
STOCK_GREEN = (51, 204, 51)
STOCK_BLUE = (0, 143, 254)
STOCK_YELLOW = (255, 204, 0)
STOCK_TEXT = (221, 221, 221)
STOCK_MUTED = (128, 128, 128)

MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
MONO_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
EVIOCGRAB = 0x40044590

# Keycodes from m5stack-linux-dtoverlays' tca8418_m5stack.dts. The driver emits
# base codes normally, keymap1 codes with Sym held and keymap2 codes with Fn.
KEY_NAMES = {
    1: "esc", 2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8",
    10: "9", 11: "0", 14: "bs", 15: "tab", 28: "ok",
    16: "q", 17: "w", 18: "e", 19: "r", 20: "t", 21: "y", 22: "u", 23: "i",
    24: "o", 25: "p",
    29: "ctrl", 30: "a", 31: "s", 32: "d", 33: "f", 34: "g", 35: "h", 36: "j",
    37: "k", 38: "l", 42: "shift",
    44: "z", 45: "x", 46: "c", 47: "v", 48: "b", 49: "n", 50: "m", 56: "alt",
    57: "space",
    # Fn-layer cursor / editing keys.
    102: "home", 103: "up", 104: "pgup", 105: "left", 106: "right",
    107: "end", 108: "down", 109: "pgdn", 110: "insert", 111: "del", 119: "del",
    59: "f1", 60: "f2", 61: "f3", 62: "f4", 63: "f5", 64: "f6",
    65: "f7", 66: "f8", 67: "f9", 68: "f10", 87: "f11", 88: "f12",
    164: "play", 165: "prev", 163: "next", 224: "bright_down",
    225: "bright_up", 113: "mute", 114: "voldown", 115: "volup",
    138: "help", 99: "sysrq",
    383: "sym", 389: "fn",
    # Sym layer. The driver switches to linux,keymap1 when Sym is active, then
    # the console keymap (tca8418_keypad_m5stack_keymap.map) relabels those
    # evdev codes with the blue symbols actually printed on the keycaps.
    26: "!", 27: "@", 39: "#", 40: "$", 41: "%", 43: "^", 51: "&", 52: "*",
    53: "(", 94: ")", 55: "~", 69: "`", 70: "_", 71: "-", 72: "+", 73: "=",
    74: "[", 75: "]", 76: "{", 77: "}", 79: ";", 80: ":", 81: "'", 82: '"',
    83: "<", 85: ">", 86: "\\", 89: "|", 90: ",", 91: ".", 92: "/", 93: "?",
}
SEMANTIC = {
    # Plain letters double as vi-style navigation; arrows work with Sym held.
    "up": ("up", "k", "i"), "down": ("down", "j", "m"),
    "left": ("left", "h"), "right": ("right", "l"),
    "ok": ("ok", "enter"), "esc": ("esc",),
    "back": ("esc", "bs"), "tab": ("tab",),
}


@lru_cache(maxsize=None)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    path = MONO_BOLD if bold else MONO
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def rgb565(pixel: tuple[int, int, int]) -> bytes:
    r, g, b = pixel
    return struct.pack("<H", ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3))


def frame_to_rgb565(image: Image.Image) -> bytes:
    """Convert a full frame to the ST7789 RGB565 byte order.

    The pure-Python version loops 54,400 times per frame and was the single
    biggest per-frame cost. NumPy does the same conversion in a few array
    operations when available.
    """
    if np is not None:
        pixels = np.asarray(image, dtype=np.uint8)
        value = (((pixels[:, :, 0].astype(np.uint16) & 0xF8) << 8)
                 | ((pixels[:, :, 1].astype(np.uint16) & 0xFC) << 3)
                 | (pixels[:, :, 2].astype(np.uint16) >> 3))
        return value.astype("<u2").tobytes()
    px = image.load()
    raw = bytearray()
    for y in range(H):
        for x in range(W):
            raw += rgb565(px[x, y])
    return bytes(raw)


def default_fb() -> str:
    """Find the Cardputer Zero LCD framebuffer.

    The ST7789 fb is exposed as /dev/fb_lcd by 99-cardputer-zero-lcd.rules.
    Its numbered alias can be fb0 or fb1 depending on probe order, so never
    assume /dev/fb0 is the LCD (upstream APPLaunch tries fb_lcd first too).
    """
    for candidate in (os.environ.get("DARKCARD_FB"), "/dev/fb_lcd", FB_PATH):
        if candidate and os.path.exists(candidate):
            return candidate
    return FB_PATH


class Screen:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or default_fb()
        self.fd = os.open(self.path, os.O_RDWR)

    def show(self, image: Image.Image) -> None:
        raw = frame_to_rgb565(image.convert("RGB"))
        os.lseek(self.fd, 0, os.SEEK_SET)
        view = memoryview(raw)
        while view:
            written = os.write(self.fd, view)
            if written <= 0:
                raise OSError("short framebuffer write")
            view = view[written:]

    def clear(self) -> None:
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, b"\x00" * (W * H * 2))

    def close(self) -> None:
        os.close(self.fd)


DEBUG_LOG = "/home/kali/darkcard-ui.log"


def debug(message: str) -> None:
    """Append a diagnostic line to a persistent, post-mortem-readable log."""
    try:
        with open(DEBUG_LOG, "a") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except OSError:
        pass


def keyboard_candidates() -> list[str]:
    """Return every event node that could be the TCA8418 internal keypad."""
    candidates: list[str] = []

    # Explicit symlink from the M5 overlay, if udev created it.
    candidates.append("/dev/input/cardputer-zero-internal")
    candidates += sorted(glob.glob("/dev/input/by-path/*3f804000.i2c*event*"))

    # Identify the device by its driver name. Input names come from the
    # tca8418_keypad_m5stack driver (input->name = client->name).
    for pattern in ("/sys/class/input/event*", "/sys/class/input/input*"):
        for sysdev in sorted(glob.glob(pattern)):
            try:
                name = (Path(sysdev) / "name").read_text().strip().lower()
                if not name:
                    name = (Path(sysdev) / "device" / "name").read_text().strip().lower()
            except OSError:
                continue
            if not any(tag in name for tag in
                       ("tca8418", "keypad", "cardputer", "m5stack",
                        "darkcard-web")):
                continue
            if Path(sysdev).name.startswith("event"):
                candidates.append("/dev/input/" + Path(sysdev).name)
            else:
                for evdir in sorted(Path(sysdev).glob("event*")):
                    candidates.append("/dev/input/" + evdir.name)

    # Honour an explicit override too, even if sysfs enumeration missed it.
    override = os.environ.get("DARKCARD_KEYBOARD")
    if override:
        candidates.append(override)

    unique: list[str] = []
    for path in candidates:
        real = os.path.realpath(path)
        if real not in unique and os.path.exists(path):
            unique.append(real)
    return unique


def find_keyboard() -> str:
    """Backwards-compatible: first keypad candidate."""
    candidates = keyboard_candidates()
    if not candidates:
        raise RuntimeError("no Cardputer Zero keyboard device found")
    return candidates[0]


class Keyboard:
    def __init__(self) -> None:
        self.paths = keyboard_candidates()
        if not self.paths:
            raise RuntimeError("no Cardputer Zero keyboard device found")
        self.path = self.paths[0]
        self.last_code = 0
        # A single evdev read can contain several key events. Keep them all so
        # a modifier press never hides the character pressed in the same scan.
        self.pending: deque[tuple[str, int, int]] = deque()
        self.fds: list[int] = []
        self._open_paths: set[str] = set()
        self._last_scan = 0.0
        self._open_all(self.paths)
        if not self.fds:
            raise RuntimeError("cannot open any Cardputer Zero keyboard device")
        debug(f"keyboard paths={self.paths}")

    def _open_all(self, paths: list[str]) -> None:
        import fcntl
        for path in paths:
            real = os.path.realpath(path)
            if real in self._open_paths:
                continue
            try:
                fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as exc:
                debug(f"kbd open {real} failed: {exc}")
                continue
            self.fds.append(fd)
            self._open_paths.add(real)
            try:
                fcntl.ioctl(fd, EVIOCGRAB, struct.pack("i", 1))
            except OSError:
                # Another consumer may already own it; reading still works.
                pass

    def _rescan(self) -> None:
        now = time.monotonic()
        if now - self._last_scan < 3.0:
            return
        self._last_scan = now
        paths = keyboard_candidates()
        new_paths = [p for p in paths if os.path.realpath(p)
                     not in self._open_paths]
        if new_paths:
            self.paths = paths
            self._open_all(new_paths)
            if new_paths:
                debug(f"keyboard hot-plug: {new_paths}")

    def read_event(self, timeout: float = 0.2) -> tuple[str, int, int] | None:
        """Return the next evdev key event as (name, value, code).

        value 1 is a press, 0 a release and 2 a repeat. All events are queued:
        the TCA8418 sends modifier and ordinary key presses in the same scan,
        so dropping events after the first one breaks Sym/Fn typing.
        """
        if self.pending:
            name, value, code = self.pending.popleft()
            self.last_code = code
            return name, value, code

        if self.fds:
            ready, _, _ = select.select(self.fds, [], [], timeout)
        else:
            time.sleep(min(timeout, 0.2))
            ready = []
        if not ready:
            self._rescan()
            return None
        for fd in ready:
            try:
                data = os.read(fd, 24 * 32)
            except OSError:
                continue
            # struct input_event on 64-bit is: __s64 sec, __s64 usec,
            # __u16 type, __u16 code, __s32 value = 24 bytes.  With '<' Python
            # uses standard sizes, so 'l' is 4 bytes; 'q' must be used for the
            # two timeval seconds/microseconds fields.
            for i in range(0, len(data) - 23, 24):
                _, _, etype, code, value = struct.unpack_from("<qqHHi", data, i)
                if etype != 1:
                    continue  # EV_MSC scan codes are not key presses.
                name = KEY_NAMES.get(code, f"key{code}")
                debug(f"key code={code} value={value} -> {name}")
                self.pending.append((name, value, code))
        if self.pending:
            name, value, code = self.pending.popleft()
            self.last_code = code
            return name, value, code
        return None

    def read(self, timeout: float = 0.2) -> str | None:
        """Backwards-compatible: next key press/release-only key name."""
        deadline = time.monotonic() + timeout
        while True:
            event = self.read_event(max(0.0, deadline - time.monotonic()))
            if event is None:
                return None
            name, value, _code = event
            # 2 is an evdev auto-repeat, not a new key press.
            if value == 1:
                return name

    def close(self) -> None:
        import fcntl
        for fd in self.fds:
            try:
                fcntl.ioctl(fd, EVIOCGRAB, struct.pack("i", 0))
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []


# Earlier builds overlaid deterministic grain/scanlines on every background.
# On the ST7789's native 320x170 panel that noise reads as blur and costs
# hundreds of draw calls per frame, so all screens now render clean pixels.
_BASE_FRAMES: dict[tuple[str, str], Image.Image] = {}


def _battery_label() -> str:
    for path in glob.glob("/sys/class/power_supply/*/capacity"):
        try:
            return Path(path).read_text().strip() + "%"
        except OSError:
            continue
    return "--"


def base_frame(title: str, subtitle: str = "") -> tuple[Image.Image, ImageDraw.ImageDraw]:
    key = (title, subtitle)
    cached = _BASE_FRAMES.get(key)
    if cached is None:
        cached = Image.new("RGB", (W, H), STOCK_BG)
        cd = ImageDraw.Draw(cached)
        cd.rectangle((0, 0, W, BAR), fill=STOCK_BAR)
        cd.rectangle((0, BAR - 1, W, BAR - 1), fill=STOCK_GREEN)
        cd.rectangle((0, H - 13, W, H), fill=STOCK_BAR)
        cd.rectangle((0, H - 13, W, H - 12), fill=STOCK_BORDER)
        _BASE_FRAMES[key] = cached
    img = cached.copy()
    d = ImageDraw.Draw(img)
    d.text((6, 3), "ZERO", font=font(10, bold=True), fill=STOCK_YELLOW)
    d.text((52, 3), str(title)[:24], font=font(10, bold=True),
           fill=STOCK_GREEN)
    d.text((86, 3), datetime.datetime.now().strftime("%H:%M"),
           font=font(10), fill=STOCK_TEXT)
    if subtitle:
        box = d.textbbox((0, 0), subtitle, font=font(8))
        d.text((150, 5), str(subtitle)[:20], font=font(8), fill=CYAN)
    battery = _battery_label()
    d.rectangle((W - 39, 4, W - 15, 14), outline=STOCK_TEXT)
    d.rectangle((W - 38, 5, W - 16, 13), fill=STOCK_BORDER)
    if battery.rstrip("%").isdigit():
        level = max(0, min(100, int(battery.rstrip("%")))) * 22 // 100
        if level:
            d.rectangle((W - 38, 5, W - 38 + level, 13), fill=STOCK_GREEN)
    d.rectangle((W - 13, 7, W - 11, 11), fill=STOCK_TEXT)
    bbox = d.textbbox((0, 0), battery, font=font(8))
    d.text((W - 43 - (bbox[2] - bbox[0]), 5), battery,
           font=font(8), fill=STOCK_TEXT)
    return img, d


def wrap(text: str, width: int, fnt) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        current = ""
        for word in paragraph.split(" "):
            trial = f"{current} {word}".strip()
            if dummy.textbbox((0, 0), trial, font=fnt)[2] > width and current:
                lines.append(current)
                current = word
            else:
                current = trial
        lines.append(current)
    return lines


dummy = ImageDraw.Draw(Image.new("RGB", (1, 1)))


def text_block(d: ImageDraw.ImageDraw, text: str, x: int, y: int, width: int,
               size: int = 9, color=WHITE, leading: int = 2) -> int:
    fnt = font(size)
    for line in wrap(text, width, fnt):
        d.text((x, y), line, font=fnt, fill=color)
        y += size + leading
    return y


def menu_index(key: str, count: int, current: int) -> int | None:
    if count <= 0:
        return None
    # F/X/Z/C are the original Cardputer Zero direction keys (up/down/left/
    # right). Single-column menus use F/X for previous/next; Z/C are handled
    # by the caller as back/confirm.
    if key in ("up", "k", "i", "f"):
        return (current - 1) % count
    if key in ("down", "j", "m", "x"):
        return (current + 1) % count
    if key == "pgup":
        return (current - 1) % count
    if key == "pgdn":
        return (current + 1) % count
    return None


def grid_index(key: str, count: int, current: int,
               cols: int = 2, rows: int = 2) -> int | None:
    """Move focus in a 2x2 tile grid; OK is the only activation key."""
    if count <= 0:
        return None
    page_size = cols * rows
    pages = max(1, (count + page_size - 1) // page_size)
    page = current // page_size
    row = (current % page_size) // cols
    col = current % cols
    if key in ("tab", "pgdn"):
        page = (page + 1) % pages
    elif key == "pgup":
        page = (page - 1) % pages
    elif key in ("up", "k", "i", "f"):
        row = (row - 1) % rows
    elif key in ("down", "j", "m", "x"):
        row = (row + 1) % rows
    elif key in ("left", "h", "z"):
        col = (col - 1) % cols
    elif key in ("right", "l", "c"):
        col = (col + 1) % cols
    else:
        return None
    index = page * page_size + row * cols + col
    return min(index, min((page + 1) * page_size, count) - 1)


# The image grants `kali` NOPASSWD sudo; these tools need it for raw sockets,
# I2C, GPIO, LIRC and media devices. `sudo -n` never prompts for a password.
PRIVILEGED = {
    "iw", "ip", "nmcli", "bluetoothctl", "i2cdetect", "gpioinfo", "mode2",
    "pinctrl", "arecord", "libcamera-still", "rpicam-still", "ffmpeg",
    "airodump-ng", "aireplay-ng", "airmon-ng", "aircrack-ng", "iwlist",
    "tcpdump", "nmap", "arp-scan", "ethtool", "nc", "ifdown", "ifup",
    "timedatectl",
}


class CommandResult(str):
    """Command output that also carries the process exit code.

    It is a plain ``str`` subclass so existing callers that only inspect output
    keep working, while status checks can read ``result.returncode``.
    """

    def __new__(cls, text: str, returncode: int):
        value = super().__new__(cls, text)
        value.returncode = returncode
        return value


def run(command: list[str], timeout: int = 15) -> CommandResult:
    if any(Path(c).name in PRIVILEGED for c in command):
        command = ["sudo", "-n"] + command
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        # Both streams matter: aireplay-ng/iw often print a useful warning on
        # stderr after a short stdout banner. Returning only one stream hid
        # real failures and made attack actions look successful.
        text = "\n".join(part for part in (out.stdout, out.stderr) if part).strip()
        return CommandResult(text, out.returncode)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CommandResult(f"error: {exc}", 1)


class App:
    title = "DarkCard"
    subtitle = "v1.0.0"

    def __init__(self, screen=None, keys=None, sound=None) -> None:
        # The virtual web launcher injects its own screen and key queue. In that
        # case the app must not open the framebuffer or TCA8418, and must not
        # close the shared virtual resources on exit.
        self.owns_resources = screen is None and keys is None
        # Injected resources mean a virtual session unless the launcher passes
        # its own sound player explicitly.
        self.sound = sound or ui_sound.Sound(
            virtual=screen is not None or keys is not None)
        self.screen = screen or Screen()
        try:
            self.keys = keys or Keyboard()
        except Exception:
            if self.owns_resources:
                self.screen.close()
            raise
        self.running = True
        self.last = 0.0

    def draw(self) -> Image.Image:
        img, d = base_frame(self.title, self.subtitle)
        d.text((8, BAR + 12), "override draw()", font=font(10), fill=WHITE)
        return img

    def on_key(self, key: str) -> bool:
        if key in SEMANTIC.get("back", ()):
            return False
        return True

    def tick(self) -> None:
        pass

    def run(self, fps: float = 4.0) -> None:
        try:
            while self.running:
                now = time.monotonic()
                if now - self.last >= 1 / fps:
                    self.screen.show(self.draw())
                    self.last = now
                key = self.keys.read(0.1)
                if key is not None:
                    if key in SEMANTIC.get("back", ()):
                        self.sound.play("back")
                    elif key in SEMANTIC.get("ok", ()):
                        self.sound.play("select")
                    else:
                        self.sound.play("nav")
                    if not self.on_key(key):
                        break
                    self.screen.show(self.draw())
                    self.last = time.monotonic()
                self.tick()
        finally:
            if self.owns_resources:
                self.keys.close()
                self.screen.clear()
                self.screen.close()
