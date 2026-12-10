"""Paint primitives evaluated per texel on an Atlas.

Every primitive returns a float32 coverage image in [0, 1] (shape res x res).
They are functions of the texel's 3D position / normal / part, so the result is
continuous across UV seams and texture sets by construction, and anti-aliased
in world units at any resolution.
"""
from __future__ import annotations

import math

import numpy as np

from .atlas import Atlas


def _aa(signed_inside: np.ndarray, texel: np.ndarray) -> np.ndarray:
    """signed distance (world units, >0 inside) -> pixel coverage with a 1-texel ramp."""
    return np.clip(signed_inside / texel + 0.5, 0.0, 1.0).astype(np.float32)


def densify(points, normals=None, spacing=0.2, closed=False):
    P = np.asarray(points, np.float64)
    N = None if normals is None else np.asarray(normals, np.float64)
    if closed and len(P) > 2:
        P = np.vstack([P, P[:1]])
        if N is not None:
            N = np.vstack([N, N[:1]])
    if len(P) == 1:
        return P, N
    seg = np.diff(P, axis=0)
    L = np.linalg.norm(seg, axis=1)
    n = np.maximum(1, np.ceil(L / spacing).astype(int))
    out, outn = [], []
    for i in range(len(seg)):
        t = (np.arange(n[i]) / n[i])[:, None]
        out.append(P[i] + seg[i] * t)
        if N is not None:
            outn.append(N[i] * (1 - t) + N[i + 1] * t)
    out.append(P[-1:])
    if N is not None:
        outn.append(N[-1:])
        Nn = np.vstack(outn)
        Nn /= np.maximum(np.linalg.norm(Nn, axis=1, keepdims=True), 1e-9)
        return np.vstack(out), Nn
    return np.vstack(out), None


def densify_many(polylines, spacing):
    """Vectorised densify of many polylines at once -> (samples, normals or NaN)."""
    A, B, NA, NB, single = [], [], [], [], []
    for pl in polylines:
        P = np.asarray(pl["points"], np.float64).reshape(-1, 3)
        N = pl.get("normals")
        N = np.full_like(P, np.nan) if N is None else np.asarray(N, np.float64).reshape(-1, 3)
        if pl.get("closed") and len(P) > 2:
            P, N = np.vstack([P, P[:1]]), np.vstack([N, N[:1]])
        if len(P) == 1:
            single.append((P, N))
            continue
        A.append(P[:-1]); B.append(P[1:]); NA.append(N[:-1]); NB.append(N[1:])
        single.append((P[-1:], N[-1:]))
    S, SN = [], []
    if A:
        A, B, NA, NB = (np.vstack(x) for x in (A, B, NA, NB))
        n = np.maximum(1, np.ceil(np.linalg.norm(B - A, axis=1) / spacing).astype(np.int64))
        seg = np.repeat(np.arange(len(A)), n)
        start = np.cumsum(n) - n
        t = ((np.arange(n.sum()) - start[seg]) / n[seg])[:, None]
        S.append(A[seg] + (B - A)[seg] * t)
        nn = NA[seg] * (1 - t) + NB[seg] * t
        with np.errstate(invalid="ignore"):
            nn = nn / np.maximum(np.linalg.norm(nn, axis=1, keepdims=True), 1e-9)
        SN.append(nn)
    for p, nrm in single:
        S.append(p)
        SN.append(nrm)
    return np.vstack(S), np.vstack(SN)


def curve_distance(at: Atlas, polylines, reach: float, gate_cos: float = 0.0, spacing: float = 0.2,
                   k: int = 8) -> np.ndarray:
    """World distance from each texel to the nearest polyline sample whose normal agrees
    with the texel normal (dot > gate_cos). inf beyond ``reach``.

    The normal gate stops paint leaking through thin shells (the two skins of a wing
    trailing edge face opposite ways) without needing any UV or part logic.
    """
    from scipy.spatial import cKDTree

    dist = np.full((at.res, at.res), np.inf, np.float32)
    if not polylines:
        return dist
    S, SN = densify_many(polylines, spacing)
    tree = cKDTree(S)
    ys, xs = at.valid_index()
    pos = at.pos[ys, xs]
    # only texels inside the curves' bounding box (+reach) can be hit: big win for local paint
    lo, hi = S.min(0) - reach - spacing, S.max(0) + reach + spacing
    near = np.all((pos >= lo) & (pos <= hi), axis=1)
    ys, xs, pos = ys[near], xs[near], pos[near].astype(np.float64)
    # cheap k=1 pass first: most texels are far from every curve, drop them before the k-query
    d1, _ = tree.query(pos, k=1, distance_upper_bound=reach + spacing, workers=-1)
    hit = np.isfinite(d1)
    ys, xs, pos = ys[hit], xs[hit], pos[hit]
    nrm = at.nrm[ys, xs].astype(np.float64)
    d, j = tree.query(pos, k=k, distance_upper_bound=reach + spacing, workers=-1)
    ok = np.isfinite(d)
    jj = np.where(ok, j, 0)
    sn = SN[jj]
    agree = np.einsum("mkc,mc->mk", np.nan_to_num(sn, nan=0.0), nrm)
    agree = np.where(np.isnan(sn[..., 0]), 1.0, agree)
    dd = np.where(ok & (agree > gate_cos), d, np.inf).min(axis=1)
    # nearest sample can sit up to spacing/2 along the line from the true foot point
    dd = np.sqrt(np.maximum(dd * dd - (spacing * 0.5) ** 2, 0.0))
    dist[ys, xs] = dd
    return dist


def _texel(at: Atlas) -> np.ndarray:
    """texel size in world units, with degenerate (near-zero UV area) triangles clamped so
    they cannot smear anti-aliasing over a wide area."""
    t = at.texel
    med = float(np.median(t[at.inside])) if at.inside.any() else 1.0
    return np.clip(t, 0.05 * med, 3.0 * med)


def curves(at: Atlas, polylines, width: float, gate_cos: float = 0.0, spacing: float | None = None,
           k: int = 8) -> np.ndarray:
    """Lines of constant world width along 3D polylines on the surface (anti-aliased).

    polylines: list of {"points": (n,3), "normals": (n,3) optional, "closed": bool}
    """
    sp = spacing or max(0.05, min(0.25, width / 6.0))
    tex = _texel(at)
    reach = width / 2 + 1.5 * float(tex[at.valid].max())
    d = curve_distance(at, polylines, reach, gate_cos, sp, k)
    return np.where(np.isfinite(d), _aa(width / 2 - d, tex), 0).astype(np.float32)


def band(at: Atlas, polylines, radius: float, power: float = 1.0, gate_cos: float = 0.0) -> np.ndarray:
    """Soft falloff around polylines: 1 on the line, 0 at ``radius`` world units."""
    d = curve_distance(at, polylines, radius, gate_cos, max(0.05, min(0.3, radius / 8)))
    r = np.clip(1.0 - d / radius, 0, 1) ** power
    return np.nan_to_num(r).astype(np.float32)


def parts(at: Atlas, names) -> np.ndarray:
    return at.part_mask(names).astype(np.float32)


def halfspace(at: Atlas, origin, normal, feather: float = 0.0) -> np.ndarray:
    """1 on the side the normal points to. feather in world units (0 = 1-texel AA)."""
    n = np.asarray(normal, np.float64)
    n /= np.linalg.norm(n)
    s = (at.pos.astype(np.float64) - np.asarray(origin, np.float64)) @ n
    if feather > 0:
        r = np.clip(s / feather + 0.5, 0, 1)
    else:
        r = _aa(s, at.texel)
    return np.nan_to_num(r).astype(np.float32)


def box(at: Atlas, lo, hi, feather: float = 0.0) -> np.ndarray:
    r = np.ones((at.res, at.res), np.float32)
    for ax in range(3):
        e = np.zeros(3)
        e[ax] = 1
        if lo[ax] is not None:
            r = np.minimum(r, halfspace(at, [lo[ax]] * 3, e, feather))
        if hi[ax] is not None:
            r = np.minimum(r, halfspace(at, [hi[ax]] * 3, -e, feather))
    return r


def gradient(at: Atlas, start, end, ease: str = "linear") -> np.ndarray:
    a, b = np.asarray(start, np.float64), np.asarray(end, np.float64)
    d = b - a
    t = ((at.pos.astype(np.float64) - a) @ d) / max(d @ d, 1e-12)
    t = np.clip(np.nan_to_num(t), 0, 1)
    if ease == "smooth":
        t = t * t * (3 - 2 * t)
    return t.astype(np.float32)


def facing(at: Atlas, direction, lo: float = 0.0, hi: float = 1.0) -> np.ndarray:
    """How much the surface faces a direction (e.g. up = sun bleaching, down = belly grime)."""
    d = np.asarray(direction, np.float64)
    d /= np.linalg.norm(d)
    c = np.nan_to_num(at.nrm.astype(np.float64) @ d, nan=-1)
    return np.clip((c - lo) / max(hi - lo, 1e-6), 0, 1).astype(np.float32)


# --- seam-free 3D value noise ------------------------------------------------
def _hash3(ix, iy, iz, seed):
    """Integer lattice hash -> [0, 1). uint32 arithmetic (wraps), vectorised."""
    with np.errstate(over="ignore"):
        h = (ix.astype(np.uint32) * np.uint32(73856093)) ^ (iy.astype(np.uint32) * np.uint32(19349663)) \
            ^ (iz.astype(np.uint32) * np.uint32(83492791)) ^ np.uint32((seed * 2654435761) & 0xFFFFFFFF)
        h = (h ^ (h >> np.uint32(13))) * np.uint32(1274126177)
        h = h ^ (h >> np.uint32(16))
    return (h & np.uint32(0xFFFFFF)).astype(np.float32) * np.float32(1.0 / 0xFFFFFF)


def noise(at: Atlas, scale: float = 20.0, octaves: int = 4, seed: int = 0, stretch=(1, 1, 1)) -> np.ndarray:
    """fBm value noise in world space (seam-free). scale = feature size in world units.
    stretch=(1,1,4) makes streaks along z (e.g. airflow along the fuselage)."""
    ys, xs = at.valid_index()
    p = at.pos[ys, xs].astype(np.float64) / np.asarray(stretch, np.float64)
    tot = np.zeros(len(p), np.float32)
    amp, norm = 1.0, 0.0
    f = 1.0 / scale
    for o in range(int(octaves)):
        q = p * f
        i = np.floor(q)
        t = (q - i).astype(np.float32)
        t = t * t * (3 - 2 * t)
        i = i.astype(np.int64)
        x0, y0, z0 = i[:, 0], i[:, 1], i[:, 2]
        x1, y1, z1 = x0 + 1, y0 + 1, z0 + 1
        tx, ty, tz = t[:, 0], t[:, 1], t[:, 2]
        s = seed + o

        def lerp(a, b, w):
            return a + (b - a) * w

        c00 = lerp(_hash3(x0, y0, z0, s), _hash3(x1, y0, z0, s), tx)
        c10 = lerp(_hash3(x0, y1, z0, s), _hash3(x1, y1, z0, s), tx)
        c01 = lerp(_hash3(x0, y0, z1, s), _hash3(x1, y0, z1, s), tx)
        c11 = lerp(_hash3(x0, y1, z1, s), _hash3(x1, y1, z1, s), tx)
        acc = lerp(lerp(c00, c10, ty), lerp(c01, c11, ty), tz)
        tot += np.float32(amp) * acc
        norm += amp
        amp *= 0.5
        f *= 2.0
    r = np.zeros((at.res, at.res), np.float32)
    r[ys, xs] = tot / norm
    return r


def decal(at: Atlas, image, center, right, up, size, max_angle: float = 70.0, two_sided: bool = False):
    """Planar box projector. image: HxW or HxWxC float array in [0,1] (alpha = last channel
    if C in (2,4)). right/up: projector axes in world; size: (width, height) world units.
    Returns (coverage, rgb or None). Faces turned more than max_angle away are skipped,
    so it does not smear onto side walls or print through to the far skin."""
    img = np.asarray(image, np.float32)
    if img.ndim == 2:
        img = img[..., None]
    # prefilter: shrink the source to ~2 samples per texel it lands on, so small text and
    # logos are area-averaged instead of aliased (bilinear alone skips source pixels)
    ts_med = float(np.median(at.texel[at.inside])) if at.inside.any() else 1.0
    want_w = int(max(8, 2.0 * size[0] / ts_med))
    if img.shape[1] > want_w * 1.5:
        from PIL import Image as _I
        want_h = max(8, int(round(img.shape[0] * want_w / img.shape[1])))
        img = np.stack([np.asarray(_I.fromarray(img[..., c]).resize((want_w, want_h), _I.LANCZOS), np.float32)
                        for c in range(img.shape[2])], -1)
    H, W = img.shape[:2]
    r = np.asarray(right, np.float64)
    r /= np.linalg.norm(r)
    u = np.asarray(up, np.float64)
    u -= r * (u @ r)
    u /= np.linalg.norm(u)
    fwd = np.cross(r, u)  # projector looks along -fwd onto the surface
    rel = np.nan_to_num(at.pos.astype(np.float64)) - np.asarray(center, np.float64)
    s = (rel @ r) / size[0] + 0.5
    t = 0.5 - (rel @ u) / size[1]
    depth = rel @ fwd
    c = np.nan_to_num(at.nrm.astype(np.float64) @ fwd, nan=-1)
    if two_sided:
        c = np.abs(c)
    inside = (s >= 0) & (s < 1) & (t >= 0) & (t < 1) & (c > math.cos(math.radians(max_angle))) & at.valid
    inside &= np.abs(depth) < max(size) * 0.5
    # bilinear sample
    x = np.clip(s * W - 0.5, 0, W - 1)
    y = np.clip(t * H - 0.5, 0, H - 1)
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    x1, y1 = np.minimum(x0 + 1, W - 1), np.minimum(y0 + 1, H - 1)
    fx, fy = (x - x0)[..., None], (y - y0)[..., None]
    smp = (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x1] * fx * (1 - fy) +
           img[y1, x0] * (1 - fx) * fy + img[y1, x1] * fx * fy)
    C = img.shape[2]
    if C in (2, 4):
        cov = smp[..., -1]
        rgb = smp[..., :-1]
    else:
        cov = smp[..., 0] if C == 1 else np.ones(smp.shape[:2], np.float32)
        rgb = None if C == 1 else smp
    cov = np.where(inside, cov, 0).astype(np.float32)
    return cov, rgb


def to_png(cov: np.ndarray, path: str):
    from PIL import Image

    Image.fromarray(np.clip(cov * 255 + 0.5, 0, 255).astype(np.uint8), "L").save(path)


def disc(at: Atlas, center, radius: float, normal=None, max_angle: float = 60.0) -> np.ndarray:
    """Round spot of world radius around a surface point (3D distance, so it wraps curved
    skin naturally). normal: only faces within max_angle of it are painted."""
    c = np.asarray(center, np.float64)
    d = np.linalg.norm(np.nan_to_num(at.pos.astype(np.float64), nan=1e9) - c, axis=-1)
    r = _aa(radius - d, _texel(at))
    if normal is not None:
        n = np.asarray(normal, np.float64)
        n /= np.linalg.norm(n)
        r = r * (np.nan_to_num(at.nrm.astype(np.float64) @ n, nan=-1) > math.cos(math.radians(max_angle)))
    return (r * at.valid).astype(np.float32)
