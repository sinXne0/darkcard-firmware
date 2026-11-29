#!/usr/bin/env python3
"""Host checks for signed OTA channels, verification and rollback state."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

WORK = Path(tempfile.mkdtemp(prefix="darkcard-ota-test-"))
os.environ["DARKCARD_DATA"] = str(WORK / "data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/darkcard"))

import ota  # noqa: E402


def check(label: str, got, expected) -> None:
    if got != expected:
        raise SystemExit(f"FAIL {label}: expected {expected!r}, got {got!r}")
    print(f"ok  {label}: {got!r}")


def openssh(args: list[str]) -> str:
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"FAIL openssl: {result.stderr.strip()}")
    return result.stdout.strip()


check("version ordering", ota.version_tuple("1.0.10") > ota.version_tuple("1.0.9"), True)
check("newer detection", ota.is_newer("1.0.24", "1.0.23"), True)
check("older detection", ota.is_newer("1.0.23", "1.0.24"), False)

ota.OTA_DIR = WORK / "data" / "ota"
ota.CHANNEL_FILE = ota.OTA_DIR / "channel.txt"
ota.ROLLBACK_FILE = ota.OTA_DIR / "rollback.json"
check("default channel", ota.get_channel(), "stable")
check("set beta channel", ota.set_channel("beta"), "beta")
check("beta manifest url", ota.manifest_url().endswith("manifest-beta.json"), True)
check("beta signature url",
      ota.signature_url(ota.manifest_url()).endswith("manifest-beta.sig"), True)
check("set stable channel", ota.set_channel("stable"), "stable")
check("stable manifest url", ota.manifest_url().endswith("manifest.json"), True)
check("stable signature url",
      ota.signature_url(ota.manifest_url()).endswith("manifest.sig"), True)
busted = ota._cache_busted(ota.manifest_url())
check("cache busted signature path",
      ota.signature_url(busted).split("?", 1)[0].endswith("manifest.sig"), True)
check("cache busted signature query",
      "cb=" in ota.signature_url(busted), True)
check("live manifest uses contents API",
      ota.api_manifest_url().endswith("contents/ota/manifest.json"), True)
check("API signature path",
      ota.signature_url(ota.api_manifest_url()).endswith(
          "contents/ota/manifest.sig"), True)

key = WORK / "signing.pem"
pub = WORK / "public.pem"
payload = WORK / "manifest.json"
signature = WORK / "manifest.sig"
openssh(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(key)])
openssh(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)])
manifest = {
    "schema": 1,
    "version": "1.0.24",
    "url": "https://example.invalid/darkcard-tools_1.0.24_all.deb",
    "sha256": "0" * 64,
    "notes": "test",
}
data = (json.dumps(manifest, indent=2) + "\n").encode()
payload.write_bytes(data)
openssh([
    "openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key),
    "-in", str(payload), "-out", str(signature),
])
ota.PUBLIC_KEY = pub
sig = signature.read_bytes()
check("valid signature", ota.verify_signature(data, sig), True)
check("tampered signature", ota.verify_signature(data + b" ", sig), False)
check("empty signature", ota.verify_signature(data, b""), False)

target = "https://example.invalid/ota/manifest.json"
api_url = ota.api_manifest_url()
api_sig_url = ota.signature_url(api_url)
downloads = {
    target: data,
    ota.signature_url(target): sig,
    api_url: json.dumps({"content": base64.b64encode(data).decode()}).encode(),
    api_sig_url: json.dumps({"sha": "test-blob"}).encode(),
    ota.API_BASE.replace("/contents/ota/", "/git/blobs/") + "test-blob": sig,
}
original_download = ota._download
ota._download = lambda url, timeout=ota.TIMEOUT, accept=None: downloads.get(url)
try:
    fetched = ota.fetch_manifest(target)
    check("signed manifest accepted", fetched["_signed"], True)
    check("signed status", ota.signature_status(fetched), "SIGNED")
    check("contents API manifest accepted",
          ota.fetch_manifest(api_url)["version"], "1.0.24")

    downloads[ota.signature_url(target)] = sig[:-1] + bytes([sig[-1] ^ 1])
    try:
        ota.fetch_manifest(target)
        raise SystemExit("FAIL forged signature accepted")
    except ValueError:
        print("ok  forged signature rejected")

    downloads.pop(ota.signature_url(target))
    try:
        ota.fetch_manifest(target)
        raise SystemExit("FAIL unsigned manifest accepted")
    except ValueError:
        print("ok  unsigned manifest rejected")
    check("explicit unverified fetch remains available",
          ota.fetch_manifest(target, verify=False)["_signed"], False)

    # prepare_rollback() must refuse an unsigned previous manifest: rollback
    # later feeds the manifest straight into update()/install_package().
    ota.VERSION_FILE = WORK / "version"
    ota.VERSION_FILE.write_text("1.0.24\n", encoding="utf-8")
    ota.RAW_BASE = "https://example.invalid/main/ota/"
    rollback_url = ("https://example.invalid/v1.0.24/ota/"
                    "manifest.json")
    downloads[rollback_url] = data
    downloads.pop(ota.signature_url(rollback_url), None)
    ota.prepare_rollback()
    check("unsigned rollback rejected", ota.ROLLBACK_FILE.exists(), False)
finally:
    ota._download = original_download

ota.ROLLBACK_FILE.parent.mkdir(parents=True, exist_ok=True)
ota.ROLLBACK_FILE.write_text(json.dumps({
    "version": "1.0.23",
    "manifest": manifest,
    "attempts": 0,
}))
ota.mark_boot_ok()
check("pending boot marker kept before first frame", ota.ROLLBACK_FILE.exists(), True)
ota.ROLLBACK_FILE.write_text(json.dumps({
    "version": "1.0.23",
    "manifest": manifest,
    "attempts": 1,
}))
ota.mark_boot_ok()
check("boot marker cleared after first frame", ota.ROLLBACK_FILE.exists(), False)

# A successful dpkg call is not enough: the running version must match the
# manifest we just installed, or the launcher must show a failure.
real_download = ota.download_package
real_install = ota.install_package
real_version_file = ota.VERSION_FILE
try:
    ota.VERSION_FILE = WORK / "version-check"
    ota.download_package = lambda manifest, destination: None
    ota.install_package = lambda path: None

    ota.VERSION_FILE.write_text("1.0.23\n", encoding="utf-8")
    try:
        ota.update(manifest, prepare=False)
        raise SystemExit("FAIL installed version mismatch accepted")
    except RuntimeError as exc:
        check("installed version verified", "version mismatch" in str(exc), True)

    ota.install_package = lambda path: ota.VERSION_FILE.write_text(
        "1.0.24\n", encoding="utf-8")
    check("matching installed version accepted",
          ota.update(manifest, prepare=False), "1.0.24")
finally:
    ota.download_package = real_download
    ota.install_package = real_install
    ota.VERSION_FILE = real_version_file

print("all ota checks passed")
