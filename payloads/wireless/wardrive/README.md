# Wardrive payload

GPS-tagged 802.11 wardriving for the M5Stack Cardputer Zero.

## What it does

- Puts a selected Wi‑Fi adapter (the Alfa AWUS036ACS will normally be `wlan1`)
  into monitor mode with `iw`.
- Shows a live **GPS indicator** and a live **adapter indicator** in the footer
  of the wardrive screen: `GPS:3D/12`, `GPS:SAT8`, `GPS:RX` or `GPS:--`, and
  `ALFA:OK`, `WIFI:OK`, `IF:MONI` or `IF:?`.
- Runs an 8-second **TEST ADAPTER** check that temporarily forces monitor mode,
  captures real beacons with `airodump-ng`, then restores the previous mode.
- Reads position from the LoRa+GNSS cap on `/dev/ttyS0` through `gpsd` using
  `gpspipe`, then writes standard **WiGLE WiFi 1.6 CSV** with each BSSID,
  channel, frequency, RSSI, timestamp, lat/lon, altitude and accuracy.
- Uploads those CSVs to **WiGLE** (`/api/v2/file/upload`) and/or **WDGoWars**
  (`/api/upload-csv`). Successful uploads are marked with a sibling
  `.uploaded` file so nothing is sent twice. Each file shows its progress and
  the result reports successes and failures separately, so a partial upload is
  never hidden.

## Reliability

- **Verified start:** the selected adapter must exist, `airodump-ng` must be
  installed and the interface must actually enter monitor mode before a scan
  is reported as running. The scanner PID is checked one second after launch;
  if it died, monitor mode is restored and the error is shown.
- **One file per scan:** progress rewrites a single `wd-<UTC>.csv` atomically
  (via a temporary file and rename) instead of creating a new full snapshot
  every 15 seconds. A crashed write cannot leave a truncated CSV.
- **Liveness watch:** if `airodump-ng` exits during a scan the payload stops,
  restores managed mode, saves the final CSV and shows `SCAN ENDED`.
- **PID-based stop:** `Esc` kills the recorded PID, waits for it to exit and
  only then restores managed mode; a pattern kill is a fallback, not the
  primary path. The footer shows `MODE CHECK` if restoration cannot be
  confirmed.
- **Validated GPS:** out-of-range latitude/longitude and implausible altitude
  or accuracy are discarded; `gpsd` connection failures show `GPS:OFF` instead
  of a stale fix.
- **Honest indicators:** starting a scan no longer fakes an adapter `OK` test;
  `ALFA:OK`/`WIFI:OK` only appear after a real beacon capture.

## Controls

`F/X/Z/C` or `J/K/H/L` move, `OK` runs the highlighted action, number keys
`1`–`8` jump to an action, `Esc` exits (and stops an active scan).

Menu:

1. Start / stop scan
2. Select adapter
3. **Test adapter** — proves monitor mode and live beacon reception
4. GPS status — shows fix mode, satellites used and coordinates
5. Upload latest CSV to WiGLE
6. Upload latest CSV to WDGoWars
7. Upload all pending CSVs to both
8. API keys

### Reading the indicators

- `GPS:RX` — GNSS cap is sending serial data, but no position fix yet.
- `GPS:SAT<n>` — `n` satellites are being tracked, still no 2D/3D fix.
- `GPS:2D/<n>` / `GPS:3D/<n>` — position fix available; coordinates are tagged
  into new observations.
- `GPS:--` — no fresh data from gpsd. Wait outside or check the GNSS cap.
- `GPS:OFF` — `gpsd` is not reachable; check the GNSS cap/service.
- `ALFA:OK` / `WIFI:OK` — the last adapter test captured real beacons.
- `IF:MONI` — interface is in monitor mode but has not been tested yet.
- `IF:?` / `NO TOOL` / `MON FAIL` — adapter, `airodump-ng` or monitor mode
  unavailable.
- `SCAN ENDED`, `SCAN FAILED`, `MODE CHECK` — a scan problem detected by the
  liveness/mode checks.

## API keys

Get a WiGLE API token from <https://api.wigle.net/account/apiToken>. Enter it
as `username:apitoken` (the payload will Base64-encode it automatically) or as
a full `Basic <token>` string. Get a WDGoWars key from
<https://wdgwars.pl/profile/> and paste the 64-character hex key.

Keys are stored in `/home/kali/.local/share/darkcard/wardrive/config.json`
with mode `0600`, outside the payload install directory so OTA payload updates
never erase them.

## Files

Data lives in `/home/kali/.local/share/darkcard/wardrive/`:

- `files/wd-<UTC>.csv` — WiGLE 1.6 observation files
- `airodump.log` — raw scanner and adapter-test output
- `state.json` — last adapter / scan state
- `config.json` — API keys

Nothing is uploaded automatically. Review the files and use the upload menu.
