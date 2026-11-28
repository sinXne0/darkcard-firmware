"""DarkCard payload manager.

Payloads are small, reviewable Python modules contributed through GitHub pull
requests. This module installs/updates them from the generated payload index,
verifies each file's SHA-256 and exposes a tiny API to payload run() functions.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tempfile
import urllib.request
from pathlib import Path
from types import ModuleType

from ui import debug

INDEX_URL = (
    "https://raw.githubusercontent.com/sinXne0/darkcard-firmware/"
    "main/payloads/index.json"
)
LOCAL_ROOT = Path("/home/kali/.local/share/darkcard/payloads")
TIMEOUT = 20


def version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in str(value).split("."):
        digits = ""
        for char in chunk:
            if not char.isdigit():
                break
            digits += char
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer(candidate: str, current: str) -> bool:
    return version_tuple(candidate) > version_tuple(current)


def fetch_index() -> dict:
    request = urllib.request.Request(INDEX_URL, headers={"User-Agent": "DarkCard-OTA/1.0"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_manifest(path: Path) -> dict | None:
    try:
        return json.loads((path / "payload.json").read_text())
    except (OSError, ValueError):
        return None


def installed_version(payload_id: str) -> str:
    manifest = _read_manifest(LOCAL_ROOT / payload_id)
    return str(manifest.get("version", "0")) if manifest else ""


def needs_update(entry: dict) -> bool:
    return is_newer(entry.get("version", "0"), installed_version(entry["id"]))


def ensure_installed(entry: dict) -> None:
    """Install or update a payload only when it is missing or outdated."""
    payload_id = entry["id"]
    entry_file = LOCAL_ROOT / payload_id / entry.get("entry", "main.py")
    if not entry_file.is_file() or needs_update(entry):
        install(entry)


def install(entry: dict) -> None:
    """Download and verify every file for one payload."""
    target = LOCAL_ROOT / entry["id"]
    target.mkdir(parents=True, exist_ok=True)
    for name, info in entry.get("files", {}).items():
        # Reject path traversal from a remote index.
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"unsafe payload path: {name}")
        url, expected = info["url"], info["sha256"]
        request = urllib.request.Request(url, headers={"User-Agent": "DarkCard-OTA/1.0"})
        with urllib.request.urlopen(request, timeout=TIMEOUT * 3) as response:
            data = response.read()
        actual = hashlib.sha256(data).hexdigest()
        if actual.lower() != expected.strip().lower():
            raise ValueError(f"{name}: checksum mismatch")
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            handle.write(data)
            temporary = handle.name
        os.replace(temporary, destination)
    debug(f"payload installed {entry['id']} {entry.get('version')}")


def sync(index: dict | None = None) -> list[str]:
    """Install every missing/outdated payload. Returns the IDs that changed."""
    index = index or fetch_index()
    changed: list[str] = []
    for entry in index.get("payloads", []):
        if needs_update(entry):
            try:
                install(entry)
                changed.append(entry["id"])
            except Exception as exc:
                debug(f"payload update failed {entry.get('id')}: {exc}")
    return changed


def discover() -> list[dict]:
    found: list[dict] = []
    if not LOCAL_ROOT.exists():
        return found
    for path in sorted(LOCAL_ROOT.iterdir()):
        if not path.is_dir():
            continue
        manifest = _read_manifest(path)
        if manifest and manifest.get("id") == path.name:
            found.append(manifest)
    return found


def load_module(payload_id: str) -> ModuleType:
    path = LOCAL_ROOT / payload_id / "main.py"
    spec = importlib.util.spec_from_file_location(f"darkcard_payload_{payload_id}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load payload")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "run", None)):
        raise RuntimeError("payload has no run(api)")
    return module


class PayloadAPI:
    """Minimal, stable interface passed to payload.run()."""

    def __init__(self, launcher) -> None:
        self.launcher = launcher

    def screen(self, title: str, lines: list[str], footer: str = "") -> None:
        self.launcher.screen.show(
            self.launcher.draw_lines(title, lines[:7], footer))

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        self.launcher.message(lines[:7], seconds)

    def read_key(self, timeout: float = 0.15):
        return self.launcher.read_key(timeout)

    def log(self, text: str) -> None:
        debug(f"payload: {text}")

    def terminal(self) -> None:
        """Hand the LCD/keyboard to a real Kali bash shell (core capability)."""
        import terminal  # local import keeps the payload API lightweight
        terminal.run_terminal(self.launcher)
