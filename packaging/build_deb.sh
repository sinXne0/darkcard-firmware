#!/usr/bin/env bash
# Build one architecture-independent .deb containing all original DarkCard tools.
set -euo pipefail

ROOT=${1:?root is required}
OUT=${2:?output .deb is required}
NAME=darkcard-tools
VERSION=1.0.71
SHARE=/usr/share/APPLaunch/share/darkcard
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

PKG="$WORK/$NAME"
mkdir -p "$PKG/DEBIAN" "$PKG$SHARE" \
         "$PKG/usr/share/APPLaunch/bin" \
         "$PKG/usr/share/APPLaunch/applications" \
         "$PKG/usr/share/APPLaunch/share/images"

cp "$ROOT/tools/darkcard/"*.py "$PKG$SHARE/"
install -d -m755 "$PKG$SHARE/icons"
install -m644 "$ROOT/tools/darkcard/icons/"*.png "$PKG$SHARE/icons/"
install -m644 "$ROOT/tools/darkcard/cp0-dark.png" "$PKG$SHARE/cp0-dark.png"
install -m644 "$ROOT/tools/darkcard/ota_public.pem" "$PKG$SHARE/ota_public.pem"
install -m644 "$ROOT/assets/boot.gif" "$PKG$SHARE/boot.gif"
chmod 644 "$PKG$SHARE/boot_animation.py"
find "$PKG$SHARE" -name '__pycache__' -prune -exec rm -rf {} +

# Generate simple original icons (dark tile + tool glyph) with Pillow.
ICONWORK="$WORK/icons"
mkdir -p "$ICONWORK"
python3 - "$ROOT" "$ICONWORK" <<'PY'
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

root, out = Path(sys.argv[1]), Path(sys.argv[2])
tools = {
    "wifi": ("WIFI", (142, 170, 126)),
    "bluetooth": ("BT", (104, 143, 137)),
    "ir": ("IR", (176, 91, 76)),
    "io": ("I/O", (176, 141, 84)),
    "field": ("FLD", (135, 117, 151)),
    "media": ("CAM", (194, 196, 182)),
    "terminal": (">_", (142, 170, 126)),
}
try:
    f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", 18)
except OSError:
    f = ImageFont.load_default()
for key, (label, color) in tools.items():
    im = Image.new("RGBA", (64, 64), (6, 12, 10, 255))
    d = ImageDraw.Draw(im)
    d.rectangle((2, 2, 61, 61), outline=color, width=2)
    box = d.textbbox((0, 0), label, font=f)
    d.text(((64 - (box[2] - box[0])) // 2, (64 - (box[3] - box[1])) // 2 - 2),
           label, font=f, fill=color)
    im.save(out / f"darkcard-{key}.png")
PY

DESCRIPTIONS=(
    "wifi|DarkCard Wi-Fi Recon|Passive 802.11 network scanner"
    "bluetooth|DarkCard Bluetooth Recon|Passive Bluetooth LE device scanner"
    "ir|DarkCard IR Toolkit|Original infrared capture and replay tools"
    "io|DarkCard I/O Tools|I2C, GPIO, device and Cap bus inspection"
    "field|DarkCard Field Utilities|Network info, files, notes and screenshots"
    "media|DarkCard Media Capture|Camera and microphone capture tools"
    "terminal|DarkCard Kali Terminal|Full-screen Kali bash shell on the LCD"
)

for entry in "${DESCRIPTIONS[@]}"; do
    IFS='|' read -r id name desc <<< "$entry"
    launcher="$PKG/usr/share/APPLaunch/bin/darkcard-$id"
    if [ "$id" = "terminal" ]; then
        cat > "$launcher" <<LAUNCH
#!/bin/sh
cd $SHARE
exec /usr/bin/python3 $SHARE/launcher.py --terminal "\$@"
LAUNCH
    else
        cat > "$launcher" <<LAUNCH
#!/bin/sh
cd $SHARE
exec /usr/bin/python3 $SHARE/main.py "$id" "\$@"
LAUNCH
    fi
    chmod 755 "$launcher"

    install -m644 "$ICONWORK/darkcard-$id.png" \
        "$PKG/usr/share/APPLaunch/share/images/darkcard-$id.png"
    cat > "$PKG/usr/share/APPLaunch/applications/darkcard-$id.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=$name
Comment=$desc
Exec=/usr/share/APPLaunch/bin/darkcard-$id
Terminal=false
Sysplause=true
Icon=share/images/darkcard-$id.png
Categories=Utility;
StartupNotify=false
DESK
done

# DarkCard owns the LCD at boot with a familiar app carousel.
install -d -m755 "$PKG/usr/bin" "$PKG/usr/lib/systemd/user"

# The SNES frontend is a tiny C program, so build the target binary here and
# ship it alongside the Python launcher. No ROM is ever bundled: ROMs stay in
# /home/kali/.local/share/darkcard/roms on the device.
if command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
    SNES_CC=aarch64-linux-gnu-gcc
elif [ "$(uname -m)" = "aarch64" ]; then
    SNES_CC=cc
else
    echo "an aarch64 compiler is required to build libretro-fb" >&2
    exit 1
fi
make -C "$ROOT/tools/darkcard/snes" clean all CC="$SNES_CC" >/dev/null
install -d -m755 "$PKG/usr/lib/darkcard"
install -m755 "$ROOT/tools/darkcard/snes/libretro-fb" \
    "$PKG/usr/lib/darkcard/libretro-fb"
install -m755 "$ROOT/tools/darkcard/snes/snes-run" \
    "$PKG/usr/lib/darkcard/snes-run"
install -m755 "$ROOT/tools/darkcard/snes/darkcard-snes" \
    "$PKG/usr/bin/darkcard-snes"

cat > "$PKG/usr/bin/darkcard-ui" <<'SH'
#!/bin/sh
cd /usr/share/APPLaunch/share/darkcard
exec /usr/bin/python3 /usr/share/APPLaunch/share/darkcard/launcher.py "$@"
SH
chmod 755 "$PKG/usr/bin/darkcard-ui"

cat > "$PKG/usr/bin/darkcard-boot" <<'SH'
#!/bin/sh
exec /usr/bin/python3 /usr/share/APPLaunch/share/darkcard/boot_animation.py "$@"
SH
chmod 755 "$PKG/usr/bin/darkcard-boot"

cat > "$PKG/usr/lib/systemd/user/darkcard-ui.service" <<'UNIT'
[Unit]
Description=DarkCard custom UI
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=/usr/share/APPLaunch/share/darkcard
# The launcher itself creates /tmp/.darkcard-ui-starting just before its first
# frame, giving the boot GIF an exact handoff. Waiting here for the keypad (or
# for udev to settle) only added seconds of frozen splash with no benefit: the
# TCA8418 event node is discovered by the UI when it opens the keyboard.
ExecStart=/usr/bin/darkcard-ui
ExecStopPost=/bin/rm -f /tmp/.darkcard-ui-starting
Restart=always
RestartSec=1
TimeoutStartSec=30

[Install]
WantedBy=default.target
UNIT
chmod 644 "$PKG/usr/lib/systemd/user/darkcard-ui.service"

# Virtual Cardputer Zero: a browser-accessible second launcher session. It is a
# user service so it starts after autologin and needs no framebuffer or keypad.
cat > "$PKG/usr/bin/darkcard-web" <<'SH'
#!/bin/sh
cd /usr/share/APPLaunch/share/darkcard
exec /usr/bin/python3 /usr/share/APPLaunch/share/darkcard/webdevice.py "$@"
SH
chmod 755 "$PKG/usr/bin/darkcard-web"

cat > "$PKG/usr/lib/systemd/user/darkcard-web.service" <<'UNIT'
[Unit]
Description=DarkCard virtual Cardputer Zero web UI
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=/usr/share/APPLaunch/share/darkcard
Environment=DARKCARD_WEB_PORT=8080
ExecStart=/usr/bin/darkcard-web --host 0.0.0.0 --port 8080
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
UNIT
chmod 644 "$PKG/usr/lib/systemd/user/darkcard-web.service"
install -d -m755 "$PKG/home/kali/.config/systemd/user/default.target.wants"
# Enable both user units in the package itself: a pure dpkg -i (including an
# OTA install into an image without darkcardize.sh) must start the launcher
# and the browser UI after autologin. postinst repairs the ownership.
ln -sfn /usr/lib/systemd/user/darkcard-ui.service \
    "$PKG/home/kali/.config/systemd/user/default.target.wants/darkcard-ui.service"
ln -sfn /usr/lib/systemd/user/darkcard-web.service \
    "$PKG/home/kali/.config/systemd/user/default.target.wants/darkcard-web.service"

# Animated GIF splash: replaces the vendor's static fb_load splash at boot.
install -d -m755 "$PKG/etc/systemd/system"
cat > "$PKG/etc/systemd/system/darkcard-boot.service" <<'UNIT'
[Unit]
Description=DarkCard animated LCD boot splash
DefaultDependencies=no
After=systemd-udev-trigger.service systemd-udevd.service systemd-modules-load.service
Before=plymouth-start.service darkcard-ui.service
ConditionPathExists=/usr/bin/darkcard-boot
ConditionVirtualization=!container
IgnoreOnIsolate=true

[Service]
Type=oneshot
ExecStart=/usr/bin/darkcard-boot
RemainAfterExit=yes
# boot_animation.py is self-bounding (about 8s), but never let a stuck splash
# hold up sysinit if the framebuffer hangs.
TimeoutStartSec=15
RuntimeMaxSec=15

[Install]
WantedBy=sysinit.target
UNIT
chmod 644 "$PKG/etc/systemd/system/darkcard-boot.service"

# Installed version marker used by Settings -> OTA UPDATE.
install -d -m755 "$PKG/etc"
printf '%s\n' "$VERSION" > "$PKG/etc/darkcard-version"
chmod 644 "$PKG/etc/darkcard-version"

# Recovery SSH access must survive a fresh flash and every OTA. The image sets
# the kali password; this drop-in keeps password login available even if a base
# image ships with it disabled. Root login stays off.
install -d -m755 "$PKG/etc/ssh/sshd_config.d"
cat > "$PKG/etc/ssh/sshd_config.d/50-darkcard.conf" <<'SSH'
PasswordAuthentication yes
PermitRootLogin no
AllowUsers kali
SSH
chmod 644 "$PKG/etc/ssh/sshd_config.d/50-darkcard.conf"
install -d -m755 "$PKG/etc/systemd/system/multi-user.target.wants"
ln -sfn /lib/systemd/system/ssh.service \
    "$PKG/etc/systemd/system/multi-user.target.wants/ssh.service"

# `wifite` pulls its declared Kali dependencies (aircrack-ng, reaver, tshark,
# ieee-data, net-tools, python3-chardet). The remaining packages are the
# optional binaries current wifite2 actually invokes: bully, cowpatty, hashcat,
# hcxpcapngtool (from hcxtools) and macchanger. Listing them here means an OTA
# install via apt gets a complete, runnable wifite2 without a separate step.
cat > "$PKG/DEBIAN/control" <<CTRL
Package: $NAME
Version: $VERSION
Architecture: all
Maintainer: DarkCard Project <darkcard@localhost>
Depends: python3, python3-pil, python3-numpy, i2c-tools, gpiod, lirc, wireless-tools, iw, bluez, iproute2, alsa-utils, openssh-server, wifite, aircrack-ng, reaver, tshark, tcpdump, ieee-data, net-tools, python3-chardet, bully, cowpatty, hashcat, hcxdumptool, hcxtools, macchanger, libretro-snes9x, unzip
XB-DarkCard-Target-Architecture: arm64
Section: misc
Priority: optional
Description: Original DarkCard field tools for Cardputer Zero
 Keyboard-driven dark 320x170 UI, animated boot splash, browser-accessible
 virtual device, Wi-Fi and Bluetooth recon, IR tools, bus inspection, field
 utilities, media capture, SNES emulation, Packet Rain traffic visuals,
 Kali terminal, payloads and OTA.
CTRL

cat > "$PKG/DEBIAN/postinst" <<'SH'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    # The DarkCard GIF player owns the LCD during boot. Do this with symlinks
    # so it also works when the package is installed into an offline rootfs.
    unit=/etc/systemd/system/fb_load.service
    if [ -e "$unit" ] && [ ! -L "$unit" ] && [ ! -e "$unit.darkcard-orig" ]; then
        cp -a "$unit" "$unit.darkcard-orig"
    fi
    ln -sfn /dev/null "$unit"
    mkdir -p /etc/systemd/system/sysinit.target.wants
    ln -sfn /etc/systemd/system/darkcard-boot.service \
        /etc/systemd/system/sysinit.target.wants/darkcard-boot.service
    # A root-owned /home/kali makes the launcher die before its first frame:
    # apps.py cannot create ~/Pictures/darkcard, so the boot GIF stays frozen.
    # It also stops lightdm from writing ~/.Xauthority. Repair on every
    # configure so OTA heals images built with the wrong home ownership too.
    if getent passwd kali >/dev/null 2>&1; then
        chown -R kali:kali /home/kali || true
        # The enable symlinks are shipped by the package and therefore arrive
        # root-owned; make them writable by the kali user like systemctl enable
        # would. Repair on every configure for OTA-healed images too.
        chown -h kali:kali \
            /home/kali/.config/systemd/user/default.target.wants/darkcard-ui.service \
            /home/kali/.config/systemd/user/default.target.wants/darkcard-web.service || true
        install -d -o kali -g kali -m 755 /home/kali/Pictures/darkcard || true
        # User-supplied ROMs live here. Create the directory only; the package
        # must never contain a game image.
        install -d -o kali -g kali -m 755 \
            /home/kali/.local/share/darkcard/roms || true
        touch /home/kali/.Xauthority || true
        chown kali:kali /home/kali/.Xauthority || true
        chmod 600 /home/kali/.Xauthority || true
    fi
    # A signed OTA replaces the Python UI while the old launcher processes are
    # still running. Restart them shortly after configure so the new UI appears
    # without a reboot, but after the in-flight install call has returned. In
    # offline rootfs builds there is no user manager, so this is best-effort.
    if [ -d /run/user/1000 ] && id kali >/dev/null 2>&1; then
        runuser -u kali -- env XDG_RUNTIME_DIR=/run/user/1000 \
            systemd-run --user --on-active=3s \
            --unit=darkcard-services-restart --collect \
            /bin/sh -c \
            'systemctl --user daemon-reload; systemctl --user restart darkcard-ui.service darkcard-web.service' \
            >/dev/null 2>&1 || true
    fi
    # Ship the enable symlink for offline rootfs builds; heal live installs too.
    systemctl enable ssh.service >/dev/null 2>&1 || true
    systemctl start ssh.service >/dev/null 2>&1 || true
    systemctl daemon-reload >/dev/null 2>&1 || true
fi
SH
chmod 755 "$PKG/DEBIAN/postinst"

cat > "$PKG/DEBIAN/postrm" <<'SH'
#!/bin/sh
set -e
if [ "$1" = "remove" ]; then
    rm -f /etc/systemd/system/sysinit.target.wants/darkcard-boot.service
    # These symlinks are shipped by the package. Remove them explicitly as
    # well, so an interrupted dpkg or a stale copy left by an older install
    # cannot keep broken user units in default.target.wants.
    rm -f /home/kali/.config/systemd/user/default.target.wants/darkcard-ui.service
    rm -f /home/kali/.config/systemd/user/default.target.wants/darkcard-web.service
    link=/etc/systemd/system/multi-user.target.wants/ssh.service
    if [ -L "$link" ] && [ "$(readlink "$link")" = "/lib/systemd/system/ssh.service" ]; then
        rm -f "$link"
    fi
    rm -f /etc/ssh/sshd_config.d/50-darkcard.conf
    unit=/etc/systemd/system/fb_load.service
    if [ -L "$unit" ] && [ "$(readlink "$unit")" = "/dev/null" ]; then
        rm -f "$unit"
        if [ -e "$unit.darkcard-orig" ]; then
            mv "$unit.darkcard-orig" "$unit"
        fi
    fi
    systemctl daemon-reload >/dev/null 2>&1 || true
fi
SH
chmod 755 "$PKG/DEBIAN/postrm"

mkdir -p "$(dirname "$OUT")"
dpkg-deb --root-owner-group --build "$PKG" "$OUT" >/dev/null
echo "built $OUT"
