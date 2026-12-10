"""Clean-up of traced line chains before they are painted.

Tracing and joining leave a few tiny orphan pieces behind (a 2-5 unit dash that touches
nothing). On a real panel every seam ends on another seam or on a part edge, so an
isolated fragment far shorter than a panel is almost always noise. ``prune`` drops them.
"""
from __future__ import annotations

import numpy as np


def _length(p):
    p = np.asarray(p, np.float64).reshape(-1, 3)
    return float(np.linalg.norm(np.diff(p, axis=0), axis=1).sum()) if len(p) > 1 else 0.0


def prune(polylines, min_length: float, join_tol: float = 4.0):
    """Remove open polylines shorter than ``min_length`` whose two ends touch no other
    polyline within ``join_tol``. Returns (kept, dropped_count)."""
    if not polylines or min_length <= 0:
        return polylines, 0
    from scipy.spatial import cKDTree

    pts = [np.asarray(pl["points"], np.float64).reshape(-1, 3) for pl in polylines]
    own = np.concatenate([np.full(len(p), i) for i, p in enumerate(pts)])
    tree = cKDTree(np.vstack(pts))
    keep = []
    for i, (pl, p) in enumerate(zip(polylines, pts)):
        if pl.get("closed") or len(p) == 0 or _length(p) >= min_length:
            keep.append(pl)
            continue
        touches = any(np.any(own[tree.query_ball_point(e, join_tol)] != i) for e in (p[0], p[-1]))
        if touches:
            keep.append(pl)
    return keep, len(polylines) - len(keep)


def rivets(polylines, pitch: float, offset: float = 0.0, sides: str = "both", skip_ends: float | None = None):
    """Rivet centres along polylines: one every ``pitch`` world units, displaced sideways
    by ``offset`` along the surface (cross(tangent, normal)). sides: both | left | right |
    center. Returns single-point polylines (with normals) ready for ``fields.curves``."""
    out = []
    skip = pitch * 0.5 if skip_ends is None else skip_ends
    for pl in polylines:
        P = np.asarray(pl["points"], np.float64).reshape(-1, 3)
        N = pl.get("normals")
        if len(P) < 2 or N is None or any(n is None for n in N):
            continue
        N = np.asarray(N, np.float64).reshape(-1, 3)
        seg = np.diff(P, axis=0)
        L = np.linalg.norm(seg, axis=1)
        cum = np.concatenate([[0], np.cumsum(L)])
        total = cum[-1]
        if total < 2 * skip:
            continue
        n_r = int((total - 2 * skip) // pitch) + 1
        s = skip + np.arange(n_r) * pitch + ((total - 2 * skip) - (n_r - 1) * pitch) / 2
        k = np.clip(np.searchsorted(cum, s, side="right") - 1, 0, len(seg) - 1)
        t = ((s - cum[k]) / np.maximum(L[k], 1e-9))[:, None]
        c = P[k] + seg[k] * t
        nn = N[k] * (1 - t) + N[k + 1] * t
        nn /= np.maximum(np.linalg.norm(nn, axis=1, keepdims=True), 1e-9)
        tan = seg[k] / np.maximum(L[k], 1e-9)[:, None]
        side = np.cross(tan, nn)
        side /= np.maximum(np.linalg.norm(side, axis=1, keepdims=True), 1e-9)
        offs = {"both": (-offset, offset), "left": (offset,), "right": (-offset,), "center": (0.0,)}[sides]
        for o in offs:
            for ci, ni in zip(c + side * o, nn):
                out.append({"points": [ci], "normals": [ni]})
    return out
