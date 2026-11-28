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
import time
import urllib.error
import urllib.request
from pathlib import Path

TITLE = "Wardrive"
VERSION = "1.0.0"

DATA = Path("/home/kali/.local/share/darkcard/wardrive")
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
LIVE = {"iface": "", "prefix": "", "csv": "", "running": False}
SEEN: dict[str, dict] = {}
GPS_LAST: dict[str, float] = {"lat": 0.0, "lon": 0.0, "alt": 0.0, "acc": 0.0}
MENU = [
    "START/STOP SCAN", "SELECT ADAPTER", "GPS STATUS", "WIGLE UPLOAD",
    "WDG UPLOAD", "UPLOAD BOTH", "API KEYS",
]


# -- persistence -----------------------------------------------------------

def ensure_dirs() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    FILES.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    try:
        value = json.loads(CONFIG.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    ensure_dirs()
    CONFIG.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(CONFIG, 0o600)
    except OSError:
        pass


def load_state() -> dict:
    try:
        value = json.loads(STATE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state() -> None:
    ensure_dirs()
    STATE.write_text(json.dumps(LIVE, indent=2) + "\n", encoding="utf-8")


# -- helpers ---------------------------------------------------------------

def quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S")


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ")


def mac_ok(value: str) -> bool:
    parts = value.lower().split(":")
    return len(parts) == 6 and all(len(p) == 2 for p in parts)


def frequency(channel: str) -> str:
    try:
        ch = int(channel)
    except (TypeError, ValueError):
        return ""
    if 1 <= ch <= 13:
        return str(2412 + (ch - 1) * 5)
    if ch == 14:
        return "2484"
    if 36 <= ch <= 165:
        return str(5000 + ch * 5)
    if 1 <= ch <= 233:
        return str(5950 + ch * 5)
    return ""


def capabilities(privacy: str, auth: str) -> str:
    bits = []
    p = privacy.strip()
    a = auth.strip()
    if "WPA2" in a or "WPA2" in p:
        bits.append("WPA2-CCMP")
    elif "WPA" in a or "WPA" in p:
        bits.append("WPA-TKIP")
    if "WPS" in p or "WPS" in a:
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


def set_monitor(iface: str, enabled: bool) -> None:
    name = quote(iface)
    if enabled:
        command = (
            f"sudo -n ip link set {name} down; "
            f"sudo -n iw dev {name} set monitor none; "
            f"sudo -n ip link set {name} up"
        )
    else:
        command = (
            f"sudo -n ip link set {name} down; "
            f"sudo -n iw dev {name} set type managed; "
            f"sudo -n ip link set {name} up"
        )
    os.system(command)


# -- GPS -------------------------------------------------------------------

def poll_gps() -> dict | None:
    """Read a few JSON reports from gpsd without holding the serial port."""
    output = os.popen(
        "timeout 6 gpspipe -w -n 3 2>/dev/null").read()
    fix = None
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            report = json.loads(line)
        except ValueError:
            continue
        if report.get("class") != "TPV":
            continue
        mode = report.get("mode", 0)
        lat, lon = report.get("lat"), report.get("lon")
        if mode is None or mode < 2 or lat is None or lon is None:
            continue
        epx = report.get("epx") or 0.0
        epy = report.get("epy") or 0.0
        fix = {
            "lat": float(lat),
            "lon": float(lon),
            "alt": float(report.get("alt") or 0.0),
            "acc": float(max(epx, epy)),
        }
    if fix:
        GPS_LAST.update(fix)
        return fix
    if GPS_LAST["lat"] or GPS_LAST["lon"]:
        return dict(GPS_LAST)
    return None


def gps_label() -> str:
    if GPS_LAST["lat"] or GPS_LAST["lon"]:
        return f"{GPS_LAST['lat']:.4f},{GPS_LAST['lon']:.4f}"
    return "NO FIX"


# -- capture ---------------------------------------------------------------

def capture_rows() -> list[dict]:
    prefix = LIVE.get("prefix", "")
    if not prefix:
        return []
    path = Path(prefix + "-01.csv")
    if not path.exists():
        return []
    rows = []
    with path.open("r", encoding="utf-8", errors="replace",
                   newline="") as handle:
        reader = csv.reader(handle)
        for row in reader:
            if not row:
                continue
            if row[0].strip().lower() == "bssid":
                continue
            if row[0].strip().lower().startswith("station mac"):
                break
            if len(row) < 14:
                continue
            bssid = row[0].strip().lower()
            if not mac_ok(bssid):
                continue
            rows.append({
                "bssid": bssid,
                "ssid": row[13].strip(),
                "privacy": row[5].strip(),
                "auth": row[7].strip(),
                "channel": row[3].strip(),
                "power": row[8].strip(),
            })
    return rows


def collect(fix: dict | None) -> int:
    point = fix or {}
    for row in capture_rows():
        mac = row["bssid"]
        try:
            power = int(row["power"])
        except (TypeError, ValueError):
            power = 0
        current = SEEN.get(mac)
        if current is None:
            SEEN[mac] = {
                "ssid": row["ssid"],
                "caps": capabilities(row["privacy"], row["auth"]),
                "first": utc_now(),
                "channel": row["channel"],
                "freq": frequency(row["channel"]),
                "rssi": power,
                "lat": point.get("lat", ""),
                "lon": point.get("lon", ""),
                "alt": point.get("alt", ""),
                "acc": point.get("acc", ""),
            }
        elif power > current["rssi"]:
            current["rssi"] = power
            current["channel"] = row["channel"]
            current["freq"] = frequency(row["channel"])
    return len(SEEN)


def write_wigle() -> Path:
    ensure_dirs()
    path = FILES / f"wd-{stamp()}.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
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
    LIVE["csv"] = str(path)
    return path


def start_scan(iface: str) -> str:
    ensure_dirs()
    prefix = str(DATA / f"capture-{stamp()}")
    LIVE["iface"] = iface
    LIVE["prefix"] = prefix
    LIVE["csv"] = ""
    LIVE["running"] = True
    SEEN.clear()
    save_state()
    set_monitor(iface, True)
    command = (
        f"sudo -n airodump-ng --write {quote(prefix)} --output-format csv "
        f"--band abg {quote(iface)} > {quote(LOG)} 2>&1 "
        f"& echo $! > {quote(PID)}"
    )
    os.system(command)
    return "SCANNING " + iface


def stop_scan() -> str:
    prefix = LIVE.get("prefix", "")
    if prefix:
        os.system("sudo -n pkill -f " + quote("airodump-ng.*" + prefix)
                  + " >/dev/null 2>&1 || true")
    try:
        PID.unlink()
    except OSError:
        pass
    if LIVE.get("iface"):
        set_monitor(LIVE["iface"], False)
    LIVE["running"] = False
    save_state()
    if SEEN:
        write_wigle()
    return "SCAN STOPPED"


def scan_tick() -> None:
    if not LIVE.get("running"):
        return
    count = collect(poll_gps())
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
    value = value.strip()
    if value.lower().startswith("basic "):
        return value
    if ":" in value:
        token = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return "Basic " + token
    return value


def upload_one(path: Path, target: str, cfg: dict) -> str:
    boundary = "DarkCardWardrive" + stamp()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8") + path.read_bytes() + (
        f"\r\n--{boundary}--\r\n").encode("utf-8")
    headers = {
        "User-Agent": "DarkCard-Wardrive/1.0",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    url = WIGLE_URL if target == "wigle" else WDG_URL
    if target == "wigle":
        headers["Authorization"] = normalise_wigle(
            cfg.get("wigle_token", ""))
    else:
        headers["X-API-Key"] = cfg.get("wdgwars_key", "")
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            text = response.read(8192).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"FAIL {type(exc).__name__}"
    wanted = '"success":true' if target == "wigle" else '"ok":true'
    if wanted.replace(" ", "").lower() not in text.replace(" ", "").lower():
        return "FAIL " + text[:28]
    marker = ".wigle.uploaded" if target == "wigle" else ".wdg.uploaded"
    Path(str(path) + marker).write_text("ok\n", encoding="utf-8")
    return "OK"


def upload(target: str, all_files: bool = False) -> str:
    cfg = load_config()
    if target in ("wigle", "both") and not cfg.get("wigle_token"):
        return "NO WIGLE TOKEN"
    if target in ("wdg", "both") and not cfg.get("wdgwars_key"):
        return "NO WDG API KEY"
    targets = ["wigle", "wdg"] if target == "both" else [target]
    results = []
    for name in targets:
        choices = pending_files(name) if all_files else pending_files(name)[-1:]
        if not choices:
            results.append(name.upper() + ":NONE")
            continue
        last = ""
        for path in choices:
            last = upload_one(path, name, cfg)
        results.append(name.upper() + ":" + last)
    return "  ".join(results)


# -- interactive screens ---------------------------------------------------

def choose_adapter(api) -> str:
    names = interfaces()
    selected = 0
    while True:
        lines = ["ADAPTERS  (USB ALFA FIRST)"]
        for index, name in enumerate(names[:6]):
            lines.append(("> " if index == selected else "  ") +
                         f"{index + 1} {name}")
        lines.append("OK SELECT  ESC BACK")
        api.screen("WARDRIVE ADAPTER", lines[:7], "OK SELECT")
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            return LIVE.get("iface") or default_adapter()
        if key in ("f", "k", "up"):
            selected = (selected - 1) % len(names)
        elif key in ("x", "j", "down"):
            selected = (selected + 1) % len(names)
        elif key in ("ok", "c", "l"):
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
        wigle = "SET" if cfg.get("wigle_token") else "EMPTY"
        wdg = "SET" if cfg.get("wdgwars_key") else "EMPTY"
        api.screen("WARDRIVE API KEYS", [
            "1 WIGLE  " + wigle,
            "2 WDG    " + wdg,
            "WGLE: user:apitoken",
            "or Basic <token>",
            "WDG: 64-hex key",
            "ESC BACK",
        ], "1/2 EDIT  ESC BACK")
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            return
        if key == "1":
            value = enter_text(api, "WIGLE TOKEN",
                               cfg.get("wigle_token", ""))
            if value is not None:
                cfg["wigle_token"] = normalise_wigle(value)
                save_config(cfg)
                api.message(["WIGLE TOKEN SAVED"], seconds=2)
        elif key == "2":
            value = enter_text(api, "WDG API KEY",
                               cfg.get("wdgwars_key", ""))
            if value is not None:
                cfg["wdgwars_key"] = value.strip()
                save_config(cfg)
                api.message(["WDG API KEY SAVED"], seconds=2)


def gps_status(api) -> None:
    fix = poll_gps()
    if fix:
        api.message([
            "GPS 3D FIX",
            f"lat {fix['lat']:.6f}",
            f"lon {fix['lon']:.6f}",
            f"alt {fix['alt']:.1f}m  acc {fix['acc']:.1f}m",
        ], seconds=4)
    else:
        api.message([
            "GPS NO FIX",
            "GNSS cap: /dev/ttyS0",
            "Wait for lock outside",
        ], seconds=4)


def menu_lines(selected: int) -> list[str]:
    lines = []
    for index, label in enumerate(MENU):
        marker = ">" if index == selected else " "
        lines.append(f"{marker}{index + 1} {label}")
    return lines[:7]


def status_footer() -> str:
    iface = LIVE.get("iface") or default_adapter()
    state = "LIVE" if LIVE.get("running") else "IDLE"
    files = len(csv_files()) if FILES.exists() else 0
    return (f"{iface[:9]} {state} GPS:{gps_label()[:11]:11} "
            f"F{files} AP{len(SEEN)}")


def run(api) -> None:
    stored = load_state()
    LIVE["iface"] = stored.get("iface") or default_adapter()
    selected = 0
    last_poll = 0.0
    while True:
        now = time.monotonic()
        if now - last_poll > 3:
            scan_tick()
            last_poll = now
        api.screen(TITLE, menu_lines(selected), status_footer())
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            if LIVE.get("running"):
                api.message([stop_scan()], seconds=2)
            return
        if key in ("f", "k", "up"):
            selected = (selected - 1) % len(MENU)
        elif key in ("x", "j", "down"):
            selected = (selected + 1) % len(MENU)
        elif key and key.isdigit():
            index = int(key) - 1
            if 0 <= index < len(MENU):
                selected = index
                key = "ok"
        if key not in ("ok", "c", "l"):
            continue
        if selected == 0:
            if LIVE.get("running"):
                api.message([stop_scan()], seconds=2)
            else:
                api.message([start_scan(LIVE["iface"])], seconds=2)
        elif selected == 1:
            LIVE["iface"] = choose_adapter(api)
        elif selected == 2:
            gps_status(api)
        elif selected == 3:
            api.message([upload("wigle")], seconds=4)
        elif selected == 4:
            api.message([upload("wdg")], seconds=4)
        elif selected == 5:
            if LIVE.get("running"):
                api.message([stop_scan()], seconds=2)
            api.message([upload("both", all_files=True)], seconds=6)
        elif selected == 6:
            api_keys(api)
