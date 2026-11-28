#!/usr/bin/env python3
"""Host-side checks for payload UX state and terminal helpers.

Run with: python3 scripts/test-terminal-payloads.py

DARKCARD_DATA is redirected to a temporary directory *before* importing the
device modules so no real device state is touched. No PTY is started here.
"""

import json
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

TMP = tempfile.TemporaryDirectory(prefix="darkcard-terminall-test-")
os.environ["DARKCARD_DATA"] = TMP.name
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "darkcard"))

import payloads  # noqa: E402
import terminal  # noqa: E402


def check(label, got, expected):
    assert got == expected, f"{label}: expected {expected!r}, got {got!r}"
    print(f"ok  {label}: {got!r}")


# -- payload state --------------------------------------------------------
check("state file under DARKCARD_DATA",
      payloads.DATA, Path(TMP.name) / "payloads" / "state.json")

check("favorite starts empty", payloads.is_favorite("scan"), False)
check("favorite on", payloads.toggle_favorite("scan"), True)
check("favorite reads back", payloads.is_favorite("scan"), True)
check("favorite off", payloads.toggle_favorite("scan"), False)
check("favorite restored", payloads.toggle_favorite("scan"), True)
check("second favorite", payloads.toggle_favorite("wardrive"), True)
saved = json.loads(payloads.DATA.read_text())
check("state persisted to disk", "favorites" in saved, True)

payloads.mark_used("scan")
payloads.mark_used("wardrive")
payloads.mark_used("scan")
check("recent order", payloads.recent(), ["scan", "wardrive"])
check("recent is a copy", payloads.recent().append("x") or
      payloads.recent(), ["scan", "wardrive"])

entries = [
    {"id": "scan", "name": "Port Scan", "description": "TCP sweep"},
    {"id": "wardrive", "name": "Wardrive", "description": "wifi map"},
    {"id": "info", "name": "Info", "description": "show version"},
]
check("filter by description",
      [e["id"] for e in payloads.filter_entries(entries, "tcp")], ["scan"])
check("filter by name",
      [e["id"] for e in payloads.filter_entries(entries, "WARD")], ["wardrive"])
check("favorites only",
      [e["id"] for e in payloads.filter_entries(entries, favorites_only=True)],
      ["scan", "wardrive"])
check("filter and favorite",
      [e["id"] for e in payloads.filter_entries(
          entries, "wifi", favorites_only=True)], ["wardrive"])
check("filter keeps original entries",
      payloads.filter_entries(entries, "tcp")[0] is entries[0], True)

check("params start empty", payloads.get_params("scan"), {})
check("set params", payloads.set_params("scan", target="10.0.0.1", ports="22"),
      {"target": "10.0.0.1", "ports": "22"})
check("params merge", payloads.set_params("scan", ports="443"),
      {"target": "10.0.0.1", "ports": "443"})
params = payloads.get_params("scan")
params["target"] = "mutated"
check("params returned by value", payloads.get_params("scan")["target"],
      "10.0.0.1")
check("params separated by id", payloads.get_params("wardrive"), {})


# -- payload source inspection --------------------------------------------
source = Path(TMP.name) / "fake-payload.py"
source.write_text(
    '"""Helper module.\n\n'
    'Docstrings mention tcpdump and curl but must be ignored.\n'
    '"""\n'
    '# ping and arp-scan appear only in this comment.\n'
    '\n'
    'def run(api):\n'
    '    # nmap in a comment is not a dependency.\n'
    '    command = "nmap -sV 127.0.0.1"\n'
    '    api.log(command)\n'
)
fake_module = types.SimpleNamespace(__file__=str(source))
real_which = payloads.shutil.which
try:
    payloads.shutil.which = lambda tool: ("/usr/bin/nmap" if tool == "nmap"
                                          else None)
    check("available tool not reported",
          payloads.missing_dependencies({"id": "fake"}, fake_module), [])
    payloads.shutil.which = lambda tool: None
    check("missing tool reported",
          payloads.missing_dependencies({"id": "fake"}, fake_module), ["nmap"])
finally:
    payloads.shutil.which = real_which

preview_source = Path(TMP.name) / "preview.py"
preview_source.write_text(
    '"""Preview payload."""\n'
    '# tcpdump -i eth0 is only a comment\n'
    'def run(api):\n'
    '    cmd = "nmap -sV \'{target}\'"\n'
    "    other = 'nc -w 2 host 80'\n"
    '    return cmd\n'
)
expected_preview = ['cmd = "nmap -sV \'{target}\'"',
                    "other = 'nc -w 2 host 80'"]
check("command preview",
      payloads.command_preview(
          {"id": "preview"}, types.SimpleNamespace(__file__=str(preview_source))),
      expected_preview)


# -- PayloadAPI -----------------------------------------------------------
class FakeLauncher:
    def __init__(self, payload_id=None):
        if payload_id is not None:
            self.current_payload_id = payload_id


api = payloads.PayloadAPI(FakeLauncher("scan"))
check("api default param", api.param("missing", "fallback"), "fallback")
check("api stored param", api.param("target"), "10.0.0.1")
check("api set_param", api.set_param(ports="8080"),
      {"target": "10.0.0.1", "ports": "8080"})
check("api set_param persisted", payloads.get_params("scan")["ports"], "8080")
check("api preview by module",
      api.preview(types.SimpleNamespace(__file__=str(preview_source))),
      expected_preview)
check("api preview unknown id", api.preview("not-installed"), [])
check("api param without id",
      payloads.PayloadAPI(FakeLauncher()).param("x", "d"), "d")


# -- terminal -------------------------------------------------------------
check("terminal key q", terminal.key_to_bytes("q", {}), b"q")
check("terminal key shift q", terminal.key_to_bytes("q", {"shift": True}), b"Q")
check("terminal key ctrl c", terminal.key_to_bytes("c", {"ctrl": True}), b"\x03")
check("terminal key alt x", terminal.key_to_bytes("x", {"alt": True}), b"\x1bx")
check("terminal key enter", terminal.key_to_bytes("ok", {}), b"\r")
check("terminal key backspace", terminal.key_to_bytes("bs", {}), b"\x7f")
check("terminal key arrow", terminal.key_to_bytes("up", {}), b"\x1b[A")
check("terminal f1 unchanged", terminal.key_to_bytes("f1", {}), b"\x1bOP")
check("terminal f2 unchanged", terminal.key_to_bytes("f2", {}), b"\x1bOQ")
check("terminal fn esc sends esc",
      terminal.key_to_bytes("esc", {"fn": True}), b"\x1b")
check("terminal esc exits", terminal.key_to_bytes("esc", {}), None)

check("named session signature",
      "def run_terminal(launcher, name: str = \"main\")" in
      Path(terminal.__file__).read_text(), True)
check("cheat sheet has six lines", len(terminal.CHEAT_SHEET), 6)
check("status line shows session name",
      "field" in terminal.status_line({}, "field"), True)
check("status line flash message",
      terminal.status_line({}, "main", "NOTE SAVED").startswith("NOTE SAVED"), True)
check("transcript strips ansi",
      terminal._transcript_text(bytearray(b"kali$ \x1b[32mnmap\x1b[0m\r\nok")),
      "kali$ nmap\nok")

class ScreenSpy:
    def __init__(self):
        self.frames = []

    def show(self, image):
        self.frames.append(image)


spy = ScreenSpy()
terminal.Renderer().render(spy, terminal.TerminalBuffer(), "main", False,
                           terminal.CHEAT_SHEET)
check("cheat sheet overlay rendered", len(spy.frames), 1)

TMP.cleanup()
print("all terminal/payload checks passed")
