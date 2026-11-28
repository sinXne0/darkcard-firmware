#!/usr/bin/env python3
"""Host checks for web-native wardrive token entry.

Starts the real HTTP handler on an ephemeral localhost port so the config
routes, file-browsing exclusion and browser markup are exercised end to end.
"""

from __future__ import annotations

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


try:
    check("config initially empty", get_json("/api/config"),
          {"wigle_token": False, "wdgwars_key": False})

    status, body = request("/api/config", "POST", {
        "wigle_token": "user:token", "wdgwars_key": "  abc123  ",
        "unrelated": "must not be stored"})
    check("save both tokens status", status, 200)
    saved = json.loads(body)
    check("saved key list", saved["saved"],
          ["wigle_token", "wdgwars_key"])
    check("presence flags only", (saved["wigle_token"], saved["wdgwars_key"]),
          (True, True))
    check("no token echoed in response",
          "user:token" in body.decode() or "abc123" in
          body.decode(), False)

    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("wigle normalised", cfg["wigle_token"], "Basic dXNlcjp0b2tlbg==")
    check("wdg key stripped", cfg["wdgwars_key"], "abc123")
    check("unrelated POST key ignored", "unrelated" in cfg, False)
    check("token file owner-only", CONFIG.stat().st_mode & 0o777, 0o600)
    check("GET reflects saved tokens", get_json("/api/config"),
          {"wigle_token": True, "wdgwars_key": True})

    # A full Basic value passes through; a partial update keeps the other key.
    request("/api/config", "POST", {"wigle_token": "Basic alreadyencoded"})
    request("/api/config", "POST", {"wdgwars_key": "wdg-only"})
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("Basic value passthrough", cfg["wigle_token"], "Basic alreadyencoded")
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
    check("evidence download works",
          request("/api/download?path=wardrive/files/wd-check.csv")[0], 200)

    # Observer mode is read-only, including token writes.
    request("/api/observer", "POST", {"observer": True})
    check("observer blocks token write",
          request("/api/config", "POST", {"wdgwars_key": "nope"})[0], 403)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    check("observer write ignored", cfg["wdgwars_key"], "wdg-only")
    request("/api/observer", "POST", {"observer": False})

    status, html = request("/")
    page = html.decode("utf-8")
    check("index serves token panel",
          status == 200 and "WARDRIVE UPLOAD TOKENS" in page, True)
    check("password fields", page.count('type="password"'), 2)
    check("both upload targets named",
          "WiGLE" in page and "WDGoWars" in page and
          "UPLOAD BOTH" in page, True)
    check("browser never echoes saved tokens",
          "wdg-only" in page or "alreadyencoded" in page, False)
    check("keypad text entry isolated",
          "/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)" in page, True)
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    keys.close()

print("WEB CONFIG CHECKS PASSED")
