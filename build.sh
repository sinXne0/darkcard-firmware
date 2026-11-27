#!/usr/bin/env bash
# Build the DarkCard image.
# Upstream graft is fetched at a pinned commit and executed as a build-time
# dependency; none of its source is copied into this repository.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
VENDOR="$ROOT/build/vendor/M5CZ-Kali-Graft"
GRAFT="$VENDOR/graft.sh"
CACHE="$ROOT/build/cache"
IMG="$ROOT/build/darkcard.img"
GRAFT_COMMIT=d4509315c50a4b720c8b2868e84145aca36255a7

for cmd in git curl sudo python3 xz parted; do
    command -v "$cmd" >/dev/null || { echo "missing: $cmd" >&2; exit 1; }
done

python3 "$ROOT/assets/make_splash.py" "$ROOT/assets/splash.bmp"

if [[ ! -x "$GRAFT" ]]; then
    echo "[*] fetching pinned build dependency at $GRAFT_COMMIT"
    rm -rf "$VENDOR"
    mkdir -p "$VENDOR"
    git -C "$VENDOR" init -q
    git -C "$VENDOR" remote add origin https://github.com/n0xa/M5CZ-Kali-Graft.git
    git -C "$VENDOR" fetch --depth 1 -q origin "$GRAFT_COMMIT"
    git -C "$VENDOR" checkout -q FETCH_HEAD
fi

# Default account password. Override with DARKCARD_PASSWORD for a custom build.
if [[ -n "${DARKCARD_PASSWORD:-}" ]]; then
    PASSWORD="$DARKCARD_PASSWORD"
else
    PASSWORD='6454'
    install -d -m700 "$ROOT/secrets"
    printf 'kali:%s\n' "$PASSWORD" > "$ROOT/secrets/initial-password.txt"
    chmod 600 "$ROOT/secrets/initial-password.txt"
    echo "[*] using default password -> secrets/initial-password.txt"
fi

echo "[*] building base image (this downloads ~3 GB and can take a while)"
sudo -E env \
    PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    CACHE="$CACHE" \
    KALI_XZ="$ROOT/build/darkcard.img.xz" \
    OUT_IMG="$IMG" \
    CZ_HOSTNAME=darkcard \
    "$GRAFT" all

echo "[*] applying DarkCard customisation"
sudo -E env \
    PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    ROOT="$ROOT" \
    IMG="$IMG" \
    CACHE="$CACHE" \
    DARKCARD_PASSWORD="$PASSWORD" \
    bash "$ROOT/scripts/darkcardize.sh"

echo "[*] done: $IMG"
echo "    flash with: sudo $ROOT/scripts/flash.sh /dev/sdX"
