#!/usr/bin/env python3
"""Generate the Mono-flow home-screen and favicon PNGs.

One deterministic source for the PWA icons. Run from the repository root:

    python3 mobile/make_icons.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
S = 1024
BG_TOP = (11, 15, 20)
BG_BOTTOM = (16, 26, 34)
GREEN = (126, 231, 135)
TEAL = (88, 214, 199)
MUTED = (106, 168, 159)
TRACK = (79, 143, 134)


def gradient() -> Image.Image:
    image = Image.new("RGB", (1, S))
    for y in range(S):
        t = y / (S - 1)
        image.putpixel(
            (0, y),
            tuple(round(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3)),
        )
    return image.resize((S, S))


def glow() -> Image.Image:
    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.ellipse((110, 90, 760, 740), fill=(88, 214, 199, 42))
    return layer.filter(ImageFilter.GaussianBlur(120))


def bar(draw: ImageDraw.ImageDraw, x: int, y: int, w: int, color: tuple[int, int, int]) -> None:
    h = 74
    draw.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=color)


def main() -> None:
    image = gradient().convert("RGBA")
    image.alpha_composite(glow())
    draw = ImageDraw.Draw(image)

    # Three flow lines, the first one carrying the accent.
    bar(draw, 174, 300, 590, GREEN)
    bar(draw, 174, 475, 420, TEAL)
    bar(draw, 174, 650, 500, MUTED)

    # End nodes make the flow read at 32 px too.
    draw.ellipse((780, 300, 854, 374), fill=GREEN)
    draw.ellipse((610, 475, 684, 549), fill=TEAL)
    draw.ellipse((690, 650, 764, 724), fill=TRACK)

    for size in (512, 192, 180, 32):
        out = image.resize((size, size), Image.Resampling.LANCZOS)
        out.save(HERE / f"icon-{size}.png", optimize=True)
    print("wrote", ", ".join(f"icon-{s}.png" for s in (512, 192, 180, 32)))


if __name__ == "__main__":
    main()
