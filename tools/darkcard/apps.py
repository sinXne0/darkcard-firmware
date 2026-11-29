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
from pathlib import Path

from PIL import Image

from ui import (
    BAR, CYAN, DIM, GREEN, H, PANEL, PANEL_HI, RED, STOCK_BLUE,
    STOCK_BORDER, STOCK_CARD, STOCK_GREEN, STOCK_MUTED, STOCK_TEXT,
    STOCK_YELLOW, WHITE, W, App, base_frame, default_fb, font, grid_index,
    menu_index, run, text_block,
)

HOME = Path(os.environ.get("HOME", "/home/kali"))
BSSID_RE = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")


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


def preferred_wifi_adapter() -> str:
    """Prefer the Alfa/USB adapter; never take over the connected wlan0."""
    names = wifi_adapters()
    for name in names:
        if name.startswith("wlan") and name != "wlan0":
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
    """Treat any non-built-in radio as the selectable USB/Alfa adapter."""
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


def command_error(result: str) -> bool:
    """Recognise command failures even when stderr has no ``error:`` prefix."""
    text = result.strip()
    if not text:
        return False
    low = text.lower()
    if text.startswith("error:"):
        return True
    return any(marker in low for marker in (
        "command failed", "does not exist", "no such device", "not found",
        "permission denied", "operation not permitted", "not supported",
        "invalid argument", "device or resource busy", "is busy",
    ))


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
            return f"MODE FAIL {result[:24]}"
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
    return result if command_error(result) else ""


def ensure_monitor(iface: str, channel: str = "") -> tuple[str, bool, bool, str]:
    """Get a tuned monitor interface for capture without requiring an Alfa card.

    Returns ``(iface, created_vif, changed_mode, error)``. A temporary virtual
    monitor interface leaves the connected wlan0 alone; changing the interface
    itself is only a fallback for drivers that cannot add or tune a VIF.
    """
    if wifi_info(iface)["mode"] == "monitor":
        error = tune_monitor_channel(iface, channel)
        return (iface, False, False, "") if not error else ("", False, False, error)
    phy = wifi_phy(iface)
    if not phy:
        return "", False, False, "NO WI-FI PHY"
    run(["iw", "dev", MONITOR_IFACE, "del"], timeout=5)
    result = run(["iw", "phy", phy, "interface", "add", MONITOR_IFACE,
                  "type", "monitor"], timeout=8)
    if not command_error(result):
        result = run(["ip", "link", "set", MONITOR_IFACE, "up"], timeout=5)
        if not command_error(result):
            result = tune_monitor_channel(MONITOR_IFACE, channel)
        if not command_error(result):
            return MONITOR_IFACE, True, False, ""
        run(["iw", "dev", MONITOR_IFACE, "del"], timeout=5)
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
        run(["timeout", str(seconds), "airodump-ng", "--write", str(prefix),
             "--output-format", "csv", iface], timeout=seconds + 8)
        rows = parse_scan_csv(Path(str(prefix) + "-01.csv"))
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


def _eapol_markers(path: Path, limit: int = 2) -> int:
    """Count EAPOL ethertype markers in a capture without loading it all.

    airodump-ng does not always write a readable ``WPA handshake`` line to its
    log. The pcap still contains the EAPOL frames, so use them as evidence too.
    """
    marker = b"\x88\x8e"
    count = 0
    tail = b""
    try:
        with path.open("rb") as fh:
            while count < limit:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                data = tail + chunk
                count += data.count(marker)
                tail = data[-1:]
    except OSError:
        pass
    return count


def handshake_seen(log: Path) -> bool:
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    if "WPA handshake" in text or "WPA HALF" in text:
        return True
    if not log.suffix:
        return False
    prefix = log.with_suffix("")
    for pcap in (prefix.with_suffix(".cap"), prefix.with_suffix(".pcap"),
                 Path(str(prefix) + "-01.cap"), Path(str(prefix) + "-01.pcap")):
        if pcap.is_file() and _eapol_markers(pcap) >= 2:
            return True
    return False


def deauth_command(bssid: str, iface: str, count: int = 5) -> list[str]:
    """Short, targeted deauth burst; never a continuous flood."""
    return ["aireplay-ng", "--deauth", str(count), "-a", bssid, iface]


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
        except Exception:
            pass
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
            label = "DEAUTH SENT + LISTEN" if during_capture else "DEAUTH SENT"
            self.status = (label if not command_error(result)
                           else "DEAUTH FAIL")
        finally:
            if created or changed:
                release_monitor(iface, created, changed)

    def tick(self) -> None:
        if self.pmkid_job and not self._pmkid_running():
            self.pmkid_job = ""
            self._release_capture_interface()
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
            captured = handshake_seen(self.log)
            self.status = "HS CAPTURED" if captured else "NO HANDSHAKE"
            if exit_code not in (None, 0) and not captured:
                self.status = f"CAPTURE EXIT {exit_code}"
                try:
                    detail = self.log.read_text(
                        encoding="utf-8", errors="replace").strip().splitlines()
                except OSError:
                    detail = []
                self.message(["CAPTURE FAILED", f"exit {exit_code}",
                              (detail[-1] if detail else "see tools.log")[:38]],
                             seconds=5)
            try:
                import wifi_extras
                quality = wifi_extras.handshake_quality(self.log)
                eapol = int(quality.get("eapol_count") or 0)
                snr = quality.get("snr")
                if eapol:
                    self.status += f" EAPOL {eapol}"
                    if snr is not None:
                        self.status += f"/SNR {snr}"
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
                         f"{'HS' if handshake_seen(Path(str(p.with_suffix('')) + '.log')) else '--'}"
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
                self.status = ("HS CAPTURED" if handshake_seen(self.log)
                               else "CAPTURE STOPPED")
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

        def field(name: str) -> str:
            for line in eth.splitlines():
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
            (addr or "no address")[:42],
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
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None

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
        self.hosts = parse_nmap_hosts(run(["nmap", "-sn", net], timeout=60))
        self.host_sel = 0
        self.target = self.hosts[0] if self.hosts else None
        self.view = "hosts"
        self.status = f"{len(self.hosts)} hosts on {net}"
        self.sound.play("done" if self.hosts else "error")

    def port_scan(self) -> None:
        if not self.target:
            self.status = "discover hosts first"
            return
        ip = self.target["ip"]
        self.sound.play("scan")
        out = run(["nmap", "-sS", "--top-ports", "100", "-T4", ip], timeout=90)
        self.result_lines = [line.strip()[:42] for line in out.splitlines()
                             if line.strip()][:7] or ["no ports reported"]
        self.view = "result"
        self.status = f"scanned {ip}"
        self.sound.play("done")

    def tcp_test(self) -> None:
        if not self.target:
            self.status = "discover hosts first"
            return
        ip = self.target["ip"]
        ping = run(["ping", "-c", "3", ip], timeout=10)
        match = re.search(r"(\d+)% packet loss", ping)
        # Keep the useful number: a raw ping summary gets truncated on the
        # 320px LCD before the loss percentage is visible.
        loss = f"PACKET LOSS {match.group(1)}%" if match else "ping unavailable"
        self.sound.play("scan")
        scan = run(["nmap", "-Pn", "--open", "-p", "22,80,443", ip], timeout=30)
        ports = [line.strip()[:42] for line in scan.splitlines()
                 if "/tcp" in line and "open" in line]
        self.result_lines = [loss[:42]] + (ports[:3] or ["no common ports open"])
        self.view = "result"
        self.status = f"tested {ip}"
        self.sound.play("done")

    def renew_dhcp(self) -> None:
        down = run(["ifdown", self.iface], timeout=20)
        up = run(["ifup", self.iface], timeout=25)
        self.status = (f"DHCP {up[:30]}" if not up.startswith("error:")
                       else up[:38])
        if down.startswith("error:"):
            self.status = f"DOWN {down[7:30]}"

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
            self._stop_proc()
            self.status = f"CAP {self.capture.name}" if self.capture else "stopped"
            self.view = "menu"
            self.sound.play("done")

    def on_key(self, key: str) -> bool:
        if key in ("esc", "bs", "z", "h") and self.view != "menu":
            if self.view == "sniff":
                self._stop_proc()
                self.status = "SNIFF STOPPED"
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

    def __init__(self, screen=None, keys=None, sound=None):
        super().__init__(screen, keys, sound)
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
                try:
                    self.note.write_text(self.buffer, encoding="utf-8")
                except OSError:
                    self.status_note = "NOTE SAVE FAILED"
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
