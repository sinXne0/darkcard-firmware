"""Launcher for apps installed by the official cardputer.cc Store.

Store apps register themselves as .desktop entries under
``/usr/share/APPLaunch/applications`` with executables under ``bin/``. This
module reads those entries so DarkCard's APPS tile can launch downloaded apps
without going back through the stock APPLaunch grid.
"""

from __future__ import annotations

import configparser
import os
import shlex
import subprocess
from pathlib import Path

APP_ROOT = Path("/usr/share/APPLaunch/applications")
BIN_ROOT = Path("/usr/share/APPLaunch/bin")
CWD = Path("/usr/share/APPLaunch")
SKIP_PREFIXES = ("darkcard-",)
SPECIFIERS = ("%f", "%F", "%u", "%U", "%i", "%c", "%k")


def _clean_exec(value: str) -> str:
    """Remove freedesktop specifiers; DarkCard passes no file/URL arguments."""
    for marker in SPECIFIERS:
        value = value.replace(marker, "")
    return value.strip()


def discover(root: Path = APP_ROOT, bin_root: Path = BIN_ROOT) -> list[dict]:
    """Return launchable store apps as {id, name, argv} dictionaries."""
    found: list[dict] = []
    if not root.is_dir():
        return found

    for desktop in sorted(root.glob("*.desktop")):
        if desktop.name.startswith(SKIP_PREFIXES):
            continue

        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read(desktop)
        except (OSError, configparser.Error):
            continue
        if not parser.has_section("Desktop Entry"):
            continue

        section = parser["Desktop Entry"]
        if section.get("type", "Application").strip().lower() not in ("", "application"):
            continue
        if section.getboolean("nodisplay", fallback=False) or \
                section.getboolean("hidden", fallback=False):
            continue

        exec_line = _clean_exec(section.get("exec", ""))
        if not exec_line:
            continue
        try:
            argv = shlex.split(os.path.expandvars(exec_line))
        except ValueError:
            continue
        if not argv:
            continue

        candidate = Path(argv[0])
        if candidate.is_absolute():
            executable = candidate if candidate.exists() else bin_root / candidate.name
        else:
            executable = bin_root / candidate
        if not executable.is_file() or not os.access(executable, os.X_OK):
            continue

        found.append({
            "id": desktop.stem,
            "name": section.get("name", desktop.stem).strip() or desktop.stem,
            "argv": [str(executable)] + argv[1:],
        })
    return found


def run_app(app: dict, timeout: int = 3600) -> None:
    """Run one discovered app after the launcher released the LCD/keyboard."""
    subprocess.run(app["argv"], cwd=str(CWD), check=False, timeout=timeout)
