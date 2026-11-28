#!/usr/bin/env python3
"""Host checks for wardrive scan, GPS and upload reliability."""

from __future__ import annotations

import importlib.util
import io
import json
import os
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

check("version bumped", wd.VERSION, "1.3.0")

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

check("WPA2 capability", wd.capabilities("WPA2", "WPA2"), "[WPA2-CCMP][ESS]")
check("WEP capability", wd.capabilities("WEP", ""), "[WEP][ESS]")
check("open capability", wd.capabilities("", ""), "[OPN][ESS]")
check("WPS capability", wd.capabilities("WPS", "WPA"), "[WPA-TKIP][WPS][ESS]")
check("2.4GHz frequency", wd.frequency("6"), "2437")
check("5GHz frequency", wd.frequency("36"), "5180")
check("6GHz frequency", wd.frequency("169"), "6795")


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
    "gpspipe: connect failed: Connection refused\n")
wd.poll_gps()
check("gpsd failure flagged", wd.GPS_LAST["daemon"], 0.0)
wd.GPS_LAST["seen"] = 0.0
check("gpsd offline indicator", wd.gps_indicator(), "GPS:OFF")
wd.os.popen = saved_popen
wd.GPS_LAST.update({"lat": 0.0, "lon": 0.0, "alt": 0.0, "acc": 0.0,
                    "mode": 0, "sats": 0, "seen": 0.0, "daemon": 1})


# Uploads treat explicit rejection and HTTP errors as failures and never mark
# the file as sent; 2xx without a JSON marker is still accepted.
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


# Entering the payload never inherits a scanner from a previous session.
saved_refresh = wd.refresh_hardware
wd.refresh_hardware = lambda: None
wd.LIVE["running"] = True
wd.LIVE["pid"] = 4242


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


saved_upload = wd.upload
wd.upload = lambda _target, all_files=False, progress=None: "WIGLE:1/1 OK"
api = SequenceAPI(["5", "esc"])
wd.run(api)
check("upload result recorded", wd.LIVE["last_upload"], "WIGLE:1/1 OK")
check("upload result on dashboard",
      any("LAST WIGLE:1/1 OK" in line for line in api.screens[-1]), True)

api = SequenceAPI(["x", "esc"])
wd.run(api)
check("linear menu navigation preserved",
      any(">2 " in line for line in api.screens[-1]), True)
wd.upload = saved_upload

print("WARDROVE RELIABILITY CHECKS PASSED")
