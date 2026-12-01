#!/usr/bin/env python3
"""Host checks for web-native wardrive token entry.

Starts the real HTTP handler on an ephemeral localhost port so the config
routes, file-browsing exclusion and browser markup are exercised end to end.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = tempfile.TemporaryDirectory(prefix="darkcard-web-config-test-")
os.environ["DARKCARD_DATA"] = WORK.name
sys.path.insert(0, str(ROOT / "tools/darkcard"))

import webdevice  # noqa: E402


def check(label: str, got, expected) -> None:
    if got != expected:
        raise SystemExit(f"FAIL {label}: expected {expected!r}, got {got!r}")
    print(f"ok  {label}: {got!r}")


screen = webdevice.WebScreen()
keys = webdevice.WebKeys()
ui = types.SimpleNamespace(status="test")
server = ThreadingHTTPServer(
    ("127.0.0.1", 0), webdevice.build_handler(screen, keys, ui))
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"
CONFIG = webdevice._data_root() / "wardrive" / "config.json"


def request(path: str, method: str = "GET", payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def get_json(path: str) -> dict:
    status, body = request(path)
    check(f"GET {path} status", status, 200)
    return json.loads(body)


def raw_post(path: str, headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection(
        "127.0.0.1", server.server_address[1], timeout=5)
    conn.putrequest("POST", path)
    for name, value in headers.items():
        conn.putheader(name, value)
    conn.endheaders()
    conn.send(body)
    reply = conn.getresponse()
    status, data = reply.status, reply.read()
    conn.close()
    return status, data


try:
    empty_flags = {"wigle_api_name": False, "wigle_api_token": False,
                   "wigle_token": False, "wigle_ready": False,
                   "wdgwars_key": False}
    check("config initially empty", get_json("/api/config"), empty_flags)

    status, body = request("/api/config", "POST", {
        "wigle_api_name": "user", "wigle_api_token": "token",
        "wdgwars_key": "  abc123  ",
        "unrelated": "must not be stored"})
    check("save three token fields status", status, 200)
    saved = json.loads(body)
    check("saved key list", saved["saved"],
          ["wigle_api_name", "wigle_api_token", "wdgwars_key"])
    check("presence flags only",
          (saved["wigle_api_name"], saved["wigle_api_token"],
           saved["wigle_ready"], saved["wdgwars_key"]),
          (True, True, True, True))
    check("no token echoed in response",
          any(value in body.decode() for value in
              ('"user"', '"token"', '"abc123"')), False)

    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("wigle api name stored", cfg["wigle_api_name"], "user")
    check("wigle api token stored", cfg["wigle_api_token"], "token")
    check("no combined legacy written", cfg.get("wigle_token"), None)
    check("wdg key stripped", cfg["wdgwars_key"], "abc123")
    check("unrelated POST key ignored", "unrelated" in cfg, False)
    check("token file owner-only", CONFIG.stat().st_mode & 0o777, 0o600)
    check("GET reflects saved tokens", get_json("/api/config"),
          {"wigle_api_name": True, "wigle_api_token": True,
           "wigle_token": False, "wigle_ready": True,
           "wdgwars_key": True})

    # One half of the WiGLE pair is not a usable credential.
    CONFIG.write_text(json.dumps({"wigle_api_name": "only-name"}),
                      encoding="utf-8")
    check("half WiGLE credential not ready",
          get_json("/api/config")["wigle_ready"], False)
    CONFIG.write_text(json.dumps(cfg), encoding="utf-8")

    # Older combined credentials remain accepted for saved configs and API use.

    # A full Basic value passes through; a partial update keeps the other key.
    basic_value = "Basic dXNlcjphcGl0b2tlbg=="
    request("/api/config", "POST", {"wigle_token": basic_value})
    request("/api/config", "POST", {"wdgwars_key": "wdg-only"})
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("Basic value passthrough", cfg["wigle_token"], basic_value)
    check("partial update keeps wigle", cfg["wdgwars_key"], "wdg-only")
    check("unrelated config preserved", cfg.get("operator"), None)

    cfg["operator"] = "keep-me"
    CONFIG.write_text(json.dumps(cfg), encoding="utf-8")
    request("/api/config", "POST", {"wigle_token": "user:second"})
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("unrelated config key preserved", cfg["operator"], "keep-me")

    check("empty POST rejected", request("/api/config", "POST", {})[0], 400)
    check("non-string POST rejected",
          request("/api/config", "POST", {"wdgwars_key": 12})[0], 400)
    check("oversized POST rejected",
          request("/api/config", "POST", {"wigle_token": "x" * 257})[0], 400)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("rejected POST did not change config", cfg["wigle_token"],
          "Basic dXNlcjpzZWNvbmQ=")

    # Two simultaneous saves must not race on the temp file or lose a token.
    barrier = threading.Barrier(2)
    outcomes: list[int] = []

    def post_wigle() -> None:
        barrier.wait()
        outcomes.append(request("/api/config", "POST",
                                {"wigle_token": "user:parallel"})[0])

    def post_wdg() -> None:
        barrier.wait()
        outcomes.append(request("/api/config", "POST",
                                {"wdgwars_key": "parallel-key"})[0])

    workers = [threading.Thread(target=post_wigle),
               threading.Thread(target=post_wdg)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    check("parallel saves both accepted", sorted(outcomes), [200, 200])
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("parallel saves keep both keys",
          (cfg.get("wigle_token"), cfg.get("wdgwars_key")),
          ("Basic " + base64.b64encode(b"user:parallel").decode(),
           "parallel-key"))

    # Tokens must not be reachable through the unauthenticated file browser.
    decoy = webdevice._data_root() / "wardrive" / "files" / "wd-check.csv"
    decoy.parent.mkdir(parents=True, exist_ok=True)
    decoy.write_text("csv\n", encoding="utf-8")
    listing = get_json("/api/files")["files"]
    check("token config hidden from listing",
          any("config.json" in item["name"] for item in listing), False)
    check("decoy evidence listed",
          any(item["name"] == "wardrive/files/wd-check.csv"
              for item in listing), True)
    check("token config download blocked",
          request("/api/download?path=wardrive/config.json")[0], 404)
    check("status snapshot hidden from listing",
          any("status.json" in item["name"] for item in listing), False)
    check("status snapshot download blocked",
          request("/api/download?path=wardrive/status.json")[0], 404)
    check("evidence download works",
          request("/api/download?path=wardrive/files/wd-check.csv")[0], 200)

    # Observer mode is read-only, including token writes.
    request("/api/observer", "POST", {"observer": True})
    check("observer blocks token write",
          request("/api/config", "POST", {"wdgwars_key": "nope"})[0], 403)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("observer write ignored", cfg["wdgwars_key"], "parallel-key")
    request("/api/observer", "POST", {"observer": False})

    status, html = request("/")
    page = html.decode("utf-8")
    check("index serves token panel",
          status == 200 and "WARDRIVE UPLOAD TOKENS" in page, True)
    check("header API KEYS button",
          'id="api-keys"' in page and "API KEYS" in page, True)
    check("token panel is first sidebar panel",
          page.index('id="token-panel"') < page.index('id="keys"'), True)
    check("token badge wired",
          'id="token-badge"' in page and "TOKENS:" in page, True)
    check("API KEYS jumps to panel", "scrollIntoView" in page, True)
    check("API KEYS focuses WiGLE name",
          "wigle-name').focus" in page, True)
    check("two WiGLE boxes plus WDG",
          all(marker in page for marker in
              ('id="wigle-name"', 'id="wigle-token"', 'id="wdg-key"',
               'id="wigle-name-state"', 'id="wigle-token-state"')), True)
    check("single WiGLE box removed", 'id="wigle-state"' in page, False)
    check("password fields", page.count('type="password"'), 3)
    check("both upload targets named",
          "WiGLE" in page and "WDGoWars" in page and
          "UPLOAD BOTH" in page, True)
    check("browser never echoes saved tokens",
          any(value in page for value in
              ("only-name", "parallel-key", "wdg-only",
               "dXNlcjphcGl0b2tlbg==", "user:parallel")),
          False)
    check("keypad text entry isolated",
          "/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)" in page, True)
    check("button focus isolated", "closest('button')" in page, True)
    check("file links use textContent", "a.textContent=x.name" in page, True)
    check("wardrive panel present", 'id="wardrive-panel"' in page, True)
    check("wardrive panel polls API", "/api/wardrive" in page, True)
    check("device shell wraps the live LCD",
          'class="device-shell"' in page and 'id="device-keys"' in page, True)
    status, shell_png = request("/device-shell.png")
    check("device shell route", status, 200)
    check("device shell is png", shell_png[:4], b"\x89PNG")

    check("wardrive API absent", get_json("/api/wardrive")["available"], False)
    status_file = CONFIG.parent / "status.json"
    status_file.write_text(json.dumps({
        "ok": True, "tool": "Wardrive", "version": "1.9.0",
        "running": True, "source": "monitor", "interface": "wlan1",
        "note": "", "adapter": "ALFA:OK", "observations": 12,
        "wifi": 10, "ble": 2, "clients": 3,
        "gps": {"indicator": "GPS:3D/12", "mode": 3, "sats": 12,
                "latitude": 51.5, "longitude": -0.1, "accuracy": 6.0,
                "fresh": True, "usable": True, "cap": "ON"},
        "capture": {"files": 2, "confidence": 84,
                    "pending": {"wigle": 1, "wdg": 2},
                    "health": {"ticks": 10}},
        "last_upload": "WIGLE:1/1 OK",
        "wigle_api_token": "must-not-leak",
    }), encoding="utf-8")
    wardrive = get_json("/api/wardrive")
    check("wardrive API available", wardrive["available"], True)
    check("wardrive API telemetry",
          (wardrive["observations"], wardrive["capture"]["confidence"]),
          (12, 84))
    check("wardrive API GPS",
          (wardrive["gps"]["indicator"], wardrive["gps"]["usable"]),
          ("GPS:3D/12", True))
    check("wardrive API allow-lists fields",
          "must-not-leak" not in json.dumps(wardrive), True)

    # Protocol hardening: no request smuggling, no unbounded/degenerate lengths.
    status, _ = raw_post(
        "/api/config",
        {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
        b"3\r\nabc\r\n0\r\n\r\n")
    check("chunked POST rejected", status, 400)
    status, _ = raw_post(
        "/api/config",
        {"Content-Type": "application/json", "Content-Length": "-1"}, b"")
    check("negative length rejected", status, 400)
    status, _ = raw_post(
        "/api/config",
        {"Content-Type": "application/json", "Content-Length": "99999999"},
        b"")
    check("oversized length rejected", status, 400)
    status, _ = raw_post(
        "/api/config", {"Content-Type": "text/plain", "Content-Length": "2"},
        b"{}")
    check("wrong content type rejected", status, 400)
    check("invalid Basic token rejected",
          request("/api/config", "POST",
                  {"wigle_token": "Basic not-base64"})[0], 400)
    check("line break in WiGLE name rejected",
          request("/api/config", "POST",
                  {"wigle_api_name": "name\nwith-line"})[0], 400)
    check("line break in WiGLE token rejected",
          request("/api/config", "POST",
                  {"wigle_api_token": "secret\nwith-line"})[0], 400)

    # A rejected observer-mode POST must close the connection so a pipelined
    # observer toggle cannot be parsed as the next request.
    request("/api/observer", "POST", {"observer": True})
    toggle_body = json.dumps({"observer": False}).encode("utf-8")
    toggle = (
        f"POST /api/observer HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(toggle_body)}\r\n\r\n").encode("utf-8")
    first_body = b'{"wdgwars_key":"smuggled"}'
    status, _ = raw_post(
        "/api/config", {"Content-Type": "application/json",
                        "Content-Length": str(len(first_body) + len(toggle))},
        first_body + toggle)
    check("observer POST closes connection", status, 403)
    check("pipelined toggle ignored", get_json("/api/status")["observer"], True)
    request("/api/observer", "POST", {"observer": False})

    conn = http.client.HTTPConnection(
        "127.0.0.1", server.server_address[1], timeout=5)
    conn.request("HEAD", "/")
    reply = conn.getresponse()
    head_body = reply.read()
    check("HEAD status", reply.status, 200)
    check("HEAD has no body", head_body, b"")
    check("HEAD length matches GET",
          reply.getheader("Content-Length"), str(len(webdevice.HTML.encode())))
    conn.close()
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    keys.close()

print("WEB CONFIG CHECKS PASSED")
