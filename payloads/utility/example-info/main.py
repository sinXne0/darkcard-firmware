"""Reference DarkCard payload.

Every payload defines TITLE and run(api). The api object exposes screen(),
message(), read_key() and log(); no direct framebuffer or evdev access needed.
"""
from __future__ import annotations

import platform

TITLE = "Example Info"


def run(api) -> None:
    lines = [
        "DARKCARD PAYLOAD",
        f"python : {platform.python_version()}",
        f"system : {platform.system()} {platform.machine()}",
        "Press ESC to return",
    ]
    while True:
        api.screen(TITLE, lines, "OK/ESC RETURN")
        if api.read_key(0.15) in ("ok", "esc", "bs"):
            return
