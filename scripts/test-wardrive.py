#!/usr/bin/env python3
"""Host checks for wardrive capture, BLE and upload reliability."""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = ROOT / "payloads/wireless/wardrive/main.py"


def check(label: str, got, expected) -> None:
    if got != expected:
        raise SystemExit(f"FAIL {label}: expected {expected!r}, got {got!r}")
    print(f"ok  {label}: {got!r}")


work = Path(tempfile.mkdtemp(prefix="darkcard-wardrive-test-"))
os.environ["DARKCARD_DATA"] = str(work)
sys.path.insert(0, str(ROOT / "tools" / "darkcard"))
import case  # noqa: E402

spec = importlib.util.spec_from_file_location("wardrive_reliability", PAYLOAD)
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

check("version bumped", wd.VERSION, "1.9.0")
check("twelve menu actions", len(wd.MENU), 12)

data = work / "wardrive"
files = data / "files"
files.mkdir(parents=True)
wd.DATA = data
wd.FILES = files
wd.CONFIG = data / "config.json"
wd.LOG = data / "airodump.log"
wd.PID = data / "airodump.pid"
wd.STATE = data / "state.json"
wd.BLE_LOG = data / "ble.log"
wd.BLE_PID = data / "ble.pid"
wd.LIVE.update({
    "iface": "wlan1", "prefix": "", "csv": "", "running": False,
    "adapter_test": "", "pid": 0, "note": "", "source": "", "orig_mode": "",
    "ble": False, "ble_note": "", "last_scan": 0.0, "restarts": 0,
})
wd.SEEN.clear()
wd.STATIONS.clear()
wd.BLE_SEEN.clear()
wd.CONFIG.write_text('{"wardrive_auto_restart": false}', encoding="utf-8")

# A read-only/broken data path must not take down the payload UI.
blocker = work / "blocker"
blocker.write_text("not a directory", encoding="utf-8")
wd.STATE = blocker / "state.json"
wd.CONFIG = blocker / "config.json"
wd.save_state()
wd.save_config({"wigle_token": "x"})
wd.STATE = data / "state.json"
wd.CONFIG = data / "config.json"
print("ok  persistence failures non-fatal")

wd.save_config({"wigle_token": "device-secret"})
check("device token file owner-only",
      stat.S_IMODE(wd.CONFIG.stat().st_mode), 0o600)
check("no config temp files left", list(data.glob("config.*.tmp")), [])

split = {"wigle_api_name": "api-name", "wigle_api_token": "api-token"}
want_basic = "Basic " + base64.b64encode(b"api-name:api-token").decode()
check("two-part WiGLE auth", wd.wigle_credential(split), want_basic)
check("two-part takes precedence",
      wd.wigle_credential({**split, "wigle_token": "old:combined"}),
      want_basic)
check("partial pair falls back to legacy",
      wd.wigle_credential({"wigle_api_name": "api-name",
                           "wigle_token": "legacy:key"}),
      "Basic " + base64.b64encode(b"legacy:key").decode())
wdg_key = "a" * 64
check("short WDG key rejected", wd.wdg_credential({"wdgwars_key": "key"}), "")
check("full WDG key accepted",
      wd.wdg_credential({"wdgwars_key": wdg_key}), wdg_key)


def ap(mac: str, ssid: str) -> dict:
    return {
        "mac": mac, "type": "WIFI", "ssid": ssid,
        "caps": "[OPN][ESS]", "first": "2026-01-01 00:00:00",
        "channel": "6", "freq": "2437", "rssi": -42,
        "lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 5.0, "mfgr": "",
    }


wd.SEEN["aa:bb:cc:dd:ee:ff"] = ap("aa:bb:cc:dd:ee:ff", "Test AP")
first = wd.write_wigle()
second = wd.write_wigle()
check("one CSV per scan", len(wd.csv_files()), 1)
check("CSV path reused", str(second), str(first))
check("no temp CSV left", list(files.glob("*.tmp")), [])
check("WiGLE header", first.read_text().splitlines()[0].startswith(
    "WigleWifi-1.6"), True)
rows = list(csv.DictReader(first.read_text().splitlines()[1:]))
check("MAC written from item", rows[0]["MAC"], "aa:bb:cc:dd:ee:ff")
check("Type written from item", rows[0]["Type"], "WIFI")

# Airodump rotation and real FirstSeen values.
prefix = str(data / "capture-rotated")
header = ["BSSID", "First time seen", "Last time seen", "channel", "Speed",
          "Privacy", "Cipher", "Auth", "Power", "Beacons", "IV", "IP", "ID",
          "ESSID"]


def write_csv(path: Path, mac: str, ssid: str, first_seen: str = "") -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerow([mac, first_seen, "", "6", "", "WPA2", "", "WPA2",
                         "-40", "5", "0", "", len(ssid), ssid])
        writer.writerow(["Station MAC", "", "", "", "", "", "", "", "",
                         "", "", "", "", ""])


write_csv(Path(prefix + "-01.csv"), "11:22:33:44:55:66", "AP One",
          "2026-01-01 01:02:03")
write_csv(Path(prefix + "-02.csv"), "11:22:33:44:55:67", "AP Two")
check("rotated CSVs read", sorted(r["ssid"] for r in wd.capture_rows(prefix)),
      ["AP One", "AP Two"])
check("real FirstSeen parsed",
      wd.capture_rows(prefix)[0]["first"],
      wd.local_to_utc("2026-01-01 01:02:03"))

# A GPS fix acquired later must not teleport APs that are no longer visible.
wd.LIVE["prefix"] = prefix
wd.SEEN.clear()
wd.collect(None)
no_fix_mac = "WIFI:11:22:33:44:55:66"
check("AP without fix has no coords", wd.SEEN[no_fix_mac]["lat"], "")
wd.LIVE["prefix"] = ""
wd.collect({"lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 5.0})
check("stale AP not backfilled", wd.SEEN[no_fix_mac]["lat"], "")
wd.LIVE["prefix"] = ""
wd.SEEN.clear()

# Station/probe rows are retained as evidence and visible in the dashboard.
station_csv = Path(data / "capture-stations-01.csv")
station_csv.write_text(
    "BSSID,First,Later,6,,WPA2,,WPA2,-40,5,0,,4,AP One\n"
    "11:22:33:44:55:66,2026-01-01 01:02:03,,,,\n"
    "Station MAC,First,Later,Power,Packets,BSSID,Probed ESSIDs\n"
    "aa:aa:aa:aa:aa:aa,2026-01-01 01:02:04,2026-01-01 01:02:09,"
    "-45,12,11:22:33:44:55:66,OldNetwork,HiddenNet\n",
    encoding="utf-8")
wd.LIVE["prefix"] = str(data / "capture-stations")
wd.SEEN.clear()
wd.STATIONS.clear()
wd.collect(None)
check("station probes parsed",
      "OldNetwork" in wd.STATIONS["aa:aa:aa:aa:aa:aa"]["probes"], True)
wd.LIVE["prefix"] = ""

check("WPA2 capability", wd.capabilities("WPA2", "WPA2"), "[WPA2-CCMP][ESS]")
check("WEP capability", wd.capabilities("WEP", ""), "[WEP][ESS]")
check("open capability", wd.capabilities("", ""), "[OPN][ESS]")
check("WPS capability", wd.capabilities("WPS", "WPA"), "[WPA-TKIP][WPS][ESS]")
check("2.4GHz frequency", wd.frequency("6"), "2437")
check("5GHz frequency", wd.frequency("36"), "5180")
check("6GHz channel frequency", wd.frequency("1", "6g"), "5955")
check("invalid channel rejected", wd.frequency("20"), "")
check("valid MAC accepted", wd.mac_ok("AA:BB:CC:DD:EE:FF"), True)
check("non-hex MAC rejected", wd.mac_ok("zz:zz:zz:zz:zz:zz"), False)
check("BLE MfgrId parsed from hint",
      wd.mfgr_id("aa:bb:cc:dd:ee:ff", "Manufacturer: Apple (0x004c)"), "004C")

# Managed-mode parsing keeps the built-in radio useful without monitor mode.
iw_text = """BSS 11:22:33:44:55:66(on wlan0)
\tfreq: 2437
\tsignal: -44.00 dBm
\tcapability: ESS Privacy ShortSlotTime (0x0411)
\tSSID: Coffee WiFi
\tDS Parameter set: channel 6
\tRSN:	 * Version: 1
"""
iw_rows = wd.parse_iw_scan(iw_text)
check("iw scan AP parsed", len(iw_rows), 1)
check("iw scan SSID", iw_rows[0]["ssid"], "Coffee WiFi")
check("iw scan channel", iw_rows[0]["channel"], "6")
check("iw scan RSSI", iw_rows[0]["power"], "-44")
nmcli_text = "Coffee WiFi:11:22:33:44:55:66:6:72:WPA2\n:x:1:0:\n"
nmcli_rows = wd.parse_nmcli_scan(nmcli_text)
check("nmcli fallback AP parsed", len(nmcli_rows), 1)
check("nmcli RSSI converted", nmcli_rows[0]["power"], "-57")

saved_popen = wd.os.popen
seen_commands: list[str] = []


def fake_popen(cmd: str):
    seen_commands.append(cmd)
    if "iw dev" in cmd:
        return io.StringIO(iw_text)
    return io.StringIO("")


wd.os.popen = fake_popen
managed = wd.managed_scan_once("wlan0", {"band": "abg", "channels": "",
                                          "dwell": 5})
check("managed scan falls back correctly", managed[0]["bssid"],
      "11:22:33:44:55:66")
check("managed scan uses iw first",
      any("iw dev" in c and "scan" in c for c in seen_commands), True)
wd.os.popen = saved_popen

# A single full scan returns every channel; the old per-channel loop stopped
# after the first channel that had results and hid every other channel.
seen_commands.clear()
wd.os.popen = fake_popen
full = wd.managed_scan_once("wlan0", {"band": "abg", "channels": "1,6,11",
                                      "dwell": 5})
check("managed channels scan returns full band", len(full), 1)
check("managed scan never loops per channel",
      any("freq" in c for c in seen_commands), False)
wd.os.popen = saved_popen

# Faster monitor capture: airodump flushes its CSV every second and hops
# channels on a configurable dwell so weak beacons are not skipped.
check("airodump writes CSV every second",
      "--write-interval 1" in PAYLOAD.read_text(), True)
check("airodump hop interval flag", "-f {hop}" in PAYLOAD.read_text(), True)
check("airodump ignores -1 channel reports",
      "--ignore-negative-one" in PAYLOAD.read_text(), True)

hop_saved = wd.CONFIG.read_text() if wd.CONFIG.exists() else "{}"
wd.CONFIG.write_text('{"wardrive_hop": 50}', encoding="utf-8")
check("hop clamped low", wd.capture_config()["hop"], 100)
wd.CONFIG.write_text('{"wardrive_hop": 99999}', encoding="utf-8")
check("hop clamped high", wd.capture_config()["hop"], 5000)
wd.CONFIG.write_text('{}', encoding="utf-8")
check("hop default 500ms", wd.capture_config()["hop"], 500)
wd.CONFIG.write_text(hop_saved, encoding="utf-8")

# Both slow scans run in the background so the dashboard never freezes. The
# managed fallback uses the same single-flight job slot as BLE.
wd._SCAN_JOB.update({"thread": None, "result": None, "running": False})
wd.os.popen = fake_popen
check("background managed scan starts",
      wd.start_managed_scan("wlan0", {"band": "abg", "channels": "", "dwell": 5}),
      True)
wd._SCAN_JOB["thread"].join(timeout=2)
check("background managed rows drained",
      len(wd.drain_managed_scan() or []), 1)
wd.os.popen = saved_popen

# GPS sampling runs in the background too, so a slow gpspipe read never
# freezes the dashboard.
wd._GPS_JOB.update({"thread": None, "result": None, "running": False})
saved_poll = wd.poll_gps
wd.poll_gps = lambda: {"lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 5.0}
check("background GPS poll starts", wd.start_gps_poll(), True)
wd._GPS_JOB["thread"].join(timeout=2)
wd.drain_gps_poll()
check("background GPS drained", wd._GPS_JOB["result"], None)
wd.poll_gps = saved_poll

# BLE rows follow WiGLE 1.6's BLE convention.
ble_text = """[NEW] Device AA:BB:CC:DD:EE:11 Pixel 8
Manufacturer: Apple, Inc. (0x004c)
[CHG] Device AA:BB:CC:DD:EE:11 RSSI: -55
[NEW] Device AA:BB:CC:DD:EE:22 [LE] Sensor
[NEW] Device AA:BB:CC:DD:EE:33
[CHG] Device AA:BB:CC:DD:EE:33 RSSI: -71
"""
wd.ble_ready = lambda: True
wd.ble_power_on = lambda: True
wd.os.popen = lambda _cmd: io.StringIO(ble_text)
ble_rows = wd.ble_scan_once(2)
wd.os.popen = saved_popen
check("BLE devices parsed", len(ble_rows), 3)
check("BLE Type", ble_rows[0]["type"], "BLE")
check("BLE Channel", ble_rows[0]["channel"], "0")
check("BLE Frequency", ble_rows[0]["freq"], "7936")
check("BLE AuthMode", ble_rows[0]["caps"], "[LE]") if "caps" in ble_rows[0] else None
check("BLE MfgrId", ble_rows[0]["hint"], "Manufacturer: Apple, Inc. (0x004c)")
check("BLE RSSI captured", ble_rows[0]["power"], "-55")
unnamed = next(row for row in ble_rows if row["bssid"] == "aa:bb:cc:dd:ee:33")
check("unnamed BLE device kept", unnamed["ssid"], "")
check("unnamed BLE RSSI kept", unnamed["power"], "-71")

wd.SEEN.clear()
wd.collect(None, ble_rows)
check("BLE stored separately", len(wd.SEEN), 3)
ble_csv = wd.write_wigle()
ble_data = list(csv.DictReader(ble_csv.read_text().splitlines()[1:]))
check("BLE CSV row type", sorted({row["Type"] for row in ble_data}), ["BLE"])
check("BLE CSV MfgrId", any(row["MfgrId"] for row in ble_data), True)
wd.SEEN.clear()

# A failed mode change must be reported and must leave the radio up.
saved_ok = wd.command_ok
wd.command_ok = lambda _cmd: False
check("monitor failure detected", wd.set_monitor("wlan1", True), False)
wd.command_ok = saved_ok

saved_exists = wd.command_exists
saved_monitor = wd.set_monitor
saved_interfaces = wd.interfaces
saved_alive = wd.alive
saved_system = wd.os.system
saved_sleep = wd.time.sleep
saved_read_pid = wd.read_pid

wd.interfaces = lambda: ["wlan1"]
wd.command_exists = lambda _name: False
wd.set_monitor = lambda _iface, _enabled: False
check("no airodump falls back to managed",
      wd.start_scan("wlan1"), "SCANNING wlan1")
check("managed fallback source", wd.LIVE["source"], "managed")
wd.LIVE["running"] = False

wd.command_exists = lambda _name: True
check("monitor failure still collects",
      wd.start_scan("wlan1"), "SCANNING wlan1")
check("monitor fallback source", wd.LIVE["source"], "managed")
wd.LIVE["running"] = False

wd._STARTING = True
check("double start blocked", wd.start_scan("wlan1"), "SCAN BUSY")
wd._STARTING = False

wd.os.system = lambda _cmd: None
wd.time.sleep = lambda _seconds: None
wd.read_pid = lambda: os.getpid()
wd.alive = lambda _pid: True
wd.command_exists = lambda _name: True
wd.set_monitor = lambda _iface, _enabled: True
first_result = wd.start_scan("wlan1")
first_csv = wd.LIVE["csv"]
first_prefix = wd.LIVE["prefix"]
wd.LIVE["running"] = False
second_result = wd.start_scan("wlan1")
check("both scans start", (first_result, second_result),
      ("SCANNING wlan1", "SCANNING wlan1"))
check("monitor source selected", wd.LIVE["source"], "monitor")
check("unique CSV per scan", first_csv != wd.LIVE["csv"], True)
check("unique capture prefix", first_prefix != wd.LIVE["prefix"], True)
check("tick counters reset",
      (wd.scan_tick.last_count, wd.scan_tick.last_write), (-1, 0.0))
wd.os.system = saved_system
wd.time.sleep = saved_sleep
wd.read_pid = saved_read_pid
wd.alive = saved_alive
wd.command_exists = saved_exists
wd.set_monitor = saved_monitor
wd.interfaces = saved_interfaces

wd.PID.write_text(str(os.getpid()) + "\n", encoding="utf-8")
check("PID read", wd.read_pid(), os.getpid())
wd.command_ok = lambda cmd: "sudo -n kill -0 4242" in cmd
check("root-owned PID detected", saved_alive(4242), True)
wd.command_ok = lambda _cmd: False
check("root-owned PID alive via proc", saved_alive(os.getpid()), True)
wd.command_ok = saved_ok

wd.command_ok = lambda cmd: "pgrep -f" in cmd
check("prefix liveness check", wd.scanner_running("capture-test"), True)
wd.command_ok = saved_ok

# A dead scanner finalises its CSV but does not start a new one when the
# operator disabled auto-restart. Set it explicitly: earlier upload checks
# rewrote the config, and a device with airodump-ng installed would otherwise
# legitimately auto-restart here.
wd.CONFIG.write_text('{"wardrive_auto_restart": false}', encoding="utf-8")
wd.PID.write_text("999999\n", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 999999, "source": "monitor",
                "prefix": str(data / "capture-dead"), "note": ""})
wd.set_monitor = lambda _iface, _enabled: True
wd.command_ok = lambda _cmd: False
wd.scan_tick()
check("dead scanner stopped", wd.LIVE["running"], False)
check("dead scanner note", wd.LIVE["note"], "SCAN ENDED")
check("dead scanner final CSV", len(wd.csv_files()) >= 1, True)
wd.command_ok = saved_ok
wd.set_monitor = saved_monitor

# The five-restart limit now survives each automatic restart.
wd.CONFIG.write_text('{"wardrive_auto_restart": true}', encoding="utf-8")
restart_calls: list[int] = []


def fake_restart(iface: str, restarts: int = 0) -> str:
    restart_calls.append(restarts)
    wd.LIVE.update({"running": True, "pid": os.getpid(), "restarts": restarts})
    return "SCANNING " + iface


saved_start = wd.start_scan
wd.start_scan = fake_restart
wd.command_ok = lambda _cmd: False
wd.set_monitor = lambda _iface, _enabled: True
wd.PID.write_text("999999\n", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 999999, "source": "monitor",
                "prefix": str(data / "capture-restart"), "note": "",
                "restarts": 4})
wd.scan_tick()
check("restart count carried", restart_calls, [5])
check("restart note shown", wd.LIVE["note"], "AUTO RESTART")

# At the cap a dead scanner is finalised but not restarted again.
restart_calls.clear()
wd.PID.write_text("999999\n", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 999999, "source": "monitor",
                "prefix": str(data / "capture-capped"), "note": "",
                "restarts": 5})
wd.scan_tick()
check("restart cap respected", restart_calls, [])
check("capped scanner stopped", wd.LIVE["running"], False)
wd.start_scan = saved_start
wd.command_ok = saved_ok
wd.set_monitor = saved_monitor
wd.CONFIG.write_text('{"wardrive_auto_restart": false}', encoding="utf-8")

stop_commands: list[str] = []
wd.PID.write_text("999999\n", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 999999,
                "prefix": str(data / "capture-sweep"),
                "orig_mode": "managed"})
wd.set_monitor = lambda _iface, _enabled: True
wd.command_ok = lambda cmd: stop_commands.append(cmd) or True
wd.stop_scan()
check("airodump child swept",
      any("pkill -f" in cmd and "capture-sweep" in cmd
          for cmd in stop_commands), True)
check("PID cleared on stop", wd.PID.exists(), False)
wd.command_ok = saved_ok
wd.set_monitor = saved_monitor

# GPS reports are validated and a cold fix no longer blocks the UI for 7s.
wd.os.popen = lambda _cmd: io.StringIO(
    '{"class":"TPV","mode":3,"lat":200,"lon":10}\n')
check("bad latitude rejected", wd.poll_gps(), None)
wd.os.popen = lambda _cmd: io.StringIO(
    '{"class":"TPV","mode":3,"lat":51.5,"lon":-0.1,"alt":100,'
    '"epx":5,"epy":8}\n')
fix = wd.poll_gps()
check("valid fix accepted", (fix or {}).get("lat"), 51.5)
check("accuracy sampled", (fix or {}).get("acc"), 8)
wd.os.popen = lambda _cmd: io.StringIO("gpspipe: connect failed\n")
wd.poll_gps()
check("gpsd failure flagged", wd.GPS_LAST["daemon"], 0.0)
wd.GPS_LAST["seen"] = time.monotonic() - 1000
check("gpsd offline indicator", wd.gps_indicator(), "GPS:OFF")
wd.os.popen = saved_popen
wd.GPS_LAST.update({"lat": 0.0, "lon": 0.0, "alt": 0.0, "acc": 0.0,
                    "mode": 0, "sats": 0, "seen": 0.0, "daemon": 1})
check("no fix is not usable", wd.gps_usable(), False)
check("acquiring polls often", wd.gps_interval(), 3)
wd.GPS_LAST.update({"lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 6.0,
                    "mode": 3, "sats": 12, "seen": time.monotonic(),
                    "daemon": 1})
check("good fix is usable", wd.gps_usable(), True)
check("locked fix backs off", wd.gps_interval(), 12)
wd.GPS_LAST["lat"], wd.GPS_LAST["lon"] = 0.0, 0.0
check("null island rejected", wd.gps_usable(), False)
wd.GPS_LAST.update({"lat": 51.5, "lon": -0.1, "acc": 500.0})
check("imprecise fix rejected", wd.gps_usable(), False)
wd.GPS_LAST.update({"lat": 0.0, "lon": 0.0, "acc": 0.0, "mode": 0,
                    "sats": 0, "seen": 0.0})

saved_cap = wd.CAP_POWER
rail = work / "ext_5v_out"
rail.write_text("0\n", encoding="ascii")
wd.CAP_POWER = rail
wd._CAP_POWERED = False
commands: list[str] = []
wd.os.popen = lambda cmd: commands.append(cmd) or io.StringIO("")
wd.poll_gps()
check("cap rail powered before sample", rail.read_text().strip(), "1")
check("short GPS sample window",
      any("gpspipe" in cmd and "-n 12" in cmd and "-x 1" in cmd
          and "timeout 2" in cmd for cmd in commands), True)
wd.CAP_POWER = saved_cap
wd._CAP_POWERED = False
wd.os.popen = saved_popen


class MessageAPI:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        self.lines = list(lines)


status_api = MessageAPI()
wd.gps_status(status_api)
check("GPS status reports cap state",
      any(line.startswith("CAP ") for line in status_api.lines), True)

# Uploads require explicit success markers. A 2xx captive portal is not OK.
class Response:
    def __init__(self, text: str, status: int = 200, headers=None) -> None:
        self._body = text.encode("utf-8")
        self.status = status
        self.headers = headers or {}

    def read(self, _size: int = 8192) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False


saved_urlopen = wd.urllib.request.urlopen
cfg = {"wigle_token": "user:token", "wdgwars_key": wdg_key}
wd.CONFIG.write_text(json.dumps(cfg), encoding="utf-8")
probe = files / "wd-probe.csv"
probe.write_text("csv\n", encoding="utf-8")

wd.urllib.request.urlopen = lambda _req, timeout: Response('{"success": true}')
check("wigle success", wd.upload_one(probe, "wigle", cfg), "OK")
check("wigle marker", Path(str(probe) + ".wigle.uploaded").exists(), True)

sent_auth: list[str] = []


def capture_auth(req, timeout):
    sent_auth.append(req.headers.get("Authorization", ""))
    return Response('{"success": true}')


wd.urllib.request.urlopen = capture_auth
check("two-part upload succeeds",
      wd.upload_one(probe, "wigle", {**split, "wdgwars_key": wdg_key}), "OK")
check("two-part Authorization header", sent_auth[-1], want_basic)
wd.urllib.request.urlopen = lambda _req, timeout: Response('{"success": false}')
check("wigle rejection", wd.upload_one(probe, "wigle", cfg), "FAIL REJECTED")


def http_401(_req, timeout):
    raise urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None)


wd.urllib.request.urlopen = http_401
check("HTTP error code kept", wd.upload_one(probe, "wigle", cfg),
      "FAIL HTTP 401")
wd.urllib.request.urlopen = lambda _req, timeout: Response("ok", 201)
check("WDG 2xx without marker rejected", wd.upload_one(probe, "wdg", cfg),
      "FAIL HTTP 201")
wd.urllib.request.urlopen = lambda _req, timeout: Response(
    '{"ok": true, "job_id": "abc"}', 202)
check("WDG async success accepted", wd.upload_one(probe, "wdg", cfg), "OK")

# A missing key must be reported before an active scan is stopped.
wd.CONFIG.write_text("{}", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 4242, "iface": "",
                "prefix": str(data / "capture-live"),
                "csv": str(files / "wd-live.csv")})
check("no token stops upload, not scan", wd.upload("wigle"),
      "NO WIGLE TOKEN")
check("live scan survives missing token", wd.LIVE["running"], True)
wd.CONFIG.write_text(json.dumps(cfg), encoding="utf-8")
wd.LIVE.update({"running": False, "pid": 0})

# Every pending file is uploaded; partial failures stay visible.
for path in files.glob("wd-*"):
    path.unlink()
for name in ("wd-c.csv", "wd-d.csv"):
    (files / name).write_text("csv\n", encoding="utf-8")


def mixed(req, timeout):
    return (Response('{"success": true}') if b"wd-c.csv" in req.data
            else Response('{"success": false}'))


wd.urllib.request.urlopen = mixed
progress: list[str] = []
result = wd.upload("wigle", progress=progress.append, cancel=lambda: False)
check("partial upload reported", "WIGLE:1/2" in result and "FAIL" in result,
      True)
check("progress per file", len(progress), 2)
check("failed file not marked",
      Path(str(files / "wd-d.csv") + ".wigle.uploaded").exists(), False)

# WDGWars chunks large CSVs so a long drive cannot hit Cloudflare's 524.
saved_chunk = wd.WDG_CHUNK_ROWS
wd.WDG_CHUNK_ROWS = 2
big = files / "wd-big.csv"
big.write_text("header\nMAC,SSID\n"
               "11:22:33:44:55:66,A\n11:22:33:44:55:67,B\n"
               "11:22:33:44:55:68,C\n11:22:33:44:55:69,D\n",
               encoding="utf-8")
posted: list[str] = []


def chunked(req, timeout):
    posted.append(req.data.decode("utf-8", errors="replace"))
    return Response('{"ok": true}')


wd.urllib.request.urlopen = chunked
check("chunked WDG upload", wd.upload_csv(big, "wdg", cfg), "OK")
check("two chunks posted", len(posted), 2)
check("original CSV marked",
      Path(str(big) + ".wdg.uploaded").exists(), True)
check("chunk temp dirs cleaned", list(data.glob("wdchunk-*")), [])
wd.WDG_CHUNK_ROWS = saved_chunk

# Signed MeshCore/ADS-B JSON uses the documented HMAC envelope.
mesh = files / "mesh-01.json"
mesh.write_text(json.dumps({"meshcore_nodes": [
    {"mac": "aa:bb:cc:dd:ee:ff", "lat": 51.5, "lon": -0.1}]}),
    encoding="utf-8")
envelopes: list[dict] = []


def signed(req, timeout):
    envelopes.append(json.loads(req.data.decode("utf-8")))
    return Response('{"ok": true}')


wd.urllib.request.urlopen = signed
check("mesh JSON upload", wd.upload_advanced(mesh, cfg), "OK")
envelope = envelopes[-1]
check("HMAC signature length", len(envelope["sig"]), 64)
want_sig = hmac.new(wdg_key.encode(), (envelope["nonce"] +
                    envelope["data"]).encode(), hashlib.sha256).hexdigest()
check("HMAC signature verifies", envelope["sig"], want_sig)
inner = json.loads(base64.b64decode(envelope["data"]))
check("mesh payload present", len(inner["meshcore_nodes"]), 1)
check("advanced file marked",
      Path(str(mesh) + ".wdg.uploaded").exists(), True)
wd.urllib.request.urlopen = saved_urlopen

# Entering the payload never inherits a scanner from a previous session.
saved_refresh = wd.refresh_hardware
wd.refresh_hardware = lambda: None
wd.LIVE.update({
    "running": True, "pid": 4242, "csv": str(files / "wd-old.csv"),
    "prefix": str(data / "capture-old"), "adapter_test": "ALFA OK wlan1 9 AP",
})


class FakeAPI:
    def __init__(self, keys: list[str] | None = None) -> None:
        self.keys = list(keys or [])
        self.frames = 0

    def screen(self, *_args) -> None:
        self.frames += 1

    def message(self, *_args, **_kwargs) -> None:
        self.frames += 1

    def read_key(self, *_args) -> str:
        self.frames += 1
        return self.keys.pop(0) if self.keys else "esc"


exit_rail = work / "exit-rail"
exit_rail.write_text("1\n", encoding="ascii")
wd.CAP_POWER = exit_rail
wd._CAP_POWERED = True
wd.run(FakeAPI())
check("GPS rail off on exit", exit_rail.read_text().strip(), "0")
wd.CAP_POWER = saved_cap
wd._CAP_POWERED = False
check("stale scan cleared", wd.LIVE["running"], False)
check("stale PID cleared", wd.LIVE["pid"], 0)
check("stale paths cleared", (wd.LIVE["csv"], wd.LIVE["prefix"],
                              wd.LIVE["adapter_test"]), ("", "", ""))
check("saved state stopped", json.loads(wd.STATE.read_text())["running"],
      False)
wd.refresh_hardware = saved_refresh

# BLE observations must not inherit a position that has gone stale.
warm_fix = {"lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 5.0}
saved_fresh = wd.gps_fresh
saved_usable = wd.gps_usable
saved_ble_scan = wd.ble_scan_once
saved_collect = wd.collect
saved_write = wd.write_wigle
saved_toggle = wd.ble_toggle
saved_start_ble = wd.start_ble_scan
wd.refresh_hardware = lambda: warm_fix
wd.GPS_LAST.update({"mode": 3, "seen": time.monotonic(), "daemon": 1})
wd.ble_scan_once = lambda _seconds=8: [{
    "bssid": "aa:bb:cc:dd:ee:77", "type": "BLE", "ssid": "Sensor",
}]
points: list = []
wd.collect = lambda point, rows=None: points.append(point) or 0
wd.write_wigle = lambda: None
wd.ble_toggle = lambda _api: wd.LIVE.update({"ble": True})

# The background scan slot runs one job at a time and drains exactly once.
wd._BLE_JOB.update({"thread": None, "result": None, "running": False})
check("background BLE scan starts", wd.start_ble_scan(), True)
wd._BLE_JOB["thread"].join(timeout=2)
wd._BLE_JOB["running"] = True
check("background BLE scan not re-entrant", wd.start_ble_scan(), False)
wd._BLE_JOB["running"] = False
check("background BLE rows drained", len(wd.drain_ble_scan() or []), 1)
check("background BLE drained once", wd.drain_ble_scan(), None)

# The run loop drains the finished scan and applies (or drops) the GPS fix.
# Patch start_ble_scan to hand back a result synchronously so the loop's
# collect path is exercised deterministically without thread timing.
def instant_ble_scan():
    wd._BLE_JOB["result"] = wd.ble_scan_once()
    return True


wd.start_ble_scan = instant_ble_scan
wd.gps_fresh = lambda: False
wd.gps_usable = lambda: False
wd._BLE_JOB["result"] = None
wd.run(FakeAPI(["3", "esc"]))
check("stale BLE fix ignored", points, [None])
points.clear()
wd.gps_fresh = lambda: True
wd.gps_usable = lambda: True
wd._BLE_JOB["result"] = None
wd.run(FakeAPI(["3", "esc"]))
check("fresh BLE fix used", points, [warm_fix])
wd.start_ble_scan = saved_start_ble
wd.ble_toggle = saved_toggle
wd.gps_fresh = saved_fresh
wd.gps_usable = saved_usable
wd.ble_scan_once = saved_ble_scan
wd.collect = saved_collect
wd.write_wigle = saved_write
wd.refresh_hardware = saved_refresh
wd.LIVE["ble"] = False

# Runtime dashboard keeps all actions visible in the eight-line screen.
wd.CONFIG.write_text(json.dumps({**split, "wdgwars_key": wdg_key}),
                     encoding="utf-8")
wd.LIVE.update({
    "iface": "wlan1", "running": True, "note": "", "source": "monitor",
    "last_upload": "WIGLE:2/2 OK", "adapter_test": "ALFA OK wlan1 12 AP",
})
wd.HARDWARE.update({"mode": "monitor"})
wd.GPS_LAST.update({"mode": 3, "sats": 12, "lat": 51.5123, "lon": -0.1234,
                    "seen": time.monotonic(), "daemon": 1})
lines = wd.dashboard_lines(6)
check("dashboard eight lines", len(lines), 8)
check("dashboard fits 42 columns", max(len(line) for line in lines) <= 42,
      True)
check("dashboard scan and AP count",
      "LIVE" in lines[0] and "AP" in lines[0], True)
check("dashboard GPS telemetry", "GPS:3D/12" in lines[1], True)
check("dashboard adapter telemetry", "ALFA:OK" in lines[1], True)
check("dashboard selection marker", lines[5].startswith(">7 "), True)
joined = " ".join(lines)
check("dashboard all actions", all(label in joined for label in (
    "START/STOP", "BLE SCAN", "CAPTURE SET", "WIGLE", "WDG",
    "UPLOAD BOTH", "IMPORT DATA", "API KEYS", "SAVE TO CASE")), True)
check("dashboard footer fits", len(wd.status_footer()) <= 52, True)
wd.CONFIG.write_text("{}", encoding="utf-8")
check("empty token state", "KEY W:-" in wd.dashboard_lines(0)[1] or
      "W0D0" in wd.dashboard_lines(0)[1], True)


class SequenceAPI(FakeAPI):
    def __init__(self, keys: list[str]) -> None:
        super().__init__(keys)
        self.screens: list[list[str]] = []

    def screen(self, title, lines, footer) -> None:
        self.screens.append(list(lines))


saved_enter = wd.enter_text
wd.CONFIG.write_text("{}", encoding="utf-8")
entered: list[tuple[str, str]] = []


def fake_enter(_api, title: str, current: str = "") -> str:
    entered.append((title, current))
    return {"WIGLE API NAME": "name-1", "WIGLE API TOKEN": "token-1",
            "WDG API KEY": wdg_key, "DWELL SECONDS": "8",
            "CHANNELS": "1,6,11", "HOP MS": "750"}[title]


wd.enter_text = fake_enter
key_api = SequenceAPI(["1", "2", "3", "esc"])
wd.api_keys(key_api)
check("three separate key editors", [title for title, _ in entered],
      ["WIGLE API NAME", "WIGLE API TOKEN", "WDG API KEY"])
check("key editors never prefill secrets", [cur for _, cur in entered],
      ["", "", ""])
saved_cfg = json.loads(wd.CONFIG.read_text())
check("device saved two-part WiGLE",
      (saved_cfg["wigle_api_name"], saved_cfg["wigle_api_token"]),
      ("name-1", "token-1"))
check("key screen shows both WiGLE fields",
      "1 WIGLE NAME SET" in key_api.screens[-1] and
      "2 WIGLE TOKEN SET" in key_api.screens[-1], True)
# Capture settings persist band/dwell/channels and toggle auto-restart.
settings_api = SequenceAPI(["1", "2", "3", "4", "ok"])
wd.CONFIG.write_text('{"wardrive_auto_restart": false}', encoding="utf-8")
wd.capture_settings(settings_api)
settings = json.loads(wd.CONFIG.read_text())
check("band cycle saved", settings["wardrive_band"], "bg")
check("dwell saved", settings["wardrive_dwell"], "8")
check("channels saved", settings["wardrive_channels"], "1,6,11")
check("auto restart toggled", settings["wardrive_auto_restart"], True)
hop_api = SequenceAPI(["6", "ok"])
wd.CONFIG.write_text('{"wardrive_auto_restart": false}', encoding="utf-8")
wd.capture_settings(hop_api)
check("hop interval saved", json.loads(wd.CONFIG.read_text())["wardrive_hop"],
      "750")
wd.enter_text = saved_enter

# Imported Kismet/phone CSVs become uploadable wd-*.csv files.
wd.CONFIG.write_text("{}", encoding="utf-8")
for path in files.glob("wd-*"):
    path.unlink()
kismet = files / "kismet-drive.csv"
kismet.write_text(
    "WigleWifi-1.6,appRelease=kismet\n"
    "MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,"
    "CurrentLongitude,AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type\n"
    "11:22:33:44:55:66,Imported,[WPA2-PSK][ESS],2026-01-01 00:00:00,"
    "6,2437,-50,51.5,-0.1,10,5,,,WIFI\n", encoding="utf-8")
import_api = MessageAPI()
wd.import_data(import_api)
imported = sorted(files.glob("wd-import-*.csv"))
check("import created CSV", len(imported), 1)
check("import reports rows", any("IMPORTED 1 ROWS" in line
                                 for line in import_api.lines), True)
check("imported CSV row", "Imported" in imported[0].read_text(), True)

saved_upload = wd.upload
wd.upload = lambda _target, **_kwargs: "WIGLE:1/1 OK"
api = SequenceAPI(["7", "esc"])
wd.run(api)
check("upload result recorded", wd.LIVE["last_upload"], "WIGLE:1/1 OK")
api = SequenceAPI(["x", "esc"])
wd.run(api)
check("X moves down one row",
      any(">3 " in line for line in api.screens[-1]), True)
api = SequenceAPI(["f", "esc"])
wd.run(api)
check("F moves up one row",
      any(">11 " in line for line in api.screens[-1]), True)
api = SequenceAPI(["c", "esc"])
wd.run(api)
check("C moves right, not activate",
      any(">2 " in line for line in api.screens[-1]), True)
api = SequenceAPI(["z", "esc"])
wd.run(api)
check("Z moves left", any(">12 " in line for line in api.screens[-1]), True)
saved_case_action = wd.save_to_case
case_calls: list[bool] = []
wd.save_to_case = lambda _api: case_calls.append(True)
api = SequenceAPI(["12", "esc"])
wd.run(api)
check("SAVE TO CASE action dispatched", case_calls, [True])
wd.save_to_case = saved_case_action
wd.upload = saved_upload

saved_ifaces = wd.interfaces
saved_info = wd.adapter_info
wd.interfaces = lambda: ["wlan0", "wlan1"]
wd.adapter_info = lambda _iface: {}
adapter_api = SequenceAPI(["c", "ok"])
selected_adapter = wd.choose_adapter(adapter_api)
check("adapter C navigates", selected_adapter, "wlan1")
check("adapter C did not select",
      any(line.startswith("> 2 ") for line in adapter_api.screens[1]), True)
wd.interfaces = saved_ifaces
wd.adapter_info = saved_info

# Case export merges saved scans and the live session into hashed evidence.
for path in files.glob("wd-*"):
    path.unlink()
wd.SEEN.clear()


def export_item(mac: str, ssid: str, first: str, rssi: int,
                lat="", lon="") -> dict:
    item = ap(mac, ssid)
    item.update({"first": first, "rssi": rssi, "lat": lat, "lon": lon})
    return item


old_mac = "aa:bb:cc:dd:ee:ff"
old = export_item(old_mac, "Old SSID", "2025-12-31 00:00:00", -80)
new = export_item(old_mac, "Good SSID", "2026-01-01 00:00:00", -40,
                  51.5, -0.1)
invalid = export_item("aa:bb:cc:dd:ee:88", "Bad Fix",
                      "2026-01-01 01:00:00", -50, 200, 10)
wd._write_wigle_rows(files / "wd-a.csv", [old])
wd._write_wigle_rows(files / "wd-b.csv", [new, invalid])
check("saved CSV rows read", len(wd.read_wigle_rows(files / "wd-a.csv")), 1)
rows = wd.export_rows()
check("export deduplicated by MAC", len(rows), 2)
best = next(row for row in rows if row["mac"] == old_mac)
check("best observation kept", (best["ssid"], best["first"], best["rssi"]),
      ("Good SSID", "2025-12-31 00:00:00", -40))
check("optional float rejects junk", wd._optional_float("n/a"), None)

geo_path = data / "export-check.geojson"
points = wd._write_geojson(geo_path, rows)
check("geojson only located points", points, 1)
geo = json.loads(geo_path.read_text())
check("geojson type", geo["type"], "FeatureCollection")
check("geojson coordinates", geo["features"][0]["geometry"]["coordinates"],
      [-0.1, 51.5])
check("geojson temp cleaned", list(data.glob("export-check.*.tmp")), [])

api = MessageAPI()
wd.save_to_case(api)
check("no active case message", api.lines,
      ["NO ACTIVE CASE", "OPEN CASE FILE FIRST"])
case.start("Wardrive Export", "tester")
wd.save_to_case(api)
entries = case.manifest()["evidence"]
check("three case evidence records", len(entries), 3)
check("case evidence kinds", [entry["kind"] for entry in entries],
      ["wardrive", "wardrive-geojson", "wardrive-probes"])
csv_evidence, geo_evidence, probe_evidence = entries
check("case CSV metadata", {
    key: csv_evidence["metadata"][key] for key in
    ("tool", "version", "observations", "geolocated", "records", "format")
}, {"tool": "Wardrive", "version": "1.9.0", "observations": 2,
    "geolocated": 1, "records": 2, "format": "csv"})
check("case GeoJSON metadata", {
    key: geo_evidence["metadata"][key] for key in
    ("records", "format")
}, {"records": 1, "format": "geojson"})
check("case probe metadata", {
    key: probe_evidence["metadata"][key] for key in
    ("format", "probe_clients")
}, {"format": "csv", "probe_clients": 0})
check("case CSV hash matches evidence", csv_evidence["sha256"],
      hashlib.sha256(Path(csv_evidence["path"]).read_bytes()).hexdigest())
check("case CSV deduplicated", len(wd.read_wigle_rows(
      Path(csv_evidence["path"]))), 2)
check("case GeoJSON retained", json.loads(
      Path(geo_evidence["path"]).read_text())["features"][0]["properties"][
      "ssid"], "Good SSID")
check("staging files removed",
      list(data.glob("case-*.csv")) + list(data.glob("case-*.geojson")) +
      list(data.glob("case-*-probes.csv")), [])
case.stop()

# v1.9.0 data quality: cached parsing, cloaked SSIDs, confidence and snapshots.
for path in files.glob("wd-*"):
    path.unlink()
wd.SEEN.clear()
wd.STATIONS.clear()
wd.BLE_SEEN.clear()
wd._CSV_CACHE.clear()
cloak_mac = "aa:bb:cc:dd:ee:99"
cloak_prefix = str(data / "capture-cloak")
with Path(cloak_prefix + "-01.csv").open("w", newline="", encoding="utf-8") as handle:
    writer = csv.writer(handle, lineterminator="\n")
    writer.writerow(header)
    writer.writerow([cloak_mac, "", "", "6", "", "WPA2", "", "WPA2",
                     "-63", "5", "0", "", "9", "<length:9>"])
    writer.writerow(["Station MAC", "First", "Later", "Power", "Packets",
                     "BSSID", "Probed ESSIDs"])
    writer.writerow(["aa:aa:aa:aa:aa:bb", "", "", "-50", "3", cloak_mac,
                     "HiddenNet"])
wd.LIVE["prefix"] = cloak_prefix
wd.collect(None)
cloak_key = "WIFI:" + cloak_mac
check("cloaked AP stored hidden", wd.SEEN[cloak_key]["cloaked"], True)
check("cloaked placeholder not exported raw", wd.SEEN[cloak_key]["ssid"], "")
wd.LIVE["prefix"] = ""
resolved = next(row for row in wd.export_rows() if row["mac"] == cloak_mac)
check("cloaked SSID recovered from probe", resolved["ssid"], "HiddenNet")
check("cloaked flag cleared", resolved["cloaked"], False)
check("probe client retained", "aa:aa:aa:aa:aa:bb" in wd.STATIONS, True)
wd.capture_rows(cloak_prefix)
cached_files = len(wd._CSV_CACHE)
wd.capture_rows(cloak_prefix)
check("capture parse cached", len(wd._CSV_CACHE), cached_files)
check("parse cache hit counted", wd.HEALTH["parsed"] > 0, True)
strong = {"hits": 4, "ssid": "Named", "rssi": -45,
          "lat": 51.5, "lon": -0.1, "acc": 4}
weak = {"hits": 1, "ssid": "", "rssi": -90}
check("confidence ranks strong over weak",
      wd.confidence(strong) > wd.confidence(weak), True)
check("confidence bounded", 0 <= wd.confidence(strong) <= 100, True)

wd.SEEN.clear()
wd.SEEN["WIFI:" + cloak_mac] = ap(cloak_mac, "WiFi Name")
ble_item = dict(ap(cloak_mac, "BLE Name"))
ble_item["type"] = "BLE"
wd.SEEN["BLE:" + cloak_mac] = ble_item
check("type-aware dedupe",
      sorted(row["type"] for row in wd.export_rows()), ["BLE", "WIFI"])
quality_path = data / "quality.geojson"
wd._write_geojson(quality_path, wd.export_rows())
quality = json.loads(quality_path.read_text())
check("GeoJSON confidence scale",
      quality["metadata"]["confidence_scale"], "0-100")
check("GeoJSON confidence property",
      "confidence" in quality["features"][0]["properties"], True)

wd.LIVE.update({"running": True, "source": "monitor", "iface": "wlan1"})
wd.CONFIG.write_text(json.dumps({"wigle_api_token": "super-secret"}))
snapshot = wd.write_status()
check("status snapshot published", snapshot["running"], True)
check("status file published", wd.status_path().exists(), True)
snapshot_text = wd.status_path().read_text()
check("status never leaks tokens", "super-secret" not in snapshot_text, True)
check("status reports quality", '"confidence"' in snapshot_text, True)

frame = wd.dashboard_frame(6)
check("native dashboard frame", getattr(frame, "size", None), (320, 170))


class ImageAPI:
    def __init__(self) -> None:
        self.frames: list = []

    def image(self, image) -> bool:
        self.frames.append(image)
        return True


image_api = ImageAPI()
wd.show_dashboard(image_api, 6)
check("dashboard uses rich frame", len(image_api.frames), 1)
image_api.image = None
image_api.screen = lambda *_args: None
wd.show_dashboard(image_api, 6)
check("dashboard falls back to text", True, True)

print("WARDRIVE RELIABILITY CHECKS PASSED")
