#!/usr/bin/env bash
# Build one architecture-independent .deb containing all original DarkCard tools.
set -euo pipefail

ROOT=${1:?root is required}
OUT=${2:?output .deb is required}
NAME=darkcard-tools
VERSION=1.0.5
SHARE=/usr/share/APPLaunch/share/darkcard
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

PKG="$WORK/$NAME"
mkdir -p "$PKG/DEBIAN" "$PKG$SHARE" \
         "$PKG/usr/share/APPLaunch/bin" \
         "$PKG/usr/share/APPLaunch/applications" \
         "$PKG/usr/share/APPLaunch/share/images"

cp "$ROOT/tools/darkcard/"*.py "$PKG$SHARE/"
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

# DarkCard's own full-screen UI replaces the stock APPLaunch grid at boot.
install -d -m755 "$PKG/usr/bin" "$PKG/usr/lib/systemd/user"
cat > "$PKG/usr/bin/darkcard-ui" <<'SH'
#!/bin/sh
cd /usr/share/APPLaunch/share/darkcard
exec /usr/bin/python3 /usr/share/APPLaunch/share/darkcard/launcher.py "$@"
SH
chmod 755 "$PKG/usr/bin/darkcard-ui"

cat > "$PKG/usr/lib/systemd/user/darkcard-ui.service" <<'UNIT'
[Unit]
Description=DarkCard custom UI
After=systemd-udev-settle.service
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=/usr/share/APPLaunch/share/darkcard
ExecStartPre=/bin/sh -c "for i in 1 2 3 4 5 6 7 8 9 10; do [ -e /dev/input/by-path/platform-3f804000.i2c-event ] && exit 0; sleep 1; done; exit 0"
ExecStart=/usr/bin/darkcard-ui
Restart=always
RestartSec=1

[Install]
WantedBy=default.target
UNIT
chmod 644 "$PKG/usr/lib/systemd/user/darkcard-ui.service"

# Installed version marker used by Settings -> OTA UPDATE.
install -d -m755 "$PKG/etc"
printf '%s\n' "$VERSION" > "$PKG/etc/darkcard-version"
chmod 644 "$PKG/etc/darkcard-version"

cat > "$PKG/DEBIAN/control" <<CTRL
Package: $NAME
Version: $VERSION
Architecture: all
Maintainer: DarkCard Project <darkcard@localhost>
Depends: python3, python3-pil, python3-numpy, i2c-tools, gpiod, lirc, wireless-tools, iw, bluez, iproute2, alsa-utils
Section: misc
Priority: optional
Description: Original DarkCard field tools for Cardputer Zero
 Keyboard-driven dark 320x170 UI, Wi-Fi and Bluetooth recon, IR tools,
 bus inspection, field utilities, media capture and GitHub OTA updates.
CTRL

mkdir -p "$(dirname "$OUT")"
dpkg-deb --root-owner-group --build "$PKG" "$OUT" >/dev/null
echo "built $OUT"
