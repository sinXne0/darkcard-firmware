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
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

TITLE = "Wardrive"
VERSION = "1.4.2"

# A process may be restarted quickly during one drive. A counter keeps capture
# and CSV paths unique even when two actions land in the same second.
_COUNTER = 0
_STARTING = False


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

WIGLE_URL = "https://api.wigle.net/api/v2/file/upload"
WDG_URL = "https://wdgwars.pl/api/upload-csv"
HEADER = [
    "MAC", "SSID", "AuthMode", "FirstSeen", "Channel", "Frequency", "RSSI",
    "CurrentLatitude", "CurrentLongitude", "AltitudeMeters", "AccuracyMeters",
    "RCOIs", "MfgrId", "Type",
]

# Runtime-only state; nothing here is written at import time.
LIVE = {
    "iface": "", "prefix": "", "csv": "", "running": False,
    "adapter_test": "", "pid": 0, "note": "", "last_upload": "",
}
SEEN: dict[str, dict] = {}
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
MENU = [
    "START/STOP SCAN", "SELECT ADAPTER", "TEST ADAPTER", "GPS STATUS",
    "WIGLE UPLOAD", "WDG UPLOAD", "UPLOAD BOTH", "API KEYS",
]


# -- persistence -----------------------------------------------------------

def ensure_dirs() -> None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        FILES.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def load_config() -> dict:
    try:
        value = json.loads(CONFIG.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return {}
    except (OSError, ValueError):
        return {}
    # Hand-edited or older configs can hold numbers/lists; keep the UI and
    # upload paths from crashing on values that should be strings.
    for key in ("wigle_api_name", "wigle_api_token", "wigle_token",
                "wdgwars_key", "wigle", "wdg_key", "wdg"):
        if value.get(key) is not None:
            value[key] = str(value[key])
    return value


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


def command_ok(command: str) -> bool:
    """Return True when a shell command exits zero, hiding its output."""
    return os.system(command + " >/dev/null 2>&1") == 0


def command_exists(name: str) -> bool:
    return command_ok(f"command -v {quote(name)}")


def read_pid() -> int:
    try:
        return int(PID.read_text().strip())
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


def mac_ok(value: str) -> bool:
    parts = value.lower().split(":")
    digits = "0123456789abcdef"
    return (len(parts) == 6 and
            all(len(p) == 2 and all(c in digits for c in p) for p in parts))


def frequency(channel: str) -> str:
    ch = as_int(channel)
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


def interfaces() -> list[str]:
    output = os.popen("iw dev 2>/dev/null").read()
    found = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Interface "):
            parts = line.split()
            if len(parts) > 1:
                found.append(parts[1])
    return found or ["wlan0"]


def default_adapter() -> str:
    names = interfaces()
    for name in names:
        if name.startswith("wlan") and name != "wlan0":
            return name
    return names[0]


def set_monitor(iface: str, enabled: bool) -> bool:
    """Force a known interface mode and verify it before returning."""
    name = quote(iface)
    change = (f"sudo -n iw dev {name} set monitor none" if enabled else
              f"sudo -n iw dev {name} set type managed")
    ok = command_ok(
        f"sudo -n ip link set {name} down && {change} && "
        f"sudo -n ip link set {name} up"
    )
    if not ok:
        return False
    wanted = "monitor" if enabled else "managed"
    return adapter_info(iface).get("mode", "") == wanted


def adapter_info(iface: str) -> dict:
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
    changed = info.get("mode") != "monitor"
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
        set_monitor(iface, False)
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


def refresh_hardware() -> dict | None:
    """Sample GPS and adapter state once per menu refresh."""
    fix = poll_gps()
    HARDWARE.update(adapter_info(LIVE.get("iface") or default_adapter()))
    return fix


# -- GPS -------------------------------------------------------------------

def power_gps_cap() -> bool:
    """Enable the LoRa+GNSS cap before asking gpsd for reports.

    The udev rule gives the `gpio` group write access to the LED-class sysfs
    node, so the unprivileged payload can do this directly. A miss must never
    break the UI; GPS STATUS reports the rail state for diagnosis.
    """
    global _CAP_POWERED
    if _CAP_POWERED:
        return True
    try:
        CAP_POWER.write_text("1\n", encoding="ascii")
        _CAP_POWERED = True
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
    # Socket-activated gpsd needs time to open ttyS0 and recognise NMEA; -x
    # keeps the sample window open even when only a few reports arrive. -n caps
    # it once data is flowing. Both stay below the outer timeout so a wedged
    # daemon can never freeze the menu.
    output = os.popen("timeout 7 gpspipe -w -n 32 -x 5 2>&1").read()
    fix = None
    saw_report = False
    saw_error = False
    for line in output.splitlines():
        if not line.startswith("{"):
            if "gpsd" in line.lower() or "refused" in line.lower():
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
            try:
                epx = float(report.get("epx") or 0.0)
                epy = float(report.get("epy") or 0.0)
                alt = float(report.get("alt") or 0.0)
            except (TypeError, ValueError):
                epx, epy, alt = 0.0, 0.0, 0.0
            fix = {
                "lat": lat, "lon": lon,
                "alt": alt if -1000 <= alt <= 20000 else 0.0,
                "acc": max(epx, epy) if 0 <= max(epx, epy) <= 1000 else 0.0,
            }
    now = time.monotonic()
    GPS_LAST["daemon"] = 0.0 if saw_error else 1.0
    if fix:
        GPS_LAST.update(fix)
        GPS_LAST["seen"] = now
        return fix
    if saw_report:
        GPS_LAST["seen"] = now
    return None


def gps_fresh() -> bool:
    # A freshly booted device has a monotonic clock near zero. Without the
    # explicit "never seen" guard, the first 20s would look like a live fix.
    seen = float(GPS_LAST.get("seen", 0.0))
    return seen > 0 and time.monotonic() - seen <= 20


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

def capture_rows(prefix: str | None = None) -> list[dict]:
    prefix = prefix if prefix is not None else LIVE.get("prefix", "")
    if not prefix:
        return []
    base = Path(prefix)
    rows: list[dict] = []
    # airodump rotates to -02.csv, -03.csv ... when a capture restarts.
    for path in sorted(base.parent.glob(base.name + "-*.csv")):
        try:
            if path.stat().st_size > 8_000_000:
                continue
            with path.open("r", encoding="utf-8", errors="replace",
                           newline="") as handle:
                for row in csv.reader(handle):
                    if len(rows) >= 20000:
                        return rows
                    if not row:
                        continue
                    first = row[0].strip().lower()
                    if first == "bssid":
                        continue
                    if first.startswith("station mac"):
                        break
                    if len(row) < 14 or not mac_ok(first):
                        continue
                    rows.append({
                        "bssid": first,
                        "ssid": row[13].strip(),
                        "privacy": row[5].strip(),
                        "auth": row[7].strip(),
                        "channel": row[3].strip(),
                        "power": row[8].strip(),
                    })
        except OSError:
            continue
    return rows


def apply_fix(item: dict, point: dict) -> None:
    """Backfill coordinates when GNSS acquires a fix after an AP was seen."""
    if point.get("lat") is None or item.get("lat") not in ("", None):
        return
    item["lat"] = point.get("lat", "")
    item["lon"] = point.get("lon", "")
    item["alt"] = point.get("alt", "")
    item["acc"] = point.get("acc", "")


def collect(fix: dict | None) -> int:
    point = fix or {}
    for row in capture_rows():
        mac = row["bssid"]
        power = as_int(row["power"])
        current = SEEN.get(mac)
        if current is None:
            current = {
                "ssid": row["ssid"],
                "caps": capabilities(row["privacy"], row["auth"]),
                "first": utc_now(),
                "channel": row["channel"],
                "freq": frequency(row["channel"]),
                "rssi": power,
                "lat": "", "lon": "", "alt": "", "acc": "",
            }
            SEEN[mac] = current
        elif power > current["rssi"]:
            current["rssi"] = power
            current["channel"] = row["channel"]
            current["freq"] = frequency(row["channel"])
        apply_fix(current, point)
    return len(SEEN)


def write_wigle() -> Path:
    """Rewrite one stable CSV per scan, atomically, instead of making copies."""
    ensure_dirs()
    path = Path(LIVE.get("csv") or "")
    if path.parent != FILES or not path.name.startswith("wd-"):
        path = FILES / f"wd-{unique_stamp()}.csv"
        LIVE["csv"] = str(path)
    tmp = Path(str(path) + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow([
            "WigleWifi-1.6", "appRelease=" + VERSION, "model=CardputerZero",
            "release=Kali", "device=darkcard", "display=320x170",
            "board=CM0", "brand=DarkCard", "star=Sol", "body=3", "subBody=0",
        ])
        writer.writerow(HEADER)
        for mac, item in SEEN.items():
            writer.writerow([
                mac, item["ssid"], item["caps"], item["first"],
                item["channel"], item["freq"], item["rssi"],
                item["lat"], item["lon"], item["alt"], item["acc"],
                "", "", "WIFI",
            ])
    os.replace(tmp, path)
    return path


def start_scan(iface: str) -> str:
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
        if not command_exists("airodump-ng"):
            LIVE["adapter_test"] = "NO TOOL"
            save_state()
            return "NO AIRODUMP"
        if not set_monitor(iface, True):
            LIVE["adapter_test"] = "MON FAIL"
            save_state()
            return f"MONITOR FAIL {iface}"
        prefix = str(DATA / f"capture-{unique_stamp()}")
        LIVE.update({
            "iface": iface, "prefix": prefix,
            "csv": str(FILES / f"wd-{unique_stamp()}.csv"),
            "running": True, "pid": 0, "note": "", "adapter_test": "",
        })
        SEEN.clear()
        scan_tick.last_count = -1
        scan_tick.last_write = 0.0
        save_state()
        command = (
            f"sudo -n airodump-ng --write {quote(prefix)} --output-format csv "
            f"--band abg {quote(iface)} > {quote(LOG)} 2>&1 "
            f"& echo $! > {quote(PID)}"
        )
        os.system(command)
        time.sleep(1.0)
        pid = read_pid()
        if not alive(pid):
            set_monitor(iface, False)
            LIVE.update({"running": False, "pid": 0, "note": "SCAN FAILED"})
            save_state()
            return f"SCAN FAILED {iface}"
        LIVE["pid"] = pid
        save_state()
        return "SCANNING " + iface
    finally:
        _STARTING = False


def stop_scan() -> str:
    prefix = LIVE.get("prefix", "")
    pid = read_pid() or as_int(LIVE.get("pid"))
    if pid and alive(pid):
        command_ok(f"sudo -n kill {pid}")
        for _ in range(20):
            if not alive(pid):
                break
            time.sleep(0.1)
    # Killing the sudo wrapper can leave the root-owned airodump child alive.
    # Always sweep by capture prefix before touching the interface mode.
    if prefix:
        command_ok("sudo -n pkill -f " + quote("airodump-ng.*" + prefix))
    try:
        PID.unlink()
    except OSError:
        pass
    restored = True
    if LIVE.get("iface"):
        restored = set_monitor(LIVE["iface"], False)
    LIVE["running"] = False
    LIVE["pid"] = 0
    if not restored:
        LIVE["note"] = "MODE CHECK"
    if SEEN:
        write_wigle()
    save_state()
    return "SCAN STOPPED" if restored else "SCAN STOPPED/MODE?"


def scan_tick(fix: dict | None = None) -> None:
    if not LIVE.get("running"):
        return
    pid = as_int(LIVE.get("pid"))
    if pid and not alive(pid):
        if LIVE.get("iface"):
            set_monitor(LIVE["iface"], False)
        LIVE.update({"running": False, "pid": 0, "note": "SCAN ENDED"})
        if SEEN:
            write_wigle()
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

def csv_files() -> list[Path]:
    if not FILES.exists():
        return []
    return sorted(FILES.glob("wd-*.csv"))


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
    return str(cfg.get("wdgwars_key") or cfg.get("wdg_key") or
               cfg.get("wdg") or "").strip()


def upload_one(path: Path, target: str, cfg: dict) -> str:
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
        "User-Agent": "DarkCard-Wardrive/1.2",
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
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            status = getattr(response, "status", 200)
            text = response.read(8192).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return f"FAIL HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"FAIL {type(exc).__name__}"
    low = text.lower().replace(" ", "")
    wanted = '"success":true' if target == "wigle" else '"ok":true'
    rejected = '"success":false' if target == "wigle" else '"ok":false'
    if rejected in low:
        return "FAIL REJECTED"
    if wanted not in low and not (200 <= status <= 299):
        return f"FAIL HTTP {status}"
    marker = ".wigle.uploaded" if target == "wigle" else ".wdg.uploaded"
    try:
        Path(str(path) + marker).write_text("ok\n", encoding="utf-8")
    except OSError:
        return "FAIL MARKER"
    return "OK"


def upload(target: str, all_files: bool = False, progress=None) -> str:
    # A marker written during an active scan would be stale the moment the
    # next tick rewrites the same CSV. Stop first and start a fresh file later.
    if LIVE.get("running"):
        stop_scan()
        LIVE["csv"] = ""
        save_state()
    cfg = load_config()

    def has_key(name: str) -> bool:
        if name == "wigle":
            return bool(wigle_credential(cfg))
        return bool(wdg_credential(cfg))

    if target in ("wigle", "both") and not has_key("wigle"):
        return "NO WIGLE TOKEN"
    if target in ("wdg", "both") and not has_key("wdg"):
        return "NO WDG API KEY"
    targets = ["wigle", "wdg"] if target == "both" else [target]
    results = []
    for name in targets:
        choices = pending_files(name)
        if not all_files:
            choices = choices[-1:]
        if not choices:
            results.append(name.upper() + ":NONE")
            continue
        ok = 0
        errors = []
        for index, path in enumerate(choices, 1):
            if callable(progress):
                progress(f"{name.upper()} {index}/{len(choices)} "
                         f"{path.name[:14]}")
            result = upload_one(path, name, cfg)
            if result == "OK":
                ok += 1
            else:
                errors.append(result)
        if ok == len(choices):
            results.append(f"{name.upper()}:{ok}/{len(choices)} OK")
        elif ok:
            results.append(f"{name.upper()}:{ok}/{len(choices)} {errors[0]}")
        else:
            results.append(f"{name.upper()}:FAIL {errors[0]}")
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


def token_state() -> str:
    """Show whether upload credentials exist, never the credentials."""
    cfg = load_config()
    wigle = "SET" if wigle_credential(cfg) else "-"
    wdg = "SET" if (cfg.get("wdgwars_key") or cfg.get("wdg_key") or
                    cfg.get("wdg")) else "-"
    return f"KEY W:{wigle:3} D:{wdg:3}"


def menu_cell(index: int, selected: int) -> str:
    marker = ">" if index == selected else " "
    return f"{marker}{index + 1} {MENU[index]:<16}"


def dashboard_lines(selected: int) -> list[str]:
    """Live status strip plus a compact two-column action grid.

    PayloadAPI.screen() only allows eight lines of 42 characters and a short
    footer, so telemetry and all upload actions share one screen. Number keys
    still jump straight to any action.
    """
    iface = LIVE.get("iface") or default_adapter()
    mode = "LIVE" if LIVE.get("running") else (
        "ERR" if LIVE.get("note") else "IDLE")
    lines = [
        f"{mode:4} {iface[:9]:9} AP {len(SEEN):04d} [{selected + 1}]",
        f"{gps_indicator():9} {gps_label()[:18]:18}",
        f"IF {iface[:9]:9} {str(HARDWARE.get('mode') or '?')[:5]:5} "
        f"{adapter_tag()[:9]:9} F{len(csv_files()):02d}",
        (token_state() + "  LAST " +
         str(LIVE.get("last_upload") or "-")[:12])[:42],
    ]
    for row in range(4):
        lines.append(menu_cell(row * 2, selected) +
                     menu_cell(row * 2 + 1, selected))
    return lines[:8]


def status_footer() -> str:
    iface = LIVE.get("iface") or default_adapter()
    files = len(csv_files()) if FILES.exists() else 0
    if LIVE.get("note"):
        return (f"{gps_indicator():9} {LIVE['note'][:14]:14} "
                f"{iface[:9]:9} F{files:02d}")
    state = "LIVE" if LIVE.get("running") else "IDLE"
    return (f"{gps_indicator():9} {state:4} {iface[:9]:9} "
            f"{adapter_tag():8} F{files:02d}")


def run(api) -> None:
    stored = load_state()
    LIVE["iface"] = stored.get("iface") or default_adapter()
    # airodump never survives a payload exit or reboot, so never inherit it.
    LIVE.update({
        "running": False, "pid": 0, "note": "", "last_upload": "",
        "csv": "", "prefix": "", "adapter_test": "",
    })
    save_state()

    def show_upload(text: str) -> None:
        api.screen("WARDRIVE UPLOAD", [text[:42]], "UPLOADING")

    def upload_action(target: str, all_files: bool = False) -> None:
        label = {"wigle": "WIGLE", "wdg": "WDG", "both": "BOTH"}[target]
        if LIVE.get("running"):
            api.message([stop_scan()], seconds=2)
            LIVE["csv"] = ""
            save_state()
        LIVE["last_upload"] = label + "..."
        result = upload(target, all_files=all_files, progress=show_upload)
        LIVE["last_upload"] = result[:24]
        api.message([result], seconds=6 if all_files else 4)

    selected = 0
    last_poll = 0.0
    while True:
        now = time.monotonic()
        if now - last_poll > 3:
            fix = refresh_hardware()
            if LIVE.get("running"):
                previous_note = LIVE.get("note", "")
                scan_tick(fix)
                if LIVE.get("note") and LIVE["note"] != previous_note:
                    api.message([LIVE["note"]], seconds=3)
            last_poll = now
        api.screen(TITLE, dashboard_lines(selected), status_footer())
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            if LIVE.get("running"):
                api.message([stop_scan()], seconds=2)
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
            test_adapter(api)
        elif selected == 3:
            gps_status(api)
        elif selected == 4:
            upload_action("wigle")
        elif selected == 5:
            upload_action("wdg")
        elif selected == 6:
            upload_action("both", all_files=True)
        elif selected == 7:
            api_keys(api)
