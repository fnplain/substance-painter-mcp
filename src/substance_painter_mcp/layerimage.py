"""Images of one layer (bridge op export.layer): mask statistics, and a layer's own colour and
alpha recovered from its renders over black and over white.

Matting must happen in linear space. Painter blends linear values, and a colour channel is
written sRGB-encoded; matting the encoded values under-estimates coverage (a 50 % layer of
black over white encodes to 0.735, which reads as 26 % coverage). ``matte`` decodes first.

numpy and Pillow come with the "surface" extra; without them the tool returns the files and
says the statistics need them.
"""
from __future__ import annotations

import os
from typing import Any

import numpy as np

#: a texel is inside a UV island when its alpha is above this (transparent padding)
ISLAND = 0.5


def srgb_to_linear(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float64)
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)


def linear_to_srgb(v: np.ndarray) -> np.ndarray:
    v = np.clip(np.asarray(v, dtype=np.float64), 0.0, 1.0)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * v ** (1 / 2.4) - 0.055)


def matte(on_black: np.ndarray, on_white: np.ndarray, srgb: bool) -> tuple[np.ndarray, np.ndarray]:
    """A layer's alpha and straight (unpremultiplied) colour from its renders over black and
    over white, values in 0..1, shape (H, W) or (H, W, C).

    Over black a layer gives a*c, over white a*c + (1 - a), so a = 1 - (white - black) and
    c = black / a, all in linear values: ``srgb`` decodes the inputs first and encodes the
    colour again. Several components are averaged for alpha. Returns (alpha (H, W), colour
    shaped like the input; 0 where alpha is 0)."""
    b = np.asarray(on_black, dtype=np.float64)
    w = np.asarray(on_white, dtype=np.float64)
    if b.shape != w.shape:
        raise ValueError(f"the two renders differ in size: {b.shape} and {w.shape}")
    if srgb:
        b, w = srgb_to_linear(b), srgb_to_linear(w)
    diff = w - b
    alpha = np.clip(1.0 - (diff.mean(axis=-1) if diff.ndim == 3 else diff), 0.0, 1.0)
    a = alpha[..., None] if b.ndim == 3 else alpha
    colour = np.where(a > 1e-4, np.clip(b / np.maximum(a, 1e-4), 0.0, 1.0), 0.0)
    if srgb:
        colour = linear_to_srgb(colour)
    return alpha, colour


def mask_stats(value: np.ndarray, islands: np.ndarray | None = None) -> dict[str, Any]:
    """Coverage of a mask over the UV islands (``islands``: boolean, None = every texel):
    mean value, share of texels above 0.5, min, max."""
    v = np.asarray(value, dtype=np.float64)
    inside = v[islands] if islands is not None and islands.any() else v.ravel()
    if inside.size == 0:
        return {"texels": 0}
    return {"coverage": round(float(inside.mean()), 4),
            "painted_fraction": round(float((inside > 0.5).mean()), 4),
            "min": round(float(inside.min()), 4), "max": round(float(inside.max()), 4),
            "texels": int(inside.size)}


def read_grey(path: str) -> tuple[np.ndarray, np.ndarray | None]:
    """(grey values in 0..1, alpha in 0..1 or None) of an image file Pillow can open. 16-bit
    grey keeps its precision; 16-bit grey + alpha comes through Pillow at 8 bit."""
    from PIL import Image

    with Image.open(path) as im:
        im.load()
        if im.mode in ("I;16", "I;16B", "I;16L", "I"):
            arr = np.asarray(im, dtype=np.float64)
            return np.clip(arr / 65535.0, 0, 1), None
        if im.mode == "F":
            return np.asarray(im, dtype=np.float64), None
        alpha = (np.asarray(im.getchannel("A"), dtype=np.float64) / 255.0
                 if "A" in im.getbands() else None)
        return np.asarray(im.convert("L"), dtype=np.float64) / 255.0, alpha


def read_colour(path: str) -> tuple[np.ndarray, np.ndarray | None]:
    """(RGB or grey values in 0..1, alpha or None) of an 8-bit render."""
    from PIL import Image

    with Image.open(path) as im:
        im.load()
        bands = im.getbands()
        alpha = (np.asarray(im.getchannel("A"), dtype=np.float64) / 255.0
                 if "A" in bands else None)
        if set(bands) <= {"L", "A"}:
            return np.asarray(im.convert("L"), dtype=np.float64) / 255.0, alpha
        return np.asarray(im.convert("RGB"), dtype=np.float64) / 255.0, alpha


def mask_report(files: list[str]) -> dict[str, Any]:
    """Statistics of a mask written by export.layer (one file per UV tile, merged)."""
    values, islands = [], []
    for p in files:
        v, a = read_grey(p)
        values.append(v.ravel())
        islands.append((a > ISLAND).ravel() if a is not None else np.ones(v.size, bool))
    out = mask_stats(np.concatenate(values), np.concatenate(islands))
    if not any(i.size and not i.all() for i in islands):
        out["note"] = "no UV-island alpha in the file: statistics cover every texel"
    return out


def content_report(channels: list[dict[str, Any]], out_dir: str, stem: str) -> dict[str, Any]:
    """Matte each channel's black / white renders (export.layer part="content") into PNGs with
    straight alpha in ``out_dir``: RGBA for colour channels, grey + alpha otherwise.
    Returns {"files": [...], "channels": {name: stats}}."""
    from PIL import Image

    os.makedirs(out_dir, exist_ok=True)
    files, stats = [], {}
    for c in channels:
        blacks, whites = sorted(c.get("black") or []), sorted(c.get("white") or [])
        if not blacks or len(blacks) != len(whites):
            stats[c["channel"]] = {"error": "the renders over black and white are missing"}
            continue
        alphas, isles = [], []
        for pb, pw in zip(blacks, whites, strict=True):
            b, ab = read_colour(pb)
            w, _ = read_colour(pw)
            alpha, colour = matte(b, w, c.get("encoding") == "srgb")
            inside = ab > ISLAND if ab is not None else np.ones(alpha.shape, bool)
            alpha = np.where(inside, alpha, 0.0)
            a8 = np.round(alpha * 255).astype(np.uint8)
            c8 = np.round(np.clip(colour, 0, 1) * 255).astype(np.uint8)
            if c8.ndim == 3:
                img = Image.fromarray(np.dstack([c8, a8]), "RGBA")
            else:
                img = Image.fromarray(np.dstack([c8, a8]), "LA")
            name = os.path.basename(pb).replace("_on_black", "")
            name = os.path.splitext(name)[0] + ".png"
            path = os.path.join(out_dir, name)
            img.save(path)
            files.append(path)
            alphas.append(alpha[inside])
            isles.append(inside)
        a = np.concatenate(alphas) if alphas else np.zeros(0)
        stats[c["channel"]] = ({"coverage": round(float(a.mean()), 4),
                                "covered_fraction": round(float((a > 0.5).mean()), 4),
                                "alpha_min": round(float(a.min()), 4),
                                "alpha_max": round(float(a.max()), 4)} if a.size else {"texels": 0})
    return {"files": files, "channels": stats}
