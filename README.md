# DarkCard firmware

Original Kali firmware and UI for the M5Stack Cardputer Zero. Boots to the
DarkCard splash, autologs in and shows a custom 320x170 dark launcher with Wi‑Fi,
Bluetooth, IR, GPIO/cap, field utilities, media capture, the official
cardputer.cc Store and Settings.

## Install

```sh
sudo ./scripts/flash.sh /dev/sdX
```

The default `kali` password is `6454`. Override it at build time with
`DARKCARD_PASSWORD=... ./build.sh`.

## OTA updates

The device updater lives in **Settings → OTA UPDATE**. It reads
[`ota/manifest.json`](ota/manifest.json) from this repository, compares it with
`/etc/darkcard-version`, downloads the release `.deb`, verifies its SHA-256,
installs it with `dpkg` and exits so `darkcard-ui.service` restarts into the
new version.

Publish a new release from a Linux host with `gh` authenticated:

```sh
./scripts/release-ota.sh 1.0.1 "what changed"
```

That bumps the package version, builds the `.deb`, writes the checksummed
manifest, pushes it to `main` and uploads the release asset.

## Repository layout

- `build.sh` — pinned upstream graft build + DarkCard customisation
- `scripts/darkcardize.sh` — image branding, autologin and package install
- `scripts/release-ota.sh` — publish a checksummed OTA release
- `scripts/flash.sh` — guarded SD-card writer
- `tools/darkcard/` — original framebuffer UI, tools and OTA updater
- `packaging/build_deb.sh` — builds `darkcard-tools_VERSION_all.deb`
- `ota/manifest.json` — current OTA manifest consumed by the device
- `docs/tools.md` — keyboard controls, OTA and hardware notes

Authorized use only. Use this firmware only on hardware and networks you own or
have explicit permission to assess.
