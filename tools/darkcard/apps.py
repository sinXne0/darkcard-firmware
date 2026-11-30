"""Original DarkCard tools written for this firmware."""

from __future__ import annotations

import csv
import json
import os
import re
import signal
import struct
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from PIL import Image, ImageDraw

from ui import (
    BAR, CYAN, DIM, GREEN, H, PANEL, PANEL_HI, RED,
    STOCK_BLUE, STOCK_BORDER, STOCK_CARD, STOCK_GREEN, STOCK_MUTED,
    STOCK_TEXT, STOCK_YELLOW, WHITE, W, PRIVILEGED, App, base_frame,
    default_fb, font, grid_index, menu_index, run, text_block,
)

HOME = Path(os.environ.get("HOME", "/home/kali"))
BSSID_RE = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")


def _path_size(path: Path | None) -> int:
    try:
        return path.stat().st_size if path is not None and path.is_file() else 0
    except OSError:
        return 0


def _ensure_dir(path: Path, fallback: Path) -> Path:
    """Use a temp fallback if the user's home is not writable.

    A root-owned /home/kali must never keep the launcher from drawing its first
    frame: that leaves the boot GIF frozen on the LCD.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError:
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


DATA = _ensure_dir(HOME / ".local/share/darkcard",
                   Path("/tmp/darkcard-data"))
ROM_DIR = _ensure_dir(DATA / "roms", Path("/tmp/darkcard-roms"))
SNES_EXTENSIONS = (".sfc", ".smc", ".zip", ".bin")
PICS = _ensure_dir(HOME / "Pictures/darkcard",
                   Path("/tmp/darkcard-media"))
WIFI_DIR = _ensure_dir(DATA / "wifi", Path("/tmp/darkcard-wifi"))
ETH_DIR = _ensure_dir(DATA / "ethernet", Path("/tmp/darkcard-ethernet"))


def rows(d, items: list[str], selected: int, start: int = BAR + 6,
         end: int = H - 6, size: int = 9) -> None:
    """Stock-style one-column list: grey rows, green rail, yellow focus."""
    step = size + 5
    visible = max(1, (end - start) // step)
    base = max(0, min(selected - visible + 1, len(items) - visible))
    for i, item in enumerate(items[base:base + visible], start=base):
        y = start + (i - base) * step
        active = i == selected
        if active:
            d.rounded_rectangle((4, y - 2, W - 4, y + size + 2), radius=3,
                                fill=STOCK_CARD, outline=STOCK_BORDER)
            d.rectangle((4, y - 2, 7, y + size + 2), fill=STOCK_GREEN)
        d.text((12, y), str(item)[:38], font=font(size, bold=active),
               fill=STOCK_YELLOW if active else STOCK_TEXT)
        if active:
            d.polygon([(W - 14, y + 2), (W - 8, y + size // 2),
                       (W - 14, y + size)], fill=STOCK_GREEN)


def tiles(d, items: list[str], selected: int, start: int = BAR + 8,
          size: int = 8) -> None:
    """Draw four items as a 2x2 grid of stock-like cards."""
    page = selected // 4
    shown = list(enumerate(items))[page * 4:page * 4 + 4]
    for offset, (index, item) in enumerate(shown):
        col, row = offset % 2, offset // 2
        x = 4 + col * 158
        y = start + row * 38
        active = index == selected
        d.rounded_rectangle((x, y, x + 152, y + 34), radius=6,
                            fill=STOCK_CARD,
                            outline=STOCK_GREEN if active else STOCK_BORDER,
                            width=2 if active else 1)
        if active:
            d.rectangle((x + 8, y + 4, x + 144, y + 6), fill=STOCK_BLUE)
        d.text((x + 8, y + 10), str(item)[:23],
               font=font(size, bold=active),
               fill=STOCK_YELLOW if active else STOCK_TEXT)


# ── Wi-Fi recon ───────────────────────────────────────────────────────────────
class WifiRecon(App):
    """Explicit passive recon. Opening this app never starts a scan."""

    title = "DARKCARD // WIFI"
    subtitle = "passive"

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.adapters = wifi_adapters()
        chosen = initial_wifi_adapter()
        self.adapter_index = (self.adapters.index(chosen)
                              if chosen in self.adapters else 0)
        self.iface = self.adapters[self.adapter_index]
        self.networks: list[tuple[str, str, str, str, str]] = []
        self.selected = 0
        self.detail = False
        self.status = "R: SCAN"
        self._scan_thread: threading.Thread | None = None
        self._scan_result: tuple[list[dict[str, str]], str, str] | None = None

    def cycle_adapter(self) -> None:
        if self._scan_thread is not None:
            self.status = "BUSY: scan running"
            return
        self.adapters = wifi_adapters()
        self.adapter_index = (self.adapter_index + 1) % len(self.adapters)
        self.iface = self.adapters[self.adapter_index]
        remember_wifi_adapter(self.iface)
        self.networks = []
        self.selected = 0
        self.detail = False
        self.status = f"A: {self.iface}  R: SCAN"

    def _scan_worker(self) -> None:
        self._scan_result = scan_wifi_targets(self.iface, only=True)

    def rescan(self) -> None:
        if self._scan_thread is not None:
            return
        self.status = "scanning ..."
        self.sound.play("scan")
        try:
            self._scan_thread = threading.Thread(
                target=self._scan_worker, name="darkcard-recon-scan",
                daemon=True)
            self._scan_thread.start()
        except (OSError, RuntimeError) as exc:
            self._scan_thread = None
            self.status = f"SCAN FAIL {str(exc)[:20]}"
            self.sound.play("error")

    def tick(self) -> None:
        if self._scan_thread is None or self._scan_thread.is_alive():
            return
        result = self._scan_result
        self._scan_thread = None
        self._scan_result = None
        if result is None:
            self.status = "scan failed"
            self.sound.play("error")
            return
        found, iface, error = result
        self.networks = [
            (net["ssid"], net["bssid"], net["sig"], net["chan"], net["sec"])
            for net in found
        ]
        self.selected = 0
        self.status = (f"{len(self.networks)} networks  [{iface}]"
                       if found else (error or "no networks found"))
        self.sound.play("done" if found else "error")

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        d.text((6, H - 24), f"A ADAPTER {self.iface}  R SCAN",
               font=font(8), fill=DIM)
        d.text((6, H - 13), self.status, font=font(8), fill=CYAN)
        if self._scan_thread is not None:
            d.text((8, BAR + 20), "scanning ...", font=font(10), fill=WHITE)
            return img
        if self.detail and self.networks:
            ssid, bssid, sig, chan, sec = self.networks[self.selected]
            text_block(d, f"SSID : {ssid}\nBSSID: {bssid}\nSIGNAL: {sig} dBm\nCHAN : {chan}\nAUTH : {sec}\n\nup/down: move\nok/esc: back\na: adapter  r: rescan",
                        8, BAR + 10, W - 16, size=9)
            return img
        if not self.networks:
            d.text((8, BAR + 20), "press R to scan", font=font(10), fill=WHITE)
            return img
        rows(d, [f"{n[0][:22]:22} {n[2]:>6} ch{n[3]:<3} {n[4]}" for n in self.networks],
             self.selected, end=H - 30, size=8)
        return img

    def on_key(self, key):
        if key == "a":
            self.cycle_adapter()
        elif key == "r":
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


# ── Wi-Fi tools (authorized networks only) ────────────────────────────────────
def wifi_interfaces() -> list[str]:
    out = run(["iw", "dev"], timeout=5)
    return re.findall(r"Interface\s+(\S+)", out)


def wifi_adapters() -> list[str]:
    """Usable managed interfaces, excluding monitor VIFs left by a capture."""
    names = [n for n in wifi_interfaces() if not n.endswith("mon")]
    return names or ["wlan1"]


def wifi_device_bus(iface: str) -> str:
    """Return the bus name ('usb', 'sdio', ...) behind an interface.

    Interface names are not stable across reboots: the USB monitor adapter and
    the built-in SDIO radio swap ``wlan0``/``wlan1`` depending on probe order.
    Only the bus is reliable, so monitor-capability is decided here.
    """
    subsystem = Path("/sys/class/net") / iface / "device" / "subsystem"
    try:
        return subsystem.resolve(strict=True).name
    except OSError:
        return ""


def preferred_wifi_adapter() -> str:
    """Prefer a USB/Alfa adapter; never take over the built-in radio."""
    names = wifi_adapters()
    for name in names:
        if is_alfa_adapter(name):
            return name
    return names[0]


# Remember the operator's choice across RECON, WIFI TOOLS and their sub-apps.
# It is also used by the virtual web UI's independent launcher sessions.
SELECTED_WIFI_ADAPTER = ""


def remember_wifi_adapter(iface: str) -> str:
    global SELECTED_WIFI_ADAPTER
    if iface in wifi_adapters():
        SELECTED_WIFI_ADAPTER = iface
    return SELECTED_WIFI_ADAPTER


def initial_wifi_adapter() -> str:
    preferred = preferred_wifi_adapter()
    if SELECTED_WIFI_ADAPTER in wifi_adapters():
        return SELECTED_WIFI_ADAPTER
    return preferred


def is_alfa_adapter(iface: str) -> bool:
    """True for a USB-backed monitor adapter, False for the built-in SDIO radio.

    The historical ``!= "wlan0"`` heuristic breaks when the USB adapter and the
    built-in swap names after a reboot, so the bus is authoritative. When sysfs
    is unavailable (host tests, minimal images) it falls back to that heuristic.
    """
    bus = wifi_device_bus(iface)
    if bus:
        return bus == "usb"
    return bool(iface) and iface != "wlan0"


def _channel_from_freq(freq: str) -> str:
    try:
        value = int(freq)
    except ValueError:
        return "?"
    if 2407 <= value <= 2484:
        return str((value - 2407) // 5)
    if 5000 <= value <= 5895:
        return str((value - 5000) // 5)
    if 5955 <= value <= 7115:
        return str((value - 5950) // 5)
    return "?"


def parse_iw_scan(raw: str) -> list[dict[str, str]]:
    """Parse ``iw dev <iface> scan`` output into target rows.

    Works in managed mode, with or without an Alfa. BSSIDs are validated so a
    partial or errored scan never produces junk targets.
    """
    found: list[dict[str, str]] = []
    current: dict[str, str] = {}

    def flush() -> None:
        nonlocal current
        if BSSID_RE.fullmatch(current.get("bssid", "")):
            ssid = current.get("ssid", "").strip().strip('"') or "(hidden)"
            found.append({
                "ssid": ssid,
                "bssid": current["bssid"],
                "sig": current.get("sig", "?"),
                "chan": current.get("chan", "?"),
                "sec": current.get("sec", "open"),
            })
        current = {}

    for line in raw.splitlines() + ["BSS END"]:
        text = line.strip()
        if text.startswith("BSS "):
            flush()
            parts = text.split()
            if len(parts) > 1:
                match = BSSID_RE.search(parts[1].split("(")[0])
                if match:
                    current["bssid"] = match.group(0)
            continue
        if not current:
            continue
        low = text.lower()
        if low.startswith("freq:"):
            match = re.search(r"\d+", text)
            if match:
                current["chan"] = _channel_from_freq(match.group(0))
        elif low.startswith("signal:"):
            match = re.search(r"-?\d+(?:\.\d+)?", text)
            if match:
                current["sig"] = match.group(0)
        elif low.startswith("ssid:"):
            current["ssid"] = text.split(":", 1)[1].strip()
        elif "ds parameter set: channel" in low:
            current["chan"] = text.rsplit(None, 1)[-1]
        elif "sae" in low or "wpa3" in low:
            current["sec"] = "WPA3"
        elif low.startswith("rsn:") or "wpa2" in low:
            current["sec"] = "WPA2"
        elif low.startswith("wpa:") or "wep" in low:
            current["sec"] = "WEP" if "wep" in low else "WPA"
        elif low.startswith("capability:") and "privacy" in low:
            current.setdefault("sec", "WEP")
    return found


def parse_nmcli_output(raw: str) -> list[dict[str, str]]:
    """Parse terse ``nmcli device wifi list`` output.

    NetworkManager uses ``:`` by default; some builds honour ``--separator``
    and emit ``|``. Accept both so the fallback works on either device image.
    """
    found: list[dict[str, str]] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.lower().startswith("error:"):
            continue
        if "|" in text:
            parts = [part.strip() for part in text.split("|")]
            if len(parts) < 5:
                continue
            ssid, bssid, chan, sig, sec = parts[:5]
        else:
            match = re.match(
                r"^(.*):(" + BSSID_RE.pattern + r"):([0-9]*):([0-9]*):(.*)$",
                text)
            if not match:
                continue
            ssid, bssid, chan, sig, sec = (
                part.strip() for part in match.groups())
        if not BSSID_RE.fullmatch(bssid):
            continue
        try:
            percent = int(sig)
        except (TypeError, ValueError):
            dbm = sig or "?"
        else:
            dbm = (str(int(round(percent * 0.6 - 100)))
                   if 0 < percent <= 100 else (sig or "?"))
        upper = sec.upper()
        if "SAE" in upper or "WPA3" in upper:
            auth = "WPA3"
        elif "WPA2" in upper:
            auth = "WPA2"
        elif "WPA" in upper:
            auth = "WPA"
        elif "WEP" in upper:
            auth = "WEP"
        else:
            auth = sec or "open"
        found.append({
            "ssid": ssid or "(hidden)", "bssid": bssid,
            "sig": dbm, "chan": chan or "?", "sec": auth,
        })
    return found


def parse_nmcli_scan(iface: str) -> list[dict[str, str]]:
    """Fallback target list for radios whose ``iw scan`` returns nothing."""
    command = ["nmcli", "--terse", "-f",
               "SSID,BSSID,CHAN,SIGNAL,SECURITY", "device", "wifi", "list",
               "ifname", iface, "--rescan", "yes"]
    return parse_nmcli_output(run(command, timeout=20))


def wifi_info(iface: str) -> dict[str, str]:
    raw = run(["iw", "dev", iface, "info"], timeout=5)
    match = re.search(r"type\s+(\S+)", raw)
    link = run(["ip", "-br", "link", "show", "dev", iface], timeout=5)
    parts = link.split()
    return {
        "mode": match.group(1) if match else "?",
        "state": parts[1] if len(parts) > 1 else "?",
    }


_FAILURE_MARKERS = (
    "command failed", "does not exist", "no such device", "not found",
    "permission denied", "operation not permitted", "not supported",
    "invalid argument", "device or resource busy", "is busy",
    "sudo:", "cannot find device", "unknown command", "wpa_supplicant",
)


def command_error(result: str, rc: int | None = None) -> bool:
    """Recognise command failures from either output or exit status.

    ``run()`` returns a ``CommandResult`` carrying the real return code, but a
    lot of host tests (and older callers) pass plain strings. Reading the code
    with ``getattr`` keeps both forms working.
    """
    text = str(result).strip()
    if rc is None:
        rc = getattr(result, "returncode", None)
    if rc is not None and rc != 0:
        return True
    if not text:
        return False
    low = text.lower()
    return "error:" in low or any(marker in low for marker in _FAILURE_MARKERS)


def set_wifi_mode(iface: str, monitor: bool) -> str:
    if monitor:
        commands = [
            ["ip", "link", "set", iface, "down"],
            ["iw", "dev", iface, "set", "monitor", "none"],
            ["ip", "link", "set", iface, "up"],
        ]
    else:
        commands = [
            ["ip", "link", "set", iface, "down"],
            ["iw", "dev", iface, "set", "type", "managed"],
            ["ip", "link", "set", iface, "up"],
        ]
    for command in commands:
        result = run(command, timeout=8)
        if command_error(result):
            return f"MODE FAIL {str(result)[:24]}"
    return "MONITOR ON" if monitor else "MANAGED ON"


MONITOR_IFACE = "darkcardmon"


def wifi_phy(iface: str) -> str:
    """Return the phy name behind an interface, e.g. ``phy0``."""
    raw = run(["iw", "dev", iface, "info"], timeout=5)
    match = re.search(r"(?:wiphy|phy)\s+#?(\d+)", raw)
    return f"phy{match.group(1)}" if match else ""


def tune_monitor_channel(iface: str, channel: str) -> str:
    """Tune a monitor interface to a numeric channel; unknown channels are a no-op.

    An existing monitor adapter can sit on the wrong channel after a scan or a
    previous capture. Without this, both airodump-ng and aireplay-ng can run on
    the right interface but never see or reach the selected AP.
    """
    if not str(channel).isdigit() or not iface:
        return ""
    result = run(["iw", "dev", iface, "set", "channel", str(channel)], timeout=5)
    return f"CHANNEL FAIL {str(result)[:20]}" if command_error(result) else ""


def ensure_monitor(iface: str, channel: str = "",
                   allow_mode_switch: bool = True) -> tuple[str, bool, bool, str]:
    """Get a tuned monitor interface for capture without requiring an Alfa card.

    Returns ``(iface, created_vif, changed_mode, error)``. A temporary virtual
    monitor interface leaves the connected wlan0 alone; changing the interface
    itself is only a fallback for drivers that cannot add or tune a VIF. Pass
    ``allow_mode_switch=False`` to forbid that fallback, so a passive display
    like Packet Rain can never drop the connected radio.
    """
    if wifi_info(iface)["mode"] == "monitor":
        error = tune_monitor_channel(iface, channel)
        return (iface, False, False, "") if not error else ("", False, False, error)
    phy = wifi_phy(iface)
    if not phy:
        return "", False, False, "NO WI-FI PHY"
    run(["iw", "dev", MONITOR_IFACE, "del"], timeout=5)
    error = ""
    result = run(["iw", "phy", phy, "interface", "add", MONITOR_IFACE,
                  "type", "monitor"], timeout=8)
    if not command_error(result):
        result = run(["ip", "link", "set", MONITOR_IFACE, "up"], timeout=5)
        if not command_error(result):
            error = tune_monitor_channel(MONITOR_IFACE, channel)
        if not error:
            return MONITOR_IFACE, True, False, ""
        run(["iw", "dev", MONITOR_IFACE, "del"], timeout=5)
    if not allow_mode_switch:
        return "", False, False, "NO MONITOR ADAPTER"
    state = set_wifi_mode(iface, True)
    if state.startswith("MODE FAIL"):
        return "", False, False, state
    error = tune_monitor_channel(iface, channel)
    if error:
        set_wifi_mode(iface, False)
        return "", False, False, error
    return iface, False, True, ""


def release_monitor(iface: str, created: bool, mode_changed: bool) -> None:
    """Undo :func:`ensure_monitor` without touching an existing Alfa card."""
    if created and iface:
        run(["iw", "dev", iface, "del"], timeout=5)
    if mode_changed and iface:
        set_wifi_mode(iface, False)


def scan_alfa_monitor(iface: str, seconds: int = 12
                      ) -> tuple[list[dict[str, str]], str]:
    """Bounded target discovery when an Alfa blocks managed-mode ``iw scan``.

    The rtl88XXau driver refuses scan requests in managed mode on this image,
    but its existing interface can be switched to monitor briefly. Airodump's
    beacons are parsed into the same target rows; the radio is always returned
    to managed mode and the temporary CSV/capture files are removed.
    """
    original_mode = wifi_info(iface)["mode"]
    changed = False
    if original_mode != "monitor":
        state = set_wifi_mode(iface, True)
        if state.startswith("MODE FAIL"):
            return [], state
        changed = True
    rows: list[dict[str, str]] = []
    error = ""
    prefix: Path | None = None
    try:
        WIFI_DIR.mkdir(parents=True, exist_ok=True)
        prefix = WIFI_DIR / f"scan_{time.strftime('%Y%m%dT%H%M%S')}_{os.getpid()}"
        scan_result = run(["timeout", str(seconds), "airodump-ng",
                           "--write", str(prefix), "--output-format", "csv",
                           iface], timeout=seconds + 8)
        rows = parse_scan_csv(Path(str(prefix) + "-01.csv"))
        # ``timeout`` returns 124 by design after the bounded scan, so only a
        # real command failure with no parsed rows is reported as an error.
        if not rows and command_error(scan_result) and \
                getattr(scan_result, "returncode", None) != 124:
            error = f"SCAN FAIL {str(scan_result)[:24]}"
    except OSError as exc:
        error = f"SCAN FAIL {str(exc)[:24]}"
    finally:
        if changed:
            restored = set_wifi_mode(iface, False)
            if restored.startswith("MODE FAIL"):
                error = error or restored
        if prefix is not None:
            try:
                for path in WIFI_DIR.glob(prefix.name + "*"):
                    path.unlink()
            except OSError:
                pass
    return rows, error


def _signal_score(value: str) -> float:
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    return float(match.group(0)) if match else -999.0


def _merge_target(best: dict[str, dict[str, str]], row: dict[str, str]) -> None:
    key = row["bssid"].lower()
    previous = best.get(key)
    if previous is None or _signal_score(row["sig"]) > _signal_score(previous["sig"]):
        if previous and previous.get("ssid") != "(hidden)":
            row = dict(row, ssid=previous["ssid"])
        best[key] = row


def scan_wifi_targets(preferred: str = "", only: bool = False
                      ) -> tuple[list[dict[str, str]], str, str]:
    """Passive target scan. Without ``only`` every radio is merged by signal.

    ``iw`` is tried first on each managed adapter. Radios that report nothing
    fall back to NetworkManager. A selected Alfa that rejects managed scans
    with ``Operation not permitted`` gets a short, restored monitor-mode scan
    instead, so the USB radio works when the operator explicitly chooses it.
    """
    ifaces = wifi_adapters()
    if preferred not in ifaces:
        preferred = initial_wifi_adapter()
        if preferred not in ifaces:
            preferred = ifaces[0]
    ordered = [preferred] if only else (
        [preferred] + [n for n in ifaces if n != preferred])
    best: dict[str, dict[str, str]] = {}
    notes: list[str] = []
    source = ""
    for iface in ordered:
        if wifi_info(iface)["mode"] == "monitor":
            state = set_wifi_mode(iface, False)
            if state.startswith("MODE FAIL"):
                notes.append(f"{iface}: {state[:18]}")
        raw = run(["iw", "dev", iface, "scan"], timeout=18)
        rows = parse_iw_scan(raw)
        if not rows and command_error(raw) and is_alfa_adapter(iface):
            rows, monitor_error = scan_alfa_monitor(iface)
            notes.append(f"{iface}: monitor "
                         + (monitor_error or ("ok" if rows else "no targets")))
        elif not rows:
            rows = parse_nmcli_scan(iface)
        if rows:
            source = source or iface
            for row in rows:
                _merge_target(best, row)
        else:
            notes.append(f"{iface}: no targets")
    if not best:
        return [], source or ordered[0], (notes[-1] if notes else "no targets")
    found = sorted(best.values(), key=lambda r: _signal_score(r["sig"]),
                   reverse=True)[:8]
    return found, source, ""


def parse_scan_csv(path: Path) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as fh:
            for row in csv.reader(fh):
                if len(row) < 14:
                    continue
                bssid = row[0].strip()
                if not re.fullmatch(r"[0-9A-Fa-f:]{17}", bssid):
                    continue
                found.append({
                    "ssid": row[13].strip() or "(hidden)",
                    "bssid": bssid,
                    "sig": row[8].strip() or "?",
                    "chan": row[3].strip() or "?",
                    "sec": row[5].strip() or "?",
                })
    except OSError:
        return []
    return found[:8]


def _pcap_packets(path: Path):
    """Stream packet bytes from classic pcap or pcapng capture files."""
    try:
        with path.open("rb") as fh:
            header = fh.read(24)
            if len(header) < 24:
                return
            if header[4:8] == b"\x0a\x0d\x0d\x0a":
                # pcapng section header: byte-order magic lives in its body.
                block_head = header[:8]
                endian = (">" if block_head[:4] == b"\x1a\x2b\x3c\x4d"
                          else "<")
                fh.seek(0)
                while True:
                    block_head = fh.read(8)
                    if len(block_head) < 8:
                        break
                    block_type = struct.unpack(endian + "I", block_head[4:8])[0]
                    block_len = struct.unpack(endian + "I", block_head[:4])[0]
                    if block_len < 12 or block_len > (1 << 26):
                        break
                    body = fh.read(block_len - 8)
                    if len(body) < block_len - 8:
                        break
                    if block_type == 0x0A0D0D0A:
                        endian = (">" if body[:4] == b"\x1a\x2b\x3c\x4d"
                                  else "<")
                    elif block_type == 6 and len(body) >= 20:  # enhanced packet
                        caplen = struct.unpack_from(endian + "I", body, 8)[0]
                        if 0 < caplen <= len(body) - 20:
                            yield body[20:20 + caplen]
                    elif block_type == 3 and len(body) >= 4:  # simple packet
                        caplen = struct.unpack_from(endian + "I", body, 0)[0]
                        if 0 < caplen <= len(body) - 4:
                            yield body[4:4 + caplen]
                return
            magic = header[:4]
            if magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
                endian = ">"
            elif magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
                endian = "<"
            else:
                return
            while True:
                record = fh.read(16)
                if len(record) < 16:
                    break
                caplen = struct.unpack_from(endian + "I", record, 8)[0]
                if caplen > (1 << 26):
                    break
                data = fh.read(caplen)
                if len(data) < caplen:
                    break
                yield data
    except OSError:
        return


def _strip_radiotap(packet: bytes) -> bytes:
    if len(packet) >= 8 and packet[0] == 0 and packet[1] == 0:
        length = struct.unpack_from("<H", packet, 2)[0]
        if 8 <= length < len(packet):
            return packet[length:]
    return packet


def _frame_bssid(frame: bytes) -> str:
    """Return the BSSID from an 802.11 data frame, or an empty string."""
    if len(frame) < 24 or ((frame[0] >> 2) & 3) != 2:
        return ""
    flags = struct.unpack_from("<H", frame, 0)[0]
    to_ds, from_ds = bool(flags & 0x0100), bool(flags & 0x0200)
    if to_ds and not from_ds:
        address = frame[4:10]   # ADDR1 is the BSSID
    elif from_ds and not to_ds:
        address = frame[10:16]  # ADDR2 is the BSSID
    elif not to_ds and not from_ds:
        address = frame[16:22]  # ADDR3 is the BSSID
    else:
        return ""  # WDS frames carry no BSSID in the header.
    return ":".join(f"{byte:02X}" for byte in address)


def _packet_eapol_bssid(packet: bytes, expected: str = "") -> str | None:
    """Return a frame's BSSID when it really carries an EAPOL-Key frame."""
    frame = _strip_radiotap(packet)
    bssid = _frame_bssid(frame)
    # When the UI already selected a target, a frame without a readable BSSID
    # cannot be attributed to that target. Never borrow evidence from another
    # AP just because the file name looked related.
    if expected and bssid.lower() != expected.lower():
        return None
    # 802.11 data frames use a LLC/SNAP header before the EAPOL ethertype;
    # Ethernet captures carry the ethertype at the usual offset instead.
    if b"\xaa\xaa\x03\x00\x00\x00\x88\x8e" in frame:
        return bssid
    if frame[12:14] == b"\x88\x8e":
        return bssid
    return None


def _eapol_counts(path: Path, expected: str = "") -> tuple[int, set[str]]:
    count = 0
    found: set[str] = set()
    if not path.is_file():
        return count, found
    for packet in _pcap_packets(path):
        bssid = _packet_eapol_bssid(packet, expected)
        if bssid is not None:
            count += 1
            if bssid:
                found.add(bssid.lower())
    return count, found


def _capture_paths(log: Path) -> list[Path]:
    if log.suffix.lower() in (".cap", ".pcap"):
        return [log]
    stem = re.sub(r"-\d+$", "", str(log.with_suffix("")))
    return [Path(stem + suffix) for suffix in
            (".cap", ".pcap", "-01.cap", "-01.pcap")]


def capture_log_path(pcap: Path) -> Path:
    """Pair airodump's numbered capture with the launcher's own log name."""
    stem = re.sub(r"-\d+$", "", str(pcap.with_suffix("")))
    return Path(stem + ".log")


def handshake_log_bssids(log: Path) -> set[str]:
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    found: set[str] = set()
    for line in lines:
        if "wpa handshake" not in line.lower():
            continue  # "WPA HALF" is not proof of a completed capture.
        addresses = BSSID_RE.findall(line)
        found.update(value.lower() for value in addresses)
        if not addresses:
            found.add("")
    return found


def handshake_eapol_count(log: Path, bssid: str = "") -> int:
    """Count real EAPOL-Key frames for a target, not random pcap bytes."""
    best = 0
    for pcap in _capture_paths(log):
        count, _ = _eapol_counts(pcap, bssid)
        best = max(best, count)
    return best


def handshake_seen(log: Path, bssid: str = "") -> bool:
    """Only report a handshake from an explicit airodump log or 4 EAPOL frames."""
    logged = handshake_log_bssids(log)
    if logged and (not bssid or bssid.lower() in logged):
        return True
    for pcap in _capture_paths(log):
        count, _ = _eapol_counts(pcap, bssid)
        if count >= 4:
            return True
    return False


def deauth_command(bssid: str, iface: str, count: int = 5) -> list[str]:
    """Short, targeted deauth burst; never a continuous flood."""
    return ["aireplay-ng", "--deauth", str(count), "-a", bssid, iface]


def deauth_sent(result: str) -> bool:
    """Require positive aireplay-ng output before claiming a burst was sent.

    A timeout is only acceptable when the tool first reported that it sent the
    frames; otherwise a failed or missing binary must never show success.
    """
    rc = getattr(result, "returncode", None)
    if rc not in (None, 0, 124):
        return False
    text = str(result)
    low = text.lower()
    if not text or command_error(text, 0 if rc == 124 else rc):
        return False
    return bool(re.search(r"sending\s+\d+\s+deauthentication", low) or
                ("deauth" in low and "sent" in low))


def capture_files() -> list[Path]:
    try:
        files = [p for p in WIFI_DIR.glob("hs_*")
                 if p.suffix in (".cap", ".pcap")]
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:8]
    except OSError:
        return []


class WifiTools(App):
    """Wi-Fi recon and attack section for authorised networks.

    Opening this section never scans. Scanning is an explicit menu action so
    the tile can be used for adapter checks and capture review without
    putting radios into scan/monitor mode by accident.
    """

    title = "DARKCARD // WIFI"
    subtitle = "recon + attacks / authorised only"
    ITEMS = ["ADAPTER", "SCAN TARGETS", "CAPTURE HANDSHAKE", "DEAUTH BURST",
             "CAPTURES", "AUTH NOTE", "RECON SCAN", "WARDRIVE",
             "PMKID CAPTURE", "CHANNEL PLAN", "RETRY UPLOADS"]
    HANDSHAKE_ACTIONS = ["LISTEN", "BURST+LISTEN", "BURST ONLY", "BACK"]
    SCAN_PAUSE = 2.0

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.selected = 0
        self.view = "menu"
        self.adapters = wifi_adapters()
        chosen = initial_wifi_adapter()
        self.adapter_index = (self.adapters.index(chosen)
                              if chosen in self.adapters else 0)
        self.iface = self.adapters[self.adapter_index]
        self.networks: list[dict[str, str]] = []
        self.target_sel = 0
        self.target: dict[str, str] | None = None
        self.flow_sel = 0
        self.burst_return = "menu"
        self.confirm = False
        self.files: list[Path] = []
        self.proc: subprocess.Popen | None = None
        self.scan_thread: threading.Thread | None = None
        self.scan_stop = threading.Event()
        self.scan_result: tuple[list[dict[str, str]], str, str] | None = None
        self.scan_error = ""
        self.scan_updates = 0
        self.capture_iface = ""
        self.capture_created = False
        self.capture_mode_changed = False
        self.pmkid_job = ""
        self._log_fh = None
        self.started = 0.0
        self.log = WIFI_DIR / "tools.log"
        self.status = f"{self.iface} {wifi_info(self.iface)['mode']}"

    def _start_proc(self, command: list[str], log: Path) -> bool:
        self.log = log
        try:
            self._log_fh = log.open("ab")
            self.proc = subprocess.Popen(
                command, stdout=self._log_fh, stderr=subprocess.STDOUT,
                start_new_session=True)
        except (OSError, ValueError) as exc:
            if self._log_fh is not None:
                self._log_fh.close()
                self._log_fh = None
            self.proc = None
            self.status = f"START FAIL {str(exc)[:24]}"
            return False
        self.started = time.monotonic()
        return True

    def _stop_proc(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except OSError:
                    pass
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None

    def _release_capture_interface(self) -> None:
        if self.capture_iface:
            release_monitor(self.capture_iface, self.capture_created,
                            self.capture_mode_changed)
        self.capture_iface = ""
        self.capture_created = False
        self.capture_mode_changed = False

    def _pmkid_running(self) -> bool:
        if not self.pmkid_job:
            return False
        try:
            import jobs
            entry = jobs.get(self.pmkid_job)
        except Exception:
            return False
        return bool(entry and entry.get("status") in ("queued", "running"))

    def _finish_pmkid(self) -> None:
        """Publish a PMKID job's real terminal state, not just its start."""
        if not self.pmkid_job:
            return
        try:
            import jobs
            entry = jobs.get(self.pmkid_job)
        except Exception:
            return
        if not entry or entry.get("status") in ("queued", "running"):
            return
        self.pmkid_job = ""
        self._release_capture_interface()
        state = str(entry.get("status", "failed"))
        if state == "done":
            self.status = ("PMKID DONE + CASE" if entry.get("evidence")
                           else "PMKID DONE / NO CASE")
        elif state == "cancelled":
            self.status = "PMKID CANCELLED"
        else:
            detail = str(entry.get("error") or
                         (f"exit {entry.get('returncode')}"
                          if entry.get("returncode") is not None else "failed"))
            self.status = f"PMKID FAIL {detail[:24]}"
        self.sound.play("done" if state == "done" else "error")

    def _capture_status(self) -> str:
        """Report handshake proof with enough detail to expose partials."""
        bssid = (self.target or {}).get("bssid", "")
        if handshake_seen(self.log, bssid):
            return "HS CAPTURED"
        count = handshake_eapol_count(self.log, bssid)
        return f"EAPOL {count}/4" if count else "NO HANDSHAKE"

    def cycle_adapter(self) -> None:
        """Explicitly pick the next radio; scans then use only that adapter."""
        if self.proc is not None or self.scan_thread is not None:
            self.status = "BUSY: stop job first"
            return
        self._release_capture_interface()
        self.adapters = wifi_adapters()
        self.adapter_index = (self.adapter_index + 1) % len(self.adapters)
        self.iface = self.adapters[self.adapter_index]
        remember_wifi_adapter(self.iface)
        self.networks = []
        self.target_sel = 0
        self.target = None
        self.refresh_status()
        self.status = f"ADAPTER {self.status}"
        self.sound.play("nav")

    def refresh_status(self) -> None:
        info = wifi_info(self.iface)
        self.status = f"{self.iface} {info['mode']} {info['state']}"

    def show_recon(self) -> None:
        """Explicit passive iw scan; never run on section entry."""
        WifiRecon(screen=self.screen, keys=self.keys, sound=self.sound).run()
        self.adapters = wifi_adapters()
        chosen = initial_wifi_adapter()
        if chosen in self.adapters:
            self.adapter_index = self.adapters.index(chosen)
            self.iface = chosen
        self.refresh_status()

    # The wardrive payload expects the small PayloadAPI host surface. Providing
    # it here lets the payload run inside the Wi-Fi section with this app's
    # screen/keyboard, including the virtual web device's injected ones.
    def draw_lines(self, title: str, lines: list[str], footer: str = ""):
        img, d = base_frame(title)
        for i, line in enumerate(lines[:8]):
            d.text((8, BAR + 7 + i * 15), line[:42], font=font(10),
                   fill=GREEN if i == 0 else WHITE)
        d.text((6, H - 11), footer[:52], font=font(8), fill=DIM)
        return img

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.screen.show(self.draw_lines("DARKCARD", lines,
                                             "OK/ESC: continue"))
            if self.keys.read(0.1) in ("ok", "esc", "bs"):
                break

    def read_key(self, timeout: float = 0.15):
        return self.keys.read(timeout)

    def run_wardrive(self) -> None:
        """Launch the reviewed wardrive payload from the Wi-Fi section."""
        import payloads
        try:
            entries = payloads.fetch_index().get("payloads", [])
        except Exception:
            entries = []
        entry = next((e for e in entries if e.get("id") == "wardrive"), None)
        if entry is None:
            entry = next((e for e in payloads.discover()
                          if e.get("id") == "wardrive"), None)
        if entry is None:
            self.message(["WARDRIVE PAYLOAD NOT FOUND",
                          "check payload index / OTA"], seconds=5)
            return
        try:
            payloads.ensure_installed(entry)
            module = payloads.load_module(entry["id"])
            module.run(payloads.PayloadAPI(self))
        except Exception as exc:
            self.message([f"WARDRIVE ERROR {str(exc)[:24]}"], seconds=5)
        self.refresh_status()

    def toggle_monitor(self) -> None:
        if self.proc is not None:
            self.status = "BUSY: stop capture"
            return
        monitor = wifi_info(self.iface)["mode"] != "monitor"
        self.status = set_wifi_mode(self.iface, monitor)
        if not self.status.startswith("MODE FAIL"):
            self.refresh_status()

    def _passive_scan_worker(self) -> None:
        """Keep refreshing the chosen radio until the operator stops it.

        The scan is passive. An explicitly selected Alfa may use a short,
        restored monitor fallback, but only when its managed scan is rejected.
        """
        while not self.scan_stop.is_set():
            try:
                result = scan_wifi_targets(self.iface, only=True)
            except Exception as exc:
                result = [], self.iface, f"SCAN FAIL {str(exc)[:24]}"
            if self.scan_stop.is_set():
                break
            self.scan_result = result
            if self.scan_stop.wait(self.SCAN_PAUSE):
                break

    def stop_scan(self) -> None:
        """Ask the background scanner to finish after its current pass."""
        if self.scan_thread is not None:
            self.scan_stop.set()

    def _apply_scan_result(self, result) -> None:
        networks, iface, error = result
        self.scan_error = error
        selected = ""
        if self.networks and 0 <= self.target_sel < len(self.networks):
            selected = self.networks[self.target_sel].get("bssid", "").lower()
        self.networks = networks
        if iface:
            self.iface = iface
        if selected:
            match = next((i for i, row in enumerate(networks)
                          if row.get("bssid", "").lower() == selected), None)
            self.target_sel = (match if match is not None
                               else min(self.target_sel, max(0, len(networks) - 1)))
        else:
            self.target_sel = min(self.target_sel, max(0, len(networks) - 1))
        if self.target:
            current = self.target.get("bssid", "").lower()
            self.target = next((row for row in networks
                                if row.get("bssid", "").lower() == current),
                               self.target)
        running = (self.scan_thread is not None and
                   self.scan_thread.is_alive() and not self.scan_stop.is_set())
        if self.view == "targets":
            base = (f"{len(networks)} targets [{iface}]" if networks else
                    (error or f"no targets [{iface}]"))
            self.status = base + (" / scanning ..." if running else "")

    def start_scan(self) -> None:
        """List targets with a passive scan that works on any Wi-Fi adapter."""
        if self.proc is not None:
            self.status = "BUSY: stop capture"
            return
        if self.scan_thread is not None:
            self.status = "SCAN RUNNING / S STOPS"
            return
        ifaces = [n for n in wifi_interfaces() if not n.endswith("mon")]
        if not ifaces:
            self.status = "no Wi-Fi interface"
            self.sound.play("error")
            return
        if self.iface not in ifaces:
            self.iface = ifaces[0]
            remember_wifi_adapter(self.iface)
        self.networks = []
        self.target_sel = 0
        self.target = None
        self.view = "targets"
        self.status = f"scanning {self.iface} ..."
        self.scan_result = None
        self.scan_updates = 0
        self.scan_stop.clear()
        self.sound.play("scan")
        try:
            self.scan_thread = threading.Thread(
                target=self._passive_scan_worker, name="darkcard-wifi-scan",
                daemon=True)
            self.scan_thread.start()
        except (OSError, RuntimeError) as exc:
            self.scan_thread = None
            self.status = f"SCAN FAIL {str(exc)[:24]}"
            self.sound.play("error")

    def start_capture(self, arm_burst: bool = False) -> None:
        if self.proc is not None or self._pmkid_running():
            self.status = "BUSY: stop job first"
            return
        if self.scan_thread is not None:
            self.stop_scan()
            self.status = "SCAN STOPPING / WAIT"
            return
        if not self.networks:
            self.status = "scan targets first"
            return
        self._release_capture_interface()
        self.target = self.networks[self.target_sel]
        channel = self.target.get("chan", "")
        iface, created, changed, error = ensure_monitor(self.iface, channel)
        if error:
            self.status = error
            self.message(["CAPTURE NEEDS MONITOR", error[:30],
                          "OK/ESC: back"], seconds=4)
            return
        stamp = time.strftime("%Y%m%dT%H%M%S")
        prefix = WIFI_DIR / f"hs_{stamp}"
        command = ["sudo", "-n", "airodump-ng",
                   "--bssid", self.target["bssid"]]
        if str(channel).isdigit():
            command += ["--channel", str(channel)]
        command += ["--write", str(prefix), "--output-format", "pcap", iface]
        self.capture_iface = iface
        self.capture_created = created
        self.capture_mode_changed = changed
        if not self._start_proc(command, Path(str(prefix) + ".log")):
            self._release_capture_interface()
            return
        self.view = "capture"
        self.status = f"waiting for WPA handshake [{iface}]"
        self.sound.play("capture")
        if arm_burst:
            self.burst_return = "capture"
            self.confirm = False
            self.view = "deauth"

    def start_pmkid(self) -> None:
        """Queue a bounded PMKID/EAPOL capture as a background job."""
        import jobs
        if self.proc is not None or self._pmkid_running():
            self.status = "BUSY: stop capture"
            return
        if self.scan_thread is not None:
            self.stop_scan()
            self.status = "SCAN STOPPING / WAIT"
            return
        self._release_capture_interface()
        channel = self.networks[self.target_sel].get("chan", "") if self.networks else ""
        iface, created, changed, error = ensure_monitor(self.iface, channel)
        if error:
            self.status = error
            self.message(["CAPTURE NEEDS MONITOR", error[:30],
                          "OK/ESC: back"], seconds=4)
            return
        stamp = time.strftime("%Y%m%dT%H%M%S")
        prefix = WIFI_DIR / f"pmkid_{stamp}"
        command = ["sudo", "-n", "timeout", "30", "airodump-ng",
                   "--output-format", "pcap,csv", "-w", str(prefix)]
        if channel.isdigit():
            command += ["--channel", channel]
        command.append(iface)
        self.capture_iface = iface
        self.capture_created = created
        self.capture_mode_changed = changed
        try:
            job_id = jobs.start("PMKID CAPTURE", command, timeout=40,
                                evidence_kind="wifi-capture")
            self.pmkid_job = job_id
            self.status = f"PMKID JOB {job_id[:8]} [{iface}]"
            self.sound.play("scan")
        except Exception as exc:
            self.status = f"PMKID FAIL {str(exc)[:28]}"
            self.pmkid_job = ""
            self._release_capture_interface()

    def show_channel_plan(self) -> None:
        import wifi_extras
        plan = wifi_extras.channel_plan("abg", count=6, dwell=5)
        self.message(["CHANNEL PLAN", " ".join(map(str, plan)),
                      "dwell 5s / monitor mode"], 6)

    def retry_uploads(self) -> None:
        import wifi_extras
        try:
            results = wifi_extras.retry_uploads()
            self.status = f"UPLOAD {len(results)} retried" if results else "NO PENDING UPLOADS"
            if results:
                self.message(results[:7], 8)
        except Exception as exc:
            self.status = f"UPLOAD FAIL {str(exc)[:28]}"

    def send_deauth(self, during_capture: bool = False) -> None:
        """Send a short confirmed burst; only on an in-scope target."""
        if (self.proc is not None and not during_capture) or \
                self._pmkid_running():
            self.status = "BUSY: stop capture"
            return
        if self.scan_thread is not None:
            self.stop_scan()
            self.status = "SCAN STOPPING / WAIT"
            return
        if self.target is None:
            self.status = "scan targets first"
            return
        try:
            import case
            if case.active():
                if not case.in_scope("bssid", self.target.get("bssid", "")) or \
                        not case.in_scope("ssid", self.target.get("ssid", "")):
                    self.status = "TARGET OUT OF SCOPE"
                    return
        except Exception as exc:
            # A broken scope check must stop an injection, not bypass it.
            self.status = f"SCOPE CHECK FAIL {str(exc)[:20]}"
            self.sound.play("error")
            return
        if "WPA" not in self.target["sec"].upper():
            self.status = "WPA target only"
            return
        if during_capture and self.capture_iface:
            # Reuse the monitor already held by the live capture. Switching
            # modes here would drop the frames we are trying to collect.
            iface, created, changed = self.capture_iface, False, False
        else:
            self._release_capture_interface()
            iface, created, changed, error = ensure_monitor(
                self.iface, self.target.get("chan", ""))
            if error:
                self.status = error
                self.message(["BURST NEEDS MONITOR", error[:30],
                              "OK/ESC: back"], seconds=4)
                return
        command = ["timeout", "8"] + deauth_command(
            self.target["bssid"], iface)
        try:
            result = run(command, timeout=10)
            sent = deauth_sent(result)
            label = "DEAUTH SENT + LISTEN" if during_capture else "DEAUTH SENT"
            self.status = label if sent else "DEAUTH FAIL"
            self.sound.play("done" if sent else "error")
        finally:
            if created or changed:
                release_monitor(iface, created, changed)

    def tick(self) -> None:
        self._finish_pmkid()
        if self.scan_thread is not None:
            result = self.scan_result
            if result is not None:
                self.scan_result = None
                self.scan_updates += 1
                self._apply_scan_result(result)
                if self.scan_updates == 1:
                    self.sound.play("done" if result[0] else "error")
            if self.scan_thread.is_alive():
                return
            self.scan_thread = None
            self.scan_result = None
            if self.view == "targets":
                self.status = (f"{len(self.networks)} targets [{self.iface}]"
                               if self.networks else
                               (self.scan_error or
                                f"no targets [{self.iface}]"))
            return
        if self.proc is None:
            return
        exit_code = self.proc.poll()
        if exit_code is not None:
            self._stop_proc()
            self._release_capture_interface()
            captured = handshake_seen(
                self.log, (self.target or {}).get("bssid", ""))
            self.status = self._capture_status()
            if exit_code not in (None, 0) and not captured:
                try:
                    detail = self.log.read_text(
                        encoding="utf-8", errors="replace").strip().splitlines()
                except OSError:
                    detail = []
                self.message(["CAPTURE FAILED", f"exit {exit_code}",
                              (detail[-1] if detail else "see tools.log")[:38]],
                             seconds=5)
                self.status = self._capture_status()
            try:
                import wifi_extras
                quality = wifi_extras.handshake_quality(self.log)
                snr = quality.get("snr")
                if snr is not None and captured:
                    self.status += f" SNR {snr}"
            except Exception:
                pass
            self.sound.play("capture_done" if captured else "error")
            # A burst confirmation opened with D/BURST+LISTEN must survive the
            # capture ending, so the operator can still send it; return to the
            # flow grid afterwards instead of a dead capture screen.
            if self.view == "capture":
                self.view = "handshake"
            elif self.view == "deauth" and self.burst_return == "capture":
                self.burst_return = "handshake"

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        if self.view == "capture":
            elapsed = max(0, int(time.monotonic() - self.started))
            bssid = (self.target or {}).get("bssid", "")
            d.text((8, BAR + 16),
                   f"LISTEN  {elapsed // 60:02}:{elapsed % 60:02}",
                   font=font(14, bold=True), fill=GREEN)
            d.text((8, BAR + 40), bssid, font=font(10), fill=WHITE)
            d.text((6, H - 13), "ESC STOPS  D BURST",
                   font=font(8), fill=CYAN)
            return img
        if self.view == "targets":
            if not self.networks:
                d.text((8, BAR + 18), self.status, font=font(10), fill=WHITE)
            else:
                labels = [f"{n['ssid'][:13]:13} ch{n['chan'][:2]:<2} "
                          f"{n['sec'][:5]}" for n in self.networks]
                tiles(d, labels, self.target_sel, start=BAR + 8, size=8)
                page = self.target_sel // 4
                pages = max(1, (len(labels) + 3) // 4)
                d.text((6, H - 25), f"PAGE {page + 1}/{pages}",
                       font=font(8), fill=DIM)
            d.text((6, H - 20), "F/X/Z/C MOVE  OK SELECT  S STOP",
                   font=font(8), fill=DIM)
            d.text((6, H - 12), self.status[:50], font=font(8), fill=CYAN)
            return img
        if self.view == "handshake":
            target = self.target or {}
            d.text((8, BAR + 3), f"TARGET {target.get('ssid', '')[:18]}",
                   font=font(9, bold=True), fill=GREEN)
            tiles(d, self.HANDSHAKE_ACTIONS, self.flow_sel,
                  start=BAR + 22, size=9)
            footer = ("F/X/Z/C MOVE  OK RUN  S STOP"
                      if self.scan_thread is not None else
                      "F/X/Z/C MOVE  OK RUN  ESC BACK")
            d.text((6, H - 24), footer, font=font(8), fill=DIM)
            d.text((6, H - 12), self.status[:50], font=font(8), fill=CYAN)
            return img
        if self.view == "files":
            if not self.files:
                d.text((8, BAR + 18), "no captures yet", font=font(10), fill=WHITE)
            else:
                rows(d, [f"{p.name[:24]:24} "
                         f"{'HS' if handshake_seen(capture_log_path(p)) else '--'}"
                         for p in self.files], self.target_sel,
                     end=H - 22, size=8)
            d.text((6, H - 12), "ESC BACK", font=font(8), fill=CYAN)
            return img
        if self.view == "deauth":
            target = self.target or {}
            text_block(d, "DEAUTH BURST (5 FRAMES)\n"
                       f"TARGET: {target.get('ssid', '')[:22]}\n"
                       f"BSSID : {target.get('bssid', '')}\n\n"
                       "OWN / AUTHORISED NETWORK ONLY\n"
                       + ("PRESS OK AGAIN TO SEND" if self.confirm
                          else "OK ARM   ESC CANCEL"),
                       8, BAR + 10, W - 16, size=9)
            d.text((6, H - 12), "SHORT BURST / NO FLOOD",
                   font=font(8), fill=CYAN)
            return img
        if self.view == "auth":
            text_block(d, "Use only on networks you own or are\n"
                       "authorised to test. Capture is passive:\n"
                       "no deauth or injection is sent.",
                       8, BAR + 12, W - 16, size=9)
            d.text((6, H - 12), "ESC BACK", font=font(8), fill=CYAN)
            return img
        items = list(self.ITEMS)
        items[0] = f"ADAPTER {self.iface}"
        rows(d, items, self.selected, start=BAR + 8, end=H - 28)
        d.text((6, H - 21), self.status, font=font(8), fill=CYAN)
        d.text((6, H - 11), "OK SELECT/MONITOR  M MONITOR  ESC BACK",
               font=font(8), fill=DIM)
        return img

    def on_key(self, key: str) -> bool:
        if key in ("esc", "bs") and self.view != "menu":
            if self.view == "targets":
                self.stop_scan()
            if self.view == "capture":
                self._stop_proc()
                self._release_capture_interface()
                self.status = self._capture_status()
                if self.status == "NO HANDSHAKE":
                    self.status = "CAPTURE STOPPED"
                self.view = "handshake"
                return True
            if self.view == "deauth":
                self.confirm = False
                self.view = self.burst_return
                return True
            if self.view == "handshake":
                self.view = "targets"
                return True
            if self.view == "files":
                self.view = "menu"
                return True
            self.view = "menu"
            return True
        if key in ("esc", "bs"):
            if self._pmkid_running():
                import jobs
                jobs.cancel(self.pmkid_job)
            self.pmkid_job = ""
            self._release_capture_interface()
            return False
        if self.view == "deauth":
            if key == "ok":
                if not self.confirm:
                    self.confirm = True
                else:
                    self.send_deauth(during_capture=self.burst_return == "capture")
                    self.confirm = False
                    self.view = self.burst_return
                    self.burst_return = "menu"
            return True
        if self.view == "capture":
            if key in ("d", "b"):
                self.burst_return = "capture"
                self.confirm = False
                self.view = "deauth"
            return True
        if self.view == "auth":
            return True
        if self.view == "files":
            if self.files:
                idx = menu_index(key, len(self.files), self.target_sel)
                if idx is not None:
                    self.target_sel = idx
            return True
        if self.view == "handshake":
            idx = grid_index(key, len(self.HANDSHAKE_ACTIONS), self.flow_sel)
            if idx is not None:
                self.flow_sel = idx
            elif key.lower() == "s" and self.scan_thread is not None:
                self.stop_scan()
                self.status = "SCAN STOPPING ..."
            elif key == "ok":
                if self.flow_sel == 0:
                    self.start_capture()
                elif self.flow_sel == 1:
                    self.start_capture(arm_burst=True)
                elif self.flow_sel == 2:
                    self.burst_return = "handshake"
                    self.confirm = False
                    self.view = "deauth"
                elif self.flow_sel == 3:
                    self.view = "targets"
            return True
        if self.view == "targets":
            idx = grid_index(key, len(self.networks), self.target_sel)
            if idx is not None:
                self.target_sel = idx
            elif key == "r":
                self.start_scan()
            elif key.lower() == "s":
                if self.scan_thread is not None:
                    self.stop_scan()
                else:
                    self.status = "SCAN STOPPED"
            elif key == "ok" and self.networks:
                self.stop_scan()
                self.target = self.networks[self.target_sel]
                self.selected = 2
                self.flow_sel = 0
                self.view = "handshake"
                self.status = f"TARGET {self.target['ssid'][:24]}"
            return True
        idx = menu_index(key, len(self.ITEMS), self.selected)
        if idx is not None:
            self.selected = idx
        if key == "m" and self.view == "menu":
            self.toggle_monitor()
            return True
        if key == "ok":
            choice = self.selected
            if choice == 0:
                self.cycle_adapter()
            elif choice == 1:
                self.start_scan()
            elif choice == 2:
                self.start_capture()
            elif choice == 3:
                self.burst_return = "menu"
                self.confirm = False
                self.view = "deauth"
            elif choice == 4:
                self.files = capture_files()
                self.target_sel = 0
                self.view = "files"
            elif choice == 5:
                self.view = "auth"
            elif choice == 6:
                self.show_recon()
            elif choice == 7:
                self.run_wardrive()
            elif choice == 8:
                self.start_pmkid()
            elif choice == 9:
                self.show_channel_plan()
            elif choice == 10:
                self.retry_uploads()
        return True


# ── Ethernet tools (authorised wired networks only) ───────────────────────────
def ethernet_iface() -> str:
    """Pick the wired adapter; never touch wlan* or loopback."""
    out = run(["ip", "-br", "link", "show"], timeout=5)
    names = [line.split()[0] for line in out.splitlines() if line.strip()]
    for name in names:
        if name.startswith(("eth", "en")):
            return name
    return "eth0"


def subnet_of(iface: str) -> str:
    route = run(["ip", "-4", "route", "show", "dev", iface], timeout=5)
    for line in route.splitlines():
        parts = line.split()
        if parts and "/" in parts[0] and parts[0] != "default":
            return parts[0]
    return "192.168.1.0/24"


def parse_nmap_hosts(output: str) -> list[dict[str, str]]:
    hosts: list[dict[str, str]] = []
    for line in output.splitlines():
        if not line.startswith("Nmap scan report for "):
            continue
        tail = line.split("for ", 1)[1].strip()
        if tail.startswith("(") and ")" in tail:
            name, ip = tail.split(")", 1)
            name, ip = name[1:].strip(), ip.strip().strip("()")
        elif "(" in tail and tail.endswith(")"):
            # "Nmap scan report for router.lan (192.168.1.1)"
            name, ip = tail.rsplit("(", 1)
            name, ip = name.strip(), ip.strip().rstrip(")")
        else:
            name, ip = "", tail
        if not re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) or any(
                int(octet) > 255 for octet in ip.split(".")):
            continue
        hosts.append({"ip": ip, "name": name or ip})
    return hosts[:12]


class EthernetTools(App):
    """Wired link, capture and recon tools for authorised networks."""

    title = "DARKCARD // ETHERNET"
    subtitle = "wired recon / authorised only"
    ITEMS = ["LINK STATUS", "DHCP RENEW", "SNIFF 60S", "HOST DISCOVERY",
             "PORT SCAN", "TCP TEST", "CAPTURES", "AUTH NOTE",
             "OFFENSIVE PL", "DEFENSIVE PL", "LLDP/CDP", "DHCP FP",
             "MDNS", "LLMNR", "LINK TREND",
             "NTLM CAPTURE", "PCAP EXTRACT", "ROGUE PORTAL", "ARP RELAY"]
    SNIFF_SECONDS = 60

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.iface = ethernet_iface()
        self.selected = 0
        self.view = "menu"
        self.hosts: list[dict[str, str]] = []
        self.host_sel = 0
        self.target: dict[str, str] | None = None
        self.result_lines: list[str] = []
        self.confirm = False
        self.proc: subprocess.Popen | None = None
        self._log_fh = None
        self.started = 0.0
        self.capture: Path | None = None
        self.log = ETH_DIR / "tcpdump.log"
        self.status = f"{self.iface} wired tools"

    # -- helpers ----------------------------------------------------------
    def link_status(self) -> list[str]:
        addr = run(["ip", "-br", "addr", "show", "dev", self.iface], timeout=5)
        eth = run(["ethtool", self.iface], timeout=6)
        addr_text = (f"ADDR FAIL {str(addr)[:30]}" if command_error(addr)
                     else str(addr))
        eth_text = "" if command_error(eth) else str(eth)

        def field(name: str) -> str:
            for line in eth_text.splitlines():
                if name in line and ":" in line:
                    return line.split(":", 1)[1].strip()
            return "?"

        carrier = "?"
        try:
            carrier = Path(f"/sys/class/net/{self.iface}/carrier").read_text().strip()
        except OSError:
            pass
        return [
            f"IFACE {self.iface}  LINK {'UP' if carrier == '1' else 'DOWN'}",
            f"SPEED {field('Speed:')}  DUPLEX {field('Duplex:')}",
            (addr_text or "no address")[:42],
            f"NET {subnet_of(self.iface)}",
        ]

    def refresh_status(self) -> None:
        self.status = self.link_status()[0][:38]

    def _start_proc(self, command: list[str], log: Path) -> bool:
        self.log = log
        try:
            self._log_fh = log.open("ab")
            self.proc = subprocess.Popen(
                command, stdout=self._log_fh, stderr=subprocess.STDOUT,
                start_new_session=True)
        except (OSError, ValueError) as exc:
            if self._log_fh is not None:
                self._log_fh.close()
                self._log_fh = None
            self.proc = None
            self.status = f"START FAIL {str(exc)[:24]}"
            return False
        self.started = time.monotonic()
        return True

    def _stop_proc(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    pass
                try:
                    returncode = proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    returncode = proc.poll()
            else:
                returncode = proc.poll()
        else:
            returncode = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None
        return returncode

    # -- actions ----------------------------------------------------------
    def start_sniff(self) -> None:
        if self.proc is not None:
            return
        stamp = time.strftime("%Y%m%dT%H%M%S")
        self.capture = ETH_DIR / f"eth_{stamp}.pcap"
        # tcpdump needs root to put the interface in promiscuous mode. Match
        # the Wi-Fi capture path: sudo -n under the launcher's passwordless
        # kali sudoers rule, no interactive prompt on the LCD.
        command = ["sudo", "-n", "tcpdump", "-i", self.iface, "-n", "-s", "0",
                   "-w", str(self.capture)]
        if self._start_proc(command, Path(str(self.capture) + ".log")):
            self.view = "sniff"
            self.status = f"sniffing {self.iface}"
            self.sound.play("capture")

    def discover_hosts(self) -> None:
        net = subnet_of(self.iface)
        self.status = f"discovering {net}"
        self.sound.play("scan")
        result = run(["nmap", "-sn", net], timeout=60)
        hosts = parse_nmap_hosts(str(result))
        self.hosts = hosts
        self.host_sel = 0
        self.target = hosts[0] if hosts else None
        self.view = "hosts"
        if not hosts and command_error(result):
            self.status = f"DISCOVER FAIL {str(result)[:26]}"
            self.sound.play("error")
            return
        self.status = (f"{len(hosts)} hosts on {net}" if hosts
                       else f"no hosts on {net}")
        self.sound.play("done" if hosts else "error")

    def port_scan(self) -> None:
        if not self.target:
            self.status = "discover hosts first"
            return
        ip = self.target["ip"]
        self.sound.play("scan")
        out = run(["nmap", "-sS", "--top-ports", "100", "-T4", ip], timeout=90)
        if command_error(out):
            self.result_lines = [f"SCAN FAIL {str(out)[:36]}"]
            self.status = f"SCAN FAIL {ip}"
            self.sound.play("error")
        else:
            self.result_lines = [line.strip()[:42] for line in str(out).splitlines()
                                 if line.strip()][:7] or ["no ports reported"]
            self.status = f"scanned {ip}"
            self.sound.play("done")
        self.view = "result"

    def tcp_test(self) -> None:
        if not self.target:
            self.status = "discover hosts first"
            return
        ip = self.target["ip"]
        ping = run(["ping", "-c", "3", ip], timeout=10)
        match = re.search(r"(\d+)% packet loss", str(ping))
        ping_failed = not match and command_error(ping)
        # Keep the useful number: a raw ping summary gets truncated on the
        # 320px LCD before the loss percentage is visible. A non-zero ping
        # exit with a loss summary is a real result, not a failed tool.
        loss = (f"PACKET LOSS {match.group(1)}%" if match else
                (f"PING FAIL {str(ping)[:30]}" if ping_failed
                 else "ping unavailable"))
        self.sound.play("scan")
        scan = run(["nmap", "-Pn", "--open", "-p", "22,80,443", ip], timeout=30)
        if command_error(scan):
            ports = [f"PORT SCAN FAIL {str(scan)[:24]}"]
        else:
            ports = [line.strip()[:42] for line in str(scan).splitlines()
                     if "/tcp" in line and "open" in line]
        self.result_lines = [loss[:42]] + (ports[:3] or ["no common ports open"])
        self.view = "result"
        self.status = (f"tested {ip}" if not ping_failed and
                       not command_error(scan) else f"TEST FAIL {ip}")
        self.sound.play("done" if self.status == f"tested {ip}" else "error")

    def renew_dhcp(self) -> None:
        down = run(["ifdown", self.iface], timeout=20)
        up = run(["ifup", self.iface], timeout=25)
        if command_error(down):
            self.status = f"DOWN FAIL {str(down)[:26]}"
        elif command_error(up):
            self.status = f"UP FAIL {str(up)[:28]}"
        else:
            self.status = f"DHCP OK {str(up)[:29]}"
        self.sound.play("done" if self.status.startswith("DHCP OK")
                        else "error")

    def captures(self) -> list[Path]:
        try:
            return sorted(ETH_DIR.glob("eth_*.pcap"),
                          key=lambda p: p.stat().st_mtime, reverse=True)[:8]
        except OSError:
            return []

    # PayloadAPI host surface. The wired assessment payloads run inside this
    # app, so they inherit the physical LCD/keyboard and the virtual web ones.
    def draw_lines(self, title: str, lines: list[str], footer: str = ""):
        img, d = base_frame(title)
        for i, line in enumerate(lines[:8]):
            d.text((8, BAR + 7 + i * 15), line[:42], font=font(10),
                   fill=GREEN if i == 0 else WHITE)
        d.text((6, H - 11), footer[:52], font=font(8), fill=DIM)
        return img

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.screen.show(self.draw_lines("DARKCARD", lines,
                                             "OK/ESC: continue"))
            if self.keys.read(0.1) in ("ok", "esc", "bs"):
                break

    def read_key(self, timeout: float = 0.15):
        return self.keys.read(timeout)

    def run_payload(self, payload_id: str) -> None:
        """Launch a reviewed wired payload from the Ethernet section."""
        import payloads
        try:
            entries = payloads.fetch_index().get("payloads", [])
        except Exception:
            entries = []
        entry = next((e for e in entries if e.get("id") == payload_id), None)
        if entry is None:
            entry = next((e for e in payloads.discover()
                          if e.get("id") == payload_id), None)
        if entry is None:
            self.message([f"{payload_id.upper()} NOT FOUND",
                          "check payload index / OTA"], seconds=5)
            return
        try:
            payloads.ensure_installed(entry)
            module = payloads.load_module(payload_id)
            module.run(payloads.PayloadAPI(self))
        except Exception as exc:
            self.message([f"PAYLOAD ERROR {str(exc)[:24]}"], seconds=5)
        self.refresh_status()

    def run_eth_extra(self, name: str) -> None:
        import eth_extras
        self.status = f"{name} ..."
        try:
            if name == "LLDP/CDP":
                rows = eth_extras.lldp_neighbors(self.iface, seconds=20)
                keys = ("protocol", "chassis", "port")
            elif name == "DHCP FP":
                rows = eth_extras.dhcp_fingerprint(self.iface, seconds=30)
                keys = ("server_id", "vendor_class", "option_56")
            elif name == "MDNS":
                rows = eth_extras.mdns_discovery(self.iface, seconds=20)
                keys = ("name", "type")
            elif name == "LLMNR":
                rows = eth_extras.llmnr_discovery(self.iface, seconds=20)
                keys = ("name", "type")
            else:
                rows = eth_extras.link_trend(self.iface, samples=5, gap=5)
                keys = ("timestamp", "errors", "drops")
            lines = [name]
            for row in rows[:7]:
                if name == "LINK TREND":
                    counters = row.get("counters") or {}
                    top = sorted(counters.items(), key=lambda kv: kv[1],
                                 reverse=True)[:2]
                    summary = ",".join(f"{k[:8]}={v}" for k, v in top) or "none"
                    lines.append(f"#{row.get('sample', '?')} {summary[:36]}")
                else:
                    lines.append(" ".join(str(row.get(k, ""))[:18] for k in keys))
            if len(lines) == 1:
                lines.append("no results")
            self.result_lines = lines
            self.view = "result"
            self.status = f"{name} {len(rows)}"
        except Exception as exc:
            self.result_lines = [name, str(exc)[:38]]
            self.view = "result"
            self.status = f"{name} FAILED"

    # -- views ------------------------------------------------------------
    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        if self.view == "sniff":
            left = max(0, self.SNIFF_SECONDS -
                       int(time.monotonic() - self.started))
            d.text((8, BAR + 16), f"CAPTURE  {left:>3}s",
                   font=font(14, bold=True), fill=GREEN)
            d.text((8, BAR + 40), self.iface, font=font(10), fill=WHITE)
            d.text((8, H - 13), "tcpdump passive / ESC stops",
                   font=font(8), fill=CYAN)
            return img
        if self.view in ("info", "result", "auth", "dhcp"):
            if self.view == "info":
                lines = self.link_status()
            elif self.view == "result":
                lines = self.result_lines or ["no result"]
            elif self.view == "dhcp":
                lines = ["DHCP RENEW WILL DROP LINK",
                         "You may lose web/SSH access.",
                         ("PRESS OK AGAIN TO RENEW" if self.confirm
                          else "OK ARM   ESC CANCEL")]
            else:
                lines = ["Use only on networks you own or",
                         "are authorised to test. Sniffing",
                         "and discovery stay passive."]
            text_block(d, "\n".join(lines), 8, BAR + 10, W - 16, size=9)
            d.text((6, H - 11), "ESC BACK", font=font(8), fill=CYAN)
            return img
        if self.view == "hosts":
            if not self.hosts:
                d.text((8, BAR + 18), self.status, font=font(10), fill=WHITE)
            else:
                rows(d, [f"{h['ip']:16} {h['name'][:12]}" for h in self.hosts],
                     self.host_sel, end=H - 22, size=8)
            d.text((6, H - 12), self.status, font=font(8), fill=CYAN)
            return img
        if self.view == "files":
            files = self.captures()
            if not files:
                d.text((8, BAR + 18), "no captures yet", font=font(10), fill=WHITE)
            else:
                rows(d, [p.name[:26] for p in files], 0, end=H - 22, size=8)
            d.text((6, H - 12), "ESC BACK", font=font(8), fill=CYAN)
            return img
        rows(d, self.ITEMS, self.selected, start=BAR + 8, end=H - 28)
        d.text((6, H - 21), self.status, font=font(8), fill=CYAN)
        d.text((6, H - 11), "OK RUN  FX/JK MOVE  ESC BACK",
               font=font(8), fill=DIM)
        return img

    def tick(self) -> None:
        if self.proc is None:
            return
        elapsed = time.monotonic() - self.started
        if self.view == "sniff" and (
                self.proc.poll() is not None or elapsed >= self.SNIFF_SECONDS):
            returncode = self._stop_proc()
            size = _path_size(self.capture)
            if self.capture and returncode in (None, 0) and size > 0:
                self.status = f"CAP {self.capture.name} ({size}B)"
                self.sound.play("done")
            else:
                detail = (f"exit {returncode}" if returncode not in (None, 0)
                          else "empty file")
                self.status = f"CAP FAIL {detail}"
                self.sound.play("error")
            self.view = "menu"

    def on_key(self, key: str) -> bool:
        if key in ("esc", "bs", "z", "h") and self.view != "menu":
            if self.view == "sniff":
                self._stop_proc()
                self.status = ("SNIFF STOPPED" if _path_size(self.capture) > 0
                               else "SNIFF STOPPED / NO DATA")
            if self.view == "dhcp":
                self.confirm = False
            self.view = "menu"
            return True
        if key in ("esc", "bs", "z", "h"):
            return False
        if self.view == "dhcp":
            if key == "ok":
                if not self.confirm:
                    self.confirm = True
                else:
                    self.renew_dhcp()
                    self.confirm = False
                    self.view = "menu"
            return True
        if self.view in ("sniff", "auth", "result"):
            return True
        if self.view == "hosts":
            idx = menu_index(key, len(self.hosts), self.host_sel)
            if idx is not None:
                self.host_sel = idx
            elif key == "r":
                self.discover_hosts()
            elif key == "ok" and self.hosts:
                self.target = self.hosts[self.host_sel]
                self.selected = 4
                self.view = "menu"
                self.status = f"TARGET {self.target['ip']}"
            return True
        if self.view == "files":
            return True
        idx = menu_index(key, len(self.ITEMS), self.selected)
        if idx is not None:
            self.selected = idx
        if key == "ok":
            choice = self.selected
            if choice == 0:
                self.view = "info"
            elif choice == 1:
                self.confirm = False
                self.view = "dhcp"
            elif choice == 2:
                self.start_sniff()
            elif choice == 3:
                self.discover_hosts()
            elif choice == 4:
                self.port_scan()
            elif choice == 5:
                self.tcp_test()
            elif choice == 6:
                self.view = "files"
            elif choice == 7:
                self.view = "auth"
            elif choice == 8:
                self.run_payload("eth-offensive")
            elif choice == 9:
                self.run_payload("eth-defensive")
            elif choice == 10:
                self.run_eth_extra("LLDP/CDP")
            elif choice == 11:
                self.run_eth_extra("DHCP FP")
            elif choice == 12:
                self.run_eth_extra("MDNS")
            elif choice == 13:
                self.run_eth_extra("LLMNR")
            elif choice == 14:
                self.run_eth_extra("LINK TREND")
            elif choice == 15:
                self.run_payload("eth-ntlm-capture")
            elif choice == 16:
                self.run_payload("eth-pcap-extract")
            elif choice == 17:
                self.run_payload("eth-rogue-dhcp")
            elif choice == 18:
                self.run_payload("eth-arp-mitm")
        return True


# ── Bluetooth recon ───────────────────────────────────────────────────────────
class BluetoothRecon(App):
    title = "DARKCARD // BLUETOOTH"
    subtitle = "LE scan"

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.devices: list[tuple[str, str]] | None = None
        self.selected = 0
        self.detail = False
        self.detail_cache: dict[str, str] = {}
        self.status = "scanning ..."

    def rescan(self):
        power = run(["bluetoothctl", "power", "on"], timeout=6)
        if command_error(power):
            self.devices = []
            self.status = f"BT POWER FAIL {str(power)[:24]}"
            self.sound.play("error")
            return
        out = run(["timeout", "14", "bluetoothctl", "scan", "le"], timeout=18)
        found = {}
        for mac, name in re.findall(r"Device\s+([0-9A-Fa-f:]{17})\s*(.*)",
                                    str(out)):
            found[mac] = name.strip() or "(unknown)"
        rc = getattr(out, "returncode", None)
        failed = command_error(out, rc if rc not in (None, 124) else 0)
        if failed and not found:
            self.devices = []
            self.status = f"BT SCAN FAIL {str(out)[:24]}"
            self.sound.play("error")
            return
        self.devices = sorted(found.items())
        self.status = (f"{len(self.devices)} devices" if found else
                       "no BT devices")
        self.sound.play("done" if found else "error")

    def tick(self):
        if self.devices is None:
            self.rescan()

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        d.text((6, H - 13), self.status, font=font(8), fill=CYAN)
        if self.detail and self.devices:
            mac, name = self.devices[self.selected]
            info = run(["timeout", "6", "bluetoothctl", "info", mac], timeout=8)
            if command_error(info):
                cached = self.detail_cache.get(mac)
                body = (cached + "\n(STALE)") if cached else "DETAIL UNAVAILABLE"
            else:
                body = str(info)
                self.detail_cache[mac] = body
            text_block(d, f"{name}\n{mac}\n\n{body[:380]}", 8, BAR + 8,
                       W - 16, size=8)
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

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.selected = 0
        self.status = self.find_devices()
        self.store = DATA / "ir.json"
        try:
            value = json.loads(self.store.read_text(encoding="utf-8")) \
                if self.store.exists() else {}
            self.signals = value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            # A truncated hand-edited store must not make the whole app
            # unavailable; start with an empty collection instead.
            self.signals = {}

    def find_devices(self) -> str:
        devs = sorted(str(p) for p in Path("/dev").glob("lirc*"))
        self.rx = devs[0] if devs else None
        self.tx = devs[1] if len(devs) > 1 else devs[0] if devs else None
        return f"rx:{self.rx or '-'} tx:{self.tx or '-'}"

    @staticmethod
    def _normalise_signal(values: list) -> list[tuple[str, int]]:
        """Accept old integer signals and new pulse/space pair signals."""
        normalised: list[tuple[str, int]] = []
        for item in values:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                kind = str(item[0]).lower()
                duration = int(item[1])
            else:
                duration = int(item)
                # Legacy stores held durations only and replayed them all as
                # pulses; preserve that meaning for existing saved signals.
                kind = "pulse"
            normalised.append((kind if kind == "space" else "pulse",
                               duration & 0x7fffffff))
        return normalised

    def _save_signals(self) -> None:
        tmp = self.store.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self.signals), encoding="utf-8")
            os.replace(tmp, self.store)
        finally:
            tmp.unlink(missing_ok=True)

    def capture(self):
        if not self.rx:
            self.status = "no LIRC device"
            return
        proc = None
        try:
            proc = subprocess.Popen(["timeout", "5", "mode2", "-d", self.rx],
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)
            out, _ = proc.communicate(timeout=7)
            rc = proc.returncode
        except subprocess.TimeoutExpired as exc:
            if proc is not None:
                proc.kill()
                proc.communicate()
            self.status = f"IR RX FAIL {str(exc)[:24]}"
            self.sound.play("error")
            return
        except (OSError, ValueError) as exc:
            self.status = f"IR RX FAIL {str(exc)[:24]}"
            self.sound.play("error")
            return
        pairs = re.findall(r"^\s*(pulse|space)\s+(\d+)", str(out), re.M | re.I)
        values = [[kind.lower(), int(duration)] for kind, duration in pairs]
        if values and rc in (0, 124):
            name = f"sig{len(self.signals) + 1}"
            self.signals[name] = values[:512]
            try:
                self._save_signals()
                self.status = f"saved {name} ({len(values)} pulses)"
            except OSError as exc:
                self.status = f"IR SAVE FAIL {str(exc)[:24]}"
        else:
            self.status = f"nothing captured: {str(out)[:40]}"
            self.sound.play("error")

    def replay(self, values=None):
        values = values or (next(iter(self.signals.values())) if self.signals else [])
        if not values or not self.tx:
            self.status = "nothing to send / no TX"
            return
        normalised = self._normalise_signal(values)
        payload = b"".join(struct.pack(
            "<i", duration | (0x80000000 if kind == "pulse" else 0))
            for kind, duration in normalised)
        fd = None
        try:
            fd = os.open(self.tx, os.O_WRONLY)
            remaining = memoryview(payload)
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise OSError("short LIRC write")
                remaining = remaining[written:]
            self.status = f"sent {len(normalised)} pulses"
            self.sound.play("done")
        except OSError as exc:
            self.status = f"TX failed: {exc}"
            self.sound.play("error")
        finally:
            if fd is not None:
                os.close(fd)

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

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.tab = 0
        self.scroll = 0
        self.out = ""
        self.status_note = ""
        self.refresh()

    def refresh(self):
        self.status_note = ""
        if self.tab == 0:
            result = run(["i2cdetect", "-y", "1"], timeout=8)
            if command_error(result):
                self.status_note = f"I2C FAIL {str(result)[:24]}"
            self.out = str(result) or "i2c bus unavailable"
        elif self.tab == 1:
            result = run(["gpioinfo"], timeout=8)
            if command_error(result):
                self.status_note = f"GPIO FAIL {str(result)[:24]}"
            self.out = str(result)
            if not self.out.strip():
                self.out = "\n".join(str(p) for p in sorted(Path("/sys/class/gpio").glob("gpio*"))[:20])
        elif self.tab == 2:
            devs = list(Path("/dev").glob("spidev*")) + list(Path("/dev").glob("tty*"))
            self.out = "\n".join(str(p) for p in devs[:40])
        else:
            pins = [run(["pinctrl", "get", pin], timeout=5)
                    for pin in ("12", "13")]
            if any(command_error(result) for result in pins):
                self.status_note = "PINCTRL FAIL"
            self.out = "\n".join(str(result) for result in pins)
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
        if self.status_note:
            d.text((6, H - 21), self.status_note[:50], font=font(7), fill=RED)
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

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.selected = 0
        self.mode = "menu"
        self.scroll = 0
        self.note = (DATA / "notes.txt")
        try:
            self.buffer = self.note.read_text(encoding="utf-8",
                                              errors="replace") \
                if self.note.exists() else ""
        except OSError:
            self.buffer = ""
        self.path = HOME
        self.status_note = ""

    def network_text(self):
        parts: list[str] = []
        for command in (["ip", "-brief", "addr"], ["ip", "route"],
                        ["iw", "dev"]):
            result = run(command, timeout=5)
            parts.append((f"{command[0]} FAIL {str(result)[:24]}"
                          if command_error(result) else str(result)))
        return "\n".join(parts)

    def listing(self):
        try:
            items = sorted(p.name for p in self.path.iterdir())
        except OSError as exc:
            self.status_note = f"LIST FAIL {str(exc)[:24]}"
            items = []
        return items

    def screenshot(self):
        # Capture the framebuffer the UI actually draws to; virtual sessions
        # have no framebuffer path and simply report that instead of crashing.
        fb = os.environ.get("DARKCARD_FB") or \
            getattr(self.screen, "path", None) or default_fb()
        if not str(fb).startswith("/dev/"):
            return "NO PHYSICAL FB"
        try:
            raw = Path(fb).read_bytes()[:W * H * 2]
            img = Image.frombytes("RGB", (W, H), self._to_rgb(raw))
            out = PICS / f"shot-{int(time.time())}.png"
            img.save(out)
        except (OSError, ValueError):
            return "SHOT FAILED"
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
            rows(d, self.ITEMS, self.selected, start=BAR + 16, end=H - 24)
            d.text((6, H - 12), self.status_note[:52], font=font(7),
                   fill=RED if self.status_note else DIM)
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
                tmp = self.note.with_suffix(".txt.tmp")
                try:
                    tmp.write_text(self.buffer, encoding="utf-8")
                    os.replace(tmp, self.note)
                    self.status_note = "NOTE SAVED"
                except OSError:
                    self.status_note = "NOTE SAVE FAILED"
                finally:
                    tmp.unlink(missing_ok=True)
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

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.selected = 0
        self.status = "ready"

    @staticmethod
    def _media_size(path: Path) -> int:
        try:
            return path.stat().st_size if path.is_file() else 0
        except OSError:
            return 0

    def photo(self):
        out = PICS / f"img-{int(time.time())}.jpg"
        attempts = [
            ["libcamera-still", "-o", str(out), "--timeout", "1200"],
            ["rpicam-still", "-o", str(out), "--timeout", "1200"],
            ["ffmpeg", "-y", "-f", "v4l2", "-i", "/dev/video0", "-frames:v", "1", str(out)],
        ]
        result = ""
        for cmd in attempts:
            result = run(cmd, timeout=20)
            if not command_error(result) and self._media_size(out) > 1024:
                self.status = f"saved {out.name}"
                return
            if self._media_size(out) == 0:
                out.unlink(missing_ok=True)
        self.status = f"no camera image: {str(result)[:40]}"

    def audio(self):
        out = PICS / f"audio-{int(time.time())}.wav"
        result = run(["timeout", "9", "arecord", "-d", "5", "-f", "cd",
                      str(out)], timeout=12)
        if not command_error(result) and self._media_size(out) > 44:
            self.status = f"saved {out.name}"
        else:
            if self._media_size(out) == 0:
                out.unlink(missing_ok=True)
            self.status = f"audio FAIL {str(result)[:36]}"

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        rows(d, self.ITEMS, self.selected, start=BAR + 10, end=H - 30)
        d.text((6, H - 22), self.status[:48], font=font(8), fill=CYAN)
        try:
            files = sorted(p.name for p in PICS.iterdir())[:2]
        except OSError:
            files = []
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


# ── Packet Rain ────────────────────────────────────────────────────────────────
# Categories are original display labels, not protocol decodes: tcpdump already
# prints a readable frame summary and we only need a colour and a falling glyph.
PACKET_CHANNELS = ("AUTO", "1", "6", "11", "36", "149")
# Neon phosphor on near-black: bright enough to read as falling rain, dark
# enough to stay inside the firmware's locked dark theme.
PACKET_KINDS = {
    "BEACON": ((80, 255, 140), "B"),
    "PROBE": ((0, 200, 255), "P"),
    "DATA": ((70, 140, 255), "D"),
    "ACK": ((255, 200, 70), "A"),
    "DEAUTH": ((255, 70, 70), "X"),
    "EAPOL": ((200, 90, 255), "E"),
    "ACTION": ((235, 235, 255), "M"),
    "IP": ((120, 230, 140), "I"),
    "ARP": ((255, 225, 90), "R"),
    "RTS": ((150, 200, 255), "S"),
    "CTS": ((255, 150, 80), "C"),
    "OTHER": ((120, 132, 126), "."),
}
PACKET_LEGEND = ("BEACON", "PROBE", "DATA", "ACK", "DEAUTH", "EAPOL")

# Pre-rendered drop streaks: one bright head glyph with two fading trail glyphs
# baked into a single sprite. Pasting one cached RGBA per drop is far faster
# than re-rasterising text (or three pastes) for every drop every frame, which
# is what keeps the rain smooth on the little LCD.
_GLYPH_SPRITES: dict[str, Image.Image] = {}
_PACKET_GLYPH = 11


def _packet_sprite(kind: str, size: int = _PACKET_GLYPH) -> Image.Image:
    cached = _GLYPH_SPRITES.get(kind)
    if cached is not None:
        return cached
    color, glyph = PACKET_KINDS[kind]
    gap = size
    width = size + 2
    height = gap * 3
    sprite = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(sprite)
    d.text((1, 1), glyph, font=font(size, bold=False),
           fill=tuple(int(channel * 0.28) for channel in color) + (255,))
    d.text((1, 1 + gap), glyph, font=font(size, bold=False),
           fill=tuple(int(channel * 0.55) for channel in color) + (255,))
    d.text((1, 1 + 2 * gap), glyph, font=font(size, bold=True),
           fill=color + (255,))
    _GLYPH_SPRITES[kind] = sprite
    return sprite


def packet_kind(line: str) -> str | None:
    """Classify one ``tcpdump`` summary line for Packet Rain.

    Banner, error and summary lines return ``None`` so a dead or finishing
    capture cannot paint fake traffic. Everything else is matched from the most
    specific frame type to the broadest one, and any remaining non-empty line
    still falls back to ``OTHER`` so radiotap control frames rain too.
    """
    text = str(line).strip()
    if not text:
        return None
    low = text.lower()
    if (low.startswith("tcpdump:") or "listening on" in low or
            "dropped privs" in low or low.startswith("reading from") or
            "packets captured" in low or "packets received by filter" in low or
            "packets dropped by kernel" in low):
        return None
    if "beacon" in low:
        return "BEACON"
    if "probe request" in low or "probe response" in low or "probe req" in low:
        return "PROBE"
    if ("deauthentication" in low or "deauth" in low or
            "disassociation" in low or "disassoc" in low):
        return "DEAUTH"
    if "eapol" in low:
        return "EAPOL"
    if ("acknowledgement" in low or "block ack" in low or
            re.search(r"\b(ack|ba)\b", low)):
        return "ACK"
    if "action" in low:
        return "ACTION"
    if "request-to-send" in low or "request to send" in low:
        return "RTS"
    if "clear-to-send" in low or "clear to send" in low:
        return "CTS"
    if ("802.11 data" in low or "qos data" in low or
            low.startswith("data ") or " data " in low):
        return "DATA"
    if "arp" in low:
        return "ARP"
    if re.search(r"\b(ip|ipv6|icmp|udp|tcp|dhcp|dns)\b", low):
        return "IP"
    return "OTHER"


class PacketRain(App):
    """Passive Wi-Fi traffic rendered as falling protocol glyphs.

    Capture uses ``tcpdump`` on the same monitor interface helpers as Wi-Fi
    tools. There is no injection, no pcap writer and no new privileged service:
    ``sudo -n`` is applied because ``tcpdump`` is already in ``PRIVILEGED``.
    """

    title = "DARKCARD // PACKET"
    subtitle = "monitor"
    channels = PACKET_CHANNELS
    columns = 38
    max_drops = 220

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.adapters = wifi_adapters()
        chosen = initial_wifi_adapter()
        self.adapter_index = (self.adapters.index(chosen)
                              if chosen in self.adapters else 0)
        self.iface = self.adapters[self.adapter_index]
        # AUTO keeps the radio on its current channel: the connected adapter is
        # already parked where the operator's traffic lives.
        self.channel_index = 0
        self.status = "OK START"
        # App.running owns the UI loop; this flag only describes the capture.
        self.capturing = False
        self.capture_iface = ""
        self.created = False
        self.changed = False
        self.proc: subprocess.Popen[str] | None = None
        self.thread: threading.Thread | None = None
        # Each drop is a mutable [kind, column, y, speed] list. A deque evicts
        # the oldest (bottom) drop automatically once the screen is full.
        self.drops: deque[list[object]] = deque(maxlen=self.max_drops)
        self.counts = {kind: 0 for kind in PACKET_KINDS}
        self.total = 0
        self.rate = 0.0
        self._next_col = 0
        self._lock = threading.Lock()
        self._ended = False
        now = time.monotonic()
        self._last_tick = now
        self._stats_t = now
        self._last_total = 0
        # Rain geometry and the cached depth/grid backdrop for the fall area.
        self.rain_top = BAR + 2
        self.rain_bottom = H - 32
        self.column_step = max(6, (W - 12) // self.columns)
        self._backdrop = self._build_backdrop()

    @staticmethod
    def capture_command(iface: str) -> list[str]:
        """Build the line-buffered passive capture command.

        ``-I`` is deliberately omitted: the interface is already in monitor
        mode via ``ensure_monitor``, and libpcap's rfmon path fails on the
        Realtek adapter even though ``iw`` switches it fine.
        """
        command = ["tcpdump", "-i", iface, "-n", "-l", "-s", "256"]
        return (["sudo", "-n"] + command
                if "tcpdump" in PRIVILEGED else command)

    @property
    def channel(self) -> str:
        return self.channels[self.channel_index]

    def start_capture(self) -> None:
        if self.capturing or self.proc is not None:
            self.status = "ALREADY LISTENING"
            return
        tune = "" if self.channel == "AUTO" else self.channel
        # A USB/Alfa radio cannot add a monitor VIF, so allow the full mode
        # switch there. The built-in wlan0 has no monitor firmware at all and
        # must never be flipped off its connection.
        iface, created, changed, error = ensure_monitor(
            self.iface, tune, allow_mode_switch=is_alfa_adapter(self.iface))
        if error or not iface:
            self.status = error or "NO MONITOR"
            self.sound.play("error")
            return
        try:
            proc = subprocess.Popen(
                self.capture_command(iface),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, start_new_session=True)
        except OSError as exc:
            release_monitor(iface, created, changed)
            self.status = f"tcpdump FAIL {str(exc)[:18]}"
            self.sound.play("error")
            return
        self.capture_iface = iface
        self.created = created
        self.changed = changed
        self.proc = proc
        self.capturing = True
        self._ended = False
        self.status = f"LIVE {iface} CH {self.channel}"
        self.thread = threading.Thread(target=self._capture_worker,
                                       name="darkcard-packet-rain",
                                       daemon=True)
        self.thread.start()
        self.sound.play("scan")

    def _spawn(self, kind: str) -> None:
        """Queue one drop; the caller must hold ``self._lock``."""
        column = self._next_col % self.columns
        self._next_col += 1
        self.drops.append([kind, column, float(self.rain_top),
                           32 + (self._next_col % 5) * 7])

    def _capture_worker(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            with self._lock:
                self._ended = True
            return
        try:
            for line in proc.stdout:
                kind = packet_kind(line)
                if kind is None:
                    continue
                with self._lock:
                    self.total += 1
                    self.counts[kind] += 1
                    self._spawn(kind)
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                self._ended = True

    def stop_capture(self) -> None:
        """Terminate tcpdump and undo the monitor handoff exactly once."""
        proc, self.proc = self.proc, None
        thread, self.thread = self.thread, None
        self.capturing = False
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (OSError, AttributeError):
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (OSError, AttributeError):
                    pass
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            stdout = getattr(proc, "stdout", None)
            if stdout is not None:
                try:
                    stdout.close()
                except OSError:
                    pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        if self.capture_iface:
            release_monitor(self.capture_iface, self.created, self.changed)
        self.capture_iface = ""
        self.created = False
        self.changed = False
        with self._lock:
            self._ended = False

    def toggle(self) -> None:
        if self.capturing or self.proc is not None:
            self.stop_capture()
            self.status = "STOPPED"
            self.sound.play("back")
        else:
            self.start_capture()

    def cycle_channel(self, delta: int) -> None:
        if self.capturing and self.capture_iface and self.channel != "AUTO":
            error = tune_monitor_channel(self.capture_iface, self.channel)
            self.status = error or f"CH {self.channel}"
        else:
            self.status = f"CH {self.channel}"
        self.sound.play("nav")

    def cycle_adapter(self, delta: int) -> None:
        if self.capturing:
            self.status = "STOP FIRST"
            return
        self.adapters = wifi_adapters()
        if not self.adapters:
            self.adapters = ["wlan1"]
        self.adapter_index = (self.adapter_index + delta) % len(self.adapters)
        self.iface = self.adapters[self.adapter_index]
        remember_wifi_adapter(self.iface)
        self.status = f"ADAPTER {self.iface}"

    def reset_rain(self) -> None:
        with self._lock:
            self.drops.clear()
            self.counts = {kind: 0 for kind in PACKET_KINDS}
            self.total = 0
            self._last_total = 0
        self.rate = 0.0
        self.status = "RAIN RESET"

    def tick(self) -> None:
        now = time.monotonic()
        dt = min(0.25, max(0.0, now - self._last_tick))
        self._last_tick = now
        with self._lock:
            for drop in self.drops:
                drop[2] = float(drop[2]) + float(drop[3]) * dt
        if now - self._stats_t >= 1.0:
            with self._lock:
                total = self.total
            self.rate = max(0, total - self._last_total) / (now - self._stats_t)
            self._last_total = total
            self._stats_t = now
        with self._lock:
            ended = self._ended
        if ended and self.proc is not None:
            self.stop_capture()
            self.status = "CAPTURE ENDED"

    def _build_backdrop(self) -> Image.Image:
        """Pre-render the fall area: a green-to-black depth gradient plus a
        faint column grid. Built once so the per-frame cost is a single paste."""
        height = max(1, self.rain_bottom - self.rain_top)
        bg = Image.new("RGB", (W, height))
        d = ImageDraw.Draw(bg)
        for row in range(height):
            t = row / height
            d.line((0, row, W, row),
                   fill=(int(10 * t), int(20 * t), int(14 * t)))
        for col in range(self.columns):
            x = 6 + col * self.column_step
            d.line((x, 0, x, height), fill=(14, 22, 17))
        return bg

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        img.paste(self._backdrop, (0, self.rain_top))
        with self._lock:
            snapshot = [(drop[0], drop[1], drop[2]) for drop in self.drops]
            total = self.total
            counts = dict(self.counts)
        head_offset = 1 + 2 * _PACKET_GLYPH  # head glyph top in the streak sprite
        for kind, column, y in snapshot:
            kind = str(kind)
            yf = float(y)
            if not self.rain_top <= yf < self.rain_bottom:
                continue
            sprite = _packet_sprite(kind)
            x = 6 + int(column) * self.column_step
            img.paste(sprite, (x, int(yf) - head_offset), sprite)
        # The baseline glows in step with the live packet rate.
        glow = min(255, 48 + int(self.rate) * 2)
        d.line((0, self.rain_bottom, W, self.rain_bottom),
               fill=(0, glow, int(glow * 0.6)))
        live = self.capturing and self.proc is not None
        if not live and not snapshot:
            label = "OK START MONITOR"
            box = d.textbbox((0, 0), label, font=font(12, bold=True))
            d.text(((W - (box[2] - box[0])) // 2, self.rain_top + 34), label,
                   font=font(12, bold=True), fill=STOCK_YELLOW)
            hint = "PASSIVE 802.11 RAIN"
            box = d.textbbox((0, 0), hint, font=font(8))
            d.text(((W - (box[2] - box[0])) // 2, self.rain_top + 52), hint,
                   font=font(8), fill=DIM)
        status = (f"{'LIVE' if live else 'IDLE'} "
                  f"{self.capture_iface or self.iface} CH {self.channel}  "
                  f"{total} pkt {self.rate:.0f}/s")
        d.text((6, H - 27), status[:50], font=font(8),
               fill=STOCK_GREEN if live else CYAN)
        for offset, kind in enumerate(PACKET_LEGEND):
            color, glyph = PACKET_KINDS[kind]
            x = 6 + offset * 52
            d.text((x, H - 21), glyph, font=font(8, bold=True), fill=color)
            d.text((x + 9, H - 21),
                   f"{kind[:3]} {counts.get(kind, 0):>3}",
                   font=font(7), fill=STOCK_TEXT)
        d.text((6, H - 11),
               "OK START/STOP  F/X CHANNEL  Z/C ADAPTER  R RESET  ESC EXIT",
               font=font(7), fill=STOCK_MUTED)
        return img

    def on_key(self, key):
        if key in ("esc", "bs"):
            self.stop_capture()
            return False
        if key in ("ok", "enter"):
            self.toggle()
            return True
        if key in ("f", "up", "k", "i"):
            self.channel_index = (self.channel_index - 1) % len(self.channels)
            self.cycle_channel(-1)
            return True
        if key in ("x", "down", "j", "m"):
            self.channel_index = (self.channel_index + 1) % len(self.channels)
            self.cycle_channel(1)
            return True
        if key in ("z", "left", "h"):
            self.cycle_adapter(-1)
            return True
        if key in ("c", "right", "l"):
            self.cycle_adapter(1)
            return True
        if key == "r":
            self.reset_rain()
        return True

    def run(self, fps: float = 24.0) -> None:
        """Run with smooth 24 fps physics and a non-blocking key poll.

        The stock ``App.run`` blocks on the keypad for 100 ms, which caps every
        animation at 10 fps. Here keys are drained without blocking, drops
        advance in ``tick()`` every frame, and a short sleep only caps the rate
        when the draw itself is faster than the target frame budget.
        """
        frame = 1.0 / fps
        try:
            while self.running:
                start = time.monotonic()
                # Drain any pending keypresses first so the UI never stalls.
                while self.running:
                    key = self.keys.read(0.0)
                    if key is None:
                        break
                    if key in ("esc", "bs"):
                        self.sound.play("back")
                    elif key in ("ok", "enter"):
                        self.sound.play("select")
                    else:
                        self.sound.play("nav")
                    if not self.on_key(key):
                        self.running = False
                        break
                if not self.running:
                    break
                self.tick()
                self.screen.show(self.draw())
                elapsed = time.monotonic() - start
                if elapsed < frame:
                    time.sleep(frame - elapsed)
        finally:
            self.stop_capture()
            if self.owns_resources:
                self.keys.close()
                self.screen.clear()
                self.screen.close()


class SnesEmulator(App):
    """Pick a user-supplied SNES ROM and hand it to the framebuffer frontend."""

    title = "DARKCARD // SNES"
    subtitle = "libretro"

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
        self.selected = 0
        self.status = "ready"
        self.refresh()

    def refresh(self) -> None:
        try:
            self.roms = sorted(
                (p for p in ROM_DIR.iterdir()
                 if p.is_file() and p.suffix.lower() in SNES_EXTENSIONS),
                key=lambda p: p.name.lower())
        except OSError:
            self.roms = []
        self.selected = min(self.selected, max(0, len(self.roms) - 1))
        self.status = f"{len(self.roms)} ROM(s)" if self.roms else "no ROMs"

    def draw(self):
        img, d = base_frame(self.title, self.subtitle)
        items = [p.name for p in self.roms]
        if not items:
            items = ["NO ROMS IN ~/.local/share/darkcard/roms",
                     "COPY SFC / SMC / ZIP VIA USB OR SCP"]
        rows(d, items, self.selected, start=BAR + 8, end=H - 34)
        d.text((6, H - 25), self.status[:48], font=font(8), fill=CYAN)
        d.text((6, H - 13),
               "F/X SEL  OK RUN  SHIFT/OK JUMP  ESC+OK EXIT",
               font=font(7), fill=DIM)
        return img

    def launch(self) -> None:
        rom = self.roms[self.selected]
        try:
            subprocess.Popen(
                ["/usr/bin/darkcard-snes", str(rom)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            self.status = f"launching {rom.name[:22]}"
        except OSError as exc:
            self.status = f"launch FAIL {str(exc)[:30]}"

    def on_key(self, key):
        if key in ("esc", "bs"):
            return False
        if key == "tab":
            self.refresh()
            return True
        if not self.roms:
            return True
        idx = menu_index(key, len(self.roms), self.selected)
        if idx is not None:
            self.selected = idx
        if key == "ok":
            self.launch()
            return False
        return True


TOOLS = {
    "wifi": WifiRecon,
    "bluetooth": BluetoothRecon,
    "ir": IRToolkit,
    "io": GPIOTools,
    "field": FieldUtilities,
    "media": CameraMic,
    "snes": SnesEmulator,
    "packet": PacketRain,
}
