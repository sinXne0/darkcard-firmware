"""Kali terminal capability for DarkCard payloads.

Starts a real interactive bash shell on a pseudo-terminal, renders its output
to the ST7789 LCD and feeds it from the complete TCA8418 46-key keyboard.
This is core, reviewed DarkCard code; payloads only call api.terminal().
"""

from __future__ import annotations

import errno
import fcntl
import os
import pty
import select
import signal
import struct
import termios
import time

from PIL import Image, ImageDraw

from ui import BG, GREEN, H, PANEL_HI, W, WHITE, debug, font, grunge

COLS = 52
ROWS = 13
STATUS_H = 14
FONT_SIZE = 9
LINE_H = FONT_SIZE + 2
MAX_SCROLLBACK = 200

MODIFIER_KEYS = ("shift", "sym", "fn", "ctrl", "alt")

SEQUENCES = {
    "up": b"\x1b[A", "down": b"\x1b[B", "left": b"\x1b[D",
    "right": b"\x1b[C", "home": b"\x1b[H", "end": b"\x1b[F",
    "del": b"\x1b[3~", "insert": b"",
    "f1": b"\x1bOP", "f2": b"\x1bOQ", "f3": b"\x1bOR", "f4": b"\x1bOS",
    "f5": b"\x1b[15~", "f6": b"\x1b[17~", "f7": b"\x1b[18~",
    "f8": b"\x1b[19~", "f9": b"\x1b[20~", "f10": b"\x1b[21~",
    "f11": b"\x1b[23~", "f12": b"\x1b[24~",
}


def key_to_bytes(name: str, mods: dict[str, bool]) -> bytes | None:
    """Translate one driver key name into terminal input.

    Returns None for a plain Esc (the caller treats that as exit). Fn+Esc sends
    a raw ESC byte for applications such as vi.
    """
    if name == "esc":
        return b"\x1b" if mods.get("fn") else None
    if name in SEQUENCES:
        return SEQUENCES[name]

    if name == "ok":
        ch = "\r"
    elif name == "bs":
        ch = "\x7f"
    elif name == "tab":
        ch = "\t"
    elif name == "space":
        ch = " "
    elif len(name) == 1:
        ch = name.upper() if mods.get("shift") else name
    else:
        return b""

    if mods.get("ctrl") and len(ch) == 1:
        upper = ch.upper()
        code = None
        if "A" <= upper <= "Z":
            code = ord(upper) - ord("A") + 1
        elif ch in "@[\\]^_":
            code = ord(ch) - 0x40
        elif ch == "?":
            code = 0x1F
        if code is not None:
            ch = chr(code)

    data = ch.encode("utf-8")
    return b"\x1b" + data if mods.get("alt") else data


class TerminalBuffer:
    """Small ANSI-aware text buffer for the LCD terminal."""

    def __init__(self, cols: int = COLS, rows: int = ROWS) -> None:
        self.cols = cols
        self.rows = rows
        self.lines: list[list[str]] = [[" "] * cols for _ in range(rows)]
        self.scrollback: list[str] = []
        self.view = 0
        self.row = 0
        self.col = 0
        self.state = "text"
        self.params = ""

    # -- output parsing ---------------------------------------------------
    def feed(self, data: bytes) -> None:
        for ch in data.decode("utf-8", "replace"):
            if self.state == "text":
                if ch == "\x1b":
                    self.state = "esc"
                else:
                    self._put(ch)
            elif self.state == "esc":
                if ch == "[":
                    self.params = ""
                    self.state = "csi"
                elif ch == "]":
                    self.state = "osc"
                else:
                    self.state = "text"
            elif self.state == "csi":
                if ch in "0123456789;?":
                    self.params += ch
                else:
                    self._csi(self.params, ch)
                    self.state = "text"
            elif self.state == "osc":
                if ch == "\x07":
                    self.state = "text"
                elif ch == "\x1b":
                    self.state = "osc_esc"
            elif self.state == "osc_esc":
                self.state = "text" if ch == "\\" else "osc"

    def _put(self, ch: str) -> None:
        self.view = 0
        if ch == "\r":
            self.col = 0
        elif ch == "\n":
            self.row += 1
            self.col = 0
            if self.row >= self.rows:
                self.scroll()
        elif ch == "\b":
            self.col = max(0, self.col - 1)
        elif ch == "\t":
            self.col = min(self.cols - 1, (self.col // 4 + 1) * 4)
        elif ch in ("\x07", "\x7f"):
            return
        elif ch >= " ":
            if self.col >= self.cols:
                self.col = 0
                self.row += 1
                if self.row >= self.rows:
                    self.scroll()
            self.lines[self.row][self.col] = ch
            self.col += 1

    def _csi(self, params: str, final: str) -> None:
        nums = [int(p) if p.isdigit() else 0 for p in params.split(";")]
        n = nums[0] if nums and nums[0] else 1
        self.view = 0
        if final in ("H", "f"):
            row = nums[0] - 1 if len(nums) > 0 and nums[0] else 0
            col = nums[1] - 1 if len(nums) > 1 and nums[1] else 0
            self.row = min(self.rows - 1, max(0, row))
            self.col = min(self.cols - 1, max(0, col))
        elif final == "J":
            if n in (2, 3):
                self.lines = [[" "] * self.cols for _ in range(self.rows)]
                self.row = self.col = 0
            elif n == 0:
                for c in range(self.col, self.cols):
                    self.lines[self.row][c] = " "
        elif final == "K":
            for c in range(self.col, self.cols):
                self.lines[self.row][c] = " "
        elif final == "A":
            self.row = max(0, self.row - n)
        elif final == "B":
            self.row = min(self.rows - 1, self.row + n)
        elif final == "C":
            self.col = min(self.cols - 1, self.col + n)
        elif final == "D":
            self.col = max(0, self.col - n)

    def scroll(self) -> None:
        self.scrollback.append("".join(self.lines.pop(0)).rstrip())
        if len(self.scrollback) > MAX_SCROLLBACK:
            self.scrollback.pop(0)
        self.lines.append([" "] * self.cols)
        self.row = self.rows - 1

    def page(self, direction: int) -> None:
        """Fn+PgUp/PgDn scrolls saved output without disturbing the shell."""
        if direction > 0:
            self.view = min(len(self.scrollback), self.view + 6)
        else:
            self.view = max(0, self.view - 6)


class Renderer:
    def __init__(self) -> None:
        self.fnt = font(FONT_SIZE)
        probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        self.char_w = max(1, int(round(probe.textlength("M", font=self.fnt))))
        self.small = font(8)

    def render(self, screen, buf: TerminalBuffer, status: str,
               cursor: bool) -> None:
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, W, STATUS_H), fill=PANEL_HI)
        grunge(d, 4)
        d.text((4, 2), status[:60], font=self.small, fill=GREEN)

        all_lines = buf.scrollback + ["".join(line).rstrip()
                                      for line in buf.lines]
        end = len(all_lines) - buf.view
        start = max(0, end - ROWS)
        visible = all_lines[start:end]
        visible += [""] * (ROWS - len(visible))
        for i, line in enumerate(visible):
            d.text((2, STATUS_H + 2 + i * LINE_H), line,
                   font=self.fnt, fill=WHITE)

        if cursor and buf.view == 0:
            x = 2 + buf.col * self.char_w
            y = STATUS_H + 2 + buf.row * LINE_H
            d.rectangle((x, y, x + self.char_w - 1, y + FONT_SIZE),
                        fill=GREEN)
        screen.show(img)


def status_line(mods: dict[str, bool]) -> str:
    flags = "".join(tag for key, tag in (
        ("shift", "S"), ("sym", "Y"), ("fn", "F"),
        ("ctrl", "^"), ("alt", "A"),
    ) if mods.get(key))
    base = "KALI TERMINAL  ESC EXIT"
    return f"{base}  {flags}" if flags else base


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            select.select([], [], [fd], 0.05)
            continue
        view = view[written:]


def _cleanup(pid: int, master: int) -> None:
    try:
        os.close(master)
    except OSError:
        pass
    for sig in (signal.SIGHUP, signal.SIGTERM):
        try:
            os.killpg(pid, sig)
        except OSError:
            pass
        time.sleep(0.05)
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
        except ChildProcessError:
            return
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def run_terminal(launcher) -> None:
    """Interactive Kali shell driven by the internal keyboard."""
    mods = {key: False for key in MODIFIER_KEYS}
    buf = TerminalBuffer()
    renderer = Renderer()
    launcher.reset_modifiers()
    debug("terminal: starting bash")

    try:
        pid, master = pty.fork()
    except OSError as exc:
        debug(f"terminal: fork failed {exc}")
        launcher.message(["TERMINAL FAILED", str(exc)[:38]], seconds=4)
        return

    if pid == 0:  # child: become a normal Kali shell
        try:
            home = ("/home/kali" if os.path.isdir("/home/kali")
                    else os.path.expanduser("~"))
            os.chdir(home)
            env = os.environ.copy()
            env.update({
                "HOME": home, "USER": "kali", "LOGNAME": "kali",
                "SHELL": "/bin/bash", "TERM": "xterm", "PS1": "kali$ ",
                "PAGER": "cat",
            })
            os.execve("/bin/bash", ["/bin/bash", "--login", "-i"], env)
        except BaseException:
            os._exit(127)

    try:
        fcntl.ioctl(master, termios.TIOCSWINSZ,
                    struct.pack("HHHH", ROWS, COLS, 0, 0))
    except OSError:
        pass
    try:
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    except OSError:
        pass

    last_draw = 0.0
    try:
        while True:
            ready, _, _ = select.select([master], [], [], 0.02)
            if ready:
                data: bytes | None
                try:
                    data = os.read(master, 8192)
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        data = None  # harmless non-blocking race
                    else:
                        break
                if data == b"":  # shell exited (for example after 'exit')
                    break
                if data:
                    buf.feed(data)

            event = launcher.keys.read_event(0.01)
            if event is not None:
                name, value, _code = event
                if name in MODIFIER_KEYS:
                    mods[name] = bool(value)
                elif value in (1, 2):
                    if name == "esc":
                        if mods.get("fn"):
                            _write_all(master, b"\x1b")
                        else:
                            break
                    elif name in ("pgup", "pgdn"):
                        buf.page(1 if name == "pgup" else -1)
                    else:
                        data = key_to_bytes(name, mods)
                        if data:
                            _write_all(master, data)

            now = time.monotonic()
            if now - last_draw >= 0.05:
                renderer.render(launcher.screen, buf, status_line(mods),
                                int(now * 2) % 2 == 0)
                last_draw = now
    finally:
        _cleanup(pid, master)
        launcher.reset_modifiers()
        debug("terminal: exited")
