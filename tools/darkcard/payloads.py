"""DarkCard payload manager.

Payloads are small, reviewable Python modules contributed through GitHub pull
requests. This module installs/updates them from the generated payload index,
verifies each file's SHA-256 and exposes a tiny API to payload run() functions.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import tempfile
import tokenize
import urllib.request
from pathlib import Path
from types import ModuleType

from ui import H, W, debug

INDEX_URL = (
    "https://raw.githubusercontent.com/sinXne0/darkcard-firmware/"
    "main/payloads/index.json"
)
LOCAL_ROOT = Path("/home/kali/.local/share/darkcard/payloads")
DATA = (Path(os.environ.get(
    "DARKCARD_DATA", str(Path.home() / ".local/share/darkcard")))
    / "payloads" / "state.json")
TIMEOUT = 20
RECENT_LIMIT = 20

# Categories shown in the PAYLOADS tile. Payloads live in matching folders in
# the repository, but are installed flat as LOCAL_ROOT/<id>/ so existing ids and
# checksums stay stable across a folder reorganise.
CATEGORIES = (
    ("all", "ALL"), ("recon", "RECON"), ("wireless", "WIFI"),
    ("ethernet", "ETH"), ("bluetooth", "BT"), ("pentest", "PENTEST"),
    ("utility", "TOOLS"), ("terminal", "SHELL"),
)

# Tools a payload may shell out to. Names are reported only when the payload
# source mentions them and shutil.which() cannot find them on the device.
KNOWN_TOOLS = (
    "nmap", "tcpdump", "arp-scan", "ethtool", "nc", "ping",
    "airodump-ng", "aireplay-ng", "nmcli", "iw", "curl",
    "responder", "dnsmasq", "arpspoof", "tshark", "wifite",
)
TOOL_PATTERNS = tuple(
    (tool, re.compile(r"(?<!\w)" + re.escape(tool) + r"(?!\w)", re.IGNORECASE))
    for tool in KNOWN_TOOLS
)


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


def files_current(entry: dict) -> bool:
    """True when every published file is present with its signed checksum."""
    base = LOCAL_ROOT / entry["id"]
    for name, info in entry.get("files", {}).items():
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            return False
        path = base / relative
        try:
            actual = _sha256(path)
        except OSError:
            return False
        expected = str(info.get("sha256", "")).strip().lower()
        if actual.lower() != expected:
            return False
    return True


def needs_update(entry: dict) -> bool:
    """A newer version or drifted local bytes both require a clean reinstall."""
    if is_newer(entry.get("version", "0"), installed_version(entry["id"])):
        return True
    return bool(entry.get("files")) and not files_current(entry)


def ensure_installed(entry: dict) -> None:
    """Install or update a payload only when it is missing or outdated."""
    payload_id = entry["id"]
    base = LOCAL_ROOT / payload_id
    entry_file = base / entry.get("entry", "main.py")
    missing = any(not (base / name).is_file()
                  for name in entry.get("files", {}))
    if not entry_file.is_file() or missing or needs_update(entry):
        install(entry)


def install(entry: dict) -> None:
    """Download and verify every file, then swap the payload directory atomically."""
    target = LOCAL_ROOT / entry["id"]
    LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(
        prefix="." + entry["id"] + "-stage-", dir=str(LOCAL_ROOT)))
    previous: Path | None = None
    try:
        for name, info in entry.get("files", {}).items():
            # Reject path traversal from a remote index.
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"unsafe payload path: {name}")
            url, expected = info["url"], info["sha256"]
            request = urllib.request.Request(
                url, headers={"User-Agent": "DarkCard-OTA/1.0"})
            with urllib.request.urlopen(request, timeout=TIMEOUT * 3) as response:
                data = response.read()
            actual = hashlib.sha256(data).hexdigest()
            if actual.lower() != expected.strip().lower():
                raise ValueError(f"{name}: checksum mismatch")
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        # All bytes are verified before the installed directory changes. A
        # failed download cannot leave a half-installed payload.json behind.
        if target.exists():
            previous = Path(tempfile.mkdtemp(
                prefix="." + entry["id"] + "-old-", dir=str(LOCAL_ROOT)))
            previous.rmdir()
            os.replace(target, previous)
        try:
            os.replace(staging, target)
        except OSError:
            if previous is not None:
                os.replace(previous, target)
                previous = None
            raise
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)
        debug(f"payload installed {entry['id']} {entry.get('version')}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)


def sync(index: dict | None = None) -> tuple[list[str], list[str]]:
    """Install missing/outdated payloads; report changed and failed IDs."""
    index = index or fetch_index()
    changed: list[str] = []
    failed: list[str] = []
    for entry in index.get("payloads", []):
        if needs_update(entry):
            try:
                install(entry)
                changed.append(entry["id"])
            except Exception as exc:
                failed.append(entry["id"])
                debug(f"payload update failed {entry.get('id')}: {exc}")
    return changed, failed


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


# -- persistent UX state -------------------------------------------------


def _read_state() -> dict:
    try:
        state = json.loads(DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_state(state: dict) -> None:
    DATA.parent.mkdir(parents=True, exist_ok=True)
    temporary = ""
    try:
        with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=DATA.parent, delete=False) as handle:
            json.dump(state, handle)
            temporary = handle.name
        os.replace(temporary, DATA)
    except OSError:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _sections(state: dict) -> tuple[list[str], list[str], dict]:
    favorites = state.get("favorites")
    recent_ids = state.get("recent")
    params = state.get("params")
    favorites = [str(item) for item in favorites] if isinstance(favorites, list) else []
    recent_ids = [str(item) for item in recent_ids] if isinstance(recent_ids, list) else []
    params = params if isinstance(params, dict) else {}
    return favorites, recent_ids, params


def toggle_favorite(payload_id: str) -> bool:
    """Add/remove a payload from favourites; return its new favourite state."""
    key = str(payload_id)
    state = _read_state()
    favorites, recent_ids, params = _sections(state)
    if key in favorites:
        favorites = [item for item in favorites if item != key]
        favorite = False
    else:
        favorites.append(key)
        favorite = True
    state.update({"favorites": favorites, "recent": recent_ids, "params": params})
    _write_state(state)
    return favorite


def is_favorite(payload_id: str) -> bool:
    favorites, _recent, _params = _sections(_read_state())
    return str(payload_id) in favorites


def mark_used(payload_id: str) -> None:
    """Put a payload at the front of the recently-used list."""
    key = str(payload_id)
    state = _read_state()
    favorites, recent_ids, params = _sections(state)
    recent_ids = [item for item in recent_ids if item != key]
    recent_ids.insert(0, key)
    state.update({
        "favorites": favorites, "recent": recent_ids[:RECENT_LIMIT],
        "params": params,
    })
    _write_state(state)


def recent() -> list[str]:
    _favorites, recent_ids, _params = _sections(_read_state())
    return list(recent_ids)


def category_label(category: str) -> str:
    """Return the short LCD label for a category id."""
    for key, label in CATEGORIES:
        if key == category:
            return label
    return str(category).upper()[:4]


def filter_entries(entries, query: str = "",
                   favorites_only: bool = False,
                   category: str = "all") -> list[dict]:
    """Filter index entries by category, free text and/or favourite state."""
    needle = str(query).strip().lower()
    favorites = set(_read_state().get("favorites") or []) if favorites_only else set()
    result: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if category != "all" and str(entry.get("category", "utility")) != category:
            continue
        if favorites_only and str(entry.get("id", "")) not in favorites:
            continue
        if needle:
            fields = ("id", "name", "title", "description", "desc",
                      "summary", "category", "tags", "author")
            values = [str(entry.get(field, "")) for field in fields]
            tags = entry.get("tags")
            if isinstance(tags, (list, tuple)):
                values.extend(str(tag) for tag in tags)
            if needle not in " ".join(values).lower():
                continue
        result.append(entry)
    return result


def get_params(payload_id: str) -> dict:
    _favorites, _recent, params = _sections(_read_state())
    return dict(params.get(str(payload_id), {})) if isinstance(
        params.get(str(payload_id)), dict) else {}


def set_params(payload_id: str, **kwargs) -> dict:
    """Merge parameter overrides for one payload and return a safe copy."""
    key = str(payload_id)
    state = _read_state()
    favorites, recent_ids, params = _sections(state)
    current = params.get(key)
    current = dict(current) if isinstance(current, dict) else {}
    current.update(kwargs)
    params[key] = current
    state.update({"favorites": favorites, "recent": recent_ids, "params": params})
    _write_state(state)
    return dict(current)


# -- payload source inspection -------------------------------------------


def _source_lines(entry, module=None) -> list[str]:
    """Read payload source from a module, an inline string or a local file."""
    candidates: list[str] = []
    if module is not None:
        path = getattr(module, "__file__", None)
        if path:
            candidates.append(str(path))
        for attr in ("__source__", "source"):
            value = getattr(module, attr, None)
            if isinstance(value, str):
                return value.splitlines()
    if isinstance(entry, dict):
        value = entry.get("source")
        if isinstance(value, str):
            return value.splitlines()
        for attr in ("path", "file"):
            value = entry.get(attr)
            if value:
                candidates.append(str(value))
        payload_id = entry.get("id")
        if payload_id:
            relative = entry.get("entry", "main.py")
            if isinstance(relative, str):
                candidates.append(str(LOCAL_ROOT / str(payload_id) / relative))
    elif isinstance(entry, str) and entry:
        candidates.append(str(LOCAL_ROOT / entry / "main.py"))
    elif entry is not None and getattr(entry, "__file__", None):
        candidates.append(str(entry.__file__))
    for candidate in candidates:
        try:
            return Path(candidate).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
    return []


def _code_text(lines: list[str]) -> str:
    """Join source tokens, skipping comments and true docstrings."""
    source = "\n".join(lines)
    docstring_lines: set[tuple[int, int]] = set()
    try:
        tree = ast.parse(source)
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if not isinstance(body, list) or not body:
                continue
            if not isinstance(node, (ast.Module, ast.FunctionDef,
                                     ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            first = body[0]
            if (isinstance(first, ast.Expr) and
                    isinstance(first.value, ast.Constant) and
                    isinstance(first.value.value, str)):
                docstring_lines.add((first.value.lineno,
                                     first.value.end_lineno or first.value.lineno))
    except (SyntaxError, ValueError):
        pass
    tokens: list[str] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type in (tokenize.COMMENT, tokenize.NEWLINE, tokenize.NL,
                              tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER):
                continue
            if token.type == tokenize.STRING and any(
                    start <= token.start[0] <= end
                    for start, end in docstring_lines):
                continue
            tokens.append(token.string)
    except (tokenize.TokenError, IndentationError):
        return "\n".join(line for line in lines
                         if not line.lstrip().startswith("#"))
    return " ".join(tokens)


def missing_dependencies(entry: dict, module=None) -> list[str]:
    """Return known tools used by a payload but unavailable on the device."""
    text = _code_text(_source_lines(entry, module))
    found = {tool for tool, pattern in TOOL_PATTERNS if pattern.search(text)}
    return [tool for tool in KNOWN_TOOLS
            if tool in found and shutil.which(tool) is None]


def command_preview(entry: dict, module=None) -> list[str]:
    """Return up to four source lines that look like tool commands."""
    preview: list[str] = []
    for line in _source_lines(entry, module):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if any(pattern.search(stripped) for _tool, pattern in TOOL_PATTERNS):
            preview.append(stripped)
            if len(preview) == 4:
                break
    return preview


class PayloadAPI:
    """Minimal, stable interface passed to payload.run()."""

    def __init__(self, launcher) -> None:
        self.launcher = launcher

    def screen(self, title: str, lines: list[str], footer: str = "") -> None:
        self.launcher.screen.show(
            self.launcher.draw_lines(title, lines[:8], footer))

    def image(self, image) -> bool:
        """Show a full-frame image on the same LCD/web screen as screen().

        Payloads that need a richer dashboard can compose a 320x170 RGB image
        and hand it here. Size is enforced so a bad payload cannot corrupt the
        framebuffer or the web mirror. Returns False when the screen cannot
        accept it; older launchers simply lack this method and callers fall
        back to screen().
        """
        try:
            if tuple(getattr(image, "size", ())) != (W, H):
                return False
            self.launcher.screen.show(image.convert("RGB"))
            return True
        except (AttributeError, OSError, TypeError, ValueError):
            return False

    def message(self, lines: list[str], seconds: float = 3.0) -> None:
        self.launcher.message(lines[:7], seconds)

    def read_key(self, timeout: float = 0.15):
        return self.launcher.read_key(timeout)

    def log(self, text: str) -> None:
        debug(f"payload: {text}")

    def _payload_id(self) -> str:
        """The launcher sets this while running a payload; older ones do not."""
        return str(getattr(self.launcher, "current_payload_id", "") or "")

    def param(self, key, default=""):
        """Read one persisted parameter for the currently running payload."""
        return get_params(self._payload_id()).get(str(key), default)

    def set_param(self, **kwargs) -> dict:
        """Persist parameter overrides for the currently running payload."""
        return set_params(self._payload_id(), **kwargs)

    def preview(self, entry_or_id) -> list[str]:
        """Preview the shell commands a payload entry/module would run."""
        try:
            if isinstance(entry_or_id, dict):
                return command_preview(entry_or_id)
            if (hasattr(entry_or_id, "__file__") or
                    hasattr(entry_or_id, "__source__")):
                return command_preview({}, module=entry_or_id)
            return command_preview({"id": str(entry_or_id or "")})
        except (OSError, TypeError, ValueError):
            return []

    def terminal(self, name: str = "main", prefill: str = "") -> None:
        """Hand the LCD/keyboard to a real Kali bash shell (core capability)."""
        import terminal  # local import keeps the payload API lightweight
        terminal.run_terminal(self.launcher, name, prefill)
