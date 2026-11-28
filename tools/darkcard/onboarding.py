#!/usr/bin/env python3
"""First-run setup state for DarkCard.

The wizard lives in ``launcher.py``; this module owns the small JSON record it
writes under ``$DARKCARD_DATA/setup.json``.  Like the case and job stores, the
data root is resolved at call time so tests can redirect it with the
``DARKCARD_DATA`` environment variable after import.  No plaintext PIN is ever
stored: the launcher keeps a salted PBKDF2 digest here instead.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_DATA = Path.home() / ".local/share/darkcard"
DATA = Path(os.environ.get("DARKCARD_DATA", str(_DEFAULT_DATA)))
STATE_NAME = "setup.json"
ZONEINFO_ROOT = Path("/usr/share/zoneinfo")
PIN_MIN = 4
PIN_MAX = 8
_PBKDF2_ROUNDS = 120000

_DEFAULTS: dict = {
    "complete": False,
    "acknowledged": False,
    "operator": "",
    "timezone": "UTC",
    "pin": None,
    "wifi": {"mode": "saved", "ssid": ""},
    "ota_channel": "stable",
    "completed_at": "",
}


def _data() -> Path:
    """Return the data root, honouring DARKCARD_DATA changes after import."""
    global DATA
    value = os.environ.get("DARKCARD_DATA")
    if value is not None:
        candidate = Path(value)
        if candidate != DATA:
            DATA = candidate
    return DATA


def path() -> Path:
    return _data() / STATE_NAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load() -> dict:
    """Read setup state, filling in defaults for old or partial records."""
    try:
        raw = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    state = dict(_DEFAULTS)
    if isinstance(raw, dict):
        for key in _DEFAULTS:
            if key in raw:
                state[key] = raw[key]
    pin = state.get("pin")
    if not isinstance(pin, dict) or not pin.get("digest"):
        state["pin"] = None
    if not isinstance(state.get("wifi"), dict):
        state["wifi"] = {"mode": "saved", "ssid": ""}
    state["complete"] = bool(state.get("complete"))
    state["acknowledged"] = bool(state.get("acknowledged"))
    return state


def save(state: dict) -> dict:
    """Atomically write setup state with owner-only permissions."""
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(
            json.dumps(state, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return state


def is_complete() -> bool:
    return bool(load().get("complete"))


def complete(values: dict) -> dict:
    """Record a finished wizard run, including the authorised-use acknowledgement."""
    state = dict(_DEFAULTS)
    state.update(values)
    state["complete"] = True
    state["acknowledged"] = True
    state["completed_at"] = _now()
    return save(state)


def valid_pin(pin: str) -> bool:
    value = str(pin)
    return PIN_MIN <= len(value) <= PIN_MAX and value.isdigit()


def hash_pin(pin: str) -> dict:
    """Return a salted digest suitable for ``load()['pin']``."""
    if not valid_pin(pin):
        raise ValueError(f"PIN must be {PIN_MIN}-{PIN_MAX} digits")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", pin.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ROUNDS)
    return {"salt": salt, "digest": digest.hex(), "rounds": _PBKDF2_ROUNDS}


def has_pin(state: dict | None = None) -> bool:
    entry = (state if state is not None else load()).get("pin")
    return isinstance(entry, dict) and bool(entry.get("digest"))


def check_pin(pin: str, state: dict | None = None) -> bool:
    entry = (state if state is not None else load()).get("pin")
    if not isinstance(entry, dict) or not entry.get("digest"):
        return False
    try:
        rounds = int(entry.get("rounds", _PBKDF2_ROUNDS))
        salt = bytes.fromhex(str(entry["salt"]))
        expected = bytes.fromhex(str(entry["digest"]))
    except (KeyError, TypeError, ValueError):
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256", str(pin).encode("utf-8"), salt, rounds)
    return hmac.compare_digest(candidate, expected)


def canonical_timezone(value: str) -> str | None:
    """Return a safe zoneinfo name, or None when the zone is unknown."""
    zone = str(value).strip()
    if not zone or zone.startswith("/") or ".." in zone.split("/"):
        return None
    root = ZONEINFO_ROOT
    candidate = root / zone
    if candidate.is_file():
        return zone
    if zone.upper() == "UTC":
        return "UTC"
    # Accept case mistakes in names such as "america/new_york" without ever
    # leaving the zoneinfo tree.
    current = root
    resolved: list[str] = []
    for part in zone.split("/"):
        if not current.is_dir():
            return None
        matches = [p for p in current.iterdir()
                   if p.name.lower() == part.lower()]
        if not matches:
            return None
        current = matches[0]
        resolved.append(current.name)
    return "/".join(resolved) if current.is_file() else None
