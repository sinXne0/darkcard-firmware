#!/usr/bin/env python3
"""Host-side checks for payload UX state and terminal helpers.

Run with: python3 scripts/test-terminal-payloads.py

DARKCARD_DATA is redirected to a temporary directory *before* importing the
device modules so no real device state is touched. No PTY is started here.
"""

import hashlib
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

check("pentest category registered",
      "pentest" in [key for key, _label in payloads.CATEGORIES], True)
check("pentest label", payloads.category_label("pentest"), "PENTEST")
index = json.loads((ROOT / "payloads" / "index.json").read_text())
triad = next((e for e in index.get("payloads", [])
              if e.get("id") == "triad"), None)
check("triad published", triad is not None, True)
check("triad category", triad["category"], "pentest")
check("triad files checksummed", sorted(triad["files"]),
      ["README.md", "main.py", "payload.json"])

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
      "def run_terminal(launcher, name: str = \"main\", prefill: str = \"\")" in
      Path(terminal.__file__).read_text(), True)
check("prefill drops newlines",
      terminal.sanitize_prefill("sudo wifite\nreboot"), "sudo wifite reboot")
check("prefill keeps short printable commands",
      terminal.sanitize_prefill("sudo wifite -i wlan1"),
      "sudo wifite -i wlan1")
check("prefill is capped", len(terminal.sanitize_prefill("a" * 200)), 80)

seen_terminal: dict[str, str] = {}
_saved_run_terminal = terminal.run_terminal
try:
    terminal.run_terminal = lambda launcher, name, prefill: seen_terminal.update(
        name=name, prefill=prefill)
    api.terminal("wifite2", "sudo wifite")
finally:
    terminal.run_terminal = _saved_run_terminal
check("api forwards prefilled command", seen_terminal,
      {"name": "wifite2", "prefill": "sudo wifite"})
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


# A failed download must not leave a partially installed payload that looks
# current. Files are staged and verified before the installed dir is swapped.
class FakeResponse:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def read(self) -> bytes:
        return self.data


payload_root = Path(TMP.name) / "atomic-payloads"
payloads.LOCAL_ROOT = payload_root
main_data = b"print('atomic')\n"
manifest_data = json.dumps({
    "id": "atomic", "version": "1.0.0", "entry": "main.py",
}).encode() + b"\n"
extra_data = b"extra = 1\n"
entry = {
    "id": "atomic", "version": "1.0.0", "entry": "main.py",
    "files": {
        "main.py": {"url": "http://x/main.py",
                    "sha256": hashlib.sha256(main_data).hexdigest()},
        "payload.json": {"url": "http://x/payload.json",
                         "sha256": hashlib.sha256(manifest_data).hexdigest()},
        "extra.py": {"url": "http://x/extra.py",
                     "sha256": hashlib.sha256(extra_data).hexdigest()},
    },
}
responses = {
    "http://x/main.py": main_data,
    "http://x/payload.json": manifest_data,
    "http://x/extra.py": extra_data,
}
saved_urlopen = payloads.urllib.request.urlopen
payloads.urllib.request.urlopen = lambda req, timeout: FakeResponse(
    responses[req.full_url])


def install_bad_extra() -> None:
    responses["http://x/extra.py"] = b"corrupt\n"
    try:
        payloads.install(entry)
    except ValueError:
        pass


try:
    install_bad_extra()
    check("failed install leaves no payload", (payload_root / "atomic").exists(),
          False)
    responses["http://x/extra.py"] = extra_data
    payloads.install(entry)
    installed = payload_root / "atomic"
    check("atomic install has every file",
          sorted(p.name for p in installed.iterdir()),
          ["extra.py", "main.py", "payload.json"])
    check("installed version visible",
          payloads.installed_version("atomic"), "1.0.0")
    (installed / "extra.py").unlink()
    payloads.ensure_installed(entry)
    check("ensure_installed repairs missing file",
          (installed / "extra.py").read_bytes(), extra_data)
    (installed / "extra.py").write_bytes(b"tampered\n")
    check("checksum drift detected", payloads.needs_update(entry), True)
    payloads.ensure_installed(entry)
    check("ensure_installed repairs checksum drift",
          (installed / "extra.py").read_bytes(), extra_data)
finally:
    payloads.urllib.request.urlopen = saved_urlopen


# -- shipped wifite2 stack -------------------------------------------------
control = (ROOT / "packaging" / "build_deb.sh").read_text()
image = (ROOT / "scripts" / "darkcardize.sh").read_text()
WIFITE_STACK = (
    "wifite", "aircrack-ng", "reaver", "tshark", "ieee-data",
    "net-tools", "python3-chardet", "bully", "cowpatty", "hashcat",
    "hcxdumptool", "hcxtools", "macchanger",
)
for package in WIFITE_STACK:
    check(f"deb declares {package}", package in control, True)
    check(f"image installs {package}", package in image, True)
check("wifite payload ships",
      (ROOT / "payloads" / "wireless" / "wifite2" / "payload.json").is_file(),
      True)
check("wifite is a known tool", "wifite" in payloads.KNOWN_TOOLS, True)

TMP.cleanup()
print("all terminal/payload checks passed")
