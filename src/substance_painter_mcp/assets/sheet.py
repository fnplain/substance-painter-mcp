"""A numbered contact sheet of candidate thumbnails, so the model can look before it picks."""
from __future__ import annotations

import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import net

TILE = 192
COLS = 4


def _thumb(url: str) -> bytes | None:
    key = hashlib.sha1(url.encode()).hexdigest()[:20]
    path = net.cache_dir() / "_thumbs" / f"{key}.img"
    if path.is_file():
        return path.read_bytes()
    try:
        data = net.get_bytes(url, timeout=15, max_bytes=4 * 1024 * 1024)
    except net.NetError:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def contact_sheet(cands: list[dict[str, Any]]) -> bytes | None:
    """JPEG bytes: one tile per candidate with its number and id; None without Pillow or
    without any thumbnail."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    urls = [c.get("thumbnail") for c in cands]
    with ThreadPoolExecutor(max_workers=8) as pool:
        blobs = list(pool.map(lambda u: _thumb(u) if u else None, urls))
    if not any(blobs):
        return None
    rows = (len(cands) + COLS - 1) // COLS
    label_h = 30
    sheet = Image.new("RGB", (COLS * TILE, rows * (TILE + label_h)), (32, 32, 32))
    draw = ImageDraw.Draw(sheet)
    for i, (c, blob) in enumerate(zip(cands, blobs, strict=True)):
        x, y = (i % COLS) * TILE, (i // COLS) * (TILE + label_h)
        if blob:
            try:
                im = Image.open(io.BytesIO(blob)).convert("RGB")
                im.thumbnail((TILE, TILE))
                sheet.paste(im, (x + (TILE - im.width) // 2, y + (TILE - im.height) // 2))
            except Exception:  # noqa: BLE001 - a broken thumbnail leaves a blank tile
                draw.text((x + 8, y + TILE // 2), "no preview", fill=(160, 160, 160))
        else:
            draw.text((x + 8, y + TILE // 2), "no preview", fill=(160, 160, 160))
        label = f"{i + 1}. {c.get('id', '')}"
        draw.text((x + 4, y + TILE + 3), label[:30], fill=(235, 235, 235))
        draw.text((x + 4, y + TILE + 15), str(c.get("name", ""))[:30], fill=(170, 170, 170))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=85)
    return buf.getvalue()
