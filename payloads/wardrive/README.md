# Wardrive payload

GPS-tagged 802.11 wardriving for the M5Stack Cardputer Zero.

## What it does

- Puts a selected Wi‑Fi adapter (the Alfa AWUS036ACS will normally be `wlan1`)
  into monitor mode with `iw`.
- Runs `airodump-ng` across the 2.4/5/6 GHz bands to collect as many BSSIDs as
  possible.
- Reads position from the LoRa+GNSS cap on `/dev/ttyS0` through `gpsd` using
  `gpspipe`, then writes standard **WiGLE WiFi 1.6 CSV** with each BSSID,
  channel, frequency, RSSI, timestamp, lat/lon, altitude and accuracy.
- Uploads those CSVs to **WiGLE** (`/api/v2/file/upload`) and/or **WDGoWars**
  (`/api/upload-csv`). Successful uploads are marked with a sibling
  `.uploaded` file so nothing is sent twice.

## Controls

`F/X/Z/C` or `J/K/H/L` move, `OK` runs the highlighted action, number keys
`1`–`7` jump to an action, `Esc` exits (and stops an active scan).

Menu:

1. Start / stop scan
2. Select adapter
3. GPS status
4. Upload latest CSV to WiGLE
5. Upload latest CSV to WDGoWars
6. Upload all pending CSVs to both
7. API keys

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
- `airodump.log` — raw scanner output
- `state.json` — last adapter / scan state
- `config.json` — API keys

Nothing is uploaded automatically. Review the files and use the upload menu.
