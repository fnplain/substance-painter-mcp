"""Draws docs/img/thanks-claude.gif: a little paint blob that paints a heart and says thanks.

Original art, drawn with Pillow. Run: python docs/img/make_thanks.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, S = 380, 150, 3          # output size and supersampling factor
FRAMES, MS = 36, 70
BG = (251, 245, 236)
BLOB = (224, 122, 95)
BLOB_DARK = (190, 96, 72)
INK = (61, 52, 48)
CHEEK = (246, 166, 150)
HEART = (232, 85, 106)
HANDLE = (139, 94, 60)
BRISTLE = (245, 222, 179)
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def heart(d: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill) -> None:
    pts = []
    for i in range(64):
        t = 2 * math.pi * i / 64
        x = 16 * math.sin(t) ** 3
        y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
        pts.append((cx + x * r / 16, cy - y * r / 16))
    d.polygon(pts, fill=fill)


def blend(a, b, t):
    return tuple(round(a[k] + (b[k] - a[k]) * t) for k in range(3))


def frame(i: int) -> Image.Image:
    p = i / FRAMES
    img = Image.new("RGB", (W * S, H * S), BG)
    d = ImageDraw.Draw(img)

    def s(v):
        return v * S

    # floating hearts behind everything, fading as they rise
    for k, (x0, ph) in enumerate(((42, 0.0), (112, 0.45), (78, 0.7))):
        q = (p + ph) % 1.0
        y = 128 - 100 * q
        x = x0 + 6 * math.sin(2 * math.pi * (q * 2 + k / 3))
        heart(d, s(x), s(y), s(5 + 2 * (k % 2)), blend(HEART, BG, q ** 1.5))

    # the blob, bobbing
    bob = 4 * math.sin(2 * math.pi * p * 2)
    cx, cy, r = 80, 88 + bob, 38
    d.ellipse([s(cx - 32), s(124), s(cx + 32), s(134)], fill=blend(BLOB_DARK, BG, 0.55))  # shadow
    d.ellipse([s(cx - r), s(cy - r * 0.92), s(cx + r), s(cy + r * 0.92)], fill=BLOB)
    d.ellipse([s(cx - r * 0.55), s(cy - r * 0.8), s(cx - r * 0.15), s(cy - r * 0.55)],
              fill=blend(BLOB, (255, 255, 255), 0.35))          # shine

    # eyes: closed happy arcs for a blink, round otherwise
    blink = 0.62 < p < 0.70
    for ex in (cx - 12, cx + 12):
        if blink:
            d.arc([s(ex - 5), s(cy - 8), s(ex + 5), s(cy + 2)], 200, 340, fill=INK, width=s(2))
        else:
            d.ellipse([s(ex - 4), s(cy - 9), s(ex + 4), s(cy + 1)], fill=INK)
            d.ellipse([s(ex - 1), s(cy - 7), s(ex + 2), s(cy - 4)], fill=(255, 255, 255))
        ox = ex + (5 if ex > cx else -5)                                 # rosy cheeks
        d.ellipse([s(ox - 5), s(cy + 3), s(ox + 5), s(cy + 9)], fill=CHEEK)
    d.arc([s(cx - 6), s(cy - 1), s(cx + 6), s(cy + 9)], 20, 160, fill=INK, width=s(2))

    # arm holding a brush, waving
    ang = math.radians(-35 + 25 * math.sin(2 * math.pi * p * 2))
    ax, ay = cx + r * 0.85, cy - 4
    hx, hy = ax + 18 * math.cos(ang), ay + 18 * math.sin(ang)
    d.line([s(ax), s(ay), s(hx), s(hy)], fill=BLOB_DARK, width=s(7))
    d.ellipse([s(hx - 5), s(hy - 5), s(hx + 5), s(hy + 5)], fill=BLOB)
    bx, by = hx + 22 * math.cos(ang - 0.9), hy + 22 * math.sin(ang - 0.9)
    d.line([s(hx), s(hy), s(bx), s(by)], fill=HANDLE, width=s(4))
    tx, ty = bx + 8 * math.cos(ang - 0.9), by + 8 * math.sin(ang - 0.9)
    d.line([s(bx), s(by), s(tx), s(ty)], fill=BRISTLE, width=s(6))
    d.ellipse([s(tx - 3), s(ty - 3), s(tx + 3), s(ty + 3)], fill=HEART)

    # text, then a brush stroke that paints itself in underneath
    font = ImageFont.truetype(FONT, s(24))
    d.text((s(168), s(48)), "thank you,", font=font, fill=INK)
    d.text((s(168), s(78)), "Claude!", font=font, fill=HEART)
    grow = min(1.0, p / 0.5)
    x_end = 170 + 170 * grow
    pts = [(s(x), s(116 + 2.5 * math.sin(x / 9))) for x in range(170, int(x_end) + 1, 2)]
    if len(pts) > 1:
        d.line(pts, fill=HEART, width=s(5), joint="curve")
        d.ellipse([pts[-1][0] - s(2.5), pts[-1][1] - s(2.5), pts[-1][0] + s(2.5),
                   pts[-1][1] + s(2.5)], fill=HEART)
    if grow >= 1.0:
        pop = min(1.0, (p - 0.5) / 0.12)
        heart(d, s(354), s(117), s(7 * (1 + 0.25 * math.sin(math.pi * pop))), HEART)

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
