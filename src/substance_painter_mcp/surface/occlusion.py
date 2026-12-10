"""Offline ambient occlusion and curvature baked straight into an Atlas.

Ambient occlusion is computed with ortho shadow maps: the mesh is rasterised from many
directions on the sphere, and a texel counts as lit from a direction when nothing in the
depth map lies in front of it. That gives seam-free AO in world space with no ray tracer
(and no GPU), good enough to preview Painter's AO-driven generators (Dirt, grime) offline.

Curvature comes from the mesh itself: per-vertex signed curvature from welded neighbours,
interpolated to texels with the atlas barycentrics (convex > 0.5 > concave).
"""
from __future__ import annotations

import time

import numpy as np

from .atlas import Atlas
from .mesh import Mesh


def fibonacci_dirs(n: int) -> np.ndarray:
    i = np.arange(n) + 0.5
    phi = np.arccos(1 - 2 * i / n)
    th = np.pi * (1 + 5 ** 0.5) * i
    return np.stack([np.cos(th) * np.sin(phi), np.cos(phi), np.sin(th) * np.sin(phi)], 1)


def ambient_occlusion(mesh: Mesh, atlases: dict[str, Atlas], directions: int = 48, px: int = 1024,
                      bias_px: float = 1.5) -> dict[str, np.ndarray]:
    """Cosine-weighted visibility per texel (1 = open sky, 0 = fully occluded).
    Cached on each atlas, so the cost is paid once per mesh."""
    from . import render as R

    key = ("_ao", directions, px)
    if all(key in a.__dict__.get("_cache", {}) for a in atlases.values()):
        return {k: a._cache[key] for k, a in atlases.items()}
    t0 = time.time()
    lo, hi = mesh.V.min(0), mesh.V.max(0)
    c, diag = (lo + hi) / 2, float(np.linalg.norm(hi - lo))
    pix_w = diag * 1.02 / px
    pts = {}
    for k, at in atlases.items():
        ys, xs = at.valid_index()
        p = at.pos[ys, xs].astype(np.float64)
        n = at.nrm[ys, xs].astype(np.float64)
        pts[k] = (ys, xs, p + n * pix_w * 0.75, n, np.zeros(len(p)), np.zeros(len(p)))
    for d in fibonacci_dirs(directions):
        cam = R.Camera.ortho(-d, (0, 1, 0), c, diag * 1.02, px, px)
        gb = R.rasterize(mesh, cam)
        z = np.where(gb.tri >= 0, gb.depth, np.inf).astype(np.float64)
        # conservative depth map: min over the 3x3 neighbourhood would over-occlude; use the
        # pixel itself and a slope-scaled bias instead
        for k, (ys, xs, p, n, vis, wsum) in pts.items():
            w = np.clip(n @ d, 0, None)
            on = w > 0
            x, y, dep = cam.project(p[on])
            xi = np.clip(x.astype(np.int64), 0, px - 1)
            yi = np.clip(y.astype(np.int64), 0, px - 1)
            slope = np.sqrt(np.clip(1 - w[on] ** 2, 0, 1)) / np.maximum(w[on], 0.2)
            lit = dep <= z[yi, xi] + pix_w * (bias_px + slope)
            vis[on] += lit * w[on]
            wsum[on] += w[on]
    out = {}
    for k, at in atlases.items():
        ys, xs, _, _, vis, wsum = pts[k]
        ao = np.ones((at.res, at.res), np.float32)
        ao[ys, xs] = vis / np.maximum(wsum, 1e-9)
        at.__dict__.setdefault("_cache", {})[key] = ao
        out[k] = ao
    out_t = time.time() - t0
    for at in atlases.values():
        at._cache[("_ao_seconds",)] = out_t
    return out


def vertex_curvature(mesh: Mesh, weld: float = 1e-3) -> np.ndarray:
    """Signed mean curvature per (unwelded) vertex, from welded positions and face normals.
    > 0 convex (ridges, edges that chip), < 0 concave (creases where dirt collects)."""
    V = mesh.V
    key = np.round(V / weld).astype(np.int64)
    _, wid = np.unique(key, axis=0, return_inverse=True)
    wid = wid.reshape(-1)
    nw = wid.max() + 1
    P = np.zeros((nw, 3))
    P[wid] = V
    F = wid[mesh.F_v]
    # area-weighted welded normals (ignores split normals, so hard edges count as curvature)
    N = np.zeros((nw, 3))
    fa = np.linalg.norm(np.cross(P[F[:, 1]] - P[F[:, 0]], P[F[:, 2]] - P[F[:, 0]]), axis=1)
    for j in range(3):
        np.add.at(N, F[:, j], mesh.F_normal * fa[:, None])
    N /= np.maximum(np.linalg.norm(N, axis=1, keepdims=True), 1e-12)
    e = np.concatenate([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
    e = np.unique(np.sort(e, axis=1), axis=0)
    a, b = e[:, 0], e[:, 1]
    dp = P[b] - P[a]
    L2 = np.maximum((dp * dp).sum(1), 1e-12)
    # (n_b - n_a) . (p_b - p_a) / |p_b - p_a|^2  > 0 when normals diverge (convex)
    k = ((N[b] - N[a]) * dp).sum(1) / L2
    K = np.zeros(nw)
    cnt = np.zeros(nw)
    np.add.at(K, a, k)
    np.add.at(K, b, k)
    np.add.at(cnt, a, 1)
    np.add.at(cnt, b, 1)
    return (K / np.maximum(cnt, 1))[wid]


def curvature(mesh: Mesh, at: Atlas, scale: float | None = None) -> np.ndarray:
    """Per-texel curvature in [0, 1], 0.5 = flat. ``scale`` is the curvature radius (world
    units) that maps to fully convex/concave; default: the mesh's 95th percentile."""
    key = ("_curv", scale)
    cache = at.__dict__.setdefault("_cache", {})
    if key in cache:
        return cache[key]
    vk = vertex_curvature(mesh)
    ys, xs = at.valid_index()
    t = at.tri[ys, xs]
    b = at.bary[ys, xs].astype(np.float64)
    kv = (vk[mesh.F_v[t]] * b).sum(1)
    s = scale or 1.0 / max(float(np.percentile(np.abs(kv), 95)), 1e-9)
    out = np.full((at.res, at.res), 0.5, np.float32)
    out[ys, xs] = np.clip(0.5 + 0.5 * np.tanh(kv * s), 0, 1)
    cache[key] = out
    return out
