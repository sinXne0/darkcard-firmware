"""Discover apps installed by the official Store.

Store apps register themselves as .desktop entries under
``/usr/share/APPLaunch/applications`` with executables under ``bin/``. Their
launcher icons are PNGs installed alongside the other image assets. DarkCard
reads those entries directly so downloaded apps appear as ordinary launcher
tiles with the icons they shipped.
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
IMAGE_ROOT = CWD / "share/images"
ICON_ROOTS = (
    Path.home() / ".local/share/icons",
    Path("/usr/share/icons/hicolor"),
    Path("/usr/local/share/icons/hicolor"),
)
SKIP_PREFIXES = ("darkcard-",)
SPECIFIERS = ("%f", "%F", "%u", "%U", "%i", "%c", "%k")


def _clean_exec(value: str) -> str:
    """Remove freedesktop specifiers; DarkCard passes no file/URL arguments."""
    for marker in SPECIFIERS:
        value = value.replace(marker, "")
    return value.strip()


def icon_path(icon: str, image_root: Path = IMAGE_ROOT) -> Path | None:
    """Resolve a .desktop Icon name to the PNG the app shipped."""
    name = str(icon or "").strip()
    if not name:
        return None

    candidates: list[Path] = []
    if name.startswith("/"):
        candidates.append(Path(name))
    elif "/" in name:
        candidates += [image_root / name, CWD / name, Path(name)]
    else:
        candidates += [image_root / name, image_root / f"{name}.png"]
        for root in ICON_ROOTS:
            if root.name == "hicolor":
                for size in ("128x128", "96x96", "64x64", "48x48", "32x32",
                             "scalable"):
                    candidates.append(root / size / "apps" / f"{name}.png")
            else:
                candidates += [root / f"{name}.png", root / "apps" / f"{name}.png"]

    for candidate in candidates:
        if candidate.suffix.lower() == ".png" and candidate.is_file():
            return candidate
    return None


def discover(root: Path = APP_ROOT, bin_root: Path = BIN_ROOT,
             image_root: Path | None = None) -> list[dict]:
    """Return launchable store apps as dictionaries for the launcher."""
    found: list[dict] = []
    images = (image_root if image_root is not None
              else bin_root.parent / "share/images")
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
            if not executable.is_file():
                executable = bin_root / candidate.name
        if not executable.is_file() or not os.access(executable, os.X_OK):
            continue

        icon = section.get("icon", "").strip()
        resolved = icon_path(icon, images)
        found.append({
            "id": desktop.stem,
            "name": section.get("name", desktop.stem).strip() or desktop.stem,
            "icon": icon,
            "icon_path": str(resolved) if resolved else None,
            "argv": [str(executable)] + argv[1:],
        })
    return found


def run_app(app: dict, timeout: int = 3600) -> None:
    """Run one discovered app after the launcher released the LCD/keyboard."""
    subprocess.run(app["argv"], cwd=str(CWD), check=False, timeout=timeout)
