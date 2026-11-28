#!/usr/bin/env python3
"""Play the DarkCard boot GIF on the Cardputer Zero LCD.

This runs from sysinit.target before the launcher. It writes RGB565 frames
straight to the ST7789 framebuffer, so the animation is visible as soon as the
panel is ready. The launcher creates /tmp/.darkcard-ui-starting just before it
takes over; this process finishes its current loop and exits at that point.
"""

from __future__ import annotations

import os
import struct
import sys
import time
from pathlib import Path

from PIL import Image, ImageSequence

try:
    import numpy as np
except ImportError:  # pragma: no cover - package depends on python3-numpy
    np = None

W, H = 320, 170
GIF = Path("/usr/share/APPLaunch/share/darkcard/boot.gif")
READY_FLAG = Path("/tmp/.darkcard-ui-starting")
FB_WAIT_SECONDS = 3.0
MAX_SECONDS = 8.0
# A single long GIF frame must never make the splash appear frozen while the
# launcher is already starting. Check the handoff flag several times per frame.
MAX_FRAME_SECONDS = 0.12
FLAG_POLL_SECONDS = 0.05


def rgb565(pixel: tuple[int, int, int]) -> bytes:
    r, g, b = pixel
    return struct.pack("<H", ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3))


def frame_to_rgb565(image: Image.Image) -> bytes:
    if np is not None:
        pixels = np.asarray(image, dtype=np.uint8)
        value = (((pixels[:, :, 0].astype(np.uint16) & 0xF8) << 8)
                 | ((pixels[:, :, 1].astype(np.uint16) & 0xFC) << 3)
                 | (pixels[:, :, 2].astype(np.uint16) >> 3))
        return value.astype("<u2").tobytes()
    pixels = image.load()
    raw = bytearray()
    for y in range(H):
        for x in range(W):
            raw += rgb565(pixels[x, y])
    return bytes(raw)


def find_framebuffer() -> str | None:
    candidates = (os.environ.get("DARKCARD_FB"), "/dev/fb_lcd", "/dev/fb0")
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    deadline = time.monotonic() + FB_WAIT_SECONDS
    while time.monotonic() < deadline:
        for candidate in ("/dev/fb_lcd", "/dev/fb0"):
            if os.path.exists(candidate):
                return candidate
        time.sleep(0.1)
    return None


def load_frames() -> list[tuple[bytes, float]]:
    with Image.open(GIF) as gif:
        frames: list[tuple[bytes, float]] = []
        for frame in ImageSequence.Iterator(gif):
            image = frame.convert("RGB")
            if image.size != (W, H):
                image = image.resize((W, H), Image.Resampling.LANCZOS)
            raw = frame_to_rgb565(image)
            duration = float(frame.info.get("duration", 100)) / 1000.0
            frames.append((raw, max(0.01, min(duration, MAX_FRAME_SECONDS))))
    if not frames:
        raise ValueError("boot GIF has no frames")
    return frames


def write_frame(fd: int, raw: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(raw)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short framebuffer write")
        view = view[written:]


def main() -> int:
    try:
        frames = load_frames()
    except Exception as exc:
        print(f"darkcard-boot: cannot read {GIF}: {exc}", file=sys.stderr)
        return 0  # never block boot on a missing cosmetic asset

    fb_path = find_framebuffer()
    if fb_path is None:
        print("darkcard-boot: no LCD framebuffer found", file=sys.stderr)
        return 0

    try:
        fd = os.open(fb_path, os.O_RDWR)
    except OSError as exc:
        print(f"darkcard-boot: {fb_path}: {exc}", file=sys.stderr)
        return 0

    deadline = time.monotonic() + MAX_SECONDS
    played = False
    try:
        # Always paint at least one frame: the launcher may create its ready
        # flag while we are still decoding the GIF.
        while (not played) or (not READY_FLAG.exists()
                               and time.monotonic() < deadline):
            for raw, duration in frames:
                if played and READY_FLAG.exists():
                    break
                started = time.monotonic()
                write_frame(fd, raw)
                remaining = duration - (time.monotonic() - started)
                # Poll the launcher handoff while waiting so the splash exits
                # within FLAG_POLL_SECONDS instead of sleeping a whole frame.
                while remaining > 0 and not READY_FLAG.exists():
                    pause = min(FLAG_POLL_SECONDS, remaining)
                    time.sleep(pause)
                    remaining -= pause
            played = True
    except OSError as exc:
        print(f"darkcard-boot: {fb_path}: {exc}", file=sys.stderr)
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
