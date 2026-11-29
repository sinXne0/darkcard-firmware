#!/usr/bin/env bash
# Apply DarkCard branding, password login and original tools to the base image
# produced by the pinned upstream graft.
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run as root (or via build.sh)" >&2; exit 1; }
: "${ROOT:?ROOT is required}"
: "${IMG:?IMG is required}"
: "${DARKCARD_PASSWORD:?DARKCARD_PASSWORD is required}"

SRC="$ROOT"
BOOT=/mnt/darkcard_boot
R=/mnt/darkcard_root
CACHE="${CACHE:-$ROOT/build/cache}"
DEB="$ROOT/build/darkcard-tools.deb"

cleanup() {
    if mountpoint -q "$R/boot/firmware" 2>/dev/null; then umount "$R/boot/firmware" || true; fi
    for m in dev/pts dev proc sys; do
        if mountpoint -q "$R/$m" 2>/dev/null; then umount "$R/$m" 2>/dev/null || umount -l "$R/$m" || true; fi
    done
    if mountpoint -q "$R" 2>/dev/null; then umount "$R" || true; fi
    if mountpoint -q "$BOOT" 2>/dev/null; then umount "$BOOT" || true; fi
    if [[ -n "${LOOP:-}" ]]; then losetup -d "$LOOP" 2>/dev/null || true; fi
    rm -f "$R/usr/sbin/policy-rc.d" 2>/dev/null || true
}
trap cleanup EXIT

echo "[*] packaging DarkCard tools"
bash "$ROOT/packaging/build_deb.sh" "$ROOT" "$DEB"

echo "[*] mounting $IMG"
LOOP=$(losetup -fP --show "$IMG")
case "$LOOP" in
    *[0-9]) P1="${LOOP}p1"; P2="${LOOP}p2" ;;
    *)      P1="${LOOP}1";  P2="${LOOP}2" ;;
esac
mkdir -p "$BOOT" "$R"
mount -o rw "$P1" "$BOOT"
mount -o rw "$P2" "$R"

echo "[*] installing DarkCard boot splash"
install -m644 "$SRC/assets/splash.bmp" "$BOOT/splash.bmp"

echo "[*] staging DarkCard tools package"
install -d -m755 "$R/var/cache/darkcard"
install -m644 "$DEB" "$R/var/cache/darkcard/"

# Give the chroot the host resolver and keep maintainer scripts quiet.
if [[ -L "$R/etc/resolv.conf" ]]; then
    cp -L /etc/resolv.conf "$R/etc/resolv.conf.host" 2>/dev/null || true
    rm -f "$R/etc/resolv.conf"
    cp "$R/etc/resolv.conf.host" "$R/etc/resolv.conf"
elif [[ -f "$R/etc/resolv.conf" ]]; then
    cp -a "$R/etc/resolv.conf" "$R/etc/resolv.conf.darkcard-orig"
    cat /etc/resolv.conf > "$R/etc/resolv.conf"
fi
printf '#!/bin/sh\nexit 101\n' > "$R/usr/sbin/policy-rc.d"
chmod 755 "$R/usr/sbin/policy-rc.d"

mount --bind /dev "$R/dev"
mount --bind /dev/pts "$R/dev/pts"
mount -t proc proc "$R/proc"
mount -t sysfs sysfs "$R/sys"
mkdir -p "$R/boot/firmware"
mount --bind "$BOOT" "$R/boot/firmware"

echo "[*] configuring password login, branding and tools in the image"
chroot "$R" /usr/bin/env -i \
    DEBIAN_FRONTEND=noninteractive HOME=/root \
    PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C TERM=dumb \
    DARKCARD_PASSWORD="$DARKCARD_PASSWORD" \
    bash -e -s <<'CHROOT'
set -e

apt-get update

# Boot straight into the UI: autologin kali -> LXDE, then darkcard-ui on the LCD.
install -d -m755 /etc/lightdm/lightdm.conf.d
rm -f /etc/lightdm/lightdm.conf.d/90-darkcard.conf
cat > /etc/lightdm/lightdm.conf.d/lightdm-autologin-greeter.conf <<'EOF'
[Seat:*]
autologin-user=kali
autologin-session=LXDE
user-session=LXDE
greeter-session=lightdm-autologin-greeter
EOF

# The tools package installs darkcard-boot.service (animated GIF) and masks the
# vendor fb_load splash. The static BMP above remains the fallback splash.

# Our tools plus their runtime dependencies.
apt-get install -y --no-install-recommends python3-pil python3-numpy

# wifite2 on Kali: the `wifite` package supplies the current upstream script
# and pulls aircrack-ng, reaver, tshark, ieee-data, net-tools and
# python3-chardet. Install the helper binaries wifite2 also calls so every WEP,
# WPA, WPS and PMKID mode works on first boot.
apt-get install -y --no-install-recommends \
    wifite aircrack-ng reaver tshark ieee-data net-tools python3-chardet \
    bully cowpatty hashcat hcxdumptool hcxtools macchanger

apt-get install -y --no-install-recommends /var/cache/darkcard/darkcard-tools.deb

# Hardware access for the tools: Wi-Fi, Bluetooth, serial/Cap and network.
for grp in bluetooth plugdev netdev dip spi gpio dialout audio video i2c \
           input render kmem; do
    if getent group "$grp" >/dev/null 2>&1; then
        usermod -aG "$grp" kali
    fi
done

# Password for the kali account.
printf 'kali:%s\n' "$DARKCARD_PASSWORD" | chpasswd
unset DARKCARD_PASSWORD

# Start kali's user manager (and APPLaunch) at boot without waiting for login.
install -d -m755 /var/lib/systemd/linger
: > /var/lib/systemd/linger/kali
chown kali:kali /var/lib/systemd/linger/kali 2>/dev/null || true

# DarkCard's own UI owns the LCD/keypad: disable the stock APPLaunch autostart
# and enable our service for the kali user (UID 1000). We only remove the
# wants symlink (not mask the unit), so the official Store can still invoke
# APPLaunch itself when it needs to launch downloaded apps.
install -d -m755 /home/kali/.config/systemd/user/default.target.wants
rm -f /home/kali/.config/systemd/user/default.target.wants/APPLaunch.service
ln -sfn /usr/lib/systemd/user/darkcard-ui.service \
    /home/kali/.config/systemd/user/default.target.wants/darkcard-ui.service
chown -R kali:kali /home/kali/.config/systemd

# Branding and version marker.
cat > /etc/darkcard-release <<'EOF'
NAME="DarkCard"
VERSION=1.0.0
BASE="Kali Linux 2026.3 (arm64)"
DEVICE="M5Stack Cardputer Zero"
EOF
cat > /etc/issue <<'EOF'
DarkCard 1.0.0  //  Cardputer Zero  //  authorized use only
EOF
cat > /etc/motd <<'EOF'
  ____             _   ____             _
 |  _ \  __ _  ___| | / ___|  ___  _ __| |_ __ _
 | | | |/ _` |/ __| | \___ \ / _ \| '__| __/ _` |
 | |_| | (_| | (__| |  ___) | (_) | |  | || (_| |
 |____/ \__,_|\___|_| |____/ \___/|_|   \__\__,_|

  Cardputer Zero // Kali arm64 // v1.0.0
  The DarkCard UI starts automatically. Change password with: passwd
EOF
chmod 644 /etc/issue /etc/motd /etc/darkcard-release

rm -rf /var/cache/darkcard
apt-get clean
rm -rf /var/lib/apt/lists/*
CHROOT

# Restore the image's original resolver file.
if [[ -f "$R/etc/resolv.conf.darkcard-orig" ]]; then
    mv -f "$R/etc/resolv.conf.darkcard-orig" "$R/etc/resolv.conf"
elif [[ -f "$R/etc/resolv.conf.host" ]]; then
    mv -f "$R/etc/resolv.conf.host" "$R/etc/resolv.conf"
else
    rm -f "$R/etc/resolv.conf"
    ln -s /run/systemd/resolve/stub-resolv.conf "$R/etc/resolv.conf"
fi

echo "[✓] DarkCard customisation applied"
