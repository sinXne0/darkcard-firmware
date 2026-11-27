# Contributing payloads

Payloads are small Python modules contributed through GitHub pull requests to
`sinXne0/darkcard-firmware`. They are published to devices by the same OTA
system that ships firmware fixes.

## Add a payload

Create a directory under `payloads/`:

```text
payloads/my-payload/
├── payload.json
└── main.py
```

`payload.json`:

```json
{
  "id": "my-payload",
  "name": "My Payload",
  "version": "1.0.0",
  "author": "your-handle",
  "description": "One-line description",
  "entry": "main.py"
}
```

- `id` must match the directory name.
- `version` must be `MAJOR.MINOR.PATCH`.
- Bump the version in every PR that changes a payload.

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

Forbidden in payloads: `eval`, `exec`, `__import__`, `compile`, and imports of
`subprocess`, `pty` or `ctypes`. These are enforced by CI so PRs stay reviewable.

## What happens after merge

1. `.github/workflows/validate.yml` checks the PR: keyboard/OTA tests, payload
   schema and AST safety, and a test package build.
2. On merge to `main`, `.github/workflows/release.yml`:
   - regenerates `payloads/index.json` with raw URLs and SHA-256 checksums,
   - bumps the firmware patch version,
   - builds and checksums the new `.deb`,
   - commits the generated manifest/index,
   - publishes a GitHub release asset.
3. Devices see the new firmware and payloads in **Settings → OTA UPDATE** and
   **Settings → PAYLOADS**, verify checksums, and install them.

You do not create a release yourself. Merging the PR is enough.
