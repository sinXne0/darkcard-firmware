#!/usr/bin/env python3
"""Generate DarkCard's LCD boot splash as a 170x320 RGB565 BITMAPV4HEADER BMP.

When assets/boot.gif is present, its first frame becomes the static fallback
splash. The animated GIF itself is played by darkcard-boot.service at boot.
The Cardputer Zero's ST7789 framebuffer is 170x320 in its native orientation
(even though the user sees 320x170), so the 320x170 frame is transposed here.
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence

W, H = 170, 320
BOOT_GIF = Path(__file__).with_name("boot.gif")

MONO_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    path = MONO_BOLD if bold else MONO
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def centered(draw: ImageDraw.ImageDraw, y: int, text: str, fnt, fill) -> None:
    box = draw.textbbox((0, 0), text, font=fnt)
    draw.text(((W - (box[2] - box[0])) // 2, y), text, font=fnt, fill=fill)


def render() -> Image.Image:
    img = Image.new("RGB", (W, H), (0, 0, 0))
    d = ImageDraw.Draw(img)

    # Subtle vertical gradient: near-black to a very dark blue-green.
    for y in range(H):
        t = y / (H - 1)
        d.line((0, y, W, y), fill=(int(2 + 6 * t), int(6 + 14 * t), int(10 + 18 * t)))

    # Scanlines.
    for y in range(0, H, 3):
        d.line((0, y, W, y), fill=(0, 8, 6))

    green = (57, 255, 20)
    dim_green = (18, 96, 26)
    cyan = (70, 220, 210)
    white = (210, 230, 220)

    # Sparse "matrix" rain in the background.
    for x in range(6, W, 12):
        for y in range(28, 190, 14):
            if (x * 7 + y) % 5 == 0:
                d.text((x, y), "0" if (x + y) % 2 else "1", font=font(8), fill=dim_green)

    # Header bar.
    d.rectangle((0, 0, W - 1, 3), fill=green)
    centered(d, 12, "DARKCARD", font(24, bold=True), green)
    centered(d, 40, "KALI // CARDPUTER ZERO", font(8), cyan)
    d.line((12, 56, W - 12, 56), fill=dim_green)

    # Terminal-style boot log.
    lines = [
        "> initialising cm0 ...",
        "> loading darkcard ui",
        "> mount /dev/mmcblk0p2   [ok]",
        "> keyboard  tca8418      [ok]",
        "> panel     st7789v3     [ok]",
        "> store     cardputer.cc [ok]",
        "> auth      required     [ok]",
    ]
    y = 70
    for line in lines:
        d.text((12, y), line, font=font(8), fill=green if "[ok]" in line else white)
        y += 15

    # A little lock glyph / framed badge.
    d.rectangle((46, 190, W - 46, 236), outline=dim_green)
    centered(d, 199, "SECURE BOOT", font(11, bold=True), cyan)
    centered(d, 216, "AUTHORIZED USE ONLY", font(7), green)

    # Progress bar.
    d.rectangle((16, 262, W - 16, 271), outline=dim_green)
    d.rectangle((18, 264, W - 18, 269), fill=green)
    centered(d, 278, "READY", font(9, bold=True), green)
    centered(d, 300, "DARKCARD v1.0.0", font(8), dim_green)

    return img


def render_from_gif(path: Path) -> Image.Image:
    """Use the first boot-GIF frame as the static fallback splash."""
    with Image.open(path) as gif:
        frame = next(ImageSequence.Iterator(gif)).convert("RGBA")
    canvas = Image.new("RGBA", frame.size, (0, 0, 0, 255))
    canvas.alpha_composite(frame)
    image = canvas.convert("RGB")
    transpose = getattr(Image, "Transpose", Image).TRANSPOSE
    image = image.transpose(transpose)
    if image.size != (W, H):
        image = image.resize((W, H), Image.Resampling.LANCZOS)
    return image


def rgb565(pixel: tuple[int, int, int]) -> bytes:
    r, g, b = pixel
    value = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    return struct.pack("<H", value)


def write_bmp(img: Image.Image, path: Path) -> None:
    """Write BITMAPV4HEADER / BI_BITFIELDS 16bpp BMP (matches M5's splash)."""
    pixels = img.load()
    rows = []
    for y in range(H - 1, -1, -1):  # BMP rows are bottom-up
        row = bytearray()
        for x in range(W):
            row += rgb565(pixels[x, y])
        rows.append(bytes(row))
    body = b"".join(rows)

    header = bytearray()
    header += struct.pack("<2sIHHI", b"BM", 14 + 124 + len(body), 0, 0, 14 + 124)
    header += struct.pack(
        "<IiiHHIIiiII",
        124, W, H, 1, 16, 3, len(body), 2835, 2835, 0, 0,
    )
    header += struct.pack("<I", 0xF800)  # R mask
    header += struct.pack("<I", 0x07E0)  # G mask
    header += struct.pack("<I", 0x001F)  # B mask
    header += struct.pack("<I", 0x0000)  # A mask
    header += b"BGRs"
    header += bytes(48)  # endpoints + gamma, unused by fb_load
    header += bytes(16)  # intent, profile data/size, reserved

    assert len(header) == 138, len(header)
    path.write_bytes(bytes(header) + body)


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "assets/splash.bmp")
    out.parent.mkdir(parents=True, exist_ok=True)
    if BOOT_GIF.is_file():
        image = render_from_gif(BOOT_GIF)
        source = BOOT_GIF.name
    else:
        image = render()
        source = "generated art"
    write_bmp(image, out)
    print(f"wrote {out} from {source} ({out.stat().st_size} bytes, {W}x{H} RGB565)")


if __name__ == "__main__":
    main()
