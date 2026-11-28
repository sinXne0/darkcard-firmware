#!/usr/bin/env python3
"""Host checks for wardrive scan, GPS and upload reliability."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import stat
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


spec = importlib.util.spec_from_file_location("wardrive_reliability", PAYLOAD)
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

check("version bumped", wd.VERSION, "1.4.2")

work = Path(tempfile.mkdtemp(prefix="darkcard-wardrive-test-"))
data = work / "wardrive"
files = data / "files"
files.mkdir(parents=True)
wd.DATA = data
wd.FILES = files
wd.CONFIG = data / "config.json"
wd.LOG = data / "airodump.log"
wd.PID = data / "airodump.pid"
wd.STATE = data / "state.json"
wd.LIVE.update({
    "iface": "wlan1", "prefix": "", "csv": "", "running": False,
    "adapter_test": "", "pid": 0, "note": "",
})
wd.SEEN.clear()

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

# Device-side key entry must not expose a plaintext token while writing.
wd.save_config({"wigle_token": "device-secret"})
check("device token file owner-only",
      stat.S_IMODE(wd.CONFIG.stat().st_mode), 0o600)
check("no config temp files left", list(data.glob("config.*.tmp")), [])
wd.CONFIG.write_text("{}", encoding="utf-8")

# WiGLE issues an API Name and an API Token. They combine into Basic auth, and
# a saved single combined value still works after an OTA update.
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


def ap(mac: str, ssid: str) -> dict:
    return {
        "ssid": ssid, "caps": "[OPN][ESS]", "first": "2026-01-01 00:00:00",
        "channel": "6", "freq": "2437", "rssi": -42,
        "lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 5.0,
    }


# One stable, atomic CSV per scan instead of a new file on every tick.
wd.SEEN["aa:bb:cc:dd:ee:ff"] = ap("aa:bb:cc:dd:ee:ff", "Test AP")
first = wd.write_wigle()
second = wd.write_wigle()
check("one CSV per scan", len(wd.csv_files()), 1)
check("CSV path reused", str(second), str(first))
check("no temp CSV left", list(files.glob("*.tmp")), [])
check("WiGLE header", first.read_text().splitlines()[0].startswith(
    "WigleWifi-1.6"), True)


# airodump can rotate to -02.csv; all parts must be read.
prefix = str(data / "capture-rotated")
header = ["BSSID", "First", "Last", "channel", "Speed", "Privacy", "Cipher",
          "Auth", "Power", "Beacons", "IV", "IP", "ID", "ESSID"]


def write_csv(path: Path, mac: str, ssid: str) -> None:
    import csv as csv_module
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv_module.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerow([mac, "", "", "6", "", "WPA2", "", "WPA2", "-40",
                         "5", "0", "", len(ssid), ssid])
        writer.writerow(["Station MAC", "", "", "", "", "", "", "", "",
                         "", "", "", "", ""])


write_csv(Path(prefix + "-01.csv"), "11:22:33:44:55:66", "AP One")
write_csv(Path(prefix + "-02.csv"), "11:22:33:44:55:67", "AP Two")
check("rotated CSVs read", sorted(r["ssid"] for r in wd.capture_rows(prefix)),
      ["AP One", "AP Two"])

# An AP first seen without GNSS must be backfilled when a fix arrives later.
saved_prefix = wd.LIVE["prefix"]
wd.LIVE["prefix"] = prefix
wd.SEEN.clear()
wd.collect(None)
backfill_mac = "11:22:33:44:55:66"
check("AP without fix has no coords", wd.SEEN[backfill_mac]["lat"], "")
wd.collect({"lat": 51.5, "lon": -0.1, "alt": 10.0, "acc": 5.0})
check("late GPS fix backfilled", wd.SEEN[backfill_mac]["lat"], 51.5)
wd.LIVE["prefix"] = saved_prefix
wd.SEEN.clear()

check("WPA2 capability", wd.capabilities("WPA2", "WPA2"), "[WPA2-CCMP][ESS]")
check("WEP capability", wd.capabilities("WEP", ""), "[WEP][ESS]")
check("open capability", wd.capabilities("", ""), "[OPN][ESS]")
check("WPS capability", wd.capabilities("WPS", "WPA"), "[WPA-TKIP][WPS][ESS]")
check("2.4GHz frequency", wd.frequency("6"), "2437")
check("5GHz frequency", wd.frequency("36"), "5180")
check("6GHz frequency", wd.frequency("169"), "6795")
check("invalid channel rejected", wd.frequency("20"), "")
check("valid MAC accepted", wd.mac_ok("AA:BB:CC:DD:EE:FF"), True)
check("non-hex MAC rejected", wd.mac_ok("zz:zz:zz:zz:zz:zz"), False)


# A failed mode change must be reported, not assumed successful.
saved_ok = wd.command_ok
wd.command_ok = lambda _cmd: False
check("monitor failure detected", wd.set_monitor("wlan1", True), False)
wd.command_ok = saved_ok

saved_exists = wd.command_exists
saved_monitor = wd.set_monitor
saved_interfaces = wd.interfaces
wd.interfaces = lambda: ["wlan1"]
wd.command_exists = lambda _name: False
check("scan without airodump", wd.start_scan("wlan1"), "NO AIRODUMP")
check("failed start not running", wd.LIVE["running"], False)
wd.command_exists = lambda _name: True
wd.set_monitor = lambda _iface, _enabled: False
check("scan with monitor failure", wd.start_scan("wlan1"),
      "MONITOR FAIL wlan1")
check("failed start still stopped", wd.LIVE["running"], False)
wd.command_exists = saved_exists
wd.set_monitor = saved_monitor
wd.interfaces = saved_interfaces

# A repeated OK during the start delay and two rapid scans must not reuse the
# same airodump prefix or CSV.
wd._STARTING = True
check("double start blocked", wd.start_scan("wlan1"), "SCAN BUSY")
wd._STARTING = False
saved_system = wd.os.system
saved_sleep = wd.time.sleep
saved_read_pid = wd.read_pid
saved_alive = wd.alive
try:
    wd.os.system = lambda _cmd: None
    wd.time.sleep = lambda _seconds: None
    wd.interfaces = lambda: ["wlan1"]
    wd.command_exists = lambda _name: True
    wd.set_monitor = lambda _iface, _enabled: True
    wd.read_pid = lambda: os.getpid()
    wd.alive = lambda _pid: True
    first_result = wd.start_scan("wlan1")
    first_csv = wd.LIVE["csv"]
    first_prefix = wd.LIVE["prefix"]
    wd.LIVE["running"] = False
    second_result = wd.start_scan("wlan1")
    check("both scans start", (first_result, second_result),
          ("SCANNING wlan1", "SCANNING wlan1"))
    check("unique CSV per scan", first_csv != wd.LIVE["csv"], True)
    check("unique capture prefix", first_prefix != wd.LIVE["prefix"], True)
    check("tick counters reset",
          (wd.scan_tick.last_count, wd.scan_tick.last_write), (-1, 0.0))
finally:
    wd.os.system = saved_system
    wd.time.sleep = saved_sleep
    wd.read_pid = saved_read_pid
    wd.alive = saved_alive
    wd.command_exists = saved_exists
    wd.set_monitor = saved_monitor
    wd.interfaces = saved_interfaces
    wd.LIVE.update({"running": False, "pid": 0, "note": ""})

wd.PID.write_text(str(os.getpid()) + "\n", encoding="utf-8")
check("PID read", wd.read_pid(), os.getpid())
check("live PID", wd.alive(os.getpid()), True)
check("dead PID", wd.alive(999999), False)

liveness_commands: list[str] = []
wd.command_ok = lambda cmd: (
    liveness_commands.append(cmd) or "sudo -n kill -0 4242" in cmd)
check("root-owned PID detected", wd.alive(4242), True)
check("sudo liveness attempted",
      "sudo -n kill -0 4242" in liveness_commands, True)
wd.command_ok = lambda _cmd: False
check("root-owned PID alive via proc", wd.alive(os.getpid()), True)
wd.command_ok = saved_ok

wd.set_monitor = lambda _iface, _enabled: True
wd.PID.write_text("999999\n", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 999999, "note": ""})
wd.scan_tick()
check("dead scanner stopped", wd.LIVE["running"], False)
check("dead scanner note", wd.LIVE["note"], "SCAN ENDED")
check("dead scanner final CSV", len(wd.csv_files()), 1)
wd.set_monitor = saved_monitor
wd.LIVE.update({"running": False, "pid": 0, "note": ""})

# A dead sudo wrapper must not skip the sweep for its root-owned child.
stop_commands: list[str] = []
wd.PID.write_text("999999\n", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 999999,
                "prefix": str(data / "capture-sweep")})
wd.set_monitor = lambda _iface, _enabled: True
wd.command_ok = lambda cmd: stop_commands.append(cmd) or True
wd.stop_scan()
check("airodump child swept",
      any("pkill -f" in cmd and "capture-sweep" in cmd
          for cmd in stop_commands), True)
wd.command_ok = saved_ok
wd.set_monitor = saved_monitor
wd.LIVE.update({"running": False, "pid": 0, "prefix": "", "note": ""})


# GPS reports are validated and daemon failures are visible.
saved_popen = wd.os.popen
wd.os.popen = lambda _cmd: io.StringIO(
    '{"class":"TPV","mode":3,"lat":200,"lon":10}\n')
check("bad latitude rejected", wd.poll_gps(), None)
wd.os.popen = lambda _cmd: io.StringIO(
    '{"class":"TPV","mode":3,"lat":51.5,"lon":-0.1,"alt":100,'
    '"epx":5,"epy":8}\n')
fix = wd.poll_gps()
check("valid fix accepted", (fix or {}).get("lat"), 51.5)
check("accuracy sampled", (fix or {}).get("acc"), 8)
wd.os.popen = lambda _cmd: io.StringIO(
    '{"class":"SKY","satellites":null}\n'
    '{"class":"TPV","mode":"3a","lat":51.5,"lon":-0.1}\n')
check("malformed GPS reports ignored", wd.poll_gps(), None)
check("malformed mode not stored", wd.GPS_LAST["mode"], 0)
wd.os.popen = lambda _cmd: io.StringIO(
    "gpspipe: connect failed: Connection refused\n")
wd.poll_gps()
check("gpsd failure flagged", wd.GPS_LAST["daemon"], 0.0)
wd.GPS_LAST["seen"] = 0.0
check("no GPS freshness before first report", wd.gps_fresh(), False)
wd.GPS_LAST["seen"] = time.monotonic() - 1000
check("gpsd offline indicator", wd.gps_indicator(), "GPS:OFF")
wd.os.popen = saved_popen
wd.GPS_LAST.update({"lat": 0.0, "lon": 0.0, "alt": 0.0, "acc": 0.0,
                    "mode": 0, "sats": 0, "seen": 0.0, "daemon": 1})


# The LoRa+GNSS cap needs its ExtPort rail raised before gpsd can see NMEA.
saved_cap = wd.CAP_POWER
rail = work / "ext_5v_out"
rail.write_text("0\n", encoding="ascii")
wd.CAP_POWER = rail
wd._CAP_POWERED = False
commands: list[str] = []
wd.os.popen = lambda cmd: commands.append(cmd) or io.StringIO("")
wd.poll_gps()
check("cap rail powered before sample", rail.read_text().strip(), "1")
check("long enough GPS sample window",
      any("gpspipe" in cmd and "-n 32" in cmd and "-x 5" in cmd
          and "timeout 7" in cmd for cmd in commands), True)
check("cap rail state visible", wd.gps_cap_powered(), True)


class GPSStatusAPI:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        self.lines = list(lines)


wd.os.popen = lambda _cmd: io.StringIO(
    '{"class":"TPV","mode":3,"lat":51.5,"lon":-0.1}\n')
status_api = GPSStatusAPI()
wd.gps_status(status_api)
check("GPS status reports powered cap",
      any(line.startswith("CAP ON") for line in status_api.lines), True)

# A missing sysfs node (other kernel/overlay) must not break sampling.
wd.CAP_POWER = work / "missing" / "brightness"
wd._CAP_POWERED = False
wd.os.popen = lambda _cmd: io.StringIO("")
check("missing cap sysfs tolerated", wd.poll_gps(), None)
wd.CAP_POWER = saved_cap
wd._CAP_POWERED = False
wd.os.popen = saved_popen


# Uploads treat explicit rejection and HTTP errors as failures and never mark
# the file as sent; even a 2xx without the success marker is rejected.
class Response:
    def __init__(self, text: str, status: int = 200) -> None:
        self._body = text.encode("utf-8")
        self.status = status

    def read(self, _size: int) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False


saved_urlopen = wd.urllib.request.urlopen
cfg = {"wigle_token": "user:token", "wdgwars_key": "key"}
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
      wd.upload_one(probe, "wigle", {**split, "wdgwars_key": "key"}), "OK")
check("two-part Authorization header", sent_auth[-1], want_basic)
wd.urllib.request.urlopen = lambda _req, timeout: Response('{"success": true}')
wd.urllib.request.urlopen = lambda _req, timeout: Response(
    '{"success": false}')
check("wigle rejection", wd.upload_one(probe, "wigle", cfg), "FAIL REJECTED")


def http_401(_req, timeout):
    raise urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None)


wd.urllib.request.urlopen = http_401
check("HTTP error code kept", wd.upload_one(probe, "wigle", cfg),
      "FAIL HTTP 401")
wd.urllib.request.urlopen = lambda _req, timeout: Response("ok", 201)
check("WDG 2xx accepted", wd.upload_one(probe, "wdg", cfg), "OK")

for path in files.glob("wd-*"):
    path.unlink()
for name in ("wd-c.csv", "wd-d.csv"):
    (files / name).write_text("csv\n", encoding="utf-8")


def mixed(_req, timeout):
    if b"wd-c.csv" in _req.data:
        return Response('{"success": true}')
    return Response('{"success": false}')


wd.urllib.request.urlopen = mixed
progress: list[str] = []
result = wd.upload("wigle", all_files=True, progress=progress.append)
check("partial upload reported", "WIGLE:1/2" in result and "FAIL" in result,
      True)
check("progress per file", len(progress), 2)
check("failed file not marked",
      Path(str(files / "wd-d.csv") + ".wigle.uploaded").exists(), False)
wd.urllib.request.urlopen = saved_urlopen

# Uploading while a scan is live must finalise it and release the CSV so the
# next scan cannot keep rewriting an already-marked file.
wd.CONFIG.write_text("{}", encoding="utf-8")
wd.LIVE.update({"running": True, "pid": 4242, "iface": "",
                "prefix": str(data / "capture-live"),
                "csv": str(files / "wd-live.csv")})
wd.PID.write_text("999999\n", encoding="utf-8")
wd.set_monitor = lambda _iface, _enabled: True
wd.command_ok = lambda _cmd: False
check("no token stops upload", wd.upload("wigle"), "NO WIGLE TOKEN")
check("upload stopped live scan", wd.LIVE["running"], False)
check("uploaded CSV released", wd.LIVE["csv"], "")
wd.command_ok = saved_ok
wd.set_monitor = saved_monitor


# Entering the payload never inherits a scanner from a previous session.
saved_refresh = wd.refresh_hardware
wd.refresh_hardware = lambda: None
wd.LIVE.update({
    "running": True, "pid": 4242, "csv": str(files / "wd-old.csv"),
    "prefix": str(data / "capture-old"), "adapter_test": "ALFA OK wlan1 9 AP",
})


class FakeAPI:
    def __init__(self) -> None:
        self.frames = 0

    def screen(self, *_args) -> None:
        self.frames += 1

    def message(self, *_args, **_kwargs) -> None:
        self.frames += 1

    def read_key(self, *_args) -> str:
        self.frames += 1
        return "esc"


wd.run(FakeAPI())
check("stale scan cleared", wd.LIVE["running"], False)
check("stale PID cleared", wd.LIVE["pid"], 0)
check("stale paths cleared", (wd.LIVE["csv"], wd.LIVE["prefix"],
                              wd.LIVE["adapter_test"]), ("", "", ""))
check("saved state stopped", json.loads(wd.STATE.read_text())["running"],
      False)
wd.refresh_hardware = saved_refresh


# Runtime dashboard: compact telemetry, token state and explicit upload rows.
wd.LIVE.update({
    "iface": "wlan1", "running": True, "note": "",
    "last_upload": "WIGLE:2/2 OK", "adapter_test": "ALFA OK wlan1 12 AP",
})
wd.HARDWARE.update({"mode": "monitor"})
wd.GPS_LAST.update({
    "mode": 3, "sats": 12, "lat": 51.5123, "lon": -0.1234,
    "seen": time.monotonic(), "daemon": 1,
})
wd.CONFIG.write_text(json.dumps({"wigle_token": "Basic abc",
                                 "wdgwars_key": "key"}), encoding="utf-8")
lines = wd.dashboard_lines(4)
check("dashboard eight lines", len(lines), 8)
check("dashboard fits 42 columns", max(len(line) for line in lines) <= 42, True)
check("dashboard scan and AP count",
      "LIVE" in lines[0] and f"AP {len(wd.SEEN):04d}" in lines[0], True)
check("dashboard GPS telemetry",
      "GPS:3D/12" in lines[1] and "51.5123" in lines[1], True)
check("dashboard adapter telemetry",
      "IF wlan1" in lines[2] and "ALFA:OK" in lines[2], True)
check("dashboard token state", "KEY W:SET D:SET" in lines[3], True)
check("dashboard last upload", "LAST WIGLE:2/2 OK" in lines[3], True)
joined = " ".join(lines)
check("dashboard upload rows",
      "WIGLE UPLOAD" in joined and "WDG UPLOAD" in joined and
      "UPLOAD BOTH" in joined, True)
check("dashboard selection marker", lines[6].startswith(">5 "), True)
check("dashboard footer fits", len(wd.status_footer()) <= 52, True)

wd.CONFIG.write_text("{}", encoding="utf-8")
check("empty token state", "KEY W:-" in wd.dashboard_lines(0)[3], True)
wd.CONFIG.write_text(json.dumps({"wigle": "user:legacy",
                                 "wdg": "legacy"}), encoding="utf-8")
check("legacy keys visible", "KEY W:SET D:SET" in
      wd.dashboard_lines(0)[3], True)
wd.CONFIG.write_text(json.dumps(split), encoding="utf-8")
check("two-part keys visible", "KEY W:SET" in wd.dashboard_lines(0)[3], True)

class SequenceAPI:
    def __init__(self, keys: list[str]) -> None:
        self.keys = list(keys)
        self.screens: list[list[str]] = []

    def screen(self, _title, lines, _footer) -> None:
        self.screens.append(list(lines))

    def message(self, *_args, **_kwargs) -> None:
        pass

    def read_key(self, *_args) -> str:
        return self.keys.pop(0) if self.keys else "esc"


# Device-side key screen edits the two WiGLE values independently and never
# paints a stored secret back into the text editor.
saved_enter = wd.enter_text
wd.CONFIG.write_text("{}", encoding="utf-8")
entered: list[tuple[str, str]] = []


def fake_enter(_api, title: str, current: str = "") -> str:
    entered.append((title, current))
    return {"WIGLE API NAME": "name-1", "WIGLE API TOKEN": "token-1",
            "WDG API KEY": "wdg-1"}[title]


wd.enter_text = fake_enter
key_api = SequenceAPI(["1", "2", "3", "esc"])
wd.api_keys(key_api)
check("three separate key editors", [title for title, _ in entered],
      ["WIGLE API NAME", "WIGLE API TOKEN", "WDG API KEY"])
check("key editors never prefill secrets", [cur for _, cur in entered],
      ["", "", ""])
saved_cfg = json.loads(wd.CONFIG.read_text(encoding="utf-8"))
check("device saved two-part WiGLE",
      (saved_cfg["wigle_api_name"], saved_cfg["wigle_api_token"]),
      ("name-1", "token-1"))
check("key screen shows both WiGLE fields",
      "1 WIGLE NAME SET" in key_api.screens[-1] and
      "2 WIGLE TOKEN SET" in key_api.screens[-1], True)
wd.enter_text = saved_enter


saved_upload = wd.upload
wd.upload = lambda _target, all_files=False, progress=None: "WIGLE:1/1 OK"
api = SequenceAPI(["5", "esc"])
wd.run(api)
check("upload result recorded", wd.LIVE["last_upload"], "WIGLE:1/1 OK")
check("upload result on dashboard",
      any("LAST WIGLE:1/1 OK" in line for line in api.screens[-1]), True)

api = SequenceAPI(["x", "esc"])
wd.run(api)
check("X moves down one row",
      any(">3 " in line for line in api.screens[-1]), True)
api = SequenceAPI(["f", "esc"])
wd.run(api)
check("F moves up one row",
      any(">7 " in line for line in api.screens[-1]), True)
api = SequenceAPI(["c", "esc"])
wd.run(api)
check("C moves right, not activate",
      any(">2 " in line for line in api.screens[-1]), True)
api = SequenceAPI(["z", "esc"])
wd.run(api)
check("Z moves left", any(">8 " in line for line in api.screens[-1]), True)
wd.upload = saved_upload

# The adapter list is a single column: all four original arrows move one row,
# and C must not select an adapter.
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

print("WARDROVE RELIABILITY CHECKS PASSED")
