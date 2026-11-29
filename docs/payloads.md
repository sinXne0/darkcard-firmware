# Contributing payloads

Payloads are small Python modules contributed through GitHub pull requests to
`sinXne0/darkcard-firmware`. They are published to devices by the same OTA
system that ships firmware fixes.

## Add a payload

Create a directory inside one of the category folders under `payloads/`:

```text
payloads/<category>/my-payload/
├── payload.json
└── main.py
```

The categories are `recon`, `wireless`, `ethernet`, `bluetooth`, `utility` and
`terminal`. Put the payload in the folder that matches its `category` field.

`payload.json`:

```json
{
  "id": "my-payload",
  "name": "My Payload",
  "version": "1.0.0",
  "author": "your-handle",
  "description": "One-line description",
  "category": "recon",
  "entry": "main.py"
}
```

- `id` must match the payload directory name.
- `category` must be one of the folders above.
- `version` must be `MAJOR.MINOR.PATCH`.
- Bump the version in every PR that changes a payload.

The generated index records both `category` and the source `path`, but devices
still install payloads flat as `~/.local/share/darkcard/payloads/<id>/`. Moving
a payload between category folders therefore does not change its installed id
or break checksums.

`main.py` must define `TITLE` and `run(api)`:

```python
TITLE = "My Payload"

def run(api):
    while True:
        api.screen(TITLE, ["hello from a payload"], "OK/ESC RETURN")
        if api.read_key(0.15) in ("ok", "esc", "bs"):
            return
```

The `api` object provides:

- `api.screen(title, lines, footer)` — draw a 320x170 text screen
- `api.message(lines, seconds)` — show a temporary message
- `api.read_key(timeout)` — read the internal keypad
- `api.log(text)` — append to `/home/kali/darkcard-ui.log`
- `api.terminal()` — hand the LCD/keyboard to a real Kali bash shell

## Run payloads on the device

Open **PAYLOADS** from the main menu. The `>` marker shows the selected row;
`F`/`X` move the selection. `Tab` cycles through ALL, RECON, WIFI, ETH, BT,
TOOLS and SHELL; `G` steps back. Press `OK`, `R`, or the row's number key to run
that payload directly — if it is missing or outdated, the launcher installs it
first over Wi‑Fi and verifies its SHA‑256 checksum. `U` installs/updates the
selected payload without running it. `F` toggles a favourite and `V` shows only
favourites; `/` filters by text. `Esc` returns to the main menu.

If GitHub is unreachable, the launcher falls back to payloads already installed
on the device, so local payloads stay runnable offline.

## Bundled payload: Kali Terminal

`payloads/kali-terminal/` is the first published payload. Its entire `main.py`
is just `api.terminal()`; the shell, PTY, ANSI renderer and keyboard handling
are core reviewed code in `tools/darkcard/terminal.py`, so payloads never need
unsafe imports.

In the terminal:

- type normally; letters/digits/Sym symbols all work
- **Shift** produces uppercase, **Sym** produces the blue symbol layer
- **Fn** + F/X/Z/C (or the navigation cluster) sends arrow keys
- **Ctrl** and **Alt** produce real control/ESC prefixes (`Ctrl+C`, `Alt+X`)
- **Enter**, **Backspace**, **Tab** and **Space** behave as expected
- **Fn+Esc** sends a raw ESC to programs such as `vi`
- plain **Esc** exits the terminal and returns to the payload menu
- **Fn+PgUp/PgDn** scrolls saved output

Bundled payload: **Wardrive** keeps `GPS:...` and adapter status in its footer
so hardware problems are visible before a long capture. Its **TEST ADAPTER**
action briefly forces monitor mode and checks for real beacons from the selected
adapter, then restores the original mode. See `payloads/wardrive/README.md` for
how to read `GPS:RX`, `GPS:SAT<n>`, `GPS:2D/<n>`, `GPS:3D/<n>`, `ALFA:OK` and
`IF:?`.

## Bundled payload: Wifite2

The **WIFITE2** home-screen tile and `payloads/wireless/wifite2/` both open the
reviewed Kali terminal with `sudo wifite` already typed at the prompt. Press
**Enter** to start the audit, or edit the command first (for example
`sudo wifite -i wlan1`). The command is only prefilled, never auto-executed.

The DarkCard deb installs Kali's `wifite` package, which supplies the current
wifite2 script and pulls its declared dependencies: `aircrack-ng`, `reaver`,
`tshark`, `ieee-data`, `net-tools` and `python3-chardet`. It also installs the
optional helpers wifite2 actually invokes: `bully`, `cowpatty`, `hashcat`,
`hcxdumptool`, `hcxtools` (`hcxpcapngtool`) and `macchanger`. Run it only
against networks you are authorised to assess.

## Bundled wired extraction payloads

Four separate payloads are published for authorised wired penetration tests.
They are reachable both from **PAYLOADS** and from the `E` **ETHERNET** tile:

| Payload id | What it does |
| --- | --- |
| `eth-ntlm-capture` | Responder LLMNR/NBT-NS/MDNS poisoning for NetNTLM hashes, optional WPAD forced auth |
| `eth-pcap-extract` | Passive capture plus tshark extraction of HTTP/FTP logins, DNS, NTLMSSP and HTTP objects |
| `eth-rogue-dhcp` | Rogue DHCP/DNS and a local portal that records submitted credentials |
| `eth-arp-mitm` | Two-way ARP spoofing, NAT forwarding and relayed-traffic capture |

Each one requires an explicit on-screen confirmation, runs until `Esc`, restores
any interface/forwarding changes it made, and writes captures, logs and a JSON
summary under the active case's `evidence/` directory. When no case is open the
files land in `$DARKCARD_DATA/ethernet/<payload-id>/evidence/`. The portal is a
small stdlib HTTP server in `portal.py` next to its `main.py`; credentials are
only written to the evidence log, never shown on the LCD.

Forbidden in payloads: `eval`, `exec`, `__import__`, `compile`, and imports of
`subprocess`, `pty` or `ctypes`. These are enforced by CI so PRs stay reviewable.

## What happens after merge

1. `.github/workflows/validate.yml` checks the PR: keyboard/OTA tests, payload
   schema, AST safety, a smoke test that imports every payload and runs it with
   a harmless fake API, and a test package build. Payloads that crash, loop
   forever or produce no screen output fail the check before they can be merged.
2. On merge to `main`, `.github/workflows/release.yml`:
   - regenerates `payloads/index.json` with raw URLs and SHA-256 checksums,
   - bumps the firmware patch version,
   - builds and checksums the new `.deb`,
   - commits the generated manifest/index,
   - publishes a GitHub release asset.
3. Devices pull firmware from the main-menu **Update** tile and see payloads on
   the **Payloads** tile; both verify checksums before installing, with no SD
   card step.

You do not create a release yourself. Merging the PR is enough.
