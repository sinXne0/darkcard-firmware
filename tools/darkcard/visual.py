#!/usr/bin/env python3
"""Shared DarkCard visual primitives for the native 320x170 screen.

Everything here composes ordinary Pillow frames, so a frame drawn with these
helpers works unchanged on the LCD and on the virtual web screen. Icons come
from shipped PNG assets; no glyph is generated at runtime.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

from ui import (
    BAR, CYAN, DIM, GREEN, H, PANEL, PANEL_HI, SELECT, W, WHITE,
    base_frame, font,
)

ICON_DIR = Path(__file__).resolve().parent / "icons"
_RESAMPLE = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
_MASKS: dict[tuple[str, int], object] = {}


def icon_mask(name: str, size: int):
    """Return a cached 1-bit alpha mask from a shipped PNG icon."""
    key = (str(name), int(size))
    if key in _MASKS:
        return _MASKS[key]
    try:
        source = Image.open(ICON_DIR / f"{key[0]}.png").convert("RGBA")
    except (OSError, ValueError):
        return None
    if source.size != (key[1], key[1]):
        source = source.resize((key[1], key[1]), _RESAMPLE)
    mask = source.getchannel("A").point(
        lambda value: 255 if value >= 96 else 0).convert("1")
    _MASKS[key] = mask
    return mask


def draw_icon(d: ImageDraw.ImageDraw, name: str, x: int, y: int, size: int,
              color=GREEN) -> bool:
    """Tint and place a shipped PNG icon; False means the asset is absent."""
    mask = icon_mask(name, size)
    if mask is None:
        return False
    d.bitmap((int(x), int(y)), mask, fill=color)
    return True


def text_width(d: ImageDraw.ImageDraw, text: str, fnt) -> float:
    try:
        return float(d.textlength(text, font=fnt))
    except (AttributeError, TypeError):
        box = d.textbbox((0, 0), text, font=fnt)
        return float(box[2] - box[0])


def fit(d: ImageDraw.ImageDraw, text: str, width: int, fnt) -> str:
    value = str(text)
    if text_width(d, value, fnt) <= width:
        return value
    while value and text_width(d, value + ".", fnt) > width:
        value = value[:-1]
    return (value + ".") if value else ""


def frame_accent(d: ImageDraw.ImageDraw, title: str, accent=GREEN) -> None:
    """Highlight the title width in the top bar without adding visual noise."""
    width = min(W - 12, max(28, int(text_width(d, title, font(9, True))) + 10))
    d.rectangle((0, BAR - 1, width, BAR - 1), fill=accent)
    d.rectangle((width + 2, BAR - 1, W, BAR - 1), fill=DIM)


def status_pill(d: ImageDraw.ImageDraw, text: str, x: int, y: int,
                color=CYAN, size: int = 8) -> int:
    """Draw a small bordered status label and return its width."""
    fnt = font(size)
    value = fit(d, text, 92, fnt)
    width = int(text_width(d, value, fnt)) + 10
    d.rounded_rectangle((x, y, x + width, y + 13), radius=3,
                        fill=PANEL_HI, outline=color)
    d.text((x + 5, y + 2), value, font=fnt, fill=color)
    return width


def card(d: ImageDraw.ImageDraw, box, accent=GREEN, fill=PANEL) -> None:
    """A panel with a slim accent rail on the left edge."""
    x0, y0, x1, y1 = [int(value) for value in box]
    d.rounded_rectangle((x0, y0, x1, y1), radius=3, fill=fill,
                        outline=DIM, width=1)
    d.rectangle((x0, y0 + 2, x0 + 2, y1 - 2), fill=accent)


def meter(d: ImageDraw.ImageDraw, x: int, y: int, width: int, height: int,
          ratio: float, color=GREEN, track=PANEL_HI) -> None:
    d.rounded_rectangle((x, y, x + width, y + height), radius=2, fill=track)
    done = max(0, min(width, int(width * max(0.0, min(1.0, ratio)))))
    if done:
        d.rounded_rectangle((x, y, x + done, y + height), radius=2, fill=color)


def sparkline(d: ImageDraw.ImageDraw, values, x: int, y: int, width: int,
              height: int, color=CYAN) -> None:
    points = list(values)
    if len(points) < 2:
        d.line((x, y + height // 2, x + width, y + height // 2),
               fill=DIM, width=1)
        return
    low, high = min(points), max(points)
    span = max(1, high - low)
    coords = [
        (x + int(index * width / (len(points) - 1)),
         y + height - int((value - low) * height / span))
        for index, value in enumerate(points)
    ]
    d.line(coords, fill=color, width=2)


def scrollbar(d: ImageDraw.ImageDraw, x: int, y0: int, y1: int,
              selected: int, total: int, visible: int, accent=GREEN) -> None:
    """Show position in a long list; no-op when everything already fits."""
    if total <= visible or visible <= 0:
        return
    span = max(1, y1 - y0)
    thumb = max(8, span * visible // total)
    pos = int((span - thumb) * min(1.0, max(0.0, selected / max(1, total - 1))))
    d.rounded_rectangle((x, y0, x + 3, y1), radius=1, fill=PANEL_HI)
    d.rounded_rectangle((x, y0 + pos, x + 3, y0 + pos + thumb),
                        radius=1, fill=accent)


def list_rows(d: ImageDraw.ImageDraw, items, selected: int,
              start: int = BAR + 6, end: int = H - 6, size: int = 8,
              icon: str | None = None, accent=GREEN,
              visible: int | None = None) -> tuple[int, int]:
    """Draw a scrollable card list and return ``(first_visible, count)``."""
    step = size + 4
    rows = max(1, (int(end) - int(start)) // step)
    if visible is not None:
        rows = min(rows, max(1, int(visible)))
    total = max(1, len(items))
    count = min(rows, total)
    base = max(0, min(int(selected) - count + 1, total - count))
    icon_size = min(14, size + 4)

    for offset in range(count):
        index = base + offset
        y = int(start) + offset * step
        active = index == int(selected)
        card(d, (3, y, W - 9, y + size + 3),
             accent=accent if active else DIM,
             fill=SELECT if active else PANEL)
        tx = 6
        if icon:
            draw_icon(d, icon, 6, y + max(0, (size + 3 - icon_size) // 2),
                      icon_size, accent if active else DIM)
            tx = 6 + icon_size + 4
        label = fit(d, items[index], W - tx - 12,
                    font(size, bold=active))
        d.text((tx, y + 1), label, font=font(size, bold=active),
               fill=accent if active else WHITE)

    scrollbar(d, W - 5, int(start), int(start) + count * step - 3,
              int(selected), total, count, accent)
    return base, count


def grid_cards(d: ImageDraw.ImageDraw, items, selected: int,
               start: int = BAR + 8, size: int = 8,
               icon: str | None = None, accent=GREEN) -> tuple[int, int]:
    """Draw a 2x2 grid of icon cards and return ``(page, shown_count)``."""
    page = max(0, int(selected) // 4)
    shown = list(enumerate(items))[page * 4:page * 4 + 4]
    icon_size = min(20, size + 10)
    for offset, (index, label) in enumerate(shown):
        col, row = offset % 2, offset // 2
        x = 4 + col * 158
        y = int(start) + row * 38
        active = index == int(selected)
        card(d, (x, y, x + 152, y + 34),
             accent=accent if active else DIM,
             fill=SELECT if active else PANEL)
        tx = x + 6
        if icon:
            draw_icon(d, icon, tx, y + 7, icon_size,
                      accent if active else DIM)
            tx += icon_size + 5
        text = fit(d, label, x + 146 - tx, font(size, bold=active))
        d.text((tx, y + 8), text, font=font(size, bold=active),
               fill=accent if active else WHITE)
        if active:
            d.rounded_rectangle((x + 132, y + 2, x + 149, y + 12), radius=2,
                                fill=accent)
            d.text((x + 135, y + 3), "OK", font=font(7, bold=True),
                   fill=(10, 11, 10))
    pages = max(1, (len(items) + 3) // 4)
    dots_y = int(start) + 79
    dot_x = W // 2 - (pages * 8) // 2
    for number in range(pages):
        x = dot_x + number * 8
        if number == page:
            d.rounded_rectangle((x, dots_y, x + 6, dots_y + 3),
                                radius=1, fill=accent)
        else:
            d.ellipse((x + 1, dots_y, x + 4, dots_y + 3), fill=DIM)
    return page, len(shown)


def menu_frame(title: str, items, selected: int, visible: int = 7,
               icon: str | None = None, accent=GREEN):
    """Base chrome plus a scrollable icon list for launcher menus."""
    img, d = base_frame(title, "SELECT")
    frame_accent(d, title, accent)
    start = BAR + 8
    end = min(H - 18, start + max(1, visible) * 13)
    list_rows(d, items, selected, start=start, end=end, size=9,
              icon=icon, accent=accent)
    return img, d
