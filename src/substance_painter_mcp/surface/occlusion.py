"""Offline ambient occlusion and curvature baked straight into an Atlas.

Ambient occlusion is computed with ortho shadow maps: the mesh is rasterised from many
directions on the sphere, and a texel counts as lit from a direction when nothing in the
depth map lies in front of it. That gives seam-free AO in world space with no ray tracer
(and no GPU). 128 directions with bilinear (PCF) shadow lookups, then a smoothing pass over
the surface in world space (normal-gated, across texture sets, so it cannot create seams),
remove the terraces a few hard shadow directions leave in intakes, bays and cockpits.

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
_AO_STRIDE = 3        # shadow look-ups on every n-th texel; smoothing fills the rest
_SEED_CELL = 1.0      # smoothing seed voxel, in smoothing radii
_SEED_K = 32          # seeds looked up per texel: room for every seed within the taper (~8 per sheet)


def ambient_occlusion(mesh: Mesh, atlases: dict[str, Atlas], directions: int = 128, px: int = 1024,
                      bias_px: float = 1.5, smooth: float | None = 5.0) -> dict[str, np.ndarray]:
    """Cosine-weighted sky visibility per valid texel (1 = open, 0 = fully occluded), as a
    vector over each atlas' texels (``at.P`` order). ``smooth``: world-space smoothing radius
    in median texels (None/0 = raw). Cached on the atlas and on disk: paid once per mesh."""
    key = ("ao", directions, px, smooth)
    with _AO_LOCK:          # texture sets compile in parallel threads: bake once, share
        if all(key in a.cache for a in atlases.values()):
            return {k: a.cache[key] for k, a in atlases.items()}
        name = f"ao4_{directions}_{px}_{bias_px:g}_{smooth or 0:g}"
        disk = {k: a.aux_load(name) for k, a in atlases.items()}      # 6 s on the jet, once per mesh
        if all(v is not None for v in disk.values()):
            for k, a in atlases.items():
                a.cache[key] = disk[k].astype(np.float32)
            return {k: a.cache[key] for k, a in atlases.items()}
        if smooth:
            # smoothing pools texels into seeds of ~2.5 texels, so shadow lookups on every
            # 3rd texel carry the same information at a third of the cost
            sub = {k: np.arange(0, a.N, _AO_STRIDE) for k, a in atlases.items()}
            raw = _bake(mesh, atlases, directions, px, bias_px, sub=sub)
            tex = float(np.median([a.tex_med for a in atlases.values()]))
            out = smooth_surface(atlases, raw, smooth * tex, sub=sub)
            out = {k: despeckle(atlases[k], out[k]) for k in atlases}
        else:
            out = _bake(mesh, atlases, directions, px, bias_px)
        for k, a in atlases.items():
            a.cache[key] = out[k]
            a.aux_save(name, out[k])
        return out


def broad_occlusion(mesh: Mesh, atlases: dict[str, Atlas], radius: float = 16.0) -> dict[str, np.ndarray]:
    """Ambient occlusion smoothed over ``radius`` median texels: the low-frequency occlusion a
    dirt film follows. Dirt multiplies occlusion several times, which would otherwise turn the
    last per-triangle shadow-bias differences into visible wedges. Cached like the AO."""
    key = ("ao_broad", radius)
    with _AO_LOCK:
        if all(key in a.cache for a in atlases.values()):
            return {k: a.cache[key] for k, a in atlases.items()}
    ao = ambient_occlusion(mesh, atlases)
    with _AO_LOCK:
        if all(key in a.cache for a in atlases.values()):
            return {k: a.cache[key] for k, a in atlases.items()}
        name = f"aobroad4_{radius:g}"
        disk = {k: a.aux_load(name) for k, a in atlases.items()}
        if any(v is None for v in disk.values()):
            tex = float(np.median([a.tex_med for a in atlases.values()]))
            sub = {k: np.arange(0, a.N, 4) for k, a in atlases.items()}
            disk = smooth_surface(atlases, {k: ao[k][sub[k]] for k in atlases}, radius * tex, sub=sub)
            disk = {k: despeckle(atlases[k], disk[k]) for k in atlases}
            for k, a in atlases.items():
                a.aux_save(name, disk[k])
        for k, a in atlases.items():
            a.cache[key] = np.asarray(disk[k], np.float32)
        return {k: a.cache[key] for k, a in atlases.items()}


def depth_map(mesh: Mesh, cam, budget: int = 1 << 22, far: bool = False, clip=None):
    """Nearest depth per pixel (inf = empty), depth-only rasterization (no G-buffer).
    Fragments are reduced with a sort instead of ufunc.at, which is several times faster.
    ``far=True`` also returns the farthest depth (-inf = empty): the nearest surface seen
    from the opposite direction, so one rasterization serves two shadow directions.
    ``clip=(lo, hi)`` keeps only fragments with lo <= depth <= hi (near and far planes)."""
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
    zf = np.full(H * W, -np.inf) if far else None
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
        if clip is not None:
            inz = (d >= clip[0]) & (d <= clip[1])
            pix, d = pix[inz], d[inz]
        o = np.argsort(-d, kind="stable")          # far first: the nearest write wins
        zc = np.full(H * W, np.inf)
        zc[pix[o]] = d[o]
        np.minimum(z, zc, out=z)
        if far:
            o = o[::-1]                              # near first: the farthest write wins
            zc[:] = -np.inf
            zc[pix[o]] = d[o]
            np.maximum(zf, zc, out=zf)
        start = stop
    if far:
        return z.reshape(H, W), zf.reshape(H, W)
    return z.reshape(H, W)


def _bake(mesh, atlases, directions, px, bias_px, max_dist=None, sub=None):
    """Raw AO per texel (or per texel of ``sub[k]``, in that order)."""
    from concurrent.futures import ThreadPoolExecutor

    from . import render as R

    lo, hi = mesh.V.min(0), mesh.V.max(0)
    c, diag = (lo + hi) / 2, float(np.linalg.norm(hi - lo))
    pix_w = diag * 1.02 / px
    sel = {k: (slice(None) if sub is None else sub[k]) for k in atlases}
    base = {k: ((at.P[sel[k]].astype(np.float64) + at.NRM[sel[k]].astype(np.float64) * pix_w * 0.75),
                at.NRM[sel[k]].astype(np.float32)) for k, at in atlases.items()}

    def one(d):
        # one rasterization, two light directions: +d reads the nearest depth, -d the farthest
        cam = R.Camera.ortho(-d, (0, 1, 0) if abs(d[1]) < 0.99 else (1, 0, 0), c, diag * 1.02, px, px)
        z_near, z_far = depth_map(mesh, cam, far=True)
        out = []
        for k, (p, n) in base.items():
            x, y, dep = cam.project(p)
            fx, fy = x - 0.5, y - 0.5
            x0, y0 = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
            ax, ay = (fx - x0).astype(np.float32), (fy - y0).astype(np.float32)
            nd = n @ d.astype(np.float32)
            for sign, z in ((1.0, z_near), (-1.0, z_far)):
                w = np.clip(sign * nd, 0, None)
                on = np.nonzero(w > 0)[0]
                if not len(on):
                    continue
                wo = w[on]
                slope = np.sqrt(np.clip(1 - wo ** 2, 0, 1)) / np.maximum(wo, 0.2)
                tol = pix_w * (bias_px + slope)
                dn = dep[on]
                xo, yo, axo, ayo = x0[on], y0[on], ax[on], ay[on]
                # bilinear percentage-closer lookup: soft shadow edges instead of pixel stairs
                lit = np.zeros(len(on), np.float32)
                for dy, wy in ((0, 1 - ayo), (1, ayo)):
                    yi = np.clip(yo + dy, 0, px - 1)
                    for dx, wx in ((0, 1 - axo), (1, axo)):
                        xi = np.clip(xo + dx, 0, px - 1)
                        zz = z[yi, xi]
                        gap = (dn - zz) * sign          # > 0: something lies between texel and light
                        hit = gap > tol
                        if max_dist:
                            hit &= gap <= max_dist
                        lit += wx * wy * ~hit
                out.append((k, on, lit * wo, wo))
        return out

    vis = {k: np.zeros(len(b[0]), np.float32) for k, b in base.items()}
    wsum = {k: np.zeros(len(b[0]), np.float32) for k, b in base.items()}
    with ThreadPoolExecutor(4) as ex:
        # the upper half of a Fibonacci sphere plus its antipodes: an even spread of directions
        half = fibonacci_dirs(max(2, directions))[: max(1, directions // 2)]
        for res in ex.map(one, list(half)):
            for k, on, v, w in res:
                vis[k][on] += v
                wsum[k][on] += w
    return {k: (vis[k] / np.maximum(wsum[k], 1e-9)).astype(np.float32) for k in atlases}


def despeckle(at: Atlas, v: np.ndarray) -> np.ndarray:
    """Clamp each texel to the range of its 8 image neighbours, where all 8 lie inside the
    island and on the surface next to it (within 3 texels in 3D). A smooth field can have no
    isolated single-texel extremes; the few left by seed pooling at hard creases and tiny
    triangles would become pinholes once dirt multiplies the occlusion. Island borders and
    stacked UVs are left alone, so this cannot create seams."""
    from scipy import ndimage

    img = at.image(v, fill=np.nan)
    ok = np.isfinite(img)
    pos = at.pos
    near = ok.copy()
    lim = 3.0 * np.where(np.isfinite(at.texel), at.texel, 0)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy or dx:
                sh = np.roll(np.roll(pos, dy, 0), dx, 1)
                d = np.linalg.norm(np.nan_to_num(sh - pos, nan=1e30), axis=2)
                near &= np.roll(np.roll(ok, dy, 0), dx, 1) & (d <= lim)
    near[[0, -1], :] = False
    near[:, [0, -1]] = False
    fp = np.ones((3, 3), bool)
    fp[1, 1] = False
    z = np.where(ok, img, 0)
    hi = ndimage.maximum_filter(np.where(ok, img, -np.inf), footprint=fp, mode="nearest")
    lo = ndimage.minimum_filter(np.where(ok, img, np.inf), footprint=fp, mode="nearest")
    out = np.where(near, np.clip(z, lo, hi), z)
    return out.reshape(-1)[at.vflat].astype(np.float32)


def smooth_surface(atlases: dict[str, Atlas], vals: dict[str, np.ndarray], radius: float,
                   sub: dict[str, np.ndarray] | None = None) -> dict[str, np.ndarray]:
    """Gaussian smoothing of per-texel values over the surface in world space.

    Texels are pooled into seeds (voxel of one radius x normal octant), and every texel takes
    the Gaussian-weighted mean of its nearest seeds whose normals agree with its own. Being
    world-space and pooled across texture sets, it is seam-free by construction; the normal
    gate keeps the two skins of thin shells (wing trailing edges) apart. With ``sub``,
    ``vals[k]`` holds values for texels ``sub[k]`` only; every texel is still filled."""
    from scipy.spatial import cKDTree

    keys = list(atlases)
    P = np.concatenate([atlases[k].P for k in keys]).astype(np.float64)
    N = np.concatenate([atlases[k].NRM for k in keys]).astype(np.float32)
    if not len(P):
        return vals
    off = np.cumsum([0] + [atlases[k].N for k in keys])
    src = np.arange(len(P)) if sub is None else np.concatenate([sub[k] + off[i] for i, k in enumerate(keys)])
    A = np.concatenate([vals[k] for k in keys]).astype(np.float64)
    fallback = np.ones(len(P))          # texels with no agreeing seed nearby: own value, else open
    fallback[src] = A
    Ps, Ns = P[src], N[src]
    vox = np.floor((Ps - Ps.min(0)) / (radius * _SEED_CELL)).astype(np.int64)
    m = vox.max(0) + 1
    octant = (Ns[:, 0] > 0) * 1 + (Ns[:, 1] > 0) * 2 + (Ns[:, 2] > 0) * 4
    key = ((vox[:, 0] * m[1] + vox[:, 1]) * m[2] + vox[:, 2]) * 8 + octant
    _, inv = np.unique(key, return_inverse=True)
    inv = inv.reshape(-1)
    cnt = np.bincount(inv).astype(np.float64)
    SP = np.stack([np.bincount(inv, Ps[:, i]) for i in range(3)], 1) / cnt[:, None]
    SN = np.stack([np.bincount(inv, Ns[:, i]) for i in range(3)], 1)
    SN /= np.maximum(np.linalg.norm(SN, axis=1, keepdims=True), 1e-9)
    SA = np.bincount(inv, A) / cnt
    SN = SN.astype(np.float32)
    tree = cKDTree(SP, balanced_tree=False, compact_nodes=False)
    out = np.empty(len(P), np.float32)
    cut = 1.6 * radius
    floor = float(np.exp(-0.5 * 1.6 ** 2))
    step = 1 << 19
    for b in range(0, len(P), step):
        # the Gaussian is tapered to exactly 0 at ``cut``, and k leaves room for every seed
        # within it (about 14 per surface sheet): a hard k-nearest cut-off would switch seeds
        # between neighbouring texels and leave single-texel steps (pinholes once dirt
        # multiplies the occlusion)
        d, j = tree.query(P[b:b + step], k=_SEED_K, distance_upper_bound=cut, workers=-1)
        ok = np.isfinite(d)
        j = np.where(ok, j, 0)
        g = np.maximum(np.exp(-0.5 * (np.where(ok, d, cut) / radius) ** 2) - floor, 0) * ok
        nd = np.einsum("mkc,mc->mk", SN[j], N[b:b + step])
        w = g * np.clip(nd, 0, 1) ** 4 * np.sqrt(cnt[j])
        ws = w.sum(1)
        fb = np.where(ok[:, 0], SA[j[:, 0]], fallback[b:b + step]) if sub is not None else fallback[b:b + step]
        out[b:b + step] = np.where(ws > 1e-6, (w * SA[j]).sum(1) / np.maximum(ws, 1e-12), fb)
    res, o = {}, 0
    for k in keys:
        n = atlases[k].N
        res[k] = out[o:o + n]
        o += n
    return res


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
