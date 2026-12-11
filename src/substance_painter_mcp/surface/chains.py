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


def _declutter(out, owner, polylines, pitch, offset):
    """Where two seams meet, the rows of both crowd together: a rivet of one row lands on the
    other seam, or two rivets nearly touch. Painted, that is a cluster of specks. Drop a rivet
    that sits closer than 0.6 offset to another seam, or closer than half a pitch to a rivet
    already kept from another seam."""
    from scipy.spatial import cKDTree

    if len(out) < 2:
        return out
    C = np.array([o["points"][0] for o in out])
    keep = np.ones(len(out), bool)
    if offset > 0:
        step = max(offset / 3.0, 1e-6)
        lp, lo = [], []
        for i, pl in enumerate(polylines):
            P = np.asarray(pl["points"], np.float64).reshape(-1, 3)
            if len(P) < 2:
                continue
            if pl.get("closed"):
                P = np.vstack([P, P[:1]])
            for a, b in zip(P[:-1], P[1:]):
                k = max(1, int(np.ceil(np.linalg.norm(b - a) / step)))
                lp.append(a + (b - a) * (np.arange(k) / k)[:, None])
                lo.append(np.full(k, i))
            lp.append(P[-1:]), lo.append(np.full(1, i))
        if lp:
            lp, lo = np.vstack(lp), np.concatenate(lo)
            tree = cKDTree(lp)
            for j, near in enumerate(tree.query_ball_point(C, 0.6 * offset)):
                if any(lo[q] != owner[j] for q in near):
                    keep[j] = False
    tree = cKDTree(C)
    for a, b in sorted(tree.query_pairs(0.5 * pitch)):
        if keep[a] and keep[b] and owner[a] != owner[b]:
            keep[b] = False
    return [o for o, k in zip(out, keep) if k]


def rivets(polylines, pitch: float, offset: float = 0.0, sides: str = "both", skip_ends: float | None = None,
           declutter: bool = True):
    """Rivet centres along polylines: one every ``pitch`` world units, displaced sideways
    by ``offset`` along the surface (cross(tangent, normal)). sides: both | left | right |
    center. Returns single-point polylines (with normals) ready for ``fields.curves``.
    declutter: thin the rows where seams meet (see _declutter)."""
    out = []
    owner = []
    skip = pitch * 0.5 if skip_ends is None else skip_ends
    for pi, pl in enumerate(polylines):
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
                owner.append(pi)
    return _declutter(out, owner, polylines, pitch, offset) if declutter else out
