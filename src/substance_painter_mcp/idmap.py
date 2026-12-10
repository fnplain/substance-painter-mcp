"""The distinct colours of a baked ID map, so colour-selection masks can be set up by name
("the canopy frame is #3fa2c4") instead of by eyedropper.

Anti-aliased borders between ID islands blend two colours; those few in-between pixels are
folded into the nearest main colour, so the list holds only real IDs.
"""
from __future__ import annotations

from typing import Any

import numpy as np


def id_colors(img: np.ndarray, min_fraction: float = 0.0005, merge: float = 10.0,
              background: tuple[int, int, int] | None = None) -> list[dict[str, Any]]:
    """Colours covering at least ``min_fraction`` of the used pixels, largest first.

    img: H x W x 3/4 uint8. Pixels with alpha 0, or equal to ``background`` (if given), are
    ignored. ``merge``: colours closer than this (0..255 RGB distance) count as one ID.
    """
    a = np.asarray(img)
    if a.ndim == 2:
        a = np.stack([a] * 3, -1)
    if a.dtype != np.uint8:
        a = np.clip(np.asarray(a, np.float64) * (255.0 if a.max() <= 1.0 else 1.0), 0, 255).astype(np.uint8)
    used = np.ones(a.shape[:2], bool)
    if a.shape[2] == 4:
        used &= a[..., 3] > 0
    rgb = a[..., :3][used].reshape(-1, 3)
    if background is not None:
        rgb = rgb[np.any(rgb != np.asarray(background, np.uint8), axis=1)]
    total = len(rgb)
    if total == 0:
        return []
    key = (rgb[:, 0].astype(np.int64) << 16) | (rgb[:, 1].astype(np.int64) << 8) | rgb[:, 2]
    uniq, counts = np.unique(key, return_counts=True)
    order = np.argsort(-counts)
    uniq, counts = uniq[order], counts[order]
    cols = np.stack([(uniq >> 16) & 255, (uniq >> 8) & 255, uniq & 255], 1).astype(np.float64)
    # main colours: big enough on their own; everything else joins the nearest main colour
    main_idx: list[int] = []
    for i in range(len(uniq)):
        if counts[i] / total < min_fraction:
            break
        if main_idx and np.min(np.linalg.norm(cols[main_idx] - cols[i], axis=1)) < merge:
            continue
        if _is_blend(cols[i], counts[i], cols[main_idx], counts[main_idx], merge):
            continue
        main_idx.append(i)
    if not main_idx:
        main_idx = [0]
    centres = cols[main_idx]
    d = np.linalg.norm(cols[:, None, :] - centres[None, :, :], axis=2)
    nearest = np.argmin(d, axis=1)
    totals = np.bincount(nearest, weights=counts, minlength=len(main_idx))
    out = []
    for j, i in enumerate(main_idx):
        r, g, b = (int(c) for c in cols[i])
        out.append({"color": f"#{r:02x}{g:02x}{b:02x}", "fraction": round(float(totals[j]) / total, 5)})
    out.sort(key=lambda e: -e["fraction"])
    return out


def _is_blend(c: np.ndarray, n: int, mains: np.ndarray, main_counts: np.ndarray, tol: float) -> bool:
    """Does colour c lie on the line between two main colours (an anti-aliased border pixel),
    and is it much rarer than both?"""
    for a in range(len(mains)):
        for b in range(a + 1, len(mains)):
            p, q = mains[a], mains[b]
            d = q - p
            t = float(np.clip(np.dot(c - p, d) / max(float(np.dot(d, d)), 1e-9), 0.0, 1.0))
            if 0.0 < t < 1.0 and np.linalg.norm(p + t * d - c) < tol and n < 0.5 * min(main_counts[a], main_counts[b]):
                return True
    return False


def colors_by_part(img: np.ndarray, colors: list[dict[str, Any]], vflat: np.ndarray, res: int,
                   part_of_texel: np.ndarray, part_names: list[str], top: int = 4) -> None:
    """Add, per colour, the mesh parts it lies on (texel counts), sampling the ID map at the
    nearest pixel of every atlas texel (no blending between IDs)."""
    a = np.asarray(img)[..., :3].astype(np.float64)
    h, w = a.shape[:2]
    y, x = np.divmod(vflat, res)
    px = np.clip(((x + 0.5) / res * w).astype(np.int64), 0, w - 1)
    py = np.clip(((y + 0.5) / res * h).astype(np.int64), 0, h - 1)
    samples = a[py, px]
    centres = np.array([[int(c["color"][i:i + 2], 16) for i in (1, 3, 5)] for c in colors], np.float64)
    nearest = np.argmin(np.linalg.norm(samples[:, None, :] - centres[None], axis=2), axis=1)
    for j, c in enumerate(colors):
        parts = part_of_texel[nearest == j]
        if not len(parts):
            continue
        counts = np.bincount(parts, minlength=len(part_names))
        order = np.argsort(-counts)[:top]
        c.setdefault("parts", {})
        for k in order:
            if counts[k]:
                c["parts"][part_names[k]] = c["parts"].get(part_names[k], 0) + int(counts[k])
