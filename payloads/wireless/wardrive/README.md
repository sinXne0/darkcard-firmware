# Wardrive payload

GPS-tagged Wi-Fi, Bluetooth LE and auxiliary wardriving for the M5Stack Cardputer
Zero. Version 1.9.0 works with or without an Alfa adapter.

## What it does

- **Wi-Fi:** puts a selected adapter (the Alfa AWUS036ACS is normally `wlan1`)
  into monitor mode and captures beacons and probe requests with `airodump-ng`
  (`--write-interval 1` so new APs reach the dashboard within a second or two
  instead of waiting for airodump's default 5 s flush, `--ignore-negative-one`
  for flaky driver channel reports, and a configurable `-f` hop interval so
  you can dwell longer per channel to catch weak or rare beacons). Radios that
  cannot do monitor mode — the built-in `wlan0` is one —
  fall back to a single bounded passive `iw` scan that returns every channel at
  once, with a NetworkManager `nmcli` fallback, so a drive still collects real
  networks instead of reporting "no networks found".
- **BLE:** `bluetoothctl scan le` adds LE advertisements as WiGLE `BLE` rows with
  channel `0`, frequency `7936`, `[LE]` auth mode and the company identifier
  from advertising data when present. Unnamed advertisements are kept as well
  (with an empty SSID), and RSSI is captured for every device. BLE capture is
  toggled from the menu and continues alongside Wi-Fi scanning or by itself.
  The scan runs in the background, so the dashboard never freezes while
  `bluetoothctl` is collecting.
- **Other captures:** locally produced MeshCore nodes and ADS-B records in
  `files/mesh-*.json`, `files/nodes-*.json` or `files/aircraft-*.json` are sent
  through WDGWars' signed JSON endpoint. WiGLE CSVs from Kismet, hcxdumptool or
  a phone can be merged with **IMPORT DATA**.
- Shows a live **rich native dashboard** drawn at the panel's true 320x170
  resolution: a large observation count with Wi-Fi/BLE/client breakdown, a GPS
  card with mode, satellites, accuracy and coordinates, quality/signal/queue
  meters with a live RSSI trace, and all twelve actions in a highlighted grid.
  The same frame is mirrored to the browser; an eight-line text screen remains
  as a fallback on older launchers.
- Runs **TEST RADIO**, an 8-second adapter check that forces monitor mode,
  captures real beacons, then restores the original interface mode.
- Powers the LoRa+GNSS cap through the `ext_5v_out` rail, then reads position
  from its ATGM336H receiver on `/dev/ttyS0` through `gpsd` using a short
  `gpspipe` sample. Each scan writes standard **WiGLE WiFi 1.6 CSV** rows with
  BSSID, SSID, auth mode, real `FirstSeen`, channel, frequency, RSSI, lat/lon,
  altitude, accuracy, MfgrId and `Type` (`WIFI` or `BLE`).
- **SAVE TO CASE** merges every saved scan and the live session, deduplicates by
  type and MAC address, and records a WiGLE CSV, a GeoJSON FeatureCollection
  and a client/probe CSV into the active case as hashed evidence. Geolocated
  rows only appear in the GeoJSON. Hidden `<length:N>` SSIDs are resolved from
  probe requests when a client reveals a matching name.
- Uploads pending CSVs to **WiGLE** (`/api/v2/file/upload`) and/or **WDGoWars**
  (`/api/upload-csv`), plus signed JSON to WDGWars (`/api/upload`). Only
  explicit success markers count. Successful uploads are marked with sibling
  `.uploaded` files so nothing is sent twice; partial failures stay visible.

## Reliability

- **Verified start:** the adapter must exist; monitor mode is verified before a
  monitor capture is reported as running. A second OK during the start delay is
  rejected instead of launching a second scanner. Every file and capture prefix
  gets a unique UTC stamp and counter.
- **Works without an Alfa:** when monitor mode, `airodump-ng` or a suitable radio
  is unavailable, the scan runs as passive managed scans on the selected
  interface, parsing `iw` and falling back to `nmcli`. The radio is always
  brought back up, even if a mode change is rejected.
- **Non-blocking scans:** BLE discovery, managed `iw`/`nmcli` scans and GPS
  sampling run in background daemon threads with single-flight guards. Slow
  radio or gpsd reads never freeze the dashboard.
- **Liveness and auto-restart:** both the recorded PID and the capture prefix are
  checked, because the `sudo` wrapper can exit before its root-owned child. A
  dead scanner saves its final CSV, restores the original mode and starts a
  fresh capture unless **CAPTURE SET → RESTART** is off (maximum five
  restarts, now carried across each restart). `kill -0` EPERM against a
  root-owned scanner is not mistaken for death.
- **Stop is clean:** `Esc` kills the recorded PID, waits for it to exit and then
  sweeps by capture prefix so a root-owned `airodump-ng` child cannot survive.
  The original interface mode is restored; the footer shows `MODE CHECK` when
  restoration cannot be confirmed.
- **One file per scan:** progress rewrites a single `wd-<UTC>-<n>.csv` atomically
  instead of creating a new full snapshot every 15 seconds. There is no silent
  size or row cutoff: a long drive keeps the tail of the capture. A failed write
  leaves no truncated CSV.
- **Upload lifecycle:** credentials are validated before an active scan is
  stopped, so a missing key cannot end a drive. Any successful upload first
  finalises the CSV and starts a fresh file later, so an `.uploaded` marker can
  never hide later observations. The tools-layer retry queue honours the same
  markers and only accepts wardrive CSVs.
- **Strict uploads with retry:** a 200 response from a captive portal is not
  success. WiGLE needs `"success": true`; WDGoWars accepts `"ok": true`,
  `"success": true`, `duplicate_upload` or a `job_id`. Transient HTTP failures
  retry with `Retry-After`/backoff. Large WDG CSVs are chunked to 5,000 rows so
  a long drive cannot hit the proxy timeout; the original is only marked after
  every chunk succeeds. Signed JSON uses the documented
  `HMAC-SHA256(api_key, nonce + base64(json))` envelope.
- **Cap GPS is powered:** the payload enables `ext_5v_out` before sampling, so
  wardriving does not depend on another cap app having left the rail on, and
  switches the rail off when you exit so it cannot drain the battery later.
  `GPS STATUS` shows `CAP ON`, `CAP OFF` or `CAP N/A` alongside the fix mode.
- **Validated GPS:** out-of-range coordinates, malformed reports and implausible
  altitude/accuracy are discarded; gpsd connection failures show `GPS:OFF`.
  `FirstSeen` is converted to UTC. A fix acquired later no longer teleports
  into APs that have not been seen again.
- **Honest indicators:** starting a scan no longer fakes an adapter OK result;
  `ALFA:OK`/`WIFI:OK` only appear after a real beacon capture.

## Data quality and efficiency

- **Confidence scoring:** every observation gets a 0-100 score from repeat
  sightings, signal strength, a real SSID and position accuracy. The score is
  used to pick the best duplicate and is exported in GeoJSON properties and the
  live web snapshot.
- **Cleaner GPS:** gpsd's `(0, 0)` "unknown position" sentinel and fixes worse
  than 200 m accuracy are never tagged into observations. GPS is sampled in a
  background thread — often while acquiring and every 12 seconds once a good
  fix exists — so the UI never freezes on a slow `gpspipe` read during a long
  drive.
- **Incremental parsing:** rotated airodump CSVs are parsed once per file size
  and timestamp; unchanged files are reused on later ticks. Config, interface
  probes and evidence-directory listings are cached with mtime-aware keys,
  removing repeated `iw` calls and globs from the redraw loop.
- **Probe evidence:** client MACs, BSSIDs, power and probed SSIDs are exported as
  a separate CSV in the case, and are attached to matching GeoJSON features.
- **Status snapshot:** `status.json` is published every few seconds with counts,
  GPS, health metrics and pending uploads. It never contains tokens. The web UI
  serves it read-only at `/api/wardrive` and shows a compact panel.

## Runtime dashboard

The payload composes a 320x170 frame for the native LCD and the browser mirror:

```
WARDRIVE v1.7              [LIVE wlan1]
OBSERVATIONS               GPS FIX
0142       WIFI 0120       3D  12 SAT
          BLE 022 CLI 031  51.5123,-0.1234
QUALITY   [==========--]
SIGNAL    /\/\/\---/\/
QUEUE     [==--------]
01 START/STOP  02 ADAPTER  03 BLE SCAN  04 CAPTURE SET
... 12 actions in four columns / three rows
GPS:3D/12 ALFA:OK BLE:012 W1D2 KEY W:S D:S
```

Cards show the observation breakdown and GPS fix; the meters show confidence,
a rolling RSSI trace and the upload queue. `LIVE` / `IDLE` / `ERR`, the capture
source, adapter tag and pending counts `W<n>D<n>` remain visible. The selected
action is highlighted with a green accent. Older launchers without the image
API receive the original eight-line text screen instead.

## Controls

`F/X` (or `K/J`) move one row and `Z/C` (or `H/L`) move one column in the
two-column grid, matching the launcher. `OK` (or `Enter`) runs the highlighted
action; `C` never activates by itself. Number keys `1`–`12` jump straight to an
action, and `Esc` exits (stopping an active scan and powering down the GPS cap).
In the adapter list all four arrows move one row.

Menu:

1. Start / stop scan
2. Select adapter
3. **BLE SCAN** — toggle LE capture
4. **CAPTURE SET** — band, dwell, channels, auto-restart, BLE, hop interval
5. **TEST RADIO** — proves monitor mode and live beacon reception
6. GPS status — fix mode, satellites used and coordinates
7. **WIGLE** — upload pending CSVs to WiGLE
8. **WDG** — upload pending CSVs and auxiliary JSON to WDGoWars
9. **UPLOAD BOTH** — upload all pending data to both services
10. **IMPORT DATA** — merge local WiGLE-format CSVs
11. API keys
12. **SAVE TO CASE** — record deduplicated WiGLE CSV and GeoJSON into the
    active case

### Reading the indicators

- `GPS:RX` — GNSS cap is sending serial data, but no position fix yet.
- `GPS:SAT<n>` — `n` satellites are being tracked, still no 2D/3D fix.
- `GPS:2D/<n>` / `GPS:3D/<n>` — position fix available; coordinates are tagged
  into new observations.
- `GPS:--` — no fresh data from gpsd. Wait outside for ~30 s on a cold fix.
- `GPS:OFF` — `gpsd` is not reachable; check `CAP ON` in **GPS STATUS**.
- `BLE:OFF` / `BLE:--` / `BLE:<n>` — LE capture off, no recent devices, or the
  number of devices seen in the last scan.
- `ALFA:OK` / `WIFI:OK` — the last radio test captured real beacons.
- `IF:MONI` — interface is in monitor mode but has not been tested yet.
- `IF:?` / `NO TOOL` / `MON FAIL` — adapter, `airodump-ng` or monitor mode
  unavailable; the passive managed fallback is still collecting.
- `MANAGED SCAN`, `SCAN ENDED`, `AUTO RESTART`, `MODE CHECK` — scan state
  reported by the liveness and mode checks.

## API keys

WiGLE issues **two separate values** on <https://wigle.net/account>: an **API
Name** and an **API Token**. Enter them in their own boxes — device payload menu
**11 API KEYS** then `1`/`2`, or the web **API KEYS** panel. The payload combines
them into HTTP Basic auth for uploads. Both halves are required; a single half
is shown as unset. Get a WDGoWars key from <https://wdgwars.pl/profile/> and
paste the key into box `3`.

Older configs that stored one combined `wigle_token` (`username:apitoken` or a
full `Basic <token>` string) are still accepted, so keys saved before an OTA
update keep working.

Keys are stored in `/home/kali/.local/share/darkcard/wardrive/config.json`
(or `$DARKCARD_DATA/wardrive/config.json` when that variable is set) with mode
`0600`, outside the payload install directory so OTA payload updates never
erase them. Legacy `wigle`/`wdg_key`/`wdg` entries are still accepted by all
upload paths and shown as `SET` in the device UI.

They can also be saved from the **Virtual Zero web UI** at
`http://<device-ip>:8080`: the **WARDRIVE UPLOAD TOKENS** panel is the first
sidebar panel (before the keypad), and the header **API KEYS** button jumps to
it. It has three password fields: WiGLE API Name, WiGLE API Token and WDGoWars
API key. The page only reports `SET`/`EMPTY`, never the token itself, and the
saved config is excluded from the web file browser. Leaving a field blank keeps
the value already saved on the card.

## Files

Data lives in `/home/kali/.local/share/darkcard/wardrive/`:

- `files/wd-<UTC>-<n>.csv` — WiGLE 1.6 observation files (one per scan)
- `files/wd-import-*.csv` — merged data from **IMPORT DATA**
- `files/mesh-*.json`, `files/nodes-*.json`, `files/aircraft-*.json` — auxiliary
  records for the signed WDGWars endpoint
- `capture-*.csv` — raw airodump capture files
- `airodump.log`, `ble.log` — raw scanner output
- `state.json` — last adapter, scan and BLE state
- `status.json` — read-only live snapshot served by the web panel
- `config.json` — API keys and capture settings

Nothing is uploaded automatically. Review the files and use the upload menu.
