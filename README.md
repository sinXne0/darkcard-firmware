# DarkCard

Original Kali firmware for the **M5Stack Cardputer Zero** (320x170 LCD, 46-key
keyboard). It boots the DarkCard animated GIF splash → autologin → a launcher
with a familiar Cardputer Zero-style app carousel. The official cardputer.cc
Store stays installed and is reachable from a tile.

All DarkCard UI, tools and branding are written from scratch.

## Install

### 1. Get the source

```sh
git clone https://github.com/sinXne0/darkcard-firmware.git
cd darkcard-firmware
```

### 2. Build the image (Linux amd64 host)

Requirements: `sudo`, `git`, `curl`, `xz-utils`, `parted`, `qemu-user-static`
with binfmt `F`, `python3`, `python3-pil`.

```sh
./build.sh
```

This downloads the pinned Kali/M5 base and writes `build/darkcard.img`. The
default `kali` password is **`6454`**. Override it with
`DARKCARD_PASSWORD=... ./build.sh`.

### 3. Flash the SD card

```sh
lsblk
sudo ./scripts/flash.sh /dev/sdX
```

The script only accepts a whole removable/USB/MMC disk with no mounted
partitions and asks for typed confirmation. It erases the card.

### 4. First boot

- On a fresh install the launcher opens a short first-run wizard before the
  home carousel. `OK` acknowledges authorised use, then it asks for an operator name,
  a timezone (blank means UTC), an optional 4–8 digit UI PIN, whether to connect
  to Wi-Fi now or use saved networks, and the OTA channel (stable or beta). The
  last screen summarises the choices; `OK` finishes and `Esc` steps back. The
  marker is written to `~/.local/share/darkcard/setup.json` (override with
  `DARKCARD_DATA`), so it only runs once.
- If a PIN was chosen, every launcher session — including the virtual web UI —
  shows a masked PIN prompt before the home carousel. The PIN is stored as a salted
  PBKDF2 digest, never as plaintext.
- **Settings → RUN SETUP** replays the wizard when you want to change those
  choices. `Esc` at the welcome screen cancels a manual rerun; the home screen
  returns as soon as setup finishes.
- The home screen is a two-row carousel: five tiles per row, ten per page,
  titles, position dots, an `n/N` page counter and arrow hints. Built-in tiles
  use shipped PNG icons; apps downloaded from the Store appear as ordinary
  tiles using the PNG icons installed with them. There is no separate Apps
  section.
- Navigate with original `F/X/Z/C` keys (or `J/K/H/L` / `Fn` arrows). `F/X`
  move between rows, `Z/C` move between columns, `Tab`/`PgDn` advance one page,
  and `PgUp` goes back one page. Page keys cycle: `Tab`/`PgDn` on the last page
  returns to the first and `PgUp` on the first page returns to the last. `OK`
  opens the focused app and `Esc` returns focus to the first tile. `C` only
  moves right; it never activates. Letter shortcuts still jump straight to an
  app.
- Every original tool stays reachable from the carousel: Wi-Fi, Bluetooth, IR,
  GPIO, field utilities, cam/mic, SNES, Terminal, Store, Payloads, Update,
  Settings, Ethernet, Case File and Packet Rain.
- **WIFITE2** is a home-screen tile, also reachable as **Payloads → Wifite2**.
  It opens a ready-to-run `sudo wifite` shell. Kali's packaged wifite2,
  aircrack-ng, reaver, tshark and every helper it invokes are installed by the
  deb, so no extra setup is needed after OTA or a fresh flash.
- **Store** opens the official cardputer.cc App Store (shortcut `S`). Installed
  Store apps are picked up from `/usr/share/APPLaunch/applications` and added
  to the home carousel with their own icons. Shortcut `A` is gone with the old
  Apps section.
- **Terminal** is a first-class panel and shortcut `T`.
- Store password, if prompted: `6454`.
- Opening **APP STORE** refreshes apt package indexes when they are missing or
  older than 12 hours. Keep Wi‑Fi connected for the first download; this is what
  lets the official Store install dependencies that are not preinstalled.
- **Settings → WIFI TOOLS** opens the Wi‑Fi tools menu (adapter, target scan,
  passive WPA handshake capture and saved captures).
- **Settings → VIRTUAL WEB UI** shows the address and start/stop controls for the
  browser-accessible virtual Cardputer Zero (`http://<device-ip>:8080`).
- **Settings → SOUND** toggles the quiet UI feedback. It is on by default at a
  low 55% softvol; `1`/`2` lower/raise the volume and `3` plays a test cue and
  shows the ALSA result. The player also forces the ES8389 speaker pin and DAC
  volumes on and retries the softvol control after the first PCM opens.
  Movement, selection, back, scans, captures, OTA results, PIN rejection and
  boot each have a short generated tone. Virtual browser sessions are silent and
  never touch the card's ALSA device.

The animated boot asset is `assets/boot.gif` (320x170). `darkcard-boot.service`
plays it on the LCD until the launcher's first frame is ready, then exits. It no
longer waits for udev to settle or polls for the keypad for ten seconds, and it
checks the handoff every 50ms between short GIF frames, so the splash should not
appear frozen. The vendor static splash is masked and only used as a fallback.
OTA packages can replace the GIF without reflashing.

The launcher draws its first frame before any network work: remembered Wi‑Fi
rejoin and status polling run in a background thread. Framebuffer conversion
uses NumPy when available, and static menu chrome is cached instead of being
redrawn every frame.

The familiar shell is shared by every screen. The top bar shows the wordmark,
signal, clock and battery; the home is a two-row carousel and tool menus are
single-column lists with a shipped PNG icon rail and a green focus marker. The
screen stays at the panel's native 320x170; "crisper" means cleaner native
composition, not a higher framebuffer resolution. Frames are built as ordinary
Pillow images, so the LCD and the browser UI show the same layout.

## Update over the air (OTA)

Connect to Wi-Fi with **Settings → Wi‑Fi scan + connect**, then open the main
menu's **Update** tile (or **Settings → OTA update**). The device pulls the
update itself over Wi-Fi — there is no SD card removal, copying or reflashing.
It:

1. reads `ota/manifest.json` from this repo,
2. compares it with `/etc/darkcard-version`,
3. downloads the release `.deb`,
4. verifies its SHA-256,
5. installs it with `dpkg` and restarts the UI.

Wi-Fi profiles are saved with autoconnect enabled. On boot the launcher enables
the radio and rejoins a remembered network automatically, so users do not need
to reconnect each time.

## Wi-Fi tools (authorized networks only)

**Settings → WIFI TOOLS** is an original DarkCard menu that works with or
without the Alfa/USB adapter. It prefers the Alfa when present;
**SCAN TARGETS** also works with the built-in `wlan0`: it tries every managed
radio with passive `iw`, falls back to NetworkManager when a driver reports no
results, and keeps refreshing until `S` or `Esc` stops it. Results are merged,
deduplicated by BSSID and ranked by signal; the list updates while the scan
continues. Opening the Wi-Fi recon view shows `R: SCAN`; that view scans only
when `R` is pressed.
After `SCAN TARGETS`, `OK` on a WPA network opens a four-tile handshake flow:
`LISTEN`, `BURST+LISTEN`, `BURST ONLY` and `BACK`. `F/X/Z/C` move between tiles,
`Tab`/`PgUp`/`PgDn` change target pages without wrapping at either end, and
`OK` runs the focused tile. Capture
tunes the monitor adapter to the target channel, uses an existing monitor
adapter when available, otherwise creates a temporary `darkcardmon` monitor VIF
on the selected radio, and removes it when the action finishes. `LISTEN` stays
active until stopped; unknown channels omit the airodump channel flag rather
than failing. A live capture can be followed by a confirmed burst with `D`;
`BURST+LISTEN` arms that path automatically. Saved `.cap` files are listed
under `~/.local/share/darkcard/wifi/`.

Capture alone is passive. The separate 5-frame `aireplay-ng` burst is confirmed
with `OK`, then `OK` again, and can be sent before or during a capture; it tunes
its monitor interface to the target channel, never floods, and never outlives
the capture. There is no WPS attack. Only test networks you own or are
explicitly authorised to test.

## Virtual Cardputer Zero (web UI)

The device can run a virtual second launcher at `http://<device-ip>:8080`,
using the same launcher code as the LCD. Open
**Settings → VIRTUAL WEB UI** on the card: `OK` toggles the service, `1` starts
it, `2` stops it, `3`/`R` restarts it and `4` runs a local HTTP self-test. The
screen shows the current address, service state and whether port 8080 actually
answers; if the browser cannot connect, press `4` for the last journal lines.
The browser page streams a virtual LCD and sends keypad
events into the same launcher code used on the device, so the dashboard,
payloads, Wi‑Fi setup and the Kali terminal are available there too. It has an on-screen
full keypad (SHIFT, SYM, FN, CTRL, ALT and a symbol layer) and also accepts your
computer keyboard. Installed Store tiles appear in the browser too, but Store
apps and the official Store binary still run on the physical LCD.

Use **OPEN KALI TERMINAL (T)** on the web page, or press `T`, to open a complete
Kali terminal in the virtual session. It is a real interactive `bash` PTY
running on the Cardputer, not a browser emulator: commands execute on the card
and output is drawn into the virtual LCD. Type with the on-screen or computer
keyboard, press `OK`/`Enter` to run and `Esc` to go back.

The web service has no authentication and listens on the local network only by
convention; use it on a network you trust.

The **Terminal** tile opens a real interactive Kali `bash` shell on the LCD. It
uses the full 46-key keyboard, scrolls output and returns to the main menu on
`Esc`. Plain `Esc` exits; `Fn+Esc` sends a raw ESC to programs such as `vi`.

The **Payloads** tile on the main menu lists community payloads. The `>`
marker shows the highlighted entry: use `F/X` to move and `OK`, `R` or its
number key to run it directly. Missing or outdated payloads are downloaded and
SHA-256 verified automatically when run; `U` installs/updates without running.
Published payloads include **Kali Terminal** (a full-screen bash shell driven
by all 46 keys) and **Wardrive**: GPS-tagged Wi-Fi and BLE capture with or
without a USB adapter such as the Alfa AWUS036ACS, managed/NetworkManager
fallback for built-in radios, WiGLE 1.6 CSV export, WiGLE/WDGoWars uploads and
on-device API-key entry. The **Ethernet** tile also launches four separate
authorised wired extraction payloads — **NTLM Capture**, **PCAP Extract**,
**Rogue Portal** and **ARP Relay** — each with explicit start confirmation,
`Esc` to stop, network-state restoration and evidence saved to the active case.
The **Payloads** tile is organised into **Recon**, **Wireless**, **Ethernet**,
**Bluetooth**, **Tools** and **Shell** categories; press `Tab`/`G` to change
category. See [`docs/payloads.md`](docs/payloads.md) for details.

## Submit a change by pull request

Every merged PR automatically publishes a new OTA release, so contributors do
not build or upload releases themselves.

1. Fork the repo and create a branch:

   ```sh
   git checkout -b my-change
   ```

2. Make your change:
   - Firmware fix/feature: edit `tools/`, `packaging/`, `scripts/` or `docs/`.
   - New payload: add `payloads/<id>/payload.json` and `main.py`. See
     [`docs/payloads.md`](docs/payloads.md) for the exact format. Bump the
     payload version for any update.

3. Run the same checks CI runs:

   ```sh
   python3 scripts/test-keyboard.py
   python3 scripts/validate-payloads.py  # includes payload smoke tests
   bash packaging/build_deb.sh . /tmp/darkcard-test.deb
   ```

4. Commit and push, then open a PR against `main`. Fill in the PR template.

5. CI validates the PR. After a maintainer merges it, the release workflow
   regenerates `payloads/index.json`, bumps the firmware patch version, builds
   the `.deb`, writes the checksummed manifest and publishes a GitHub release.
   Devices pick it up from the main-menu **Update** tile. The workflow also
   posts the merged commit subjects (the new features and fixes) to Discord via
   the repository's `DISCORD_WEBHOOK_URL` secret.

## Manual OTA release (maintainers)

```sh
./scripts/release-ota.sh 1.0.3 "description of change"
```

Normally the GitHub Actions workflow does this automatically on merge.

## Repository layout

- `build.sh` — pinned upstream graft build + DarkCard customisation
- `scripts/darkcardize.sh` — image branding, autologin and package install
- `scripts/flash.sh` — guarded SD-card writer
- `scripts/release-ota.sh` — manual release publisher
- `scripts/validate-payloads.py` — PR payload schema/safety checks and index builder
- `tools/darkcard/` — UI, tools, OTA updater and payload manager
- `packaging/build_deb.sh` — builds `darkcard-tools_VERSION_all.deb`
- `payloads/` — PR-contributed payloads and generated `index.json`
- `ota/manifest.json` — current firmware OTA manifest
- `.github/workflows/` — PR validation and automatic OTA release
- `docs/tools.md`, `docs/payloads.md` — controls, OTA and payload guide

## Authorized use only

Use this firmware only on hardware and networks you own or have explicit
permission to assess.
