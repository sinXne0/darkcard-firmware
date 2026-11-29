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

echo "ok  deb enables, cleans up and restarts darkcard user units"
