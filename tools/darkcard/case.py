#!/usr/bin/env python3
"""Chain-of-custody case state for DarkCard tools.

A case owns a directory under ``$DARKCARD_DATA/cases``.  The active pointer,
manifest, evidence log, notes and bundles all live under that same data root so
tests can redirect every write with ``DARKCARD_DATA``.  Importing this module
has no filesystem side effects; directories are created on first use.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_DATA = Path.home() / ".local/share/darkcard"
DATA = Path(os.environ.get("DARKCARD_DATA", str(_DEFAULT_DATA)))

SCOPE_KEYS = ("ssid", "bssid", "ip", "mac")
_LOCK = threading.RLock()
_CHUNK = 1024 * 1024


def _data() -> Path:
    """Return the data root, honouring DARKCARD_DATA changes after import."""
    global DATA
    value = os.environ.get("DARKCARD_DATA")
    if value is not None:
        candidate = Path(value)
        if candidate != DATA:
            DATA = candidate
    return DATA


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def _safe_name(value: object, fallback: str = "item") -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._")
    return (name or fallback)[:60]


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(
            json.dumps(value, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _normalise_scope(raw: dict | None) -> dict[str, list[str]]:
    scope = {key: [] for key in SCOPE_KEYS}
    for key, value in (raw or {}).items():
        if key not in scope:
            continue
        if isinstance(value, (str, bytes)):
            values = [value]
        else:
            try:
                values = list(value)
            except TypeError:
                values = [value]
        scope[key] = [str(item).strip() for item in values if str(item).strip()]
    return scope


def _pointer_path() -> Path:
    return _data() / "active.json"


def _cases_dir() -> Path:
    return _data() / "cases"


def _active() -> tuple[dict, Path] | None:
    """Read the active manifest and its case directory, or None."""
    pointer = _read_json(_pointer_path())
    if not pointer:
        return None
    dirname = str(pointer.get("dir", ""))
    if not dirname or Path(dirname).name != dirname:
        return None
    case_dir = _cases_dir() / dirname
    manifest = _read_json(case_dir / "manifest.json")
    if not manifest:
        return None
    return manifest, case_dir


def _require_active() -> tuple[dict, Path]:
    active = _active()
    if active is None:
        raise RuntimeError("no active case")
    return active


def _with_path(manifest: dict, case_dir: Path) -> dict:
    result = dict(manifest)
    result["path"] = str(case_dir)
    result["dir"] = case_dir.name
    return result


def start(name: str, operator: str = "", scope: dict | None = None) -> dict:
    """Open a new case.  An existing case is closed first."""
    with _LOCK:
        if _active() is not None:
            stop()
        case_id = uuid.uuid4().hex[:12]
        case_dir = _cases_dir() / f"{_stamp()}-{case_id}-{_safe_name(name, 'case')}"
        (case_dir / "evidence").mkdir(parents=True, exist_ok=True)
        (case_dir / "reports").mkdir(parents=True, exist_ok=True)
        (case_dir / "evidence.jsonl").write_text("", encoding="utf-8")
        (case_dir / "notes.txt").write_text("", encoding="utf-8")
        manifest = {
            "id": case_id,
            "name": str(name),
            "operator": str(operator),
            "scope": _normalise_scope(scope),
            "started_at": _now(),
            "stopped_at": None,
            "evidence": [],
            "notes": [],
        }
        _write_json(case_dir / "manifest.json", manifest)
        _write_json(_pointer_path(), {
            "id": case_id, "dir": case_dir.name, "name": str(name),
        })
        return _with_path(manifest, case_dir)


def stop() -> dict | None:
    """Close the active case and return its final manifest."""
    with _LOCK:
        active = _active()
        if active is None:
            _pointer_path().unlink(missing_ok=True)
            return None
        manifest, case_dir = active
        manifest["stopped_at"] = _now()
        _write_json(case_dir / "manifest.json", manifest)
        _pointer_path().unlink(missing_ok=True)
        return _with_path(manifest, case_dir)


def current() -> dict | None:
    """Return the active case manifest, or None when no case is open."""
    with _LOCK:
        active = _active()
    return _with_path(*active) if active else None


def active() -> bool:
    with _LOCK:
        return _active() is not None


def path(*parts: str) -> Path:
    """Return a path inside the active case; raise when there is no case."""
    with _LOCK:
        active = _active()
    if active is None:
        raise RuntimeError("no active case")
    return active[1].joinpath(*parts)


def _ip_in(value: str, rules: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value in rules
    for rule in rules:
        if value == rule:
            return True
        try:
            if address in ipaddress.ip_network(rule, strict=False):
                return True
        except ValueError:
            continue
    return False


def _mac_prefix(value: str, rules: list[str]) -> bool:
    raw = value.strip().lower()
    compact = re.sub(r"[^0-9a-f]", "", raw)
    for rule in rules:
        pattern = str(rule).strip().lower()
        if not pattern:
            continue
        if raw == pattern or raw.startswith(pattern):
            return True
        short = re.sub(r"[^0-9a-f]", "", pattern)
        if short and compact.startswith(short):
            return True
    return False


def in_scope(kind: str, value: str) -> bool:
    """Check one value against the active scope.

    An empty scope (or no active case) allows everything.  IP rules accept
    exact addresses and CIDRs; BSSID/MAC rules accept exact values or prefixes;
    SSID rules are exact.
    """
    with _LOCK:
        active = _active()
    scope = active[0].get("scope", {}) if active else {}
    if not isinstance(scope, dict) or not any(scope.values()):
        return True
    kind = str(kind).lower()
    rules = scope.get(kind, [])
    if not rules:
        return True
    text = str(value)
    if kind == "ip":
        return _ip_in(text, rules)
    if kind in ("bssid", "mac"):
        return _mac_prefix(text, rules)
    return text in rules


def set_scope(scope: dict) -> dict:
    """Replace the active case scope and persist it; return the new scope."""
    with _LOCK:
        manifest, case_dir = _require_active()
        scope = _normalise_scope(scope)
        manifest["scope"] = scope
        _write_json(case_dir / "manifest.json", manifest)
        return {key: list(values) for key, values in scope.items()}


def add_scope(kind: str, value: str) -> dict:
    """Append one value to a scope list without duplicates; return the scope."""
    key = str(kind).lower()
    if key not in SCOPE_KEYS:
        raise ValueError(f"unknown scope kind: {kind}")
    item = str(value).strip()
    with _LOCK:
        manifest, case_dir = _require_active()
        scope = _normalise_scope(manifest.get("scope"))
        if item and item not in scope[key]:
            scope[key].append(item)
            manifest["scope"] = scope
            _write_json(case_dir / "manifest.json", manifest)
        return {name: list(values) for name, values in scope.items()}


def record(kind: str, source: Path, metadata: dict | None = None) -> dict:
    """Copy a file into the case, hash it, and log it in both manifests."""
    with _LOCK:
        manifest, case_dir = _require_active()
        src = Path(source)
        if not src.is_file():
            raise FileNotFoundError(str(src))
        target_dir = case_dir / "evidence" / (_safe_name(kind, "misc"))
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / (
            f"{_stamp()}-{uuid.uuid4().hex[:8]}-{_safe_name(src.name, 'evidence')}"
        )
        digest = hashlib.sha256()
        with src.open("rb") as reader, target.open("wb") as writer:
            for chunk in iter(lambda: reader.read(_CHUNK), b""):
                digest.update(chunk)
                writer.write(chunk)
        try:
            shutil.copystat(src, target)
        except OSError:
            pass
        entry = {
            "kind": str(kind),
            "source": str(src),
            "path": str(target),
            "relpath": target.relative_to(case_dir).as_posix(),
            "name": src.name,
            "sha256": digest.hexdigest(),
            "size": target.stat().st_size,
            "recorded_at": _now(),
            "metadata": dict(metadata or {}),
        }
        with (case_dir / "evidence.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
        manifest.setdefault("evidence", []).append(entry)
        _write_json(case_dir / "manifest.json", manifest)
        return dict(entry)


def notes(text: str) -> None:
    """Append a timestamped operator note to the active case."""
    with _LOCK:
        manifest, case_dir = _require_active()
        note = {"at": _now(), "text": str(text)}
        with (case_dir / "notes.txt").open("a", encoding="utf-8") as log:
            log.write(f"[{note['at']}] {note['text']}\n")
        manifest.setdefault("notes", []).append(note)
        _write_json(case_dir / "manifest.json", manifest)


def manifest() -> dict:
    """Return a copy of the active case manifest ({} with no case)."""
    with _LOCK:
        active = _active()
    return _with_path(*active) if active else {}


def bundle() -> Path:
    """Write a zip of the manifest, hash, notes and all evidence files."""
    with _LOCK:
        manifest_data, case_dir = _require_active()
        manifest_bytes = (
            json.dumps(manifest_data, indent=2, sort_keys=True, default=str) + "\n"
        ).encode("utf-8")
        (case_dir / "manifest.json").write_bytes(manifest_bytes)
        checksum = hashlib.sha256(manifest_bytes).hexdigest()
        (case_dir / "manifest.sha256").write_text(
            f"{checksum}  manifest.json\n", encoding="utf-8"
        )
        target = case_dir / f"{_safe_name(manifest_data.get('name', 'case'), 'case')}-bundle.zip"
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(case_dir / "manifest.json", "manifest.json")
            archive.write(case_dir / "manifest.sha256", "manifest.sha256")
            for name in ("notes.txt", "evidence.jsonl"):
                candidate = case_dir / name
                if candidate.is_file():
                    archive.write(candidate, name)
            for entry in manifest_data.get("evidence", []):
                rel = entry.get("relpath") or Path(str(entry.get("path", ""))).name
                candidate = case_dir / rel
                if candidate.is_file():
                    archive.write(candidate, rel)
        return target
