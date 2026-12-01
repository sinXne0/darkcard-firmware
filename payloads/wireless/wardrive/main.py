#!/usr/bin/env python3
"""Wardrive payload for the Cardputer Zero.

Captures 802.11 beacon/probe traffic with airodump-ng in monitor mode, samples
the LoRa+GNSS cap through gpsd, writes WiGLE WiFi 1.6 CSV, and uploads to both
WiGLE and WDGoWars. Uses only stdlib + on-device Kali tools so it stays inside
the payload safety rules (no subprocess/pty/ctypes imports).
"""

import base64
import csv
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

TITLE = "Wardrive"
VERSION = "1.9.0"

# A process may be restarted quickly during one drive. A counter keeps capture
# and CSV paths unique even when two actions land in the same second.
_COUNTER = 0
_STARTING = False

# Data-quality thresholds. A fix is only attached to an observation when its
# reported accuracy is good enough to be useful on a map; a weak or ancient fix
# would quietly corrupt an otherwise clean drive.
GPS_MAX_ACC = 200.0
GPS_FRESH_SECONDS = 20.0
BLE_MIN_INTERVAL = 18.0

# Hot-path caching. The UI redraws roughly seven times a second; probing `iw`,
# reading the config and globbing the evidence dir on every frame wasted CPU
# and battery. Cached probes use short TTLs and are invalidated on writes.
CACHE_TTL = {"interfaces": 5.0, "config": 2.0, "files": 1.0}
_CACHE: dict[str, tuple] = {}
_CSV_CACHE: dict[str, tuple] = {}

# Capture-health counters and a short RSSI trace for the native dashboard.
HEALTH: dict[str, float] = {
    "ticks": 0.0, "rows": 0.0, "parsed": 0.0, "parse_ms": 0.0,
    "gps_fixes": 0.0, "ble_scans": 0.0, "writes": 0.0, "last_capture": 0.0,
}
RSSI_HISTORY: list[int] = []


def data_root() -> Path:
    """Match the tools/web data root so tokens saved in the browser are seen."""
    base = os.environ.get("DARKCARD_DATA")
    return (Path(base).expanduser() if base else
            Path.home() / ".local/share/darkcard")


DATA = data_root() / "wardrive"
FILES = DATA / "files"
CONFIG = DATA / "config.json"
LOG = DATA / "airodump.log"
PID = DATA / "airodump.pid"
STATE = DATA / "state.json"
STATUS_FILE = DATA / "status.json"
BLE_LOG = DATA / "ble.log"
BLE_PID = DATA / "ble.pid"

WIGLE_URL = "https://api.wigle.net/api/v2/file/upload"
WDG_URL = "https://wdgwars.pl/api/upload-csv"
WDG_JSON_URL = "https://wdgwars.pl/api/upload"
# WDGWars processes CSV uploads synchronously behind Cloudflare's 120s timeout.
# Small chunks keep a long wardrive from returning 524 after the rows were
# already accepted; the server dedupes repeated chunks safely.
WDG_CHUNK_ROWS = 5000
HEADER = [
    "MAC", "SSID", "AuthMode", "FirstSeen", "Channel", "Frequency", "RSSI",
    "CurrentLatitude", "CurrentLongitude", "AltitudeMeters", "AccuracyMeters",
    "RCOIs", "MfgrId", "Type",
]

# Runtime-only state; nothing here is written at import time.
LIVE = {
    "iface": "", "prefix": "", "csv": "", "running": False,
    "adapter_test": "", "pid": 0, "note": "", "last_upload": "",
    "source": "", "orig_mode": "", "ble": False, "ble_note": "",
    "last_scan": 0.0, "restarts": 0,
}
SEEN: dict[str, dict] = {}
STATIONS: dict[str, dict] = {}
BLE_SEEN: dict[str, dict] = {}
BLE_LAST: dict[str, float] = {"devices": 0, "seen": 0.0, "scan": 0.0}
# Background scan jobs so a slow `bluetoothctl` or `iw` scan never freezes the
# dashboard. Each slot holds a daemon thread plus the result it produced; the
# main loop starts a job and drains its finished result on a later tick.
_BLE_JOB: dict[str, object] = {"thread": None, "result": None, "running": False}
_SCAN_JOB: dict[str, object] = {"thread": None, "result": None, "running": False}
_GPS_JOB: dict[str, object] = {"thread": None, "result": None, "running": False}
GPS_LAST: dict[str, float] = {
    "lat": 0.0, "lon": 0.0, "alt": 0.0, "acc": 0.0,
    "mode": 0, "sats": 0, "seen": 0.0, "daemon": 1,
}
# The LoRa+GNSS cap is powered from the Cardputer's ExtPort 5V rail. gpsd opens
# /dev/ttyS0 but does not raise that rail, so without this write there is no
# NMEA at all unless another cap app happened to leave the rail enabled.
CAP_POWER = Path("/sys/class/leds/ext_5v_out/brightness")
_CAP_POWERED = False
HARDWARE = {"mode": "", "state": "", "driver": ""}
CAPTURE_CFG = {
    "band": "abg", "dwell": 5, "channels": "", "auto_restart": True,
}
MENU = [
    "START/STOP", "ADAPTER", "BLE SCAN", "CAPTURE SET",
    "TEST RADIO", "GPS STATUS", "WIGLE", "WDG",
    "UPLOAD BOTH", "IMPORT DATA", "API KEYS", "SAVE TO CASE",
]


# -- persistence -----------------------------------------------------------

def ensure_dirs() -> None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        FILES.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def load_config() -> dict:
    # Key the cache on the file's identity, not only on a timer: a token saved
    # in the browser is visible to the next payload tick immediately, and an
    # unchanged config is never re-read during the seven-per-second redraw.
    marker = _config_marker()
    entry = _CACHE.get("config")
    if entry is not None and entry[1] == marker:
        return dict(entry[2])
    try:
        value = json.loads(CONFIG.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            value = {}
    except (OSError, ValueError):
        value = {}
    # Hand-edited or older configs can hold numbers/lists; keep the UI and
    # upload paths from crashing on values that should be strings.
    for key in ("wigle_api_name", "wigle_api_token", "wigle_token",
                "wdgwars_key", "wigle", "wdg_key", "wdg",
                "wardrive_band", "wardrive_dwell", "wardrive_hop",
                "wardrive_channels"):
        if value.get(key) is not None:
            value[key] = str(value[key])
    _CACHE["config"] = (time.monotonic(), marker, value)
    return dict(value)


def capture_config() -> dict:
    """Validate operator-selectable capture settings from the saved config."""
    cfg = load_config()
    band = str(cfg.get("wardrive_band") or "abg").strip().lower()
    if band not in ("abg", "bg", "a", "2g", "5g", "6g"):
        band = "abg"
    dwell = as_int(cfg.get("wardrive_dwell") or 5)
    if not 2 <= dwell <= 30:
        dwell = 5
    # Hop interval for monitor-mode capture, in milliseconds. Slower hopping
    # spends longer on each channel (catching weak or rare beacons); faster
    # hopping covers every channel sooner while moving. Clamp to the useful
    # range instead of discarding an operator's value.
    hop = max(100, min(5000, as_int(cfg.get("wardrive_hop") or 500)))
    channels: list[int] = []
    for part in re.split(r"[\s,]+", str(cfg.get("wardrive_channels") or "")):
        if not part:
            continue
        try:
            channel = int(part)
        except ValueError:
            continue
        if 1 <= channel <= 233 and channel not in channels:
            channels.append(channel)
    auto = cfg.get("wardrive_auto_restart")
    if isinstance(auto, str):
        auto = auto.strip().lower() not in ("0", "no", "off", "false")
    CAPTURE_CFG.update({
        "band": band, "dwell": dwell, "hop": hop,
        "channels": ",".join(str(ch) for ch in channels[:48]),
        "auto_restart": True if auto is None else bool(auto),
    })
    return dict(CAPTURE_CFG)


def save_config(cfg: dict) -> None:
    """Persist keys atomically; a read-only data dir must not crash UI.

    mkstemp creates the file 0600 before any token is written, and the rename
    means a corrupt or interrupted write can never truncate a good config.
    """
    try:
        ensure_dirs()
        fd, name = tempfile.mkstemp(prefix="config.", suffix=".tmp",
                                    dir=str(DATA))
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(cfg, handle, indent=2)
                handle.write("\n")
            os.replace(tmp, CONFIG)
            cache_clear("config")
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    except (OSError, ValueError):
        pass


def load_state() -> dict:
    try:
        value = json.loads(STATE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state() -> None:
    try:
        ensure_dirs()
        STATE.write_text(json.dumps(LIVE, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


# -- helpers ---------------------------------------------------------------

def quote(value: str | Path) -> str:
    text = str(value)
    return "'" + text.replace("'", "'\\''") + "'"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S")


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ")


def unique_stamp() -> str:
    global _COUNTER
    _COUNTER += 1
    return f"{stamp()}-{_COUNTER:03d}"


def as_int(value) -> int:
    """gpsd and config files can hold odd values; never let them crash a tick."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def as_float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# -- caching ----------------------------------------------------------------

def cached(key: str, producer, ttl: float | None = None):
    """Return a short-lived cached value, refreshing it when the TTL expires."""
    now = time.monotonic()
    entry = _CACHE.get(key)
    if entry is not None and now - entry[0] <= (
            CACHE_TTL.get(key, 1.0) if ttl is None else ttl):
        return entry[1]
    value = producer()
    _CACHE[key] = (now, value)
    return value


def cache_clear(*keys: str) -> None:
    """Invalidate one key, or the whole cache when called without keys."""
    if keys:
        for key in keys:
            _CACHE.pop(key, None)
    else:
        _CACHE.clear()


def _config_marker() -> tuple:
    try:
        info = CONFIG.stat()
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return (0, 0)


def local_to_utc(value: str) -> str:
    """Convert airodump's local timestamps to WiGLE's UTC FirstSeen."""
    text = str(value or "").strip()
    if not text:
        return utc_now()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.datetime.strptime(text, fmt)
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            return parsed.astimezone(datetime.timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return text


def row_key(row: dict) -> str:
    kind = str(row.get("type") or "WIFI").upper()
    return f"{kind}:{str(row.get('bssid') or '').lower()}"


def command_ok(command: str) -> bool:
    """Return True when a shell command exits zero, hiding its output."""
    return os.system(command + " >/dev/null 2>&1") == 0


def command_exists(name: str) -> bool:
    return command_ok(f"command -v {quote(name)}")


def read_pid(path: Path | None = None) -> int:
    try:
        return int((path or PID).read_text().strip())
    except (OSError, ValueError):
        return 0


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    # airodump-ng runs via sudo, so a plain kill -0 from the kali user can get
    # EPERM and look like a dead scanner. /proc is authoritative even when
    # sudoers only permits the airodump command itself.
    if command_ok(f"sudo -n kill -0 {pid}"):
        return True
    if command_ok(f"kill -0 {pid}"):
        return True
    try:
        return Path(f"/proc/{pid}").is_dir()
    except OSError:
        return False


def scanner_running(prefix: str) -> bool:
    """The sudo wrapper can die before its root airodump child.

    Checking the capture prefix as well as the recorded PID keeps a live scan
    from being declared dead just because sudo exited first.
    """
    if not prefix:
        return False
    return command_ok(f"pgrep -f " + quote("airodump-ng.*" + prefix))


def mac_ok(value: str) -> bool:
    parts = value.lower().split(":")
    digits = "0123456789abcdef"
    return (len(parts) == 6 and
            all(len(p) == 2 and all(c in digits for c in p) for p in parts))


def frequency(channel: str, band: str = "") -> str:
    ch = as_int(channel)
    if band == "6g" and 1 <= ch <= 233:
        return str(5955 + (ch - 1) * 5)
    if 1 <= ch <= 13:
        return str(2412 + (ch - 1) * 5)
    if ch == 14:
        return "2484"
    if 36 <= ch <= 165:
        return str(5000 + ch * 5)
    if 169 <= ch <= 233:
        return str(5950 + ch * 5)
    # Channels 15-35 are not valid Wi-Fi channels; do not fabricate a band.
    return ""


def channel_from_frequency(mhz: str) -> str:
    value = as_int(mhz)
    if 2412 <= value <= 2472:
        return str((value - 2412) // 5 + 1)
    if value == 2484:
        return "14"
    if 5000 <= value <= 5895:
        return str((value - 5000) // 5)
    if 5955 <= value <= 7115:
        return str((value - 5955) // 5 + 1)
    return ""


def capabilities(privacy: str, auth: str) -> str:
    bits = []
    p = privacy.strip().lower()
    a = auth.strip().lower()
    if "wpa2" in a or "wpa2" in p:
        bits.append("WPA2-CCMP")
    elif "wpa" in a or "wpa" in p:
        bits.append("WPA-TKIP")
    elif "wep" in a or "wep" in p:
        bits.append("WEP")
    else:
        bits.append("OPN")
    if "wps" in p or "wps" in a:
        bits.append("WPS")
    bits.append("ESS")
    return "[" + "][".join(bits) + "]"


# Only manufacturers actually seen in LE advertising data are reported. WiGLE
# expects the 16-bit Company Identifier, not a guessed human-readable name.
OUI_MFGR = {
    "004c": "004C",  # Apple
    "0059": "0059",  # Nordic Semiconductor
    "00e0": "00E0",  # Google
    "0006": "0006",  # Microsoft
    "001a": "001A",  # Texas Instruments
    "000f": "000F",  # Samsung
}


def mfgr_id(mac: str, hint: str = "") -> str:
    """Return a WiGLE MfgrId when advertising data exposes a company ID."""
    match = re.search(r"0x([0-9a-fA-F]{4})", str(hint or ""))
    if match:
        return match.group(1).upper()
    return OUI_MFGR.get(str(mac or "").replace(":", "").lower()[:6], "")


def _interfaces_probe() -> list[str]:
    output = os.popen("iw dev 2>/dev/null").read()
    found = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Interface "):
            parts = line.split()
            if len(parts) > 1:
                found.append(parts[1])
    return found or ["wlan0"]


def interfaces() -> list[str]:
    return cached("interfaces", _interfaces_probe)


def default_adapter() -> str:
    names = interfaces()
    for name in names:
        if name.startswith("wlan") and name != "wlan0":
            return name
    return names[0]


def set_monitor(iface: str, enabled: bool) -> bool:
    """Force a known interface mode and verify it before returning.

    The interface is always brought back up, even when `iw` rejects the mode
    change. The built-in BCM43439 cannot do monitor mode; a failed attempt must
    leave it usable for managed scans and NetworkManager.
    """
    wanted = "monitor" if enabled else "managed"
    key = "adapter:" + iface
    cache_clear(key)
    if adapter_info(iface).get("mode", "") == wanted:
        return True
    name = quote(iface)
    change = (f"sudo -n iw dev {name} set monitor none" if enabled else
              f"sudo -n iw dev {name} set type managed")
    ok = command_ok(
        f"sudo -n ip link set {name} down; {change}; rc=$?; "
        f"sudo -n ip link set {name} up; exit $rc"
    )
    if not ok:
        return False
    cache_clear(key)
    return adapter_info(iface).get("mode", "") == wanted


def _adapter_probe(iface: str) -> dict:
    """Read the kernel's view of one Wi-Fi adapter without touching it."""
    info = {"mode": "", "state": "", "driver": ""}
    output = os.popen(f"iw dev {quote(iface)} info 2>/dev/null").read()
    for line in output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == "type":
            info["mode"] = parts[1]
    link = os.popen(
        f"ip -br link show dev {quote(iface)} 2>/dev/null").read().split()
    if len(link) > 1:
        info["state"] = link[1]
    driver_path = Path(f"/sys/class/net/{iface}/device/driver")
    try:
        if driver_path.exists():
            info["driver"] = driver_path.resolve().name
    except OSError:
        pass
    return info


def adapter_info(iface: str) -> dict:
    return cached("adapter:" + iface, lambda: _adapter_probe(iface))


def adapter_label(driver: str) -> str:
    lowered = driver.lower()
    if "88" in lowered or "rtl" in lowered or "alfa" in lowered:
        return "ALFA"
    return "WIFI"


def adapter_tag() -> str:
    """Always-visible adapter indicator in the wardrive footer."""
    result = str(LIVE.get("adapter_test", ""))
    if result.startswith("OK") or " OK " in result:
        return "ALFA:OK" if "ALFA" in result else "WIFI:OK"
    mode = str(HARDWARE.get("mode") or "").upper()
    return f"IF:{mode[:4]}" if mode else "IF:?"


def adapter_probe(iface: str) -> str:
    """Briefly capture beacons to prove monitor mode and the radio work."""
    if LIVE.get("running"):
        return "STOP SCAN FIRST"
    if iface not in interfaces():
        LIVE["adapter_test"] = "MISSING"
        save_state()
        return f"NO IFACE {iface}"
    if not command_exists("airodump-ng"):
        LIVE["adapter_test"] = "NO TOOL"
        save_state()
        return "NO AIRODUMP"
    info = adapter_info(iface)
    original = info.get("mode") or "managed"
    changed = original != "monitor"
    if changed and not set_monitor(iface, True):
        LIVE["adapter_test"] = "MON FAIL"
        save_state()
        return f"MONITOR FAIL {iface}"
    info = adapter_info(iface)
    HARDWARE.update(info)
    ensure_dirs()
    prefix = str(DATA / f"probe-{unique_stamp()}")
    command_ok(
        f"timeout 8 sudo -n airodump-ng --write {quote(prefix)} "
        f"--output-format csv --band abg {quote(iface)} "
        f"> {quote(LOG)} 2>&1"
    )
    count = len(capture_rows(prefix))
    if changed:
        set_monitor(iface, original != "monitor")
        HARDWARE.update(adapter_info(iface))
    label = adapter_label(str(info.get("driver", "")))
    if count:
        result = f"{label} OK {iface} {count} AP"
        LIVE["adapter_test"] = result
    else:
        result = f"NO BEACONS {iface}"
        LIVE["adapter_test"] = "NO DATA"
    save_state()
    return result


# -- Bluetooth LE -----------------------------------------------------------

MAC_RE = r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"


def ble_ready() -> bool:
    if not command_exists("bluetoothctl"):
        return False
    return "hci" in os.popen("bluetoothctl list 2>/dev/null").read().lower()


def ble_power_on() -> bool:
    return command_ok("sudo -n bluetoothctl power on") or command_ok(
        "bluetoothctl power on")


def ble_scan_once(seconds: int = 8) -> list[dict]:
    """Parse one bounded `bluetoothctl scan le` run into WiGLE BLE rows.

    Unnamed advertisements are kept too: a device without a friendly name is
    still a real observation, and its RSSI and company ID remain useful. Older
    code silently dropped every device that had no name line.
    """
    if not ble_ready() or not ble_power_on():
        return []
    ensure_dirs()
    output = os.popen(
        f"timeout {max(2, int(seconds))} bluetoothctl scan le 2>&1").read()
    devices: dict[str, dict] = {}
    last_mac = ""
    for line in output.splitlines():
        lowered = line.lower()
        found = re.search(MAC_RE, line)
        if found:
            last_mac = found.group(0).lower()
            devices.setdefault(last_mac, {"name": "", "rssi": "", "hint": ""})
        # BlueZ prints company identification on a continuation line with no
        # MAC. Attach it to the device that was just reported so MfgrId is
        # populated in the WiGLE CSV instead of silently lost.
        if "manufacturer" in lowered:
            if last_mac:
                devices[last_mac]["hint"] = line.strip()
            continue
        if not found or "device" not in lowered:
            continue
        entry = devices[last_mac]
        # Split on the MAC exactly as printed: BlueZ uppercases it, while the
        # dictionary key is lowercased for WiGLE output.
        tail = line.split(found.group(0), 1)[-1].strip()
        rssi = re.search(r"rssi:\s*(-?\d+)", lowered)
        if rssi:
            entry["rssi"] = rssi.group(1)
            continue
        name = re.match(r"^name:\s*(.+)$", tail, re.IGNORECASE)
        if name:
            entry["name"] = name.group(1).strip()[:32]
            continue
        if tail and not entry["name"]:
            tail = re.sub(r"^\[le\]\s*", "", tail, flags=re.IGNORECASE)
            if tail:
                entry["name"] = tail.strip("[]")[:32]
    rows: list[dict] = []
    for mac in sorted(devices):
        info = devices[mac]
        rows.append({
            "type": "BLE", "bssid": mac, "ssid": info["name"],
            "auth": "[LE]", "first": utc_now(), "channel": "0",
            "freq": "7936", "power": info["rssi"], "hint": info["hint"],
        })
    HEALTH["ble_scans"] += 1
    return rows


def _start_job(job: dict, target) -> bool:
    """Launch `target` on a daemon thread if no job is already running."""
    if job["running"]:
        return False
    job["result"] = None
    job["running"] = True

    def worker() -> None:
        try:
            job["result"] = target()
        finally:
            job["running"] = False

    job["thread"] = threading.Thread(
        target=worker, name="darkcard-wardrive-scan", daemon=True)
    job["thread"].start()
    return True


def _drain_job(job: dict):
    """Return a finished job's result once, or None while still running."""
    result = job["result"]
    if result is not None:
        job["result"] = None
        return result
    return None


def start_ble_scan() -> bool:
    """Begin a background LE scan; the dashboard stays responsive."""
    return _start_job(_BLE_JOB, ble_scan_once)


def drain_ble_scan() -> list[dict] | None:
    return _drain_job(_BLE_JOB)


def start_managed_scan(iface: str, cfg: dict) -> bool:
    """Begin a background passive scan for radios without monitor mode."""
    return _start_job(_SCAN_JOB, lambda: managed_scan_once(iface, cfg))


def drain_managed_scan() -> list[dict] | None:
    return _drain_job(_SCAN_JOB)


def start_gps_poll() -> bool:
    """Begin a background gpsd sample; ``poll_gps`` writes GPS_LAST itself."""
    return _start_job(_GPS_JOB, poll_gps)


def drain_gps_poll() -> None:
    _drain_job(_GPS_JOB)


def ble_probe() -> str:
    """Explicit BLE self-test; never blocks the menu longer than ten seconds."""
    if not command_exists("bluetoothctl"):
        BLE_LAST["seen"] = 0.0
        return "NO BLUETOOTHCTL"
    if not ble_ready():
        BLE_LAST["seen"] = 0.0
        return "NO HCI DEVICE"
    rows = ble_scan_once(10)
    BLE_LAST["devices"] = len(rows)
    BLE_LAST["seen"] = time.monotonic() if rows else 0.0
    return f"BLE OK {len(rows)} DEV" if rows else "BLE NO DEVICES"


def ble_indicator() -> str:
    if not LIVE.get("ble"):
        return "BLE:OFF"
    if BLE_LAST.get("seen", 0) and time.monotonic() - float(
            BLE_LAST["seen"]) <= 45:
        return f"BLE:{int(BLE_LAST.get('devices', 0)):03d}"
    return "BLE:--"


def refresh_hardware() -> dict | None:
    """Update adapter state and return the last good fix for tagging.

    The gpsd sample itself runs in the background (``start_gps_poll``), so this
    never blocks on a slow ``gpspipe`` read; it returns the valid fix that
    ``poll_gps`` has already written into ``GPS_LAST``.
    """
    HARDWARE.update(adapter_info(LIVE.get("iface") or default_adapter()))
    return GPS_LAST if gps_usable() else None


# -- GPS -------------------------------------------------------------------

def power_gps_cap(enable: bool = True) -> bool:
    """Switch the LoRa+GNSS cap rail on or off.

    The udev rule gives the `gpio` group write access to the LED-class sysfs
    node, so the unprivileged payload can do this directly. A miss must never
    break the UI; GPS STATUS reports the rail state for diagnosis. Leaving the
    rail up after exit drains the battery, so run() always powers it down.
    """
    global _CAP_POWERED
    if _CAP_POWERED == bool(enable):
        return True
    try:
        CAP_POWER.write_text("1\n" if enable else "0\n", encoding="ascii")
        _CAP_POWERED = bool(enable)
        return True
    except OSError:
        return False


def gps_cap_powered() -> bool | None:
    """Return the cap rail state, or None when the sysfs node is unavailable."""
    try:
        return CAP_POWER.read_text(encoding="ascii").strip() == "1"
    except OSError:
        return None


def poll_gps() -> dict | None:
    """Read gpsd reports so the indicator works even before a position fix."""
    power_gps_cap()
    # Socket-activated gpsd needs time to open ttyS0 and recognise NMEA, but a
    # seven-second read froze the whole payload on every refresh. A short
    # sample is enough because gpsd keeps the last known report; SKY reports
    # still show satellites while a 2D/3D fix is being acquired.
    output = os.popen("timeout 2 gpspipe -w -n 12 -x 1 2>&1").read()
    fix = None
    saw_report = False
    saw_error = False
    for line in output.splitlines():
        if not line.startswith("{"):
            lowered = line.lower()
            # gpspipe reports a dead daemon in several ways depending on the
            # socket state. All of them must drive the GPS:OFF indicator.
            if any(word in lowered for word in (
                    "gpsd", "refused", "connect failed", "not connected",
                    "no such file", "timed out")):
                saw_error = True
            continue
        try:
            report = json.loads(line)
        except ValueError:
            continue
        kind = report.get("class")
        if kind == "SKY":
            sats = report.get("satellites")
            if isinstance(sats, list):
                used = sum(1 for sat in sats
                           if isinstance(sat, dict) and sat.get("used"))
                if used:
                    GPS_LAST["sats"] = used
                    saw_report = True
        if kind != "TPV":
            continue
        saw_report = True
        mode = as_int(report.get("mode"))
        GPS_LAST["mode"] = mode
        lat, lon = report.get("lat"), report.get("lon")
        if mode >= 2 and lat is not None and lon is not None:
            try:
                lat, lon = float(lat), float(lon)
            except (TypeError, ValueError):
                continue
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            # (0, 0) is the gpsd "unknown position" sentinel, not a fix in the
            # Atlantic. Tagging drives with it used to create a clean-looking
            # but completely false cluster on the map.
            if lat == 0.0 and lon == 0.0:
                continue
            try:
                epx = float(report.get("epx") or 0.0)
                epy = float(report.get("epy") or 0.0)
                alt = float(report.get("alt") or 0.0)
            except (TypeError, ValueError):
                epx, epy, alt = 0.0, 0.0, 0.0
            accuracy = max(epx, epy)
            fix = {
                "lat": lat, "lon": lon,
                "alt": alt if -1000 <= alt <= 20000 else 0.0,
                "acc": accuracy if 0 <= accuracy <= 1000 else 0.0,
            }
    now = time.monotonic()
    GPS_LAST["daemon"] = 0.0 if saw_error else 1.0
    if fix:
        GPS_LAST.update(fix)
        GPS_LAST["seen"] = now
        HEALTH["gps_fixes"] += 1
        return fix
    if saw_report:
        GPS_LAST["seen"] = now
    return None


def gps_fresh() -> bool:
    # A freshly booted device has a monotonic clock near zero. Without the
    # explicit "never seen" guard, the first 20s would look like a live fix.
    seen = float(GPS_LAST.get("seen", 0.0))
    return seen > 0 and time.monotonic() - seen <= GPS_FRESH_SECONDS


def gps_usable() -> bool:
    """True only for a fresh fix accurate enough to tag an observation."""
    if not gps_fresh() or as_int(GPS_LAST.get("mode")) < 2:
        return False
    accuracy = as_float(GPS_LAST.get("acc"))
    if accuracy > GPS_MAX_ACC:
        return False
    try:
        lat, lon = float(GPS_LAST["lat"]), float(GPS_LAST["lon"])
    except (KeyError, TypeError, ValueError):
        return False
    return bool(lat or lon) and -90 <= lat <= 90 and -180 <= lon <= 180


def gps_interval() -> int:
    """Poll gpsd often while acquiring, then back off to save the UI thread."""
    return 3 if not gps_usable() else 12


def gps_indicator() -> str:
    """Short status tag for the always-visible wardrive footer."""
    if not gps_fresh():
        return "GPS:OFF" if not GPS_LAST.get("daemon", 1) else "GPS:--"
    mode = as_int(GPS_LAST.get("mode"))
    sats = as_int(GPS_LAST.get("sats"))
    if mode >= 2:
        return f"GPS:{mode}D/{sats}"
    if sats:
        return f"GPS:SAT{sats}"
    if mode == 1:
        return "GPS:RX"
    return "GPS:--"


def gps_label() -> str:
    if gps_fresh() and as_int(GPS_LAST.get("mode")) >= 2:
        try:
            return f"{float(GPS_LAST['lat']):.4f},{float(GPS_LAST['lon']):.4f}"
        except (KeyError, TypeError, ValueError):
            return "NO FIX"
    return "NO FIX"


# -- capture ---------------------------------------------------------------

def is_cloaked(ssid: str) -> bool:
    """airodump writes hidden networks as `<length:N>` (or an empty SSID)."""
    text = str(ssid or "").strip()
    return not text or text.startswith("<length:")


def capture_files(prefix: str) -> list[Path]:
    base = Path(prefix)
    if not base.name:
        return []
    # airodump rotates to -02.csv, -03.csv ... when a capture restarts. There
    # is deliberately no silent size/row cutoff: a long drive must not lose the
    # tail of a capture.
    return sorted(base.parent.glob(base.name + "-*.csv"))


def parse_capture_file(path: Path) -> tuple[list[dict], list[dict]]:
    """Parse one airodump CSV once per (size, mtime), not once per UI tick.

    Rotated files stop changing during a drive, so the expensive full parse is
    done once; only the active file is re-read when airodump rewrites it.
    """
    try:
        info = path.stat()
        marker = (info.st_size, info.st_mtime_ns)
    except OSError:
        return [], []
    hit = _CSV_CACHE.get(str(path))
    if hit is not None and hit[0] == marker:
        HEALTH["parsed"] += 1
        return hit[1], hit[2]
    started = time.monotonic()
    access: list[dict] = []
    stations: list[dict] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace",
                       newline="") as handle:
            seen_header = False
            for row in csv.reader(handle):
                if not row:
                    continue
                first = row[0].strip().lower()
                if first == "bssid":
                    continue
                if first.startswith("station mac"):
                    seen_header = True
                    continue
                if seen_header:
                    if not mac_ok(first):
                        continue
                    stations.append({
                        "mac": first,
                        "bssid": (row[5].strip().lower()
                                  if len(row) > 5 else ""),
                        "power": (row[3].strip() if len(row) > 3 else ""),
                        "probes": (row[6].strip() if len(row) > 6 else ""),
                        "first": (local_to_utc(row[1])
                                  if len(row) > 1 else utc_now()),
                    })
                    continue
                if len(row) < 14 or not mac_ok(first):
                    continue
                ssid = row[13].strip()
                access.append({
                    "type": "WIFI", "bssid": first, "ssid": ssid,
                    "cloaked": is_cloaked(ssid),
                    "privacy": row[5].strip(), "auth": row[7].strip(),
                    "channel": row[3].strip(), "power": row[8].strip(),
                    "first": local_to_utc(row[1] if len(row) > 1 else ""),
                })
    except OSError:
        return [], []
    HEALTH["parse_ms"] += (time.monotonic() - started) * 1000
    _CSV_CACHE[str(path)] = (marker, access, stations)
    return access, stations


def capture_snapshot(prefix: str | None = None) -> tuple[list[dict], list[dict]]:
    """Read APs and stations in one pass over the rotated capture files."""
    prefix = prefix if prefix is not None else LIVE.get("prefix", "")
    if not prefix:
        return [], []
    paths = capture_files(prefix)
    valid = {str(path) for path in paths}
    for key in list(_CSV_CACHE):
        if key not in valid:
            _CSV_CACHE.pop(key, None)
    access: list[dict] = []
    stations: list[dict] = []
    for path in paths:
        aps, clients = parse_capture_file(path)
        access.extend(aps)
        stations.extend(clients)
    return access, stations


def capture_rows(prefix: str | None = None) -> list[dict]:
    return capture_snapshot(prefix)[0]


def station_rows(prefix: str | None = None) -> list[dict]:
    """Return airodump's station section, including probe-request SSIDs."""
    return capture_snapshot(prefix)[1]


def parse_iw_scan(output: str) -> list[dict]:
    """Convert `iw dev <iface> scan` output into WiGLE-ready observations."""
    rows: list[dict] = []
    current: dict | None = None

    def flush() -> None:
        nonlocal current
        if current and mac_ok(current.get("bssid", "")):
            channel = current.get("channel") or channel_from_frequency(
                current.get("mhz", ""))
            rows.append({
                "type": "WIFI", "bssid": current["bssid"],
                "ssid": current.get("ssid", ""),
                "privacy": current.get("privacy", ""),
                "auth": current.get("auth", ""),
                "channel": channel,
                "power": current.get("power", ""),
                "first": utc_now(),
            })
        current = None

    for line in output.splitlines():
        text = line.strip()
        if text.startswith("BSS "):
            flush()
            match = re.search(MAC_RE, text)
            if match and mac_ok(match.group(0).lower()):
                current = {"bssid": match.group(0).lower()}
            continue
        if current is None:
            continue
        lowered = text.lower()
        if lowered.startswith("freq:"):
            current["mhz"] = re.search(r"\d+", text).group(0) if re.search(
                r"\d+", text) else ""
        elif lowered.startswith("signal:"):
            match = re.search(r"-?\d+(?:\.\d+)?", text)
            current["power"] = str(int(float(match.group(0)))) if match else ""
        elif lowered.startswith("ssid:"):
            current["ssid"] = text.split(":", 1)[1].strip()
        elif "ds parameter set: channel" in lowered:
            current["channel"] = text.rsplit(" ", 1)[-1].strip()
        elif lowered.startswith("rsn:") or lowered.startswith("wpa:"):
            current["auth"] = "WPA2" if lowered.startswith("rsn:") else "WPA"
            current["privacy"] = text.split(":", 1)[1].strip() or current[
                "auth"]
        elif lowered.startswith("capability:") and "privacy" in lowered:
            current.setdefault("privacy", "WEP")
    flush()
    return rows


def parse_nmcli_scan(output: str) -> list[dict]:
    """Convert terse NetworkManager scan lines into WiGLE rows."""
    rows: list[dict] = []
    for line in output.splitlines():
        match = re.match(
            r"^(.*):(" + MAC_RE + r"):([0-9]*):([0-9]*):(.*)$", line)
        if not match or not mac_ok(match.group(2).lower()):
            continue
        ssid, mac, channel, signal, privacy = (
            part.strip() for part in match.groups())
        value = as_int(signal)
        dbm = str(int(round(value * 0.6 - 100))) if 0 < value <= 100 else ""
        auth = "WPA2" if "WPA2" in privacy else "WPA" if "WPA" in privacy else (
            "WEP" if "WEP" in privacy else "")
        rows.append({
            "type": "WIFI", "bssid": mac.lower(), "ssid": ssid,
            "privacy": privacy, "auth": auth, "channel": channel,
            "power": dbm, "first": utc_now(),
        })
    return rows


def managed_scan_once(iface: str, cfg: dict | None = None) -> list[dict]:
    """Passive scan for radios that cannot enter monitor mode.

    Runs against the associated adapter without taking it off NetworkManager.
    One full `iw` scan returns every channel at once, so the driver's scan
    cycle is paid once instead of once per channel. (The old per-channel
    `iw scan freq` loop broke after the first channel that had results, hiding
    every other channel; and brcmfmac ignores the freq hint anyway, so each
    pass was a full scan repeated once per channel.) NetworkManager is the
    fallback because it still scans when a brcmfmac radio is associated.
    """
    name = quote(iface)
    output = os.popen(
        f"timeout 8 sudo -n iw dev {name} scan 2>&1").read()
    rows = parse_iw_scan(output)
    if not rows:
        fallback = os.popen(
            f"timeout 10 nmcli --terse -f SSID,BSSID,CHAN,SIGNAL,SECURITY "
            f"device wifi list ifname {name} --rescan yes 2>&1").read()
        rows = parse_nmcli_scan(fallback)
    return rows


def apply_fix(item: dict, point: dict) -> None:
    """Tag a currently visible observation with the GNSS fix taken with it."""
    if point.get("lat") is None or item.get("lat") not in ("", None):
        return
    item["lat"] = point.get("lat", "")
    item["lon"] = point.get("lon", "")
    item["alt"] = point.get("alt", "")
    item["acc"] = point.get("acc", "")


def confidence(item: dict) -> int:
    """0-100 quality score from repeat sightings, signal and position."""
    score = min(40, 10 * max(1, as_int(item.get("hits") or 1)))
    ssid = str(item.get("ssid") or "").strip()
    if ssid and not is_cloaked(ssid):
        score += 20
    rssi = as_int(item.get("rssi"))
    if rssi >= -50:
        score += 20
    elif rssi >= -70:
        score += 12
    elif rssi >= -85:
        score += 6
    if item.get("lat") not in ("", None) and item.get("lon") not in ("", None):
        score += 10
        accuracy = as_float(item.get("acc"))
        if 0 <= accuracy <= 30:
            score += 10
    return min(100, score)


def collect(fix: dict | None, rows: list[dict] | None = None) -> int:
    point = fix or {}
    observations, clients = capture_snapshot()
    if rows:
        observations.extend(rows)
    now = time.monotonic()
    for row in observations:
        mac = str(row.get("bssid") or "").lower()
        if not mac_ok(mac):
            continue
        kind = str(row.get("type") or "WIFI").upper()
        key = row_key({**row, "bssid": mac})
        power = as_int(row.get("power"))
        ssid = str(row.get("ssid") or "").strip()
        cloaked = (kind == "WIFI" and
                   (bool(row.get("cloaked")) or is_cloaked(ssid)))
        current = SEEN.get(key)
        if current is None:
            current = {
                "type": kind, "mac": mac,
                "ssid": "" if cloaked else ssid,
                "cloaked": cloaked, "hits": 1,
                "caps": (capabilities(str(row.get("privacy") or ""),
                                      str(row.get("auth") or ""))
                         if kind == "WIFI" else "[LE]"),
                "first": row.get("first") or utc_now(),
                "channel": str(row.get("channel") or ""),
                "freq": (str(row.get("freq") or "7936") if kind == "BLE"
                         else frequency(row.get("channel") or "")),
                "rssi": power,
                "lat": "", "lon": "", "alt": "", "acc": "",
                "mfgr": mfgr_id(mac, str(row.get("hint") or ""))
                if kind == "BLE" else "",
                "t": now,
            }
            if point:
                apply_fix(current, point)
            SEEN[key] = current
        else:
            current["hits"] = as_int(current.get("hits")) + 1
            current.setdefault("mac", mac)
            if power > as_int(current.get("rssi")):
                current["rssi"] = power
            # A `<length:N>` placeholder must never replace a name learned in
            # an earlier, better observation of the same BSSID.
            if ssid and not cloaked:
                current["ssid"] = ssid
                current["cloaked"] = False
            if row.get("channel"):
                current["channel"] = str(row["channel"])
                current["freq"] = (frequency(row["channel"])
                                   if kind == "WIFI" else "7936")
            # Only a fix taken while the device is still visible is valid.
            # A position acquired later must not teleport every earlier AP.
            if point and now - float(current.get("t", now)) <= 30:
                apply_fix(current, point)
            current["t"] = now
        if kind == "BLE":
            previous = BLE_SEEN.get(key)
            if previous is None or power > as_int(previous.get("rssi")):
                BLE_SEEN[key] = {
                    "mac": mac, "ssid": current["ssid"],
                    "rssi": power, "mfgr": current["mfgr"],
                }
        if -100 <= power <= 0:
            RSSI_HISTORY.append(power)
            del RSSI_HISTORY[:-24]
        probes = str(row.get("probes") or "").strip()
        if probes:
            STATIONS[mac] = {
                "bssid": str(row.get("bssid") or "").lower(),
                "power": power, "probes": probes, "first": row.get("first"),
            }
    for station in clients:
        STATIONS[station["mac"]] = station
    HEALTH["ticks"] += 1
    HEALTH["rows"] += len(observations)
    HEALTH["last_capture"] = now
    return len(SEEN)


def _write_wigle_rows(path: Path, items: list[dict]) -> bool:
    """Write one WiGLE 1.6 file atomically; used by capture and case export."""
    tmp = Path(str(path) + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow([
                "WigleWifi-1.6", "appRelease=" + VERSION,
                "model=CardputerZero", "release=Kali", "device=darkcard",
                "display=320x170", "board=CM0", "brand=DarkCard",
                "star=Sol", "body=3", "subBody=0",
            ])
            writer.writerow(HEADER)
            for item in items:
                writer.writerow([
                    item.get("mac", ""), item.get("ssid", ""),
                    item.get("caps", ""), item.get("first", ""),
                    item.get("channel", ""), item.get("freq", ""),
                    item.get("rssi", ""), item.get("lat", ""),
                    item.get("lon", ""), item.get("alt", ""),
                    item.get("acc", ""), "", item.get("mfgr", ""),
                    item.get("type", "WIFI"),
                ])
        os.replace(tmp, path)
        return True
    except (OSError, ValueError, TypeError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def write_wigle() -> Path | None:
    """Rewrite one stable CSV per scan, atomically, instead of making copies."""
    ensure_dirs()
    path = Path(LIVE.get("csv") or "")
    if path.parent != FILES or not path.name.startswith("wd-"):
        path = FILES / f"wd-{unique_stamp()}.csv"
        LIVE["csv"] = str(path)
    if not _write_wigle_rows(path, list(SEEN.values())):
        LIVE["note"] = "CSV WRITE FAIL"
        return None
    HEALTH["writes"] += 1
    return path


def read_wigle_rows(path: Path) -> list[dict]:
    """Read a saved WiGLE CSV back into export rows."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    start = next((i for i, line in enumerate(lines)
                  if line.startswith("MAC,")), -1)
    if start < 0:
        return []
    result: list[dict] = []
    for values in csv.DictReader(lines[start:]):
        mac = str(values.get("MAC") or "").strip().lower()
        if not mac_ok(mac):
            continue
        result.append({
            "mac": mac, "ssid": str(values.get("SSID") or ""),
            "caps": str(values.get("AuthMode") or ""),
            "first": str(values.get("FirstSeen") or ""),
            "channel": str(values.get("Channel") or ""),
            "freq": str(values.get("Frequency") or ""),
            "rssi": as_int(values.get("RSSI")),
            "lat": str(values.get("CurrentLatitude") or ""),
            "lon": str(values.get("CurrentLongitude") or ""),
            "alt": str(values.get("AltitudeMeters") or ""),
            "acc": str(values.get("AccuracyMeters") or ""),
            "mfgr": str(values.get("MfgrId") or ""),
            "type": str(values.get("Type") or "WIFI"),
        })
    return result


def reveal_cloaked(rows: list[dict]) -> list[dict]:
    """Resolve `<length:N>` SSIDs from probe requests seen by nearby clients."""
    hints: dict[str, list[str]] = {}
    for station in STATIONS.values():
        bssid = str(station.get("bssid") or "").lower()
        if not mac_ok(bssid):
            continue
        for probe in str(station.get("probes") or "").split(","):
            probe = probe.strip()
            if probe:
                hints.setdefault(bssid, []).append(probe)
    for row in rows:
        if not (row.get("cloaked") or is_cloaked(row.get("ssid", ""))):
            continue
        wanted = re.search(r"<length:(\d+)>", str(row.get("ssid") or ""))
        for probe in hints.get(str(row.get("mac") or "").lower(), []):
            if wanted is None or len(probe) == int(wanted.group(1)):
                row["ssid"] = probe
                row["cloaked"] = False
                break
    return rows


def export_rows() -> list[dict]:
    """Merge saved scans and the live session, deduplicated by type and MAC."""
    merged: dict[str, dict] = {}

    def add(row: dict) -> None:
        mac = str(row.get("mac") or "").strip().lower()
        if not mac_ok(mac):
            return
        kind = str(row.get("type") or "WIFI").upper()
        key = f"{kind}:{mac}"
        item = dict(row)
        item["mac"] = mac
        item["type"] = kind
        current = merged.get(key)
        if current is None:
            merged[key] = item
            return

        def score(value: dict) -> tuple:
            return (confidence(value), as_int(value.get("hits") or 1),
                    as_int(value.get("rssi")),
                    bool(str(value.get("ssid") or "")))

        best = item if score(item) > score(current) else current
        first = [str(entry.get("first") or "") for entry in (item, current)
                 if entry.get("first")]
        if first:
            best["first"] = min(first)
        merged[key] = best

    for path in csv_files():
        for row in read_wigle_rows(path):
            add(row)
    for item in SEEN.values():
        add(item)
    return reveal_cloaked([merged[key] for key in sorted(merged)])


def _optional_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _write_geojson(path: Path, rows: list[dict]) -> int:
    """Write located observations as a GeoJSON FeatureCollection."""
    probes: dict[str, list[str]] = {}
    for station in STATIONS.values():
        bssid = str(station.get("bssid") or "").lower()
        if not mac_ok(bssid):
            continue
        for ssid in str(station.get("probes") or "").split(","):
            ssid = ssid.strip()
            if ssid:
                probes.setdefault(bssid, []).append(ssid)
    features: list[dict] = []
    for row in rows:
        lat, lon = _optional_float(row.get("lat")), _optional_float(row.get("lon"))
        if lat is None or lon is None:
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (not lat and not lon):
            continue
        mac = str(row.get("mac") or "").lower()
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point",
                         "coordinates": [round(lon, 7), round(lat, 7)]},
            "properties": {
                "mac": mac, "ssid": row.get("ssid", ""),
                "auth_mode": row.get("caps", ""),
                "channel": row.get("channel", ""),
                "frequency_mhz": _optional_float(row.get("freq")),
                "rssi_dbm": as_int(row.get("rssi")),
                "altitude_m": _optional_float(row.get("alt")),
                "accuracy_m": _optional_float(row.get("acc")),
                "first_seen": row.get("first", ""),
                "type": row.get("type", "WIFI"),
                "confidence": confidence(row),
                "observations": as_int(row.get("hits") or 1),
                "cloaked": bool(row.get("cloaked")),
                "probes": probes.get(mac, []),
            },
        })
    tmp = Path(str(path) + ".tmp")
    try:
        tmp.write_text(json.dumps({
            "type": "FeatureCollection",
            "metadata": {
                "generator": TITLE + " " + VERSION,
                "confidence_scale": "0-100",
                "gps_max_accuracy_m": GPS_MAX_ACC,
                "observations": len(rows),
                "geolocated": len(features),
                "probe_clients": len(STATIONS),
            },
            "features": features,
        }, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return len(features)


def _write_station_rows(path: Path, stations: list[dict]) -> int:
    """Write client/probe evidence as a small, readable CSV."""
    tmp = Path(str(path) + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow([
                "MAC", "BSSID", "Power", "Probed ESSIDs", "FirstSeen",
                "Latitude", "Longitude", "AccuracyMeters",
            ])
            point = GPS_LAST if gps_usable() else {}
            for station in stations:
                writer.writerow([
                    str(station.get("mac") or ""),
                    str(station.get("bssid") or ""),
                    str(station.get("power") or ""),
                    str(station.get("probes") or ""),
                    str(station.get("first") or ""),
                    point.get("lat", ""), point.get("lon", ""),
                    point.get("acc", ""),
                ])
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return 0
    return len(stations)


def save_to_case(api) -> None:
    """Export the drive into the active case as WiGLE CSV + GeoJSON + probes."""
    try:
        import case
        if not case.active():
            api.message(["NO ACTIVE CASE", "OPEN CASE FILE FIRST"], seconds=4)
            return
    except (ImportError, RuntimeError, OSError, ValueError, TypeError,
            AttributeError) as exc:
        api.message([f"CASE ERROR {str(exc)[:24]}"], seconds=4)
        return

    rows = export_rows()
    if not rows:
        api.message(["NO DATA TO SAVE", "SCAN TARGETS FIRST"], seconds=4)
        return

    ensure_dirs()
    label = unique_stamp()
    csv_path = DATA / f"case-{label}.csv"
    geo_path = DATA / f"case-{label}.geojson"
    probe_path = DATA / f"case-{label}-probes.csv"
    probes = len(STATIONS)
    points = 0
    try:
        if not _write_wigle_rows(csv_path, rows):
            raise OSError("CSV write failed")
        points = _write_geojson(geo_path, rows)
        _write_station_rows(probe_path, list(STATIONS.values()))
        for path, kind, count in (
                (csv_path, "wardrive", len(rows)),
                (geo_path, "wardrive-geojson", points),
                (probe_path, "wardrive-probes", probes)):
            case.record(kind, path, {
                "tool": TITLE, "version": VERSION,
                "observations": len(rows), "geolocated": points,
                "probe_clients": probes, "records": count,
                "format": path.suffix.lstrip("."),
            })
    except (ImportError, RuntimeError, OSError, ValueError, TypeError,
            AttributeError) as exc:
        api.message(["CASE SAVE FAILED", str(exc)[:30]], seconds=5)
        return
    finally:
        for path in (csv_path, geo_path, probe_path):
            try:
                path.unlink()
            except OSError:
                pass
    api.message([f"SAVED {len(rows)} AP / {points} GPS",
                 f"{probes} PROBE CLIENTS", "CSV + GEOJSON"], seconds=5)


def restore_adapter() -> bool:
    """Return the adapter to the mode it had before the scan."""
    iface = str(LIVE.get("iface") or "")
    if not iface:
        return True
    original = str(LIVE.get("orig_mode") or "managed")
    ok = set_monitor(iface, original == "monitor")
    HARDWARE.update(adapter_info(iface))
    return ok


def clear_pid() -> None:
    try:
        PID.unlink()
    except OSError:
        pass


def finalize_scan(note: str = "") -> None:
    """Save the current observations and leave a consistent state behind."""
    LIVE["running"] = False
    LIVE["pid"] = 0
    if note:
        LIVE["note"] = note
    if SEEN:
        write_wigle()
    clear_pid()
    save_state()


def sweep_orphans(prefix: str) -> None:
    if prefix:
        command_ok("sudo -n pkill -f " + quote("airodump-ng.*" + prefix))


def start_scan(iface: str, restarts: int = 0) -> str:
    global _STARTING
    # OK is interruptible, so a second press during the 1s start delay must
    # not launch a second airodump into the same capture prefix.
    if _STARTING or LIVE.get("running"):
        return "SCAN BUSY"
    _STARTING = True
    try:
        ensure_dirs()
        if iface not in interfaces():
            LIVE["adapter_test"] = "MISSING"
            save_state()
            return f"NO IFACE {iface}"
        cfg = capture_config()
        prefix = str(DATA / f"capture-{unique_stamp()}")
        original = adapter_info(iface).get("mode") or "managed"
        # Monitor capture is only possible when the radio and tools allow it.
        # A built-in brcmfmac adapter falls back to passive managed scans
        # instead of refusing to collect anything.
        monitor_ok = (cfg.get("band") != "6g" and
                      command_exists("airodump-ng") and
                      set_monitor(iface, True))
        if not monitor_ok and original != "monitor":
            set_monitor(iface, False)
            HARDWARE.update(adapter_info(iface))
        source = "monitor" if monitor_ok else "managed"
        LIVE.update({
            "iface": iface, "prefix": prefix,
            "csv": str(FILES / f"wd-{unique_stamp()}.csv"),
            "running": True, "pid": 0, "note": "", "adapter_test": "",
            "source": source, "orig_mode": original, "last_scan": 0.0,
            "restarts": as_int(restarts),
        })
        SEEN.clear()
        STATIONS.clear()
        BLE_SEEN.clear()
        _CSV_CACHE.clear()
        if as_int(restarts) == 0:
            for key in HEALTH:
                HEALTH[key] = 0.0
            RSSI_HISTORY.clear()
        scan_tick.last_count = -1
        scan_tick.last_write = 0.0
        cache_clear("files", "pending")
        save_state()
        if source == "managed":
            LIVE["note"] = "MANAGED SCAN"
            save_state()
            return "SCANNING " + iface
        channels = str(cfg.get("channels") or "")
        band = str(cfg.get("band") or "abg")
        hop = as_int(cfg.get("hop") or 500)
        if channels:
            selection = "--channel " + channels.replace(",", ",")
        elif band == "2g":
            selection = "--band bg"
        elif band == "5g":
            selection = "--band a"
        else:
            selection = "--band abg"
        command = (
            f"sudo -n airodump-ng --write {quote(prefix)} --output-format csv "
            f"--write-interval 1 --ignore-negative-one -f {hop} "
            f"{selection} {quote(iface)} "
            f"> {quote(LOG)} 2>&1 & echo $! > {quote(PID)}"
        )
        os.system(command)
        time.sleep(1.0)
        pid = read_pid()
        if not alive(pid) and not scanner_running(prefix):
            sweep_orphans(prefix)
            restore_adapter()
            finalize_scan("SCAN FAILED")
            return f"SCAN FAILED {iface}"
        LIVE["pid"] = pid
        save_state()
        return "SCANNING " + iface
    finally:
        _STARTING = False


def stop_scan() -> str:
    prefix = str(LIVE.get("prefix") or "")
    pid = read_pid() or as_int(LIVE.get("pid"))
    if pid and alive(pid):
        command_ok(f"sudo -n kill {pid}")
        for _ in range(20):
            if not alive(pid) and not scanner_running(prefix):
                break
            time.sleep(0.1)
    # Killing the sudo wrapper can leave the root-owned airodump child alive.
    # Always sweep by capture prefix before touching the interface mode.
    sweep_orphans(prefix)
    restored = restore_adapter()
    finalize_scan("" if restored else "MODE CHECK")
    return "SCAN STOPPED" if restored else "SCAN STOPPED/MODE?"


def scan_tick(fix: dict | None = None) -> None:
    if not LIVE.get("running"):
        return
    if LIVE.get("source") == "managed":
        cfg = capture_config()
        now = time.monotonic()
        rows = drain_managed_scan()
        if rows:
            collect(fix, rows)
            LIVE["note"] = ""
            write_wigle()
            save_state()
        if now - float(LIVE.get("last_scan") or 0) >= int(cfg["dwell"]):
            if start_managed_scan(str(LIVE.get("iface") or ""), cfg):
                LIVE["last_scan"] = now
        return
    pid = as_int(LIVE.get("pid"))
    prefix = str(LIVE.get("prefix") or "")
    if pid and not alive(pid) and not scanner_running(prefix):
        sweep_orphans(prefix)
        restore_adapter()
        finalize_scan("SCAN ENDED")
        # A dropped sudo wrapper or an airodump restart should not end the
        # drive silently. Start a fresh file unless the operator disabled it.
        # Carry the count into start_scan(): resetting it there made the five
        # restart limit in the docs impossible to reach.
        restarts = as_int(LIVE.get("restarts"))
        if capture_config()["auto_restart"] and restarts < 5:
            iface = str(LIVE.get("iface") or "")
            if start_scan(iface, restarts + 1).startswith("SCANNING"):
                LIVE["note"] = "AUTO RESTART"
                save_state()
        return
    count = collect(fix)
    if SEEN and (count != scan_tick.last_count or
                 time.monotonic() - scan_tick.last_write > 15):
        write_wigle()
        scan_tick.last_count = count
        scan_tick.last_write = time.monotonic()


scan_tick.last_count = -1
scan_tick.last_write = 0.0


# -- upload ----------------------------------------------------------------

def _files_marker() -> tuple:
    try:
        info = FILES.stat()
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return (0, 0)


def csv_files() -> list[Path]:
    """List saved CSVs, re-globbing only when the evidence dir changes."""
    marker = _files_marker()
    entry = _CACHE.get("files")
    if entry is not None and entry[1] == marker:
        return [Path(name) for name in entry[2]]
    try:
        names = sorted(str(path) for path in FILES.glob("wd-*.csv"))
    except OSError:
        names = []
    _CACHE["files"] = (time.monotonic(), marker, names)
    return [Path(name) for name in names]


def pending_files(target: str) -> list[Path]:
    suffix = ".wigle.uploaded" if target == "wigle" else ".wdg.uploaded"
    return [path for path in csv_files()
            if not Path(str(path) + suffix).exists()]


def normalise_wigle(value: str) -> str:
    """Turn a legacy combined credential into an Authorization value."""
    value = value.strip()
    if value.lower().startswith("basic "):
        return value
    if ":" in value:
        token = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return "Basic " + token
    return value


def wigle_credential(cfg: dict) -> str:
    """Build WiGLE Basic auth from its two separate API values.

    WiGLE issues an API Name and an API Token; they are the Basic username and
    password. Older configs stored one combined value, which is still accepted
    so keys saved before an OTA update keep working.
    """
    name = str(cfg.get("wigle_api_name") or "").strip()
    token = str(cfg.get("wigle_api_token") or "").strip()
    if name and token:
        encoded = base64.b64encode(
            f"{name}:{token}".encode("utf-8")).decode("ascii")
        return "Basic " + encoded
    return normalise_wigle(
        str(cfg.get("wigle_token") or cfg.get("wigle") or "").strip())


def wdg_credential(cfg: dict) -> str:
    key = str(cfg.get("wdgwars_key") or cfg.get("wdg_key") or
              cfg.get("wdg") or "").strip()
    # WDGWars issues a long opaque key. Reject whitespace and obviously
    # truncated values before spending a network retry on them.
    if len(key) < 8 or any(char.isspace() for char in key):
        return ""
    return key


def accepted(target: str, status: int, text: str) -> bool:
    """Only explicit success markers count; captive portals answer 200."""
    low = text.lower().replace(" ", "").replace("\n", "")
    if '"success":false' in low or '"ok":false' in low:
        return False
    if target == "wigle":
        return '"success":true' in low
    return any(marker in low for marker in (
        '"ok":true', '"success":true', '"duplicate_upload"', '"job_id"'))


def retryable(status: int) -> bool:
    return status in (408, 425, 429, 500, 502, 503, 504)


def post_request(url: str, body: bytes, headers: dict,
                 timeout: int = 120) -> tuple[int, str, dict]:
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read(8192).decode("utf-8", errors="replace")
            return getattr(response, "status", 200), text, dict(
                response.headers.items())
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(8192).decode("utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            text = ""
        return exc.code, text, dict(exc.headers.items()) if exc.headers else {}


def _retry_delay(headers: dict, attempt: int) -> float:
    try:
        return min(30.0, max(0.0, float(headers.get("Retry-After", ""))))
    except (TypeError, ValueError):
        return min(8.0, 1.5 * (2 ** attempt))


def upload_one(path: Path, target: str, cfg: dict, attempts: int = 3,
               cancel=None, mark: bool = True) -> str:
    boundary = "DarkCardWardrive" + stamp()
    try:
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
            "Content-Type: text/csv\r\n\r\n"
        ).encode("utf-8") + path.read_bytes() + (
            f"\r\n--{boundary}--\r\n").encode("utf-8")
    except OSError as exc:
        return f"FAIL READ {type(exc).__name__}"
    headers = {
        "User-Agent": "DarkCard-Wardrive/" + VERSION,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    url = WIGLE_URL if target == "wigle" else WDG_URL
    if target == "wigle":
        token = wigle_credential(cfg)
        if not token:
            return "FAIL NO KEY"
        headers["Authorization"] = token
    else:
        key = wdg_credential(cfg)
        if not key:
            return "FAIL NO KEY"
        headers["X-API-Key"] = key
    for attempt in range(max(1, int(attempts))):
        if callable(cancel) and cancel():
            return "FAIL CANCEL"
        try:
            status, text, response_headers = post_request(url, body, headers)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            status, text, response_headers = 0, str(exc), {}
        if accepted(target, status, text):
            break
        low = text.lower().replace(" ", "")
        if any(rejected in low for rejected in ('"success":false',
                                                '"ok":false', '"error"')):
            return "FAIL REJECTED"
        if not retryable(status) or attempt == max(1, int(attempts)) - 1:
            return f"FAIL HTTP {status}" if status else "FAIL NETWORK"
        time.sleep(_retry_delay(response_headers, attempt))
    if mark:
        marker = ".wigle.uploaded" if target == "wigle" else ".wdg.uploaded"
        try:
            Path(str(path) + marker).write_text("ok\n", encoding="utf-8")
        except OSError:
            return "FAIL MARKER"
    return "OK"


def csv_chunks(path: Path, rows_per_chunk: int | None = None) -> list[Path]:
    """Split a WiGLE CSV into bounded chunks, preserving both header lines."""
    rows_per_chunk = int(rows_per_chunk or WDG_CHUNK_ROWS)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if len(lines) <= 2:
        return []
    header, data = lines[:2], lines[2:]
    size = max(1, int(rows_per_chunk))
    if len(data) <= size:
        return [path]
    folder = Path(tempfile.mkdtemp(prefix="wdchunk-", dir=str(DATA)))
    result: list[Path] = []
    for index in range(0, len(data), size):
        chunk = folder / f"{path.stem}-part{index // size + 1:03d}.csv"
        try:
            chunk.write_text("\n".join(header + data[
                index:index + size]) + "\n", encoding="utf-8")
            result.append(chunk)
        except OSError:
            return result
    return result


def upload_csv(path: Path, target: str, cfg: dict,
               cancel=None) -> str:
    chunks = csv_chunks(path) if target == "wdg" else [path]
    if not chunks:
        return "EMPTY"
    for chunk in chunks:
        result = upload_one(chunk, target, cfg, cancel=cancel,
                            mark=chunk == path)
        if result != "OK":
            if chunk != path:
                try:
                    chunk.unlink()
                except OSError:
                    pass
            return result
    if chunks[0] != path:
        marker = ".wigle.uploaded" if target == "wigle" else ".wdg.uploaded"
        try:
            Path(str(path) + marker).write_text("ok\n", encoding="utf-8")
        except OSError:
            return "FAIL MARKER"
        for chunk in chunks:
            try:
                chunk.unlink()
            except OSError:
                pass
            try:
                chunk.parent.rmdir()
            except OSError:
                pass
    return "OK"


def advanced_files() -> list[Path]:
    """Locally supplied MeshCore/ADS-B records for WDGWars' signed endpoint."""
    if not FILES.exists():
        return []
    result: list[Path] = []
    for pattern in ("aircraft-*.json", "mesh-*.json", "nodes-*.json"):
        result.extend(FILES.glob(pattern))
    return [path for path in sorted(result)
            if not Path(str(path) + ".wdg.uploaded").exists()]


def upload_advanced(path: Path, cfg: dict, cancel=None) -> str:
    key = wdg_credential(cfg)
    if not key:
        return "FAIL NO KEY"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "FAIL JSON"
    if isinstance(payload, dict):
        records = payload.get("networks") or []
        aircraft = payload.get("aircraft") or []
        mesh = payload.get("meshcore_nodes") or []
    elif isinstance(payload, list):
        aircraft = [row for row in payload if isinstance(row, dict) and
                    str(row.get("type", "")).upper() == "ADSB"]
        mesh = [row for row in payload if isinstance(row, dict) and
                str(row.get("type", "")).upper() in ("MESH", "MESHCORE")]
        records = [row for row in payload if row not in aircraft and
                   row not in mesh]
    else:
        return "FAIL JSON"
    body_payload = {
        "networks": records if isinstance(records, list) else [],
        "aircraft": aircraft if isinstance(aircraft, list) else [],
        "meshcore_nodes": mesh if isinstance(mesh, list) else [],
    }
    if not any(body_payload.values()):
        return "EMPTY"
    encoded = base64.b64encode(json.dumps(body_payload).encode(
        "utf-8")).decode("ascii")
    nonce = secrets.token_hex(8)
    signature = hmac.new(key.encode("utf-8"),
                         (nonce + encoded).encode("utf-8"),
                         hashlib.sha256).hexdigest()
    headers = {
        "User-Agent": "DarkCard-Wardrive/" + VERSION,
        "Content-Type": "application/json", "X-API-Key": key,
    }
    body = json.dumps({"data": encoded, "nonce": nonce,
                       "sig": signature}).encode("utf-8")
    for attempt in range(3):
        if callable(cancel) and cancel():
            return "FAIL CANCEL"
        try:
            status, text, response_headers = post_request(
                WDG_JSON_URL, body, headers, timeout=60)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            status, text, response_headers = 0, str(exc), {}
        if accepted("wdg", status, text):
            break
        if not retryable(status) or attempt == 2:
            return f"FAIL HTTP {status}" if status else "FAIL NETWORK"
        time.sleep(_retry_delay(response_headers, attempt))
    try:
        Path(str(path) + ".wdg.uploaded").write_text("ok\n", encoding="utf-8")
    except OSError:
        return "FAIL MARKER"
    return "OK"


def _pending_uncached() -> dict:
    # One directory listing replaces four glob/stat passes on every redraw.
    try:
        names = {path.name for path in FILES.iterdir()}
    except OSError:
        names = set()
    csv_names = [name for name in names
                 if name.startswith("wd-") and name.endswith(".csv")]
    advanced_prefixes = ("mesh-", "nodes-", "aircraft-")
    advanced = [name for name in names
                if name.endswith(".json") and
                name.startswith(advanced_prefixes)]
    return {
        "wigle": sum(1 for name in csv_names
                     if name + ".wigle.uploaded" not in names),
        "wdg": (sum(1 for name in csv_names
                    if name + ".wdg.uploaded" not in names) +
                sum(1 for name in advanced
                    if name + ".wdg.uploaded" not in names)),
    }


def pending_counts() -> dict:
    marker = _files_marker()
    entry = _CACHE.get("pending")
    if entry is not None and entry[1] == marker:
        return dict(entry[2])
    result = _pending_uncached()
    _CACHE["pending"] = (time.monotonic(), marker, result)
    return dict(result)


def upload(target: str, all_files: bool = True, progress=None,
           cancel=None) -> str:
    cfg = load_config()
    targets = ["wigle", "wdg"] if target == "both" else [target]

    def has_key(name: str) -> bool:
        return bool(wigle_credential(cfg) if name == "wigle"
                    else wdg_credential(cfg))

    # Check credentials first. A missing key must not stop a live scan.
    if "wigle" in targets and not has_key("wigle"):
        return "NO WIGLE TOKEN"
    if "wdg" in targets and not has_key("wdg"):
        return "NO WDG API KEY"
    if LIVE.get("running") and (pending_counts()["wigle"] or
                                pending_counts()["wdg"]):
        stop_scan()
        LIVE["csv"] = ""
        save_state()
    results: list[str] = []
    for name in targets:
        choices = list(pending_files(name))
        if name == "wdg":
            choices.extend(advanced_files())
        if not choices:
            results.append(name.upper() + ":NONE")
            continue
        ok = 0
        errors: list[str] = []
        for index, path in enumerate(choices, 1):
            if callable(progress):
                progress(f"{name.upper()} {index}/{len(choices)} "
                         f"{path.name[:14]}")
            result = (upload_advanced(path, cfg, cancel)
                      if path.suffix == ".json" and name == "wdg"
                      else upload_csv(path, name, cfg, cancel))
            if result == "OK":
                ok += 1
            elif result != "EMPTY":
                errors.append(result)
        if ok == len(choices):
            results.append(f"{name.upper()}:{ok}/{len(choices)} OK")
        elif ok:
            results.append(f"{name.upper()}:{ok}/{len(choices)} {errors[0]}")
        else:
            results.append(f"{name.upper()}:FAIL "
                           f"{errors[0] if errors else 'EMPTY'}")
    return "  ".join(results)


# -- interactive screens ---------------------------------------------------

def choose_adapter(api) -> str:
    names = interfaces() or ["wlan0"]
    selected = 0
    while True:
        lines = ["ADAPTERS  (USB ALFA FIRST)"]
        for index, name in enumerate(names[:6]):
            info = adapter_info(name)
            detail = info.get("mode") or info.get("driver") or "?"
            if info.get("driver"):
                detail = adapter_label(info["driver"]) + ":" + detail
            lines.append(("> " if index == selected else "  ") +
                         f"{index + 1} {name[:8]:8} {detail[:12]}")
        api.screen("WARDRIVE ADAPTER", lines[:7], "OK SELECT ESC BACK")
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            return LIVE.get("iface") or default_adapter()
        # A vertical list uses the launcher's panel semantics: all four
        # original arrows move one row; only OK/enter selects.
        if key in ("f", "k", "up", "z", "h", "left"):
            selected = (selected - 1) % len(names)
        elif key in ("x", "j", "down", "c", "l", "right"):
            selected = (selected + 1) % len(names)
        elif key in ("ok", "enter"):
            LIVE["iface"] = names[selected]
            save_state()
            return names[selected]
        if key and key.isdigit():
            index = int(key) - 1
            if 0 <= index < len(names):
                LIVE["iface"] = names[index]
                save_state()
                return names[index]


def enter_text(api, title: str, current: str = "") -> str | None:
    chars = list(current)
    while True:
        shown = "".join(chars)
        masked = "*" * len(chars) if "KEY" in title or "TOKEN" in title else shown
        lines = [
            "TYPE VALUE THEN OK",
            masked[:38] or "(empty)",
            "BS DELETE  ESC CANCEL",
            "OK SAVE",
        ]
        api.screen(title, lines, "TYPE / OK / ESC")
        key = api.read_key(0.15)
        if key in ("esc",):
            return None
        if key == "ok":
            return "".join(chars)
        if key in ("bs", "backspace"):
            if chars:
                chars.pop()
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            if len(chars) < 96:
                chars.append(key)


def api_keys(api) -> None:
    while True:
        cfg = load_config()
        name = "SET" if str(cfg.get("wigle_api_name") or "").strip() else "EMPTY"
        token = "SET" if str(cfg.get("wigle_api_token") or "").strip() else "EMPTY"
        wdg = "SET" if wdg_credential(cfg) else "EMPTY"
        api.screen("WARDRIVE API KEYS", [
            "1 WIGLE NAME " + name,
            "2 WIGLE TOKEN " + token,
            "3 WDG       " + wdg,
            "WiGLE: API Name + Token",
            "from wigle.net/account",
            "ESC BACK",
        ], "1/2/3 EDIT  ESC BACK")
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            return
        # Never prefill a stored secret into the on-screen editor.
        if key == "1":
            value = enter_text(api, "WIGLE API NAME", "")
            if value is not None:
                cfg["wigle_api_name"] = value.strip()
                save_config(cfg)
                api.message(["WIGLE API NAME SAVED"], seconds=2)
        elif key == "2":
            value = enter_text(api, "WIGLE API TOKEN", "")
            if value is not None:
                cfg["wigle_api_token"] = value.strip()
                save_config(cfg)
                api.message(["WIGLE API TOKEN SAVED"], seconds=2)
        elif key == "3":
            value = enter_text(api, "WDG API KEY", "")
            if value is not None:
                cfg["wdgwars_key"] = value.strip()
                for legacy in ("wdg_key", "wdg"):
                    cfg.pop(legacy, None)
                save_config(cfg)
                api.message(["WDG API KEY SAVED"], seconds=2)


def gps_status(api) -> None:
    poll_gps()
    indicator = gps_indicator()
    mode = as_int(GPS_LAST.get("mode"))
    sats = as_int(GPS_LAST.get("sats"))
    rail = gps_cap_powered()
    cap = "ON" if rail else "OFF" if rail is False else "N/A"
    lines = [
        f"GPS {indicator}",
        f"MODE {mode}  SATS {sats}",
        f"CAP {cap:3} /dev/ttyS0",
    ]
    if gps_fresh() and mode >= 2:
        lines += [
            f"lat {GPS_LAST['lat']:.6f}",
            f"lon {GPS_LAST['lon']:.6f}",
            f"alt {GPS_LAST['alt']:.1f}m  acc {GPS_LAST['acc']:.1f}m",
        ]
    else:
        hint = ("gpsd unreachable" if not GPS_LAST.get("daemon", 1)
                else "Cold fix ~30s; clear sky")
        lines.append(hint)
    api.message(lines, seconds=5)


def test_adapter(api) -> None:
    iface = LIVE.get("iface") or default_adapter()
    api.message([
        "TESTING ADAPTER",
        f"{iface} monitor + 8s scan",
        "DO NOT POWER OFF",
    ], seconds=1)
    result = adapter_probe(iface)
    api.message([result[:38], "GPS " + gps_indicator()], seconds=6)


def ble_toggle(api) -> None:
    if LIVE.get("ble"):
        LIVE["ble"] = False
        LIVE["ble_note"] = "BLE OFF"
        save_state()
        api.message(["BLE CAPTURE OFF"], seconds=2)
        return
    api.message(["STARTING BLE SCAN", "bluetoothctl power on"], seconds=1)
    result = ble_probe()
    LIVE["ble"] = True
    LIVE["ble_note"] = result
    save_state()
    api.message([result[:42], "BLE rows join next CSV"], seconds=5)


def capture_settings(api) -> None:
    bands = ["abg", "bg", "a", "2g", "5g", "6g"]
    cfg = load_config()
    while True:
        active = capture_config()
        restart = "ON" if active["auto_restart"] else "OFF"
        api.screen("WARDRIVE CAPTURE", [
            f"1 BAND       {active['band']}",
            f"2 DWELL      {active['dwell']}s",
            f"3 CHANNELS   {active['channels'] or 'AUTO'}",
            f"4 RESTART    {restart}",
            f"5 BLE        {'ON' if LIVE.get('ble') else 'OFF'}",
            f"6 HOP        {active['hop']}ms",
            "OK DONE  ESC BACK",
        ], "1-6 EDIT  OK DONE")
        key = api.read_key(0.15)
        if key in ("esc", "bs", "ok", "enter"):
            return
        if key == "1":
            current = active["band"]
            cfg["wardrive_band"] = bands[
                (bands.index(current) + 1) % len(bands)]
        elif key == "2":
            value = enter_text(api, "DWELL SECONDS", str(active["dwell"]))
            if value is not None:
                cfg["wardrive_dwell"] = value.strip()
        elif key == "3":
            value = enter_text(api, "CHANNELS", active["channels"])
            if value is not None:
                cfg["wardrive_channels"] = value.strip()
        elif key == "4":
            cfg["wardrive_auto_restart"] = not active["auto_restart"]
        elif key == "5":
            ble_toggle(api)
            continue
        elif key == "6":
            value = enter_text(api, "HOP MS", str(active["hop"]))
            if value is not None:
                cfg["wardrive_hop"] = value.strip()
        else:
            continue
        save_config(cfg)


def import_data(api) -> None:
    """Merge locally produced WiGLE CSVs (Kismet, hcxdumptool, phone)."""
    if not FILES.exists():
        api.message(["NO IMPORT FILES"], seconds=3)
        return
    items: list[dict] = []
    candidates = [path for path in FILES.glob("*.csv")
                  if not path.name.startswith("wd-") and
                  not path.name.endswith(".tmp")]
    for path in candidates:
        try:
            rows = list(csv.reader(path.open("r", encoding="utf-8",
                                             errors="replace", newline="")))
        except OSError:
            continue
        header_index = next((index for index, row in enumerate(rows)
                             if row and row[0].strip().lower() == "mac"), None)
        if header_index is None:
            continue
        names = [name.strip().lower() for name in rows[header_index]]
        for row in rows[header_index + 1:]:
            if not row or not mac_ok(row[0].strip().lower()):
                continue
            fields = {names[i]: row[i] if i < len(row) else ""
                      for i in range(len(names))}
            items.append({
                "mac": row[0].strip().lower(),
                "ssid": fields.get("ssid", ""),
                "caps": fields.get("authmode", "") or "[WIFI]",
                "first": fields.get("firstseen") or utc_now(),
                "channel": fields.get("channel", ""),
                "freq": fields.get("frequency", ""),
                "rssi": fields.get("rssi", ""),
                "lat": fields.get("currentlatitude", ""),
                "lon": fields.get("currentlongitude", ""),
                "alt": fields.get("altitudemeters", ""),
                "acc": fields.get("accuracymeters", ""),
                "mfgr": fields.get("mfgrid", ""),
                "type": (fields.get("type") or "WIFI").upper(),
            })
    if not items:
        api.message(["NO WIGLE ROWS FOUND"], seconds=3)
        return
    out = FILES / f"wd-import-{unique_stamp()}.csv"
    tmp = Path(str(out) + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow([
                "WigleWifi-1.6", "appRelease=" + VERSION,
                "model=CardputerZero", "device=darkcard",
            ])
            writer.writerow(HEADER)
            for item in items:
                writer.writerow([
                    item["mac"], item["ssid"], item["caps"], item["first"],
                    item["channel"], item["freq"], item["rssi"],
                    item["lat"], item["lon"], item["alt"], item["acc"],
                    "", item["mfgr"], item["type"],
                ])
        os.replace(tmp, out)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        api.message(["IMPORT WRITE FAIL"], seconds=3)
        return
    api.message([f"IMPORTED {len(items)} ROWS", out.name[:24],
                 f"WDG JSON READY {len(advanced_files())}"], seconds=5)


def token_state() -> str:
    """Show whether upload credentials exist, never the credentials."""
    cfg = load_config()
    wigle = "SET" if wigle_credential(cfg) else "-"
    wdg = "SET" if wdg_credential(cfg) else "-"
    return f"KEY W:{wigle[0]} D:{wdg[0]}"


def menu_cell(index: int, selected: int) -> str:
    marker = ">" if index == selected else " "
    return f"{marker}{index + 1} {MENU[index]:<17}"[:21]


def dashboard_lines(selected: int) -> list[str]:
    """Live status strip plus a compact two-column action grid.

    PayloadAPI.screen() only allows eight lines of 42 characters and a short
    footer. Two telemetry lines plus six rows keep all twelve actions visible.
    """
    iface = LIVE.get("iface") or default_adapter()
    mode = "LIVE" if LIVE.get("running") else (
        "ERR" if LIVE.get("note") else "IDLE")
    source = str(LIVE.get("source") or "-")[:4]
    counts = pending_counts()
    lines = [
        (f"{mode:4} {iface[:9]:9} {source:4} AP {len(SEEN):04d} "
         f"CL {len(STATIONS):03d} [{selected + 1}]")[:42],
        (f"{gps_indicator():9} {adapter_tag()[:8]:8} "
         f"{ble_indicator():7} {token_state():11}")[:42],
    ]
    for row in range((len(MENU) + 1) // 2):
        first = row * 2
        left = menu_cell(first, selected)
        right = (menu_cell(first + 1, selected)
                 if first + 1 < len(MENU) else "")
        lines.append((left + right)[:42])
    return lines[:8]


def status_footer() -> str:
    iface = LIVE.get("iface") or default_adapter()
    files = len(csv_files()) if FILES.exists() else 0
    counts = pending_counts()
    if LIVE.get("note"):
        detail = str(LIVE["note"])[:12]
    elif LIVE.get("last_upload"):
        detail = str(LIVE["last_upload"])[:12]
    else:
        detail = "LIVE" if LIVE.get("running") else "IDLE"
    return (f"{gps_indicator():9} {detail:12} {iface[:9]:9} "
            f"{adapter_tag()[:8]:8} F{files:02d} "
            f"W{counts['wigle']}D{counts['wdg']}")[:52]


def status_path() -> Path:
    """Follow FILES so host tests and the device agree on the snapshot path."""
    return FILES.parent / STATUS_FILE.name


def status_snapshot() -> dict:
    """Read-only, credential-free view of the current drive."""
    counts = pending_counts()
    wifi = sum(1 for item in SEEN.values()
               if str(item.get("type") or "WIFI").upper() == "WIFI")
    scores = [confidence(item) for item in SEEN.values()]
    average = round(sum(scores) / len(scores)) if scores else 0
    rail = gps_cap_powered()
    return {
        "ok": True, "tool": TITLE, "version": VERSION,
        "running": bool(LIVE.get("running")),
        "source": str(LIVE.get("source") or "-"),
        "interface": str(LIVE.get("iface") or default_adapter()),
        "note": str(LIVE.get("note") or ""),
        "adapter": adapter_tag(),
        "observations": len(SEEN), "wifi": wifi,
        "ble": len(SEEN) - wifi, "clients": len(STATIONS),
        "gps": {
            "indicator": gps_indicator(),
            "mode": as_int(GPS_LAST.get("mode")),
            "sats": as_int(GPS_LAST.get("sats")),
            "latitude": as_float(GPS_LAST.get("lat")),
            "longitude": as_float(GPS_LAST.get("lon")),
            "altitude": as_float(GPS_LAST.get("alt")),
            "accuracy": as_float(GPS_LAST.get("acc")),
            "fresh": gps_fresh(), "usable": gps_usable(),
            "cap": "ON" if rail else "OFF" if rail is False else "N/A",
        },
        "capture": {
            "files": len(csv_files()),
            "pending": counts,
            "confidence": average,
            "rssi": list(RSSI_HISTORY),
            "health": {key: round(value, 2) for key, value
                       in HEALTH.items()},
        },
        "last_upload": str(LIVE.get("last_upload") or ""),
    }


def write_status() -> dict:
    """Atomically publish a snapshot the read-only web endpoint can serve."""
    snapshot = status_snapshot()
    path = status_path()
    tmp = Path(str(path) + ".tmp")
    try:
        ensure_dirs()
        tmp.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
    return snapshot


# -- native dashboard ------------------------------------------------------

_DASH_COLORS = {
    "bg": (10, 11, 10), "panel": (18, 20, 18), "hi": (27, 31, 27),
    "green": (142, 170, 126), "cyan": (104, 143, 137),
    "amber": (176, 141, 84), "red": (176, 91, 76),
    "dim": (55, 66, 54), "white": (194, 196, 182),
}
_FONTS: dict[tuple[int, bool], object] = {}


def _dash_font(size: int, bold: bool = False):
    key = (size, bold)
    if key in _FONTS:
        return _FONTS[key]
    from PIL import ImageFont
    path = ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
            if bold else
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
    try:
        value = ImageFont.truetype(path, size)
    except OSError:
        value = ImageFont.load_default()
    _FONTS[key] = value
    return value


def _fit(draw, text: str, width: int, fnt) -> str:
    value = str(text)
    try:
        size = draw.textlength(value, font=fnt)
    except (AttributeError, TypeError):
        box = draw.textbbox((0, 0), value, font=fnt)
        size = box[2] - box[0]
    if size <= width:
        return value
    while value and size > width:
        value = value[:-1]
        try:
            size = draw.textlength(value + ".", font=fnt)
        except (AttributeError, TypeError):
            box = draw.textbbox((0, 0), value + ".", font=fnt)
            size = box[2] - box[0]
    return value + "." if value else ""


def _bar(draw, x: int, y: int, width: int, height: int, ratio: float,
         fill: tuple, track: tuple) -> None:
    draw.rounded_rectangle((x, y, x + width, y + height), radius=2,
                           fill=track)
    done = max(0, min(width, int(width * max(0.0, min(1.0, ratio)))))
    if done:
        draw.rounded_rectangle((x, y, x + done, y + height), radius=2,
                               fill=fill)


def dashboard_frame(selected: int):
    """Compose a richer 320x170 frame for the native LCD and web mirror."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    colors = _DASH_COLORS
    img = Image.new("RGB", (320, 170), colors["bg"])
    draw = ImageDraw.Draw(img)
    small = _dash_font(8)
    tiny = _dash_font(7)
    bold = _dash_font(12, True)
    huge = _dash_font(21, True)

    running = bool(LIVE.get("running"))
    note = str(LIVE.get("note") or "")
    mode = "LIVE" if running else "ERR" if note else "IDLE"
    mode_color = (colors["green"] if running else
                  colors["red"] if note else colors["dim"])
    iface = str(LIVE.get("iface") or default_adapter())
    source = str(LIVE.get("source") or "-")[:4]
    counts = pending_counts()

    # Header.
    draw.text((6, 2), "WARDRIVE", font=bold, fill=colors["green"])
    draw.text((94, 5), "v" + VERSION, font=small, fill=colors["dim"])
    draw.rounded_rectangle((240, 3, 314, 16), radius=3,
                           fill=colors["hi"], outline=mode_color)
    draw.text((247, 4), mode, font=small, fill=mode_color)
    draw.text((280, 4), _fit(draw, iface[:5], 30, small), font=small,
              fill=colors["white"])

    # Observation card.
    draw.rounded_rectangle((3, 21, 157, 63), radius=4, fill=colors["panel"],
                           outline=colors["dim"])
    draw.text((9, 24), "OBSERVATIONS", font=small, fill=colors["dim"])
    wifi = sum(1 for item in SEEN.values()
               if str(item.get("type") or "WIFI").upper() == "WIFI")
    draw.text((9, 33), f"{len(SEEN):04d}", font=huge, fill=colors["green"])
    draw.text((80, 37), f"WIFI {wifi:04d}", font=small, fill=colors["cyan"])
    draw.text((80, 49), f"BLE {len(SEEN) - wifi:03d}  CLI {len(STATIONS):03d}",
              font=tiny, fill=colors["white"])

    # GPS card.
    draw.rounded_rectangle((163, 21, 317, 63), radius=4, fill=colors["panel"],
                           outline=colors["dim"])
    draw.text((169, 24), "GPS FIX", font=small, fill=colors["dim"])
    usable = gps_usable()
    fix_color = (colors["green"] if usable else
                 colors["amber"] if gps_fresh() else colors["dim"])
    fix_mode = f"{as_int(GPS_LAST.get('mode'))}D" if gps_fresh() else "--"
    draw.text((169, 33), fix_mode, font=huge, fill=fix_color)
    draw.text((224, 37), f"{as_int(GPS_LAST.get('sats')):02d} SAT",
              font=small, fill=colors["white"])
    draw.text((224, 50), f"ACC {as_float(GPS_LAST.get('acc')):.0f}m",
              font=tiny, fill=colors["dim"])
    coords = (f"{float(GPS_LAST['lat']):.4f},{float(GPS_LAST['lon']):.4f}"
              if usable else "NO POSITION")
    draw.text((169, 56), coords, font=tiny, fill=colors["cyan"])

    # Quality, signal trace and upload queue.
    scores = [confidence(item) for item in SEEN.values()]
    quality = round(sum(scores) / len(scores)) if scores else 0
    for index, label in enumerate(("QUALITY", "SIGNAL", "QUEUE")):
        y = 67 + index * 16
        draw.text((6, y + 2), label, font=small, fill=colors["dim"])
        draw.rounded_rectangle((64, y, 314, y + 12), radius=3,
                               fill=colors["panel"], outline=colors["dim"])
    _bar(draw, 67, 70, 244, 6, quality / 100.0,
         colors["green"] if quality >= 60 else colors["amber"],
         colors["hi"])
    trace = RSSI_HISTORY[-24:]
    if len(trace) >= 2:
        points = []
        for index, rssi in enumerate(trace):
            x = 67 + int(index * 244 / (len(trace) - 1))
            y = 93 - int((max(-100, min(-30, rssi)) + 100) * 8 / 70)
            points.append((x, y))
        draw.line(points, fill=colors["cyan"], width=2)
    else:
        draw.line((67, 89, 311, 89), fill=colors["dim"], width=2)
    queue = counts["wigle"] + counts["wdg"]
    _bar(draw, 67, 102, 244, 6, min(1.0, queue / 10.0),
         colors["amber"] if queue else colors["green"], colors["hi"])

    # Action grid: four columns, three rows; all twelve actions stay visible.
    for index, label in enumerate(MENU):
        col, row = index % 4, index // 4
        x = 3 + col * 79
        y = 113 + row * 14
        active = index == selected
        draw.rounded_rectangle(
            (x, y, x + 77, y + 12), radius=2,
            fill=colors["hi"] if active else colors["panel"],
            outline=colors["green"] if active else colors["dim"],
            width=1,
        )
        if active:
            draw.rectangle((x, y + 1, x + 2, y + 11), fill=colors["green"])
        text = f"{index + 1:02d} {label}"
        draw.text((x + 5, y + 2), _fit(draw, text, 68, small), font=small,
                  fill=colors["white"] if active else colors["dim"])

    # Footer mirrors the text screen's telemetry.
    token = token_state()
    footer = (f"{gps_indicator():9} {adapter_tag():9} {ble_indicator():7} "
              f"W{counts['wigle']}D{counts['wdg']} {token}")
    draw.text((5, 155), _fit(draw, footer, 310, small), font=small,
              fill=colors["white"])
    return img


def show_dashboard(api, selected: int) -> None:
    """Prefer the rich frame, but keep the original text screen as fallback."""
    image_api = getattr(api, "image", None)
    if callable(image_api):
        try:
            frame = dashboard_frame(selected)
            if frame is not None and image_api(frame):
                return
        except (OSError, TypeError, ValueError):
            pass
    api.screen(TITLE, dashboard_lines(selected), status_footer())


def run(api) -> None:
    stored = load_state()
    LIVE["iface"] = stored.get("iface") or default_adapter()
    # airodump never survives a payload exit or reboot, so never inherit it.
    stale_prefix = str(stored.get("prefix") or "")
    if stale_prefix:
        sweep_orphans(stale_prefix)
    clear_pid()
    LIVE.update({
        "running": False, "pid": 0, "note": "", "last_upload": "",
        "csv": "", "prefix": "", "adapter_test": "", "source": "",
        "orig_mode": "", "ble": False, "ble_note": "", "last_scan": 0.0,
        "restarts": 0,
    })
    save_state()

    def show_upload(text: str) -> None:
        api.screen("WARDRIVE UPLOAD", [text[:42]], "UPLOADING")

    def cancelled() -> bool:
        return api.read_key(0) in ("esc", "bs")

    def upload_action(target: str) -> None:
        label = {"wigle": "WIGLE", "wdg": "WDG", "both": "BOTH"}[target]
        LIVE["last_upload"] = label + "..."
        result = upload(target, progress=show_upload, cancel=cancelled)
        LIVE["last_upload"] = result[:24]
        api.message([result], seconds=6)

    selected = 0
    last_gps = 0.0
    last_poll = 0.0
    last_ble = 0.0
    last_status = 0.0
    fix: dict | None = None
    while True:
        now = time.monotonic()
        # GPS is the slowest probe. Sample it in the background (often while
        # acquiring, then backing off) so a slow gpspipe read never freezes the
        # dashboard; the fix is read back from GPS_LAST when it arrives.
        if now - last_gps >= gps_interval():
            if start_gps_poll():
                last_gps = now
        drain_gps_poll()
        fix = refresh_hardware()
        if now - last_poll >= 3:
            if LIVE.get("running"):
                previous_note = LIVE.get("note", "")
                scan_tick(fix)
                if LIVE.get("note") and LIVE["note"] != previous_note:
                    api.message([LIVE["note"]], seconds=3)
            last_poll = now
        if LIVE.get("ble") and now - last_ble >= BLE_MIN_INTERVAL:
            if start_ble_scan():
                last_ble = now
        ble_rows = drain_ble_scan()
        if ble_rows:
            # Never reuse a fix that has gone stale since the last GPS
            # poll; that would tag new BLE devices with an old position.
            point = fix if fix and gps_usable() else None
            collect(point, ble_rows)
            write_wigle()
            BLE_LAST["devices"] = len(ble_rows)
            BLE_LAST["seen"] = time.monotonic()
        if now - last_status >= 3:
            write_status()
            last_status = now
        show_dashboard(api, selected)
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            if LIVE.get("running"):
                api.message([stop_scan()], seconds=2)
            power_gps_cap(False)
            return
        # Two-column grid, matching launcher.navigate(): F/X change rows and
        # Z/C change columns. C is not an activation key.
        if key in ("f", "k", "up"):
            selected = (selected - 2) % len(MENU)
        elif key in ("x", "j", "down"):
            selected = (selected + 2) % len(MENU)
        elif key in ("z", "h", "left"):
            selected = (selected - 1) % len(MENU)
        elif key in ("c", "l", "right"):
            selected = (selected + 1) % len(MENU)
        elif key and key.isdigit():
            index = int(key) - 1
            if 0 <= index < len(MENU):
                selected = index
                key = "ok"
        if key not in ("ok", "enter"):
            continue
        if selected == 0:
            if LIVE.get("running"):
                api.message([stop_scan()], seconds=2)
            else:
                api.message([start_scan(LIVE["iface"])], seconds=2)
        elif selected == 1:
            LIVE["iface"] = choose_adapter(api)
        elif selected == 2:
            ble_toggle(api)
        elif selected == 3:
            capture_settings(api)
        elif selected == 4:
            test_adapter(api)
        elif selected == 5:
            gps_status(api)
        elif selected == 6:
            upload_action("wigle")
        elif selected == 7:
            upload_action("wdg")
        elif selected == 8:
            upload_action("both")
        elif selected == 9:
            import_data(api)
        elif selected == 10:
            api_keys(api)
        elif selected == 11:
            save_to_case(api)
