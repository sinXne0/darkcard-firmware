#!/bin/sh
# Verify that a built DarkCard .deb enables both user units and cleans them up
# on removal. Used by CI so a package that boots only with darkcardize.sh
# cannot be released.
set -eu

DEB=${1:?usage: check-deb-units.sh PACKAGE.deb}
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT HUP INT TERM

fail() {
    echo "FAIL $1" >&2
    exit 1
}

dpkg-deb -x "$DEB" "$TMP/root"
WANTS="$TMP/root/home/kali/.config/systemd/user/default.target.wants"

for unit in darkcard-ui darkcard-web; do
    [ -f "$TMP/root/usr/lib/systemd/user/$unit.service" ] || \
        fail "$unit.service not shipped"
    link="$WANTS/$unit.service"
    [ -L "$link" ] || fail "$link is not an enable symlink"
    [ "$(readlink "$link")" = "/usr/lib/systemd/user/$unit.service" ] || \
        fail "$link points at $(readlink "$link")"
done

control=$(dpkg-deb -I "$DEB" postrm) || fail "cannot read postrm"
for unit in darkcard-ui darkcard-web; do
    printf '%s\n' "$control" | grep -q \
        "default.target.wants/$unit.service" || \
        fail "postrm does not clean up $unit.service"
done

control=$(dpkg-deb -I "$DEB" postinst) || fail "cannot read postinst"
printf '%s\n' "$control" | grep -q 'chown -h kali:kali' || \
    fail "postinst does not fix enable symlink ownership"
printf '%s\n' "$control" | grep -q 'darkcard-services-restart' || \
    fail "postinst does not restart DarkCard user services after OTA"

# The SNES launcher needs the compiled frontend and its handoff scripts. A
# user-supplied ROM must never be part of the package.
for file in usr/lib/darkcard/libretro-fb usr/lib/darkcard/snes-run \
            usr/bin/darkcard-snes; do
    [ -f "$TMP/root/$file" ] || fail "$file not shipped"
done
control=$(dpkg-deb -I "$DEB" control) || fail "cannot read control"
printf '%s\n' "$control" | grep -q 'libretro-snes9x' || \
    fail "control does not depend on libretro-snes9x"
printf '%s\n' "$control" | grep -q 'unzip' || \
    fail "control does not depend on unzip"
printf '%s\n' "$control" | grep -q 'tcpdump' || \
    fail "control does not depend on tcpdump for Packet Rain"
# Packet Rain only reuses the existing sudo -n wrapper; it must not introduce a
# root daemon, a new user unit or a sudoers drop-in.
if find "$TMP/root" \( -name '*packet*.service' -o \
    -path '*/sudoers.d/*packet*' \) -print -quit | grep -q .; then
    fail "Packet Rain adds a privileged service or sudoers rule"
fi
if find "$TMP/root" -type f \( -iname '*.smc' -o -iname '*.sfc' \) | grep -q .; then
    fail "package contains a ROM image"
fi

echo "ok  deb enables, cleans up, restarts user units and ships SNES frontend"
