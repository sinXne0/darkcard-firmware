# Wardrive payload

GPS-tagged 802.11 wardriving for the M5Stack Cardputer Zero.

## What it does

- Puts a selected Wi‑Fi adapter (the Alfa AWUS036ACS will normally be `wlan1`)
  into monitor mode with `iw`.
- Shows a live **status dashboard** while it runs: scan state, adapter, GPS fix
  and coordinates, access-point count, CSV count, WiGLE/WDGoWars key state and
  the last upload result. The footer repeats `GPS:3D/12`, `GPS:SAT8`, `GPS:RX`
  or `GPS:--` and `ALFA:OK`, `WIFI:OK`, `IF:MONI` or `IF:?`.
- Runs an 8-second **TEST ADAPTER** check that temporarily forces monitor mode,
  captures real beacons with `airodump-ng`, then restores the previous mode.
- Powers the LoRa+GNSS cap through the `ext_5v_out` rail, then reads position
  from its ATGM336H receiver on `/dev/ttyS0` through `gpsd` using `gpspipe`.
  Each scan writes standard **WiGLE WiFi 1.6 CSV** with each BSSID, channel,
  frequency, RSSI, timestamp, lat/lon, altitude and accuracy.
- Uploads those CSVs to **WiGLE** (`/api/v2/file/upload`) and/or **WDGoWars**
  (`/api/upload-csv`). Successful uploads are marked with a sibling
  `.uploaded` file so nothing is sent twice. Each file shows its progress and
  the result reports successes and failures separately, so a partial upload is
  never hidden.

## Reliability

- **Verified start:** the selected adapter must exist, `airodump-ng` must be
  installed and the interface must actually enter monitor mode before a scan
  is reported as running. The scanner PID is checked one second after launch;
  if it died, monitor mode is restored and the error is shown. A repeated OK
  during the start delay is rejected instead of launching a second scanner.
- **One file per scan:** progress rewrites a single `wd-<UTC>-<n>.csv` atomically
  (via a temporary file and rename) instead of creating a new full snapshot
  every 15 seconds. Every scan gets a unique capture prefix and CSV, so rapid
  restarts cannot overwrite an earlier run. A crashed write cannot leave a
  truncated CSV.
- **Liveness watch:** if `airodump-ng` exits during a scan the payload stops,
  restores managed mode, saves the final CSV and shows `SCAN ENDED`.
  `kill -0` EPERM against the root-owned scanner is not mistaken for death.
- **PID-based stop:** `Esc` kills the recorded PID, waits for it to exit and
  then sweeps by capture prefix so a root-owned `airodump-ng` child cannot
  survive. Managed mode is restored only afterwards; the footer shows
  `MODE CHECK` if restoration cannot be confirmed.
- **Upload lifecycle:** any upload first stops an active scan and releases the
  CSV, so an `.uploaded` marker can never hide APs discovered afterwards. The
  tools-layer retry queue honours the same markers.
- **Cap GPS is powered:** the payload enables `ext_5v_out` before sampling, so
  wardriving does not depend on another cap app having left the rail on.
  `GPS STATUS` shows `CAP ON`, `CAP OFF` or `CAP N/A` alongside the fix mode.
- **Validated GPS:** out-of-range latitude/longitude, malformed reports and
  implausible altitude or accuracy are discarded; `gpsd` connection failures
  show `GPS:OFF` instead of a stale fix. A fix acquired after an AP was first
  seen is backfilled into that AP before export.
- **Honest indicators:** starting a scan no longer fakes an adapter `OK` test;
  `ALFA:OK`/`WIFI:OK` only appear after a real beacon capture.

## Runtime dashboard

The running payload fills the LCD with a compact two-column dashboard instead
of a plain list:

```
LIVE wlan1     AP 0142 [5]
GPS:3D/12 51.5123,-0.1235
IF wlan1     monit ALFA:OK   F03
KEY W:SET D:SET  LAST WIGLE:2/2 OK
>5 WIGLE UPLOAD    6 WDG UPLOAD
 7 UPLOAD BOTH     8 API KEYS
```

Line 1 shows `LIVE` / `IDLE` / `ERR`, the selected adapter and the AP count.
The next lines show GPS state and coordinates, interface mode and adapter tag,
CSV count, token state (`SET` or `-`) and the last upload result. `>` marks the
selected action. All eight actions stay visible in four rows; uploads always
have their own rows so both targets are obvious.

## Controls

`F/X` (or `K/J`) move one row and `Z/C` (or `H/L`) move one column in the
two-column grid, matching the launcher. `OK` (or `Enter`) runs the highlighted
action; `C` never activates by itself. Number keys `1`–`8` jump straight to
an action, and `Esc` exits (stopping an active scan). In the adapter list all
four arrows move one row.

Menu:

1. Start / stop scan
2. Select adapter
3. **Test adapter** — proves monitor mode and live beacon reception
4. GPS status — shows fix mode, satellites used and coordinates
5. **WIGLE UPLOAD** — upload latest CSV to WiGLE
6. **WDG UPLOAD** — upload latest CSV to WDGoWars
7. **UPLOAD BOTH** — upload all pending CSVs to both services
8. API keys

### Reading the indicators

- `GPS:RX` — GNSS cap is sending serial data, but no position fix yet.
- `GPS:SAT<n>` — `n` satellites are being tracked, still no 2D/3D fix.
- `GPS:2D/<n>` / `GPS:3D/<n>` — position fix available; coordinates are tagged
  into new observations.
- `GPS:--` — no fresh data from gpsd. Wait outside for ~30 s on a cold fix.
- `GPS:OFF` — `gpsd` is not reachable; check `CAP ON` in **GPS STATUS**.
- `CAP ON` / `CAP OFF` / `CAP N/A` — ExtPort 5V rail state for the GNSS cap.
- `ALFA:OK` / `WIFI:OK` — the last adapter test captured real beacons.
- `IF:MONI` — interface is in monitor mode but has not been tested yet.
- `IF:?` / `NO TOOL` / `MON FAIL` — adapter, `airodump-ng` or monitor mode
  unavailable.
- `SCAN ENDED`, `SCAN FAILED`, `MODE CHECK` — a scan problem detected by the
  liveness/mode checks.

## API keys

WiGLE issues **two separate values** on <https://wigle.net/account>: an **API
Name** and an **API Token**. Enter them in their own boxes — device payload menu
**8 API KEYS** then `1`/`2`, or the web **API KEYS** panel. The payload combines
them into HTTP Basic auth for uploads. Both halves are required; a single half
is shown as unset. Get a WDGoWars key from <https://wdgwars.pl/profile/> and
paste the 64-character hex key.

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
- `airodump.log` — raw scanner and adapter-test output
- `state.json` — last adapter / scan state
- `config.json` — API keys

Nothing is uploaded automatically. Review the files and use the upload menu.
