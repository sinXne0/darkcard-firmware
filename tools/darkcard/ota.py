"""DarkCard OTA updater.

Fetches a version manifest from the DarkCard GitHub repository, verifies its
Ed25519 signature and the published SHA-256, installs the release package with
dpkg, and lets the launcher service restart into the new UI.

No code from other projects is used here.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
RAW_BASE = (
    "https://raw.githubusercontent.com/sinXne0/darkcard-firmware/main/ota/"
)
# raw.githubusercontent.com keeps serving stale manifest bytes even with a
# cache-busting query. The contents API reads the commit tree directly, so the
# live launcher checks that instead; raw URLs remain valid for tagged rollback.
API_BASE = (
    "https://api.github.com/repos/sinXne0/darkcard-firmware/contents/ota/"
)
CHANNEL_FILES = {"stable": "manifest.json", "beta": "manifest-beta.json"}
VERSION_FILE = Path("/etc/darkcard-version")
DEFAULT_VERSION = "0.0.0"
TIMEOUT = 20
DATA = Path(os.environ.get(
    "DARKCARD_DATA", str(Path.home() / ".local/share/darkcard")))
OTA_DIR = DATA / "ota"
CHANNEL_FILE = OTA_DIR / "channel.txt"
ROLLBACK_FILE = OTA_DIR / "rollback.json"
PUBLIC_KEY = HERE / "ota_public.pem"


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


def get_channel() -> str:
    try:
        value = CHANNEL_FILE.read_text().strip().lower()
    except OSError:
        return "stable"
    return value if value in CHANNEL_FILES else "stable"


def set_channel(channel: str) -> str:
    name = str(channel).strip().lower()
    if name not in CHANNEL_FILES:
        raise ValueError(f"unknown channel: {channel}")
    OTA_DIR.mkdir(parents=True, exist_ok=True)
    CHANNEL_FILE.write_text(name + "\n", encoding="utf-8")
    return name


def manifest_url(channel: str | None = None) -> str:
    name = channel or get_channel()
    return RAW_BASE + CHANNEL_FILES.get(name, CHANNEL_FILES["stable"])


def api_manifest_url(channel: str | None = None) -> str:
    """Fresh-manifest URL backed by GitHub's uncached contents API."""
    name = channel or get_channel()
    return API_BASE + CHANNEL_FILES.get(name, CHANNEL_FILES["stable"])


def signature_url(url: str) -> str:
    base, sep, query = url.partition("?")
    suffix = "?" + query if query else ""
    if base.endswith("manifest-beta.json"):
        return base[:-len("manifest-beta.json")] + "manifest-beta.sig" + suffix
    if base.endswith("manifest.json"):
        return base[:-len("manifest.json")] + "manifest.sig" + suffix
    return base + ".sig" + suffix


def _cache_busted(url: str) -> str:
    """Force a fresh manifest read; GitHub's raw CDN can serve stale files."""
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}cb={time.time_ns()}"


def _download(url: str, timeout: int = TIMEOUT,
              accept: str | None = None) -> bytes | None:
    headers = {
        "User-Agent": "DarkCard-OTA/1.0",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    if accept:
        headers["Accept"] = accept
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 403):
            return None
        raise


def _fetch_api_signature(url: str) -> bytes | None:
    """Fetch a binary signature through the Git blob API, not UTF-8 base64.

    The contents API mangles non-text files (it UTF-8 encodes the raw bytes
    before base64). Blob objects with Accept: raw return the exact signature.
    """
    data = _download(url)
    if data is None:
        return None
    payload = json.loads(data.decode("utf-8"))
    sha = payload.get("sha") if isinstance(payload, dict) else None
    if not sha:
        raise ValueError("signature blob SHA missing")
    repo_prefix = url.split("/contents/", 1)[0]
    return _download(f"{repo_prefix}/git/blobs/{sha}",
                     accept="application/vnd.github.raw")


def _fetch_content(url: str) -> bytes | None:
    """Return raw bytes from either a raw file URL or a GitHub API URL."""
    if url.startswith(API_BASE) and url.endswith(".sig"):
        return _fetch_api_signature(url)
    data = _download(url)
    if data is None or not url.startswith(API_BASE):
        return data
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict) or "content" not in payload:
        raise ValueError("invalid GitHub contents response")
    return base64.b64decode("".join(str(payload["content"]).split()))


def verify_signature(data: bytes, signature: bytes) -> bool:
    """Verify a detached Ed25519 signature with the bundled repository key."""
    if not signature or not PUBLIC_KEY.is_file():
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # type: ignore
            Ed25519PublicKey,
        )
        from cryptography.hazmat.primitives.serialization import (  # type: ignore
            load_pem_public_key,
        )
        public_key = load_pem_public_key(PUBLIC_KEY.read_bytes())
        if not isinstance(public_key, Ed25519PublicKey):
            return False
        public_key.verify(signature, data)
        return True
    except Exception:
        pass
    # Fallback for images without python3-cryptography: openssl is part of the
    # Kali base and verifies the same raw Ed25519 signature.
    try:
        with tempfile.TemporaryDirectory(prefix="darkcard-sig-") as work:
            payload = Path(work) / "manifest.json"
            sig = Path(work) / "manifest.sig"
            payload.write_bytes(data)
            sig.write_bytes(signature)
            result = subprocess.run([
                "openssl", "pkeyutl", "-verify", "-rawin",
                "-pubin", "-inkey", str(PUBLIC_KEY),
                "-sigfile", str(sig), "-in", str(payload),
            ], capture_output=True, timeout=15)
            return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def fetch_manifest(url: str | None = None, verify: bool = True) -> dict:
    """Download, authenticate and parse the OTA manifest."""
    # Default checks use the contents API so a stale raw CDN copy cannot hide
    # a new release. Explicit URLs (tagged rollback, tests) stay unchanged.
    target = url or api_manifest_url()
    data = _fetch_content(target)
    if data is None:
        raise ValueError("manifest not found (check OTA channel and Wi-Fi)")
    manifest = json.loads(data.decode("utf-8"))
    for field in ("version", "url", "sha256"):
        if field not in manifest:
            raise ValueError(f"manifest missing {field}")
    signature = _fetch_content(signature_url(target))
    signed = bool(signature and verify_signature(data, signature))
    if verify and not signed:
        raise ValueError("manifest signature missing or verification failed")
    manifest["_signed"] = signed
    return manifest


def signature_status(manifest: dict) -> str:
    return "SIGNED" if manifest.get("_signed") else "SHA ONLY"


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


def _load_rollback() -> dict | None:
    try:
        value = json.loads(ROLLBACK_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) and value.get("manifest") else None
    except (OSError, ValueError):
        return None


def _save_rollback(value: dict) -> None:
    OTA_DIR.mkdir(parents=True, exist_ok=True)
    ROLLBACK_FILE.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def prepare_rollback() -> None:
    """Remember the running release so a bad update can be undone automatically."""
    current = current_version()
    if current == DEFAULT_VERSION:
        return
    url = (RAW_BASE.replace("/main/ota/", f"/v{current}/ota/")
           + "manifest.json")
    try:
        # A rollback drives a real install, so it must be authenticated too.
        previous = fetch_manifest(url)
    except Exception:
        return
    previous.pop("_signed", None)
    _save_rollback({"version": current, "manifest": previous, "attempts": 0})


def maybe_rollback() -> str | None:
    """Roll back after a restart that never reached a successful first frame."""
    state = _load_rollback()
    if state is None:
        return None
    if int(state.get("attempts", 0)) < 1:
        state["attempts"] = 1
        _save_rollback(state)
        return None
    manifest = state["manifest"]
    try:
        version = update(manifest, prepare=False)
        ROLLBACK_FILE.unlink(missing_ok=True)
        return version
    except Exception:
        return None


def mark_boot_ok() -> None:
    """Called after the first good frame; cancels the pending rollback."""
    state = _load_rollback()
    if state is not None and int(state.get("attempts", 0)) >= 1:
        ROLLBACK_FILE.unlink(missing_ok=True)


def update(manifest: dict, prepare: bool = True) -> str:
    """Download, verify and install a manifest package. Returns new version."""
    if prepare:
        prepare_rollback()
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
    installed = current_version()
    expected = str(manifest.get("version", ""))
    if expected and installed != expected:
        raise RuntimeError(
            f"version mismatch: installed {installed}, expected {expected}")
    return installed
