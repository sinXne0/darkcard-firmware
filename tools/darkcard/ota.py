"""DarkCard OTA updater.

Fetches a version manifest from the DarkCard GitHub repository, verifies the
published SHA-256, installs the signed-by-HTTPS release package with dpkg and
lets the launcher service restart into the new UI.

No code from other projects is used here.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

MANIFEST_URL = (
    "https://raw.githubusercontent.com/sinXne0/darkcard-firmware/"
    "main/ota/manifest.json"
)
VERSION_FILE = Path("/etc/darkcard-version")
DEFAULT_VERSION = "0.0.0"
TIMEOUT = 20


def version_tuple(value: str) -> tuple[int, ...]:
    """Convert '1.2.3' into a comparable tuple, ignoring non-numeric suffixes."""
    parts: list[int] = []
    for chunk in value.strip().split("."):
        digits = ""
        for char in chunk:
            if not char.isdigit():
                break
            digits += char
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer(candidate: str, current: str) -> bool:
    return version_tuple(candidate) > version_tuple(current)


def current_version() -> str:
    try:
        return VERSION_FILE.read_text().strip() or DEFAULT_VERSION
    except OSError:
        return DEFAULT_VERSION


def fetch_manifest(url: str = MANIFEST_URL) -> dict:
    """Download and parse the OTA manifest."""
    request = urllib.request.Request(url, headers={"User-Agent": "DarkCard-OTA/1.0"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = response.read()
    manifest = json.loads(data.decode("utf-8"))
    for field in ("version", "url", "sha256"):
        if field not in manifest:
            raise ValueError(f"manifest missing {field}")
    return manifest


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download_package(manifest: dict, destination: str | Path) -> None:
    """Download the release .deb and refuse to keep a bad checksum."""
    request = urllib.request.Request(
        manifest["url"], headers={"User-Agent": "DarkCard-OTA/1.0"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT * 3) as response, \
            open(destination, "wb") as handle:
        while True:
            block = response.read(1024 * 256)
            if not block:
                break
            handle.write(block)
    actual = _sha256(destination)
    if actual.lower() != manifest["sha256"].strip().lower():
        raise ValueError(f"checksum mismatch: expected {manifest['sha256']}, got {actual}")


def install_package(path: str | Path) -> None:
    """Install the verified package. NOPASSWD sudo is configured on DarkCard."""
    result = subprocess.run(
        ["sudo", "-n", "dpkg", "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[-300:])


def update(manifest: dict) -> str:
    """Download, verify and install a manifest package. Returns new version."""
    with tempfile.TemporaryDirectory(prefix="darkcard-ota-") as work:
        package = os.path.join(work, "update.deb")
        download_package(manifest, package)
        install_package(package)
    # The package owns /etc/darkcard-version. Fall back only if an older deb
    # did not ship that file.
    if not VERSION_FILE.exists():
        try:
            VERSION_FILE.write_text(manifest["version"] + "\n")
        except OSError:
            pass
    return current_version()
