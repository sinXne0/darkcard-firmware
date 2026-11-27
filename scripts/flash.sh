#!/usr/bin/env bash
# Write a DarkCard image to a microSD card, with safety guards.
#   sudo ./scripts/flash.sh /dev/sdX
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
IMG="${IMG:-$ROOT/build/darkcard.img}"

die() { echo "REFUSING: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "must run as root (sudo ./scripts/flash.sh /dev/sdX)"

DEV="${1:-}"
[[ -n "$DEV" ]] || die "no device given. Usage: sudo $0 /dev/sdX"
[[ -b "$DEV" ]] || die "not a block device: $DEV"
[[ -f "$IMG" ]] || die "image not found: $IMG (build it first with ./build.sh)"

# Only a whole disk.
[[ "$(lsblk -dno TYPE "$DEV" | tr -d ' ')" == "disk" ]] \
    || die "$DEV is a partition, not a whole disk"

# Must be removable / USB / MMC and never the host's root disk.
RM=$(lsblk -dno RM "$DEV" | tr -d ' ')
TRAN=$(lsblk -dno TRAN "$DEV" | tr -d ' ')
[[ "$RM" == "1" || "$TRAN" == "usb" || "$TRAN" == "mmc" ]] \
    || die "$DEV is not removable/USB/MMC (RM=$RM TRAN=$TRAN)"
ROOTDISK=$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" 2>/dev/null | head -1 || true)
[[ "/dev/$ROOTDISK" != "$DEV" ]] || die "$DEV holds the host root filesystem"

# No mounted partitions.
if mount | grep -q "^${DEV}[0-9p]"; then
    die "$DEV has mounted partitions (unmount them first)"
fi

# Capacity check.
DEV_SIZE=$(blockdev --getsize64 "$DEV")
IMG_SIZE=$(stat -c %s "$IMG")
[[ "$DEV_SIZE" -ge "$IMG_SIZE" ]] \
    || die "$DEV ($DEV_SIZE bytes) is smaller than the image ($IMG_SIZE bytes)"

echo "Target : $DEV  ($(lsblk -dno MODEL "$DEV" | sed 's/ *$//'), $(numfmt --to=iec "$DEV_SIZE"))"
echo "Image  : $IMG  ($(numfmt --to=iec "$IMG_SIZE"))"
echo
echo "ALL DATA ON $DEV WILL BE ERASED."
read -r -p "Type the exact device path ($DEV) to continue: " ANSWER
[[ "$ANSWER" == "$DEV" ]] || die "confirmation did not match; nothing written"

# Final re-check immediately before writing.
[[ -b "$DEV" ]] || die "$DEV disappeared before writing"
[[ "$(lsblk -dno TYPE "$DEV" | tr -d ' ')" == "disk" ]] || die "$DEV is no longer a whole disk"

echo "[*] wiping partition table on $DEV"
dd if=/dev/zero of="$DEV" bs=1M count=16 conv=fsync status=none

echo "[*] writing $IMG -> $DEV"
dd if="$IMG" of="$DEV" bs=4M conv=fsync status=progress

echo "[*] syncing"
sync
echo "[✓] DarkCard written to $DEV. You can remove the card now."
