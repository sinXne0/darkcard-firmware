#!/usr/bin/env python3
"""Tests for DarkCard field extras modules.

Run with: python3 scripts/test-field-extras.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check(label, got, expected=True):
    if got != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {got!r}")
    print(f"ok  {label}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="darkcard-field-extras-") as td:
        os.environ["DARKCARD_DATA"] = td

        # Provide fake case/jobs/reports modules before importing playbooks.
        calls = {"jobs": [], "case": [], "reports": []}

        fake_case = types.ModuleType("case")
        fake_case.active = lambda: {"id": "test-case"}
        fake_case.path = lambda *parts: str(Path(td, "case", *map(str, parts)))
        fake_case.record = lambda kind, source, metadata: calls["case"].append((kind, source, metadata))
        fake_case.in_scope = lambda kind, value: True
        fake_case.bundle = lambda: str(Path(td, "case-bundle.zip"))
        sys.modules["case"] = fake_case

        fake_jobs = types.ModuleType("jobs")
        fake_jobs.start = lambda label, command, timeout, evidence_kind: calls["jobs"].append((label, list(command), timeout, evidence_kind)) or f"job-{len(calls['jobs'])}"
        fake_jobs.all = lambda: list(calls["jobs"])
        fake_jobs.output = lambda jid: f"output:{jid}"
        sys.modules["jobs"] = fake_jobs

        fake_reports = types.ModuleType("reports")
        fake_reports.build = lambda fmt: calls["reports"].append(fmt) or str(Path(td, f"report.{fmt}"))
        sys.modules["reports"] = fake_reports

        sys.path.insert(0, str(ROOT / "tools" / "darkcard"))

        import wifi_extras  # noqa: E402
        import eth_extras  # noqa: E402
        import diagnostics  # noqa: E402
        import playbooks  # noqa: E402

        # The tools layer must honour wardrive's .uploaded markers and write
        # them on success so payload and tools cannot double-submit a CSV.
        upload_dir = Path(td) / "wardrive" / "files"
        upload_dir.mkdir(parents=True)
        marked = upload_dir / "wd-marked.csv"
        pending = upload_dir / "wd-pending.csv"
        marked.write_text("csv\n", encoding="utf-8")
        pending.write_text("csv\n", encoding="utf-8")
        Path(str(marked) + ".wigle.uploaded").write_text("ok\n", encoding="utf-8")

        class UploadResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args) -> bool:
                return False

            def read(self) -> bytes:
                return b"<html>captive portal</html>"

        saved_urlopen = wifi_extras.urllib.request.urlopen
        wifi_extras.urllib.request.urlopen = \
            lambda _req, timeout: UploadResponse()
        try:
            ok, _msg = wifi_extras._post_upload(
                "wigle", pending, {"wigle_token": "user:token"})
        finally:
            wifi_extras.urllib.request.urlopen = saved_urlopen
        check("200 without success marker rejected", ok, False)

        # WiGLE's account page issues an API Name and an API Token separately;
        # the tools layer must combine them into the Basic auth header.
        import base64  # noqa: E402

        two_part = {"wigle_api_name": "api-name",
                    "wigle_api_token": "api-token"}
        want_auth = "Basic " + base64.b64encode(
            b"api-name:api-token").decode("ascii")
        check("tools two-part WiGLE auth",
              wifi_extras._wigle_credential(two_part), want_auth)

        class SuccessResponse(UploadResponse):
            def read(self) -> bytes:
                return b'{"success": true}'

        seen_auth: list[str] = []

        def capture_auth(req, timeout):
            seen_auth.append(req.headers.get("Authorization", ""))
            return SuccessResponse()

        saved_urlopen = wifi_extras.urllib.request.urlopen
        wifi_extras.urllib.request.urlopen = capture_auth
        try:
            ok, _msg = wifi_extras._post_upload("wigle", pending, two_part)
        finally:
            wifi_extras.urllib.request.urlopen = saved_urlopen
        check("tools two-part upload accepted", ok, True)
        check("tools two-part Authorization header", seen_auth[-1], want_auth)

        class BodyResponse(UploadResponse):
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

        saved_urlopen = wifi_extras.urllib.request.urlopen
        wifi_extras.urllib.request.urlopen = \
            lambda _req, timeout: BodyResponse(b'{"ok": true}')
        try:
            ok, _msg = wifi_extras._post_upload(
                "wdg", pending, {"wdgwars_key": "a" * 64})
        finally:
            wifi_extras.urllib.request.urlopen = saved_urlopen
        check("tools WDG explicit success accepted", ok, True)

        wifi_extras.urllib.request.urlopen = \
            lambda _req, timeout: BodyResponse(b"<html>maintenance</html>")
        try:
            ok, _msg = wifi_extras._post_upload(
                "wdg", pending, {"wdgwars_key": "a" * 64})
        finally:
            wifi_extras.urllib.request.urlopen = saved_urlopen
        check("tools WDG 2xx without marker rejected", ok, False)

        posted_keys: list[str] = []

        def never_called(req, timeout):
            posted_keys.append(req.headers.get("X-API-Key", ""))
            return BodyResponse(b'{"ok": true}')

        wifi_extras.urllib.request.urlopen = never_called
        try:
            ok, _msg = wifi_extras._post_upload(
                "wdg", pending, {"wdgwars_key": "short"})
        finally:
            wifi_extras.urllib.request.urlopen = saved_urlopen
        check("tools short WDG key rejected", (ok, posted_keys), (False, []))

        queue = Path(td) / "uploads.jsonl"
        queue.write_text(
            json.dumps({"service": "wigle", "path": str(marked)}) + "\n" +
            json.dumps({"service": "wdg", "path": str(pending)}) + "\n",
            encoding="utf-8",
        )
        posted: list[tuple[str, Path]] = []
        old_post = wifi_extras._post_upload
        wifi_extras._post_upload = lambda service, path, cfg: (
            posted.append((service, path)) or (True, "uploaded"))
        try:
            messages = wifi_extras.retry_uploads()
        finally:
            wifi_extras._post_upload = old_post
        check("marked CSV not reposted", posted,
              [("wdg", pending)])
        check("tools upload writes marker",
              Path(str(pending) + ".wdg.uploaded").exists(), True)
        check("queue drained", queue.exists(), False)
        check("upload messages", messages, ["uploaded"])

        # channel_plan
        plan = wifi_extras.channel_plan("abg", count=6, dwell=5)
        check("channel_plan length", len(plan), 6)
        check("channel_plan unique", len(plan) == len(set(plan)))
        check("channel_plan ints", all(isinstance(x, int) for x in plan))
        check("channel_plan has 1", 1 in plan)
        plan_b = wifi_extras.channel_plan("b", count=3, dwell=1)
        check("channel_plan b", plan_b, [1, 6, 11])

        # handshake_quality with canned CSV
        csv_path = Path(td) / "capture-01.csv"
        csv_path.write_text(
            "BSSID, first time seen, last time seen, channel, Speed, Privacy, Cipher, Authentication, Power, # beacons, # IV, LAN IP, ID-length, ESSID, Key\n"
            "AA:BB:CC:DD:EE:FF, 2026-01-01 00:00:00, 2026-01-01 00:00:10, 6, 54, WPA2, CCMP, PSK, -42, 10, 0, 0.0.0.0, 4, test, \n"
            "\n"
            "Station MAC, first time seen, last time seen, Power, # packets, BSSID, Probed ESSIDs\n"
            "11:22:33:44:55:66, 2026-01-01 00:00:01, 2026-01-01 00:00:09, -50, 5, AA:BB:CC:DD:EE:FF, \n",
            encoding="utf-8",
        )
        hq = wifi_extras.handshake_quality(csv_path)
        check("handshake_quality present", hq.get("present"), True)
        check("handshake_quality bssid", hq.get("bssid"), "aa:bb:cc:dd:ee:ff")
        check("handshake_quality has snr key", "snr" in hq)
        check("handshake_quality eapol_count int", isinstance(hq.get("eapol_count"), int))
        missing_hq = wifi_extras.handshake_quality(Path(td) / "missing.csv")
        check("handshake_quality missing tolerant", missing_hq.get("present"), False)

        half_path = Path(td) / "half.log"
        half_path.write_text("20:00:00  WPA HALF: AA:BB:CC:DD:EE:FF\n",
                             encoding="utf-8")
        half_hq = wifi_extras.handshake_quality(half_path)
        check("half handshake flagged", half_hq.get("half"), True)
        check("half handshake not complete", half_hq.get("complete"), False)
        full_path = Path(td) / "full.log"
        full_path.write_text("20:00:00  WPA handshake: AA:BB:CC:DD:EE:FF\n",
                             encoding="utf-8")
        full_hq = wifi_extras.handshake_quality(full_path)
        check("completed handshake flagged", full_hq.get("complete"), True)

        # eth_extras parsers via monkeypatched shell
        lldp_sample = """
LLDP, length 120
  Chassis ID TLV (1), length 7
    Subtype MAC address (4): aa:bb:cc:dd:ee:01
  Port ID TLV (2), length 3
    Subtype Interface Name (6): Gi1/0/1
  System Name TLV (5), length 6: switch1
"""
        dhcp_sample = """
12:00:00.000 IP 0.0.0.0.68 > 255.255.255.255.67: BOOTP/DHCP, Request
  Client-IP 0.0.0.0
  Vendor-Class Option 60, length 10: "android-dhcp"
  Option 56, length 4: 1.2.3.4
12:00:01.000 IP 192.168.1.1.67 > 192.168.1.100.68: BOOTP/DHCP, Reply
  Server-ID Option 54, length 4: 192.168.1.1
  Vendor-Class Option 60, length 3: "LAN"
"""
        mdns_sample = """
12:00:00 IP 192.168.1.5.5353 > 224.0.0.251.5353: 0 PTR printer._tcp.local.
12:00:01 IP 192.168.1.6.5353 > 224.0.0.251.5353: 0 A? myhost.local.
"""

        llmnr_sample = """
12:00:00 IP 192.168.1.10.5355 > 224.0.0.252.5355: UDP, length 24
  A? fileserver.
12:00:01 IP 192.168.1.20.5355 > 224.0.0.252.5355: UDP, length 24
  AAAA? workstation.
"""

        def fake_shell(cmd, seconds=30):
            if "ether proto 0x88cc" in cmd or "cdp" in cmd.lower() or "lldp" in cmd.lower():
                return lldp_sample
            if "udp port 67 or udp port 68" in cmd:
                return dhcp_sample
            if "udp port 5353" in cmd:
                return mdns_sample
            if "udp port 5355" in cmd:
                return llmnr_sample
            if "ethtool -S" in cmd:
                return "rx_errors: 1\ntx_dropped: 2\nok_counter: 3\n"
            return ""

        old_eth_shell = eth_extras.shell
        eth_extras.shell = fake_shell
        try:
            lldp = eth_extras.lldp_neighbors("eth0", seconds=1)
            check("lldp returns list", isinstance(lldp, list))
            check("lldp has entry", len(lldp) >= 1)
            check("lldp has chassis/port", any("chassis" in d or "port" in d for d in lldp))

            dhcp = eth_extras.dhcp_fingerprint("eth0", seconds=1)
            check("dhcp returns list", isinstance(dhcp, list))
            check("dhcp has entry", len(dhcp) >= 1)
            check("dhcp keys", any("server_id" in d or "vendor_class" in d or "option_56" in d for d in dhcp))

            mdns = eth_extras.mdns_discovery("eth0", seconds=1)
            check("mdns returns list", isinstance(mdns, list))
            check("mdns has entry", len(mdns) >= 1)
            check("mdns name", any("name" in d for d in mdns))

            llmnr = eth_extras.llmnr_discovery("eth0", seconds=1)
            check("llmnr returns list", isinstance(llmnr, list))
            # llmnr parsing can be heuristic; at least not crash and return list
        finally:
            eth_extras.shell = old_eth_shell

        # diagnostics.collect with monkeypatched run
        old_run = diagnostics.run
        diagnostics.run = lambda cmd, seconds=10: "ok\nline2\nline3\n"
        try:
            lines = diagnostics.collect(launcher=None)
            check("diagnostics returns list", isinstance(lines, list))
            check("diagnostics non-empty", len(lines) > 0)
            check("diagnostics strings", all(isinstance(x, str) for x in lines))
        finally:
            diagnostics.run = old_run

        # playbooks
        check("playbooks has WIRELESS SWEEP", "WIRELESS SWEEP" in playbooks.PLAYBOOKS)
        check("playbooks has WIRED ASSESSMENT", "WIRED ASSESSMENT" in playbooks.PLAYBOOKS)
        check("playbooks has EVIDENCE EXPORT", "EVIDENCE EXPORT" in playbooks.PLAYBOOKS)

        calls["jobs"].clear()
        result = playbooks.run("WIRELESS SWEEP", launcher=None, confirm=False)
        check("playbooks run returns list", isinstance(result, list))
        check("playbooks run non-empty", len(result) > 0)
        check("playbooks used jobs.start", len(calls["jobs"]) >= 1)

        calls["jobs"].clear()
        result2 = playbooks.run("EVIDENCE EXPORT", launcher=None, confirm=False)
        check("playbooks export returns list", isinstance(result2, list))

    print("all field extras tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
