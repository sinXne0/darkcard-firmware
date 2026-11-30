# DarkCard tools

All DarkCard tools are original Python code in `tools/darkcard/`. They draw
directly to the Cardputer Zero's 320x170 LCD framebuffer and read the 46-key
TCA8418 keyboard through evdev. They are launched from DarkCard's launcher,
which presents them in a familiar Cardputer Zero-style app carousel at boot.

## Boot animation

`darkcard-boot.service` plays `assets/boot.gif` (installed as
`/usr/share/APPLaunch/share/darkcard/boot.gif`) directly to the ST7789
framebuffer as soon as the panel is available. It masks the vendor static
`fb_load` splash, loops at least once, and exits when the launcher creates
`/tmp/.darkcard-ui-starting` immediately after painting its first frame. The
boot service no longer waits for `systemd-udev-settle` or spends up to ten
seconds polling for the keypad device. GIF frames are capped at 120ms and the
handoff flag is checked every 50ms, so a long frame cannot look like a freeze.
The service is bounded to 15 seconds as a final safety net. The same GIF's
first frame is written to the boot partition as the fallback `splash.bmp`, so
replacing `assets/boot.gif` and installing a new package changes the boot screen
without reflashing.

The launcher starts drawing immediately; remembered Wi‑Fi rejoin and IP/battery
status polls run in a daemon thread every 8 seconds instead of blocking the
first frame or key handling. Frames are converted to RGB565 with NumPy when
available, fonts are cached, and static panel chrome is cached per screen title.
Carousel titles are trimmed to the tile width; every card uses a shipped PNG
icon, and Store-installed apps use the PNG shipped with the app.

## Familiar shell

The launcher draws a shared top bar with the yellow wordmark, Wi-Fi bars, clock
and battery. Home is a two-row carousel: five 48x48 cards per row, ten tiles per
page, titles below each card, one position dot per real page, an `n/N` counter
and arrow hints at the screen edges. `F/X` move between rows, `Z/C` move between
columns, `Tab`/`PgDn` move one ten-tile page forward and stop at the last page,
`PgUp` moves one page back and stops at the first page, and `OK` opens the
focused tool. Page keys never wrap. `C` never activates.

Tool screens use the same top bar and a one-column list style: a grey row, a
green focus rail, a yellow selected label and a right chevron. Carousel tiles
and menu icon rails use the shipped RGBA PNGs in `tools/darkcard/icons/`; no
procedural glyph is pasted onto a launcher tile. Menu titles choose an icon and
accent from the section name, so CASE FILE, SETTINGS, RECON and WIRED stay
recognisable.

The framebuffer stays at its native `320,170`. This is native composition only;
it does not request a higher LCD resolution. Every frame is an ordinary Pillow
image passed to `screen.show()`, so the virtual web UI renders the same visuals
in `/frame.png` as the physical display, while virtual sessions stay silent and
never touch ALSA. The browser presents that feed inside a Cardputer Zero shell
with clickable key hotspots, matching the desktop simulator's device view;
`/frame.png` itself remains the raw 320x170 frame.

## Keyboard / navigation

The full 46-key map follows M5's `tca8418_m5stack` device tree and console
keymap. The driver itself switches layers, so DarkCard only has to translate the
evdev code it receives into the character printed on the keycap.

| Layer | Keys | Evdev codes | DarkCard result |
| --- | --- | --- | --- |
| Base | letters, digits, `Enter`, `Backspace`, `Tab`, `Esc`, `Space` | 2–57 | typed directly; `Enter` is `ok` |
| `Shift` | letters | base codes | capital letters; tap for one key, hold until release |
| `Sym` | ! @ # $ % ^ & * ( ) ~ &#96; _ - + = [ ] { } ; : ' " < > , . / ? &#92; \| | keymap1 | printed blue symbols; tap for one key or hold |
| `Fn` | arrows, `Home/End`, `PgUp/PgDn`, `Insert/Delete`, `F1`–`F12` | keymap2 | navigation/function keys |

`Sym` is evdev `KEY_CD` (383) and `Fn` is `KEY_DVD` (389). All key-down,
key-up and modifier events are queued, so pressing a modifier and a character
in the same scan cannot lose the character. The footer shows `S`, `Y` and `F`
while Shift, Sym and Fn are active, and briefly echoes the last key.

In the launcher, `F/X/Z/C` are the original Cardputer Zero direction keys
(`Up/Down/Left/Right`), matching the familiar `fzxc_to_arrow()` convention.
`J/K` and `H/L` work as vi-style alternatives. `OK` opens the highlighted app
and `Esc` returns focus to the first tile. The home screen has two rows of five
tiles; `Tab`/`PgDn` move ten tiles forward and `PgUp` moves ten back, stopping
at the last or first page instead of wrapping. Apps have direct shortcuts
`1`–`9` and `0` for the first ten tiles, plus
`W/B/R/O/T/S/P/U/G/E/N/D` for Wi‑Fi, Bluetooth, IR, I/O, Terminal, Store,
Payloads, Update, Settings, Ethernet, Case File and Packet Rain. The old `A`
shortcut and Apps section are gone.
The palette is muted charcoal/phosphor with no grain or scanlines, so the
native LCD stays sharp while still looking like field hardware.

The TCA8418 driver owns the one-shot, double-tap-lock and hold behaviour for
Shift/Sym/Fn: it delays the modifier release until the next ordinary key is
released and omits the second press for a latch. DarkCard follows those evdev
press/release states directly instead of running a second, competing timer.
The keypad is found by driver name (`tca8418`) and every matching event node is
read, so a USB keyboard cannot steal the input. Startup details and raw key
events are appended to `/home/kali/darkcard-ui.log` for diagnosis.

## OTA updates

The main-menu **UPDATE** tile (also in Settings) reads `ota/manifest.json` from
`https://github.com/sinXne0/darkcard-firmware`, compares it with
`/etc/darkcard-version`, downloads the published release `.deb`, verifies its
SHA-256, installs it with `dpkg` and exits so `darkcard-ui.service` restarts
into the new version. Everything happens on the device over Wi-Fi: you never
need to remove, mount or patch the SD card. The account password is `6454`;
passwordless `sudo` is already configured, so installation does not prompt.
Republishing is done with `scripts/release-ota.sh` or the automatic merge
workflow, which bumps the version, builds the package, uploads the release
asset and commits the checksummed manifest.

## Virtual Cardputer Zero web UI

`darkcard-web.service` starts a second, isolated launcher session for a
browser. It uses the same launcher code, tiles, payloads and Kali terminal as
the LCD session, but draws into an in-memory screen and reads from a virtual
key queue, so it never steals the framebuffer or the TCA8418 keypad.

On the card, open **Settings → VIRTUAL WEB UI**. That screen is a switch, not
just a status page: `OK` toggles the service, `1` starts it, `2` stops it,
`3`/`R` restarts it and `4` runs a local HTTP self-test. It shows the active
address, whether the service is `RUNNING`, `STOPPED`, `STARTING` or `STOPPING`,
and whether the page actually answers on port 8080. If the service is active
but the browser still cannot connect, press `4` to show the last journal lines.
From a computer on the same Wi‑Fi / local network, open:

```
http://<device-ip>:8080
```

The page streams the virtual LCD as PNG and renders a full on-screen keypad.
Click a modifier once for a one-shot (`SHIFT` then `Q` gives `Q`; `SYM` switches
to the blue symbol buttons; `FN` selects function/navigation keys), or just
type on your computer keyboard. `F/X/Z/C` keep their original Cardputer Zero
arrow behaviour, `OK` opens/runs and `Esc` goes back.

The **WARDRIVE UPLOAD TOKENS** panel is the first panel in the right-hand
sidebar, directly under the header; on a narrow screen it appears before the
keypad. The header **API KEYS** button jumps straight to it, and the header
badge shows `TOKENS: W/D` (`W`/`D` when WiGLE / WDGoWars credentials are set).
The panel saves credentials directly to the card. WiGLE has **two** values on
<https://wigle.net/account>: enter the API Name and API Token in their own
fields; the card combines them into HTTP Basic auth. WDGoWars accepts its API
key. All three fields are password inputs, the page reports only
`SET`/`EMPTY`, and no saved token is ever echoed to the browser or listed in
the evidence file browser. Leaving a field blank keeps the value already
stored. Previously saved single `username:apitoken` / `Basic <token>` values
are still accepted. The wardrive payload's **WIGLE**, **WDG** and **UPLOAD
BOTH** rows use these tokens; credentials are checked before a live scan is
stopped.

The **OPEN KALI TERMINAL (T)** button above the virtual LCD (or the `T`
shortcut) opens the real on-device Kali shell. It is a PTY running `bash` on
the Cardputer itself, not JavaScript in the browser: keystrokes are sent into
the launcher and the shell's output is rendered back into the virtual LCD. Type
normally with the on-screen keypad or computer keyboard, press `OK`/`Enter` to
run a command and `Esc` to return to the launcher. `Fn+Esc` sends a raw ESC to
programs such as `vi`.

Payloads, Wi‑Fi setup and the Kali terminal work in the virtual session; the
first-run wizard and optional PIN prompt are mirrored there too. A virtual
launcher never writes the physical boot-handoff flag or OTA rollback markers.
The official **APP STORE** binary and Store apps remain device-only because they
take over the real LCD. The service listens on `0.0.0.0:8080` with **no
authentication** by design, so only expose it on a network you control; if you
set a UI PIN, the browser session asks for it before showing the home carousel.

## Wi-Fi tools (authorized networks only)

**Settings → WIFI TOOLS** is an original DarkCard app that works with or
without an Alfa AWUS036ACS (or another non-`wlan0` adapter). It prefers the
Alfa when present. Passive scanning never takes over the connected adapter or
switches it to monitor mode.

- **ADAPTER** — shows `iface mode state`; `OK` toggles managed/monitor mode.
- **SCAN TARGETS** — runs a passive scan in the background and lists up to
  eight networks with channel and privacy. It tries every managed radio,
  starting with the Alfa when present, and falls back to NetworkManager when a
  radio's `iw scan` sees nothing while associated. Results from all radios are
  merged, deduplicated by BSSID and ranked by signal, so a busy Alfa cannot
  hide networks the built-in adapter sees. Both NetworkManager terse formats
  (`:` and `|`) are accepted. It works with or without the Alfa adapter. The
  worker keeps refreshing until `S` or `Esc` stops it, and each pass updates
  the list without resetting the focused target. `R` restarts a stopped scan;
  `OK` selects a target and stops the scanner. The same scan backs the WIFI
  recon view: opening it shows `R: SCAN` and never scans until `R` is pressed.
- **CAPTURE HANDSHAKE** — starts a passive `airodump-ng --bssid ...` capture and
  keeps listening until stopped. It tunes an existing monitor adapter to the
  target channel, otherwise it creates a temporary `darkcardmon` monitor VIF on
  the selected radio (including built-in `wlan0`), tunes that VIF, and deletes
  it when capture ends. A numeric channel is passed as `--channel`; an unknown
  channel is omitted instead of failing. The screen shows elapsed time and
  reports `HS CAPTURED` when a handshake appears in either the log or the pcap
  EAPOL frames; a failed launch shows the `airodump-ng` error instead of closing
  silently. `Esc` stops the capture.
- **DEAUTH BURST** — after a WPA target is selected, shows the target BSSID and
  requires `OK`, then `OK` again, before sending a short 5-frame `aireplay-ng`
  burst to that AP. It tunes its monitor interface to the target channel and
  uses the same temporary monitor VIF when no monitor adapter is present. It is
  bounded by an 8-second timeout and never floods. `Esc` cancels without
  sending anything.
- **CAPTURES** — lists saved `~/.local/share/darkcard/wifi/hs_*.cap` files and
  marks those with a handshake in the matching log.
- **AUTH NOTE** — on-screen reminder of the authorised-use rule.

Capture itself stays passive. Deauthentication is a separate, explicitly
confirmed action and is only offered for a WPA target already selected from the
scan. There is no injection or WPS attack. `airodump-ng`, `aireplay-ng`, `iw`
and `ip` are added to the privileged-command list so the launcher can run them
through `sudo -n` without prompting. Use these tools only on networks you own
or are explicitly authorised to test.

## Packet Rain

**PACKET RAIN** (home-screen tile, shortcut `D`) turns live monitor-mode frames
into falling glyphs on the native LCD. It is passive: `OK` starts a line-buffered
`tcpdump` listener on the monitor interface prepared by the same `darkcardmon`
handshake-capture helper, and `OK` again (or `Esc`) terminates it and restores
the radio. The monitor-capable USB/Alfa adapter is detected by its bus (USB),
not its interface name, so it is found even when the USB radio and the built-in
SDIO radio swap `wlan0`/`wlan1` after a reboot. The built-in radio has no
monitor firmware and is never touched, so the card stays online. No packets are
sent, no pcap is written, and no root service or new sudoers rule is added;
`tcpdump` is run through the existing `sudo -n` wrapper.

Each captured frame becomes one coloured drop. Beacons, probe requests, data,
ACKs, deauthentication, EAPOL and IP/ARP traffic get distinct colours and
letters, with a live packet total and per-second rate in the status line. The
screen stays readable at 320x170: `F/X` cycles the tuned channel (including
5 GHz channels and `AUTO`), `Z/C` changes adapter, `R` clears the rain, and the
bottom row shows the key map. A failed or ended capture restores the interface
before returning to the launcher. Use it only on networks you own or are
explicitly authorised to observe.

## Remembered Wi‑Fi

Networks connected through **Settings → Wi‑Fi scan + connect** are saved as
NetworkManager profiles with `connection.autoconnect yes`. At launcher startup,
DarkCard enables the Wi‑Fi radio and brings up the first saved wireless profile
if the device has no address yet, so users do not have to reconnect on every
boot.

Tools that need raw sockets or hardware access use `sudo -n`; the base image
grants the `kali` account passwordless sudo and adds it to the `input`, `video`,
`audio`, `i2c`, `gpio`, `bluetooth`, `netdev` and related groups.

## Wi-Fi recon

Passive 802.11 scan via `iw`. Lists SSID, signal, channel and authentication.
`Enter` opens a detail view; `R` rescans. The onboard BCM43439 has no nexmon
monitor-mode firmware, so handshake capture needs a supported USB adapter.

## Bluetooth recon

Uses `bluetoothctl scan le` to enumerate LE devices, with an info view on
`Enter`. `R` rescans.

## Wardrive payload

The **Wardrive** payload (v1.8.0) works with or without an Alfa AWUS036ACS:

- With a monitor-capable adapter it captures beacons and probe requests with
  `airodump-ng` (CSV flushed every second so new APs appear promptly). With the
  built-in `wlan0` or any other radio that cannot do monitor mode it falls back
  to a single full passive `iw` scan, then NetworkManager when `iw` sees
  nothing while associated. Nothing is reported as an empty drive just because
  the Alfa is absent.
- **BLE SCAN** adds `bluetoothctl scan le` advertisements as WiGLE `BLE` rows,
  including unnamed devices, RSSI and company identifiers from the advertising
  data when available.
- **CAPTURE SET** stores band, dwell, channel list and auto-restart in the
  wardrive config; a dead scanner is detected by PID and capture prefix and is
  restarted with a fresh file instead of silently ending the drive.
- **TEST RADIO** proves monitor mode and live beacon reception, then restores
  the original interface mode. **IMPORT DATA** merges local WiGLE CSVs from
  Kismet, hcxdumptool or a phone. Local `mesh-*.json`, `nodes-*.json` and
  `aircraft-*.json` files are uploaded to WDGWars' signed JSON endpoint.
- Each scan writes one atomic WiGLE 1.6 CSV with real UTC `FirstSeen` values,
  BLE/Mesh `Type` values and validated GPS from the powered LoRa+GNSS cap. A
  later fix is never backfilled into stale observations. Confidence scoring,
  probe evidence, cloaked-SSID recovery and cached incremental CSV parsing keep
  the data clean and the UI responsive. **SAVE TO CASE** merges and deduplicates
  the drive into the active case as WiGLE CSV, GeoJSON and client/probe CSV
  evidence; the GPS cap rail is powered down on exit.
- A native 320x170 dashboard shows counts, GPS, quality, a live RSSI trace and a
  highlighted action grid on the LCD and in the browser. The payload publishes
  a credential-free `status.json` snapshot served read-only at
  `/api/wardrive`; the web UI shows the same live state in a compact panel.
- Uploads require explicit success markers, retry transient failures, and
  chunk large WDG CSV uploads to avoid proxy timeouts. The original CSV is
  marked uploaded only after every chunk succeeds. Tools-layer retries honour
  the same markers. See `payloads/wireless/wardrive/README.md` for the full
  menu, indicators and file layout.

## IR toolkit

Capture from `/dev/lirc*` with `mode2`, replay pulses by writing raw durations
back to the TX device, and save/replay up to 512 pulses per signal in
`~/.local/share/darkcard/ir.json`. Note: upstream testing found the onboard IR
TX LED path may not work on all boards; RX is fine.

## GPIO / Grove / Cap

Four tabs (`H`/`L` to switch):

- **I2C** — `i2cdetect -y 1` bus scan
- **GPIO** — `gpioinfo` / sysfs gpio lines
- **DEV** — available `spidev*` and `tty*` nodes
- **CAP** — current pin states on the Cap bus pins

`R` refreshes; `K`/`J` scroll. Cap modules are not hot-swappable.

## Field utilities

- **Network** — `ip addr`, routes and `iw dev`
- **Files** — directory browser; `Enter` enters a folder
- **Notes** — type to append, `Enter` for newline, `Backspace` to delete; `Esc` saves to `~/.local/share/darkcard/notes.txt`
- **Screenshot** — grabs `/dev/fb0` and saves a PNG to `~/Pictures/darkcard/`

## Camera / mic

- **Photo** — tries `libcamera-still`, then `rpicam-still`, then `ffmpeg` v4l2
- **Audio 5s** — `arecord` to a WAV file
- **Gallery** — counts captured files
- **Status** — shows the framebuffer path

Output goes to `~/Pictures/darkcard/`.

## SNES emulator

The **SNES** tile runs a minimal libretro frontend with the Snes9x core. It
writes RGB565 frames straight to `/dev/fb_lcd`, so no X server or browser is
involved. Put your own legally obtained ROM images in:

```
/home/kali/.local/share/darkcard/roms/
```

`.sfc`, `.smc`, `.bin` and `.zip` files are listed in the app. ZIP archives are
expanded on the device before launch; the Snes9x core cannot read a ZIP
directly. The firmware and `.deb` never contain a game image.

Controls:

- **F / X / Z / C** — D-pad up / down / left / right
- **OK / Enter** — A
- **Shift** — B, which is jump in Donkey Kong Country
- **OK / Enter** also triggers B, so the main key jumps in platformers
- **Esc** — Start
- **Tab** — Select
- **Hold Esc + OK** — exit to the launcher

Launching stops `darkcard-ui.service` in a separate user unit; the launcher is
started again when the emulator exits.

## First-run setup

A fresh install opens a wizard before the home carousel. It is part of the launcher,
so the wizard's first frame still triggers the boot GIF handoff and no blocking
script delays the UI. `OK` moves forward, `Esc` steps back, and the wizard asks
for:

1. **Authorised-use acknowledgement** — `OK` accepts responsibility for work
   under the operator's authorised scope. On a manual rerun, `Esc` cancels and
   returns to the home carousel; on first boot the acknowledgement is mandatory.
2. **Operator name** — free-form text, stored in the setup record.
3. **Timezone** — a zoneinfo name such as `Europe/Berlin`; blank means `UTC`.
   It is applied with `sudo -n timedatectl set-timezone`.
4. **UI PIN** — optional. Choosing *SET PIN* asks twice with masked entry and
   accepts 4–8 digits. The record keeps only a salted PBKDF2 digest, and every
   launcher session (LCD or virtual web UI) shows a masked prompt before use.
5. **Wi-Fi** — skip and rely on saved autoconnect profiles, or explicitly scan
   and connect. Opening the wizard never scans by itself.
6. **OTA channel** — stable or beta; saved through `ota.set_channel()`.
7. **Done** — shows the choices before `OK` writes the completion marker.

State lives in `$DARKCARD_DATA/setup.json` (`~/.local/share/darkcard/setup.json`
by default) with owner-only permissions. **Settings → RUN SETUP** replays the
wizard; it reads the existing values first, and returns control to the launcher
so the wizard or a newly created PIN lock is drawn immediately. Cancelling at
the welcome screen leaves the saved setup untouched.

## Settings

The launcher's **SETTINGS** tile opens:

- **Wi‑Fi scan + connect** — runs `nmcli dev wifi list --rescan yes`, shows up
  to eight networks with signal and security, then connects on `OK`. Secured
  networks prompt for a password. The profile is saved with autoconnect enabled
  for future boots. Text entry supports letters, digits, `Sym` for symbols and
  `Shift` for capitals.
- **Wi‑Fi status** — current association and IP address.
- **System info** — kernel, uptime, memory, framebuffer and keyboard device.
- **Keyboard test** — live echo of every key; shows the last key name, evdev
  code and current Shift/Sym/Fn layer so a full keyboard pass can be checked.
- **Virtual web UI** — shows the browser address and toggles
  `darkcard-web.service` (`OK` toggle, `1` start, `2` stop, `3`/`R` restart,
  `4` local HTTP self-test and journal).
- **Run setup** — replays the first-run wizard in place. Existing values are
  preloaded; completing it with a PIN immediately locks the launcher.
- **Sound** — toggles UI feedback (`OK`), adjusts the softvol in 10% steps
  (`1` down, `2` up) and plays a test cue (`3`) that reports whether ALSA
  accepted it.

## UI sounds

Short, low, generated WAVs give feedback without any binary assets from another
project. The launcher and its tools play distinct cues for navigation,
selection, back, errors, rejected PINs, scan start/completion, capture
start/completion, OTA results and boot. Cues are synthesised once with the
Python standard library and cached under `$DARKCARD_DATA/sounds`; settings live
in `$DARKCARD_DATA/sound.json` with owner-only permissions. Feedback is enabled
by default at **55%**, and the player sets the ES8389 `Master` softvol to that
value. The softvol control only appears after the first PCM open, so a failed
mixer call is retried instead of being cached as configured. Before playback the
player also forces the DAPM `Speaker` pin on and sets both DAC playback volumes
to maximum; the softvol keeps the actual output quiet. Playback is
fire-and-forget through `aplay -q -D default`; if ALSA or the speaker is
unavailable, the UI simply stays silent. **Settings → SOUND → 3** plays the cue
synchronously and displays the ALSA result on the panel. Virtual web sessions
use the same code paths but skip ALSA and mixer access entirely.

## Kali Terminal

The **TERMINAL** tile on the main menu (shortcut `T`, icon `>_`) opens a real
interactive Kali `bash` shell on the LCD. It is a first-class launcher app, not
just a payload: an icon and `darkcard-terminal` desktop entry are installed for
APPLaunch too. The PTY renderer supports ANSI colour sequences, wrapping,
scrolling and `Fn+PgUp/PgDn` scrollback. Plain `Esc` returns to the main menu;
`Fn+Esc` sends a raw ESC to programs such as `vi`. All 46 keys work, including
Ctrl/Alt prefixes and Shift/Sym layers.

## Ethernet

The `E` shortcut opens the wired toolkit. It covers link status, DHCP renewal,
bounded captures, host discovery, port scans, LLDP/CDP, DHCP fingerprinting,
mDNS/LLMNR discovery and link trends. The last four rows launch separate
authorised extraction payloads:

- **NTLM CAPTURE** — Responder-style LLMNR/NBT-NS/MDNS poisoning that captures
  NetNTLM hashes, with an optional WPAD forced-auth mode.
- **PCAP EXTRACT** — passive wired capture, then tshark extraction of cleartext
  HTTP/FTP logins, DNS queries, NTLMSSP material and exported HTTP objects.
- **ROGUE PORTAL** — rogue DHCP/DNS plus a local sign-in portal that records
  submitted credentials. The card takes a temporary static address, which is
  removed and returned to DHCP on exit.
- **ARP RELAY** — two-way ARP spoofing between a target and the gateway with IP
  forwarding, NAT and a capture of the relayed traffic. Forwarding, firewall
  rules and the `ip_forward` value are restored on exit.

Every extraction payload asks for confirmation before it starts, runs until
`Esc`, and writes logs, captures and a JSON summary to the active case's
`evidence/` folder (or `$DARKCARD_DATA/ethernet/<id>/evidence/` when no case is
open). Use them only on networks you own or are authorised to test.

## Payloads

The **PAYLOADS** tile on the main menu opens the PR-contributed payload
manager. It lists published payloads by category — **ALL**, **RECON**,
**WIFI**, **ETH**, **BT**, **TOOLS** and **SHELL**. Press `Tab` for the next
category and `G` for the previous one; `F/X` move within a category and `OK`,
`R` or the row number runs the highlighted payload. Published payloads are
installed or updated from GitHub with SHA-256 verification. A copy of Kali
Terminal is also published there as a payload, but the main-menu tile is the
direct way in. The four wired extraction payloads above are listed here too.

## Official Store

The unmodified cardputer.cc **Store** app is installed by the base image. The
DarkCard launcher's **APP STORE** tile releases the framebuffer/keyboard and
starts the original `M5CardputerZero-AppStore` binary directly, so the Store is
still available even though APPLaunch no longer owns the boot UI.

## Installed store apps

Every non-DarkCard `.desktop` entry in `/usr/share/APPLaunch/applications`
whose executable exists in `/usr/share/APPLaunch/bin` becomes a normal home
carousel tile. There is no separate Apps section: downloaded apps sit beside
the built-in tools, using the PNG named by their `Icon=` entry whenever it can
be resolved under the app's installed image directory or the system icon
theme. DarkCard's own tools are filtered out because they already have tiles.

After the Store returns, the launcher re-reads the installed entries. New
downloads appear immediately; removed apps disappear. `OK` on a Store tile
hands the LCD and keyboard over to that app on the physical card. Virtual web
sessions show the same tiles but never launch the native binary.
