"""Offline ambient occlusion and curvature baked straight into an Atlas.

Ambient occlusion is computed with ortho shadow maps: the mesh is rasterised from many
directions on the sphere, and a texel counts as lit from a direction when nothing in the
depth map lies in front of it. That gives seam-free AO in world space with no ray tracer
(and no GPU), good enough to preview Painter's AO-driven generators (Dirt, grime) offline.

Curvature comes from the mesh itself: per-vertex signed curvature from welded neighbours,
interpolated to texels with the atlas barycentrics (convex > 0.5 > concave).
"""
from __future__ import annotations

import threading

import numpy as np

from .atlas import Atlas
from .mesh import Mesh


def fibonacci_dirs(n: int) -> np.ndarray:
    i = np.arange(n) + 0.5
    phi = np.arccos(1 - 2 * i / n)
    th = np.pi * (1 + 5 ** 0.5) * i
    return np.stack([np.cos(th) * np.sin(phi), np.cos(phi), np.sin(th) * np.sin(phi)], 1)


_AO_LOCK = threading.Lock()


def ambient_occlusion(mesh: Mesh, atlases: dict[str, Atlas], directions: int = 32, px: int = 1024,
                      bias_px: float = 1.5) -> dict[str, np.ndarray]:
    """Cosine-weighted sky visibility per valid texel (1 = open, 0 = fully occluded), as a
    vector over each atlas' texels (``at.P`` order). Cached on the atlas: paid once per mesh."""
    key = ("ao", directions, px)
    with _AO_LOCK:          # texture sets compile in parallel threads: bake once, share
        if all(key in a.cache for a in atlases.values()):
            return {k: a.cache[key] for k, a in atlases.items()}
        name = f"ao_{directions}_{px}_{bias_px:g}"
        disk = {k: a.aux_load(name) for k, a in atlases.items()}      # 6 s on the jet, once per mesh
        if all(v is not None for v in disk.values()):
            for k, a in atlases.items():
                a.cache[key] = disk[k].astype(np.float32)
            return {k: a.cache[key] for k, a in atlases.items()}
        out = _bake(mesh, atlases, directions, px, bias_px, key)
        for k, a in atlases.items():
            a.aux_save(name, out[k])
        return out


def depth_map(mesh: Mesh, cam, budget: int = 1 << 22) -> np.ndarray:
    """Nearest depth per pixel (inf = empty), depth-only rasterization (no G-buffer).
    Fragments are reduced with a sort instead of ufunc.at, which is several times faster."""
    W, H = cam.width, cam.height
    sx, sy, sd = cam.project(mesh.V)
    Fv = mesh.F_v
    tx, ty, td = sx[Fv], sy[Fv], sd[Fv]
    eps = 1e-7
    x0 = np.maximum(np.ceil(tx.min(1) - 0.5 - eps), 0).astype(np.int64)
    x1 = np.minimum(np.floor(tx.max(1) - 0.5 + eps), W - 1).astype(np.int64)
    y0 = np.maximum(np.ceil(ty.min(1) - 0.5 - eps), 0).astype(np.int64)
    y1 = np.minimum(np.floor(ty.max(1) - 0.5 + eps), H - 1).astype(np.int64)
    area2 = (tx[:, 1] - tx[:, 0]) * (ty[:, 2] - ty[:, 0]) - (ty[:, 1] - ty[:, 0]) * (tx[:, 2] - tx[:, 0])
    keep = (x1 >= x0) & (y1 >= y0) & (np.abs(area2) > 1e-12)
    tx, ty, td, area2, x0, y0 = tx[keep], ty[keep], td[keep], area2[keep], x0[keep], y0[keep]
    bw, bh = x1[keep] - x0 + 1, y1[keep] - y0 + 1
    cnt = bw * bh
    z = np.full(H * W, np.inf)
    cs = np.cumsum(cnt)
    start, n = 0, len(cnt)
    while start < n:
        base = cs[start - 1] if start else 0
        stop = max(start + 1, int(np.searchsorted(cs, base + budget, side="right")))
        kk = np.arange(start, stop)
        c = cnt[kk]
        k = np.repeat(kk, c)
        off = np.arange(int(c.sum())) - np.repeat(np.cumsum(c) - c, c)
        oy, ox = np.divmod(off, bw[k])
        px, py = x0[k] + ox, y0[k] + oy
        cx, cy = px + 0.5, py + 0.5
        ax, ay = tx[k, 0], ty[k, 0]
        inv = 1.0 / area2[k]
        w1 = ((cx - ax) * (ty[k, 2] - ay) - (cy - ay) * (tx[k, 2] - ax)) * inv
        w2 = ((tx[k, 1] - ax) * (cy - ay) - (ty[k, 1] - ay) * (cx - ax)) * inv
        w0 = 1.0 - w1 - w2
        ins = (w0 >= -1e-6) & (w1 >= -1e-6) & (w2 >= -1e-6)
        k, pix = k[ins], (py * W + px)[ins]
        d = w0[ins] * td[k, 0] + w1[ins] * td[k, 1] + w2[ins] * td[k, 2]
        o = np.argsort(-d, kind="stable")          # far first: the nearest write wins
        zc = np.full(H * W, np.inf)
        zc[pix[o]] = d[o]
        np.minimum(z, zc, out=z)
        start = stop
    return z.reshape(H, W)


def _bake(mesh, atlases, directions, px, bias_px, key):
    from concurrent.futures import ThreadPoolExecutor

    from . import render as R

    lo, hi = mesh.V.min(0), mesh.V.max(0)
    c, diag = (lo + hi) / 2, float(np.linalg.norm(hi - lo))
    pix_w = diag * 1.02 / px
    base = {k: ((at.P.astype(np.float64) + at.NRM.astype(np.float64) * pix_w * 0.75), at.NRM.astype(np.float32))
            for k, at in atlases.items()}

    def one(d):
        cam = R.Camera.ortho(-d, (0, 1, 0), c, diag * 1.02, px, px)
        z = depth_map(mesh, cam)
        out = {}
        for k, (p, n) in base.items():
            w = np.clip(n @ d.astype(np.float32), 0, None)
            on = np.nonzero(w > 0)[0]
            if not len(on):
                continue
            x, y, dep = cam.project(p[on])
            xi = np.clip(x.astype(np.int64), 0, px - 1)
            yi = np.clip(y.astype(np.int64), 0, px - 1)
            wo = w[on]
            slope = np.sqrt(np.clip(1 - wo ** 2, 0, 1)) / np.maximum(wo, 0.2)
            lit = dep <= z[yi, xi] + pix_w * (bias_px + slope)
            out[k] = (on, (lit * wo).astype(np.float32), wo)
        return out

    vis = {k: np.zeros(at.N, np.float32) for k, at in atlases.items()}
    wsum = {k: np.zeros(at.N, np.float32) for k, at in atlases.items()}
    with ThreadPoolExecutor(4) as ex:
        for res in ex.map(one, list(fibonacci_dirs(directions))):
            for k, (on, v, w) in res.items():
                vis[k][on] += v
                wsum[k][on] += w
    out = {}
    for k, at in atlases.items():
        out[k] = at.cache[key] = (vis[k] / np.maximum(wsum[k], 1e-9)).astype(np.float32)
    return out


def vertex_curvature(mesh: Mesh, weld: float | None = None) -> np.ndarray:
    """Signed mean curvature per (unwelded) vertex, from welded positions and face normals.
    > 0 convex (ridges, edges that chip), < 0 concave (creases where dirt collects)."""
    V = mesh.V
    key = np.round(V / mesh.weld_tol(weld)).astype(np.int64)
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
    """Per-texel curvature vector in [0, 1], 0.5 = flat. ``scale``: curvature (1/world units)
    that maps to fully convex/concave; default: the mesh's 95th percentile."""
    key = ("curv", scale)
    if key in at.cache:
        return at.cache[key]
    vk = vertex_curvature(mesh)
    b = at.bary_img.reshape(-1, 3)[at.vflat].astype(np.float64)
    kv = (vk[mesh.F_v[at.TRI]] * b).sum(1)
    s = scale or 1.0 / max(float(np.percentile(np.abs(kv), 95)), 1e-9)
    out = at.cache[key] = np.clip(0.5 + 0.5 * np.tanh(kv * s), 0, 1).astype(np.float32)
    return out
