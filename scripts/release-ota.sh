#!/usr/bin/env bash
# Publish a DarkCard OTA release to sinXne0/darkcard-firmware.
# Usage: scripts/release-ota.sh [version] [release notes]
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
REPO=${DARKCARD_OTA_REPO:-sinXne0/darkcard-firmware}
VERSION=${1:-$(sed -n 's/^VERSION=//p' "$ROOT/packaging/build_deb.sh" | head -1)}
NOTES=${2:-"DarkCard OTA package update"}
DEB="darkcard-tools_${VERSION}_all.deb"
DIST="$ROOT/dist"
PKG_URL="https://github.com/$REPO/releases/download/v${VERSION}/${DEB}"

echo "[*] setting package version to $VERSION"
sed -i "s/^VERSION=.*/VERSION=$VERSION/" "$ROOT/packaging/build_deb.sh"

echo "[*] building $DEB"
mkdir -p "$DIST"
bash "$ROOT/packaging/build_deb.sh" "$ROOT" "$DIST/$DEB"
SHA256=$(sha256sum "$DIST/$DEB" | awk '{print $1}')

echo "[*] writing OTA manifest"
python3 - "$ROOT/ota/manifest.json" "$VERSION" "$PKG_URL" "$SHA256" "$NOTES" <<'PY'
import json, sys
path, version, url, sha, notes = sys.argv[1:6]
manifest = {
    "schema": 1,
    "version": version,
    "package": url.rsplit("/", 1)[-1],
    "url": url,
    "sha256": sha,
    "notes": notes,
}
with open(path, "w") as handle:
    json.dump(manifest, handle, indent=2)
    handle.write("\n")
PY

echo "[*] publishing release v$VERSION"
cd "$ROOT"
git add ota/manifest.json packaging/build_deb.sh
git commit -m "OTA release v$VERSION" >/dev/null 2>&1 || true
git push origin HEAD:main >/dev/null

if gh release view "v$VERSION" --repo "$REPO" >/dev/null 2>&1; then
    gh release upload "v$VERSION" "$DIST/$DEB" --repo "$REPO" --clobber >/dev/null
else
    gh release create "v$VERSION" "$DIST/$DEB" --repo "$REPO" \
        --title "DarkCard $VERSION" --notes "$NOTES" >/dev/null
fi

echo "[✓] published $PKG_URL"
echo "    sha256 $SHA256"
