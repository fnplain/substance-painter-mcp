"""Draws docs/img/thanks-claude.gif: a little pixel-art orange Claude critter hops, waves and
says thanks, while a paint stroke draws itself under the text.

Fan art drawn here with Pillow, not an official Anthropic asset.
Run: python docs/img/make_thanks.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, S = 380, 150, 3          # output size and supersampling factor (for the text)
FRAMES, MS = 36, 70
PX = 7                         # one art pixel, in output pixels
BG = (251, 245, 236)
ORANGE = (217, 119, 87)
SHADE = (184, 94, 66)
INK = (38, 30, 28)
HEART = (232, 85, 106)
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# the critter: O body, K eyes, A arm (drawn per frame), L legs
BODY = [
    ".OOOOOOOOO.",
    ".OKOOOOOKO.",
    ".OKOOOOOKO.",
    "AOOOOOOOOOA",
    ".OOOOOOOOO.",
    ".OOOOOOOOO.",
    ".L.L...L.L.",
    ".L.L...L.L.",
]

HEART_PX = [
    ".XX.XX.",
    "XXXXXXX",
    "XXXXXXX",
    ".XXXXX.",
    "..XXX..",
    "...X...",
]


def blend(a, b, t):
    return tuple(round(a[k] + (b[k] - a[k]) * t) for k in range(3))


def block(d, x, y, size, fill):
    d.rectangle([x * S, y * S, (x + size) * S - 1, (y + size) * S - 1], fill=fill)


def pixel_heart(d, x, y, size, fill):
    for r, row in enumerate(HEART_PX):
        for c, ch in enumerate(row):
            if ch == "X":
                block(d, x + c * size, y + r * size, size, fill)


def frame(i: int) -> Image.Image:
    p = i / FRAMES
    img = Image.new("RGB", (W * S, H * S), BG)
    d = ImageDraw.Draw(img)

    # pixel hearts rising and fading behind the critter
    for x0, ph in ((20, 0.0), (128, 0.4), (60, 0.72)):
        q = (p + ph) % 1.0
        pixel_heart(d, round(x0 + 4 * math.sin(2 * math.pi * q)), round(120 - 105 * q), 2,
                    blend(HEART, BG, q ** 1.4))

    # two hops per loop
    hop = abs(math.sin(2 * math.pi * p * 2))
    left, top = 34, 52 - round(14 * hop)
    blink = 0.60 < p < 0.68
    wave = (i // 3) % 2          # arms take turns going up

    # shadow on the ground, smaller while in the air
    sw = 34 - round(10 * hop)
    d.ellipse([(left + 38 - sw) * S, 124 * S, (left + 38 + sw) * S, 130 * S],
              fill=blend(SHADE, BG, 0.6))

    for r, row in enumerate(BODY):
        for c, ch in enumerate(row):
            x, y = left + c * PX, top + r * PX
            if ch == "O":
                block(d, x, y, PX, ORANGE)
            elif ch == "K":
                block(d, x, y, PX, ORANGE if blink and r == 1 else INK)
            elif ch == "L":
                block(d, x, y, PX, SHADE if r == len(BODY) - 1 else ORANGE)
            elif ch == "A":
                up = (c == 0) == bool(wave)
                block(d, x, y - (PX if up else 0), PX, ORANGE)

    # text, then a paint stroke that draws itself in underneath
    font = ImageFont.truetype(FONT, 24 * S)
    d.text((168 * S, 46 * S), "thank you,", font=font, fill=INK)
    d.text((168 * S, 76 * S), "Claude!", font=font, fill=ORANGE)
    grow = min(1.0, p / 0.5)
    pts = [(x * S, (114 + 2.5 * math.sin(x / 9)) * S)
           for x in range(170, int(170 + 170 * grow) + 1, 2)]
    if len(pts) > 1:
        d.line(pts, fill=HEART, width=5 * S, joint="curve")
    if grow >= 1.0:
        pixel_heart(d, 344, 108, 2, HEART)

    return img.resize((W, H), Image.LANCZOS)


def main() -> None:
    frames = [frame(i) for i in range(FRAMES)]
    pal = [f.quantize(colors=64, method=Image.MEDIANCUT, dither=Image.Dither.NONE) for f in frames]
    out = Path(__file__).with_name("thanks-claude.gif")
    pal[0].save(out, save_all=True, append_images=pal[1:], duration=MS, loop=0,
                optimize=True, disposal=1)
    print(out, out.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
