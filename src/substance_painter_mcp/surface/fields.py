"""Paint primitives evaluated per texel on an Atlas.

Two layers of API:

* ``*_v(at, dom, ...)`` work on the atlas' compact texel arrays and return float32
  values for the texel subset ``dom`` (an index array into ``at.P``; ``None`` = all).
  The compiler uses these, so a term inside a product is only evaluated where the
  other factors are non-zero, and local shapes only look at texels in their box.
* The image functions (``curves``, ``disc``, ``noise`` ...) keep the original API and
  return a res x res float32 coverage image.

Everything is a function of the texel's 3D position / normal / part, so results are
continuous across UV seams and texture sets by construction, and anti-aliased in world
units at any resolution.
"""
from __future__ import annotations

import math
import os
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .atlas import Atlas

THREADS = max(1, min(8, (os.cpu_count() or 2)))
_POOL = ThreadPoolExecutor(THREADS) if THREADS > 1 else None


def _dom(at: Atlas, dom):
    return at.ALL if dom is None else dom


def _chunked(fn, n, *arrays, min_chunk=200_000):
    """Run fn(*slices) over row chunks in threads (numpy releases the GIL) and concatenate."""
    if _POOL is None or n < 2 * min_chunk:
        return fn(*arrays)
    k = min(THREADS, max(1, n // min_chunk))
    bounds = np.linspace(0, n, k + 1).astype(int)
    futs = [_POOL.submit(fn, *(a[b0:b1] for a in arrays)) for b0, b1 in zip(bounds[:-1], bounds[1:])]
    return np.concatenate([f.result() for f in futs])


def _chunked_map(fn, n, min_chunk=150_000):
    """fn(b0, b1) -> tuple of arrays, run over [0, n) in threads, results concatenated."""
    if _POOL is None or n < 2 * min_chunk:
        return fn(0, n)
    k = min(THREADS, max(1, n // min_chunk))
    bounds = np.linspace(0, n, k + 1).astype(int)
    futs = [_POOL.submit(fn, b0, b1) for b0, b1 in zip(bounds[:-1], bounds[1:])]
    res = [f.result() for f in futs]
    return tuple(np.concatenate(x) for x in zip(*res))


def _aa(signed_inside, texel):
    """signed distance (world units, >0 inside) -> pixel coverage with a 1-texel ramp."""
    return np.clip(signed_inside / texel + 0.5, 0.0, 1.0).astype(np.float32)


def _gate(cos_val, max_angle: float):
    """Soft facing gate: 1 within ``max_angle`` of the axis, 0 beyond, ramped over about
    4 degrees. A hard cut aliased and could differ across a UV seam with the gutter."""
    lim = math.cos(math.radians(max_angle))
    w = max(math.cos(math.radians(max(max_angle - 2, 0))) - math.cos(math.radians(min(max_angle + 2, 180))), 1e-3)
    return np.clip((cos_val - lim) / w + 0.5, 0.0, 1.0)


def _in_box(at: Atlas, dom, lo, hi):
    """Subset of dom whose positions lie in the world box [lo, hi]."""
    lo = np.asarray(lo, np.float32)
    hi = np.asarray(hi, np.float32)
    if np.all(lo <= at.lo) and np.all(hi >= at.hi):
        return dom
    span = np.maximum(at.hi - at.lo, 1e-6)
    cov = np.clip((np.minimum(hi, at.hi) - np.maximum(lo, at.lo)) / span, 0, 1)
    if float(np.prod(cov)) > 0.4:
        return dom          # box covers most of the model: callers test exactly anyway
    if dom is at.ALL:
        return at.query_box(lo, hi)
    if len(dom) > at.N // 4:
        # gather-free: test the box on the indexed candidates, then intersect with dom
        cand = at.query_box(lo, hi)
        return cand[np.isin(cand, dom, assume_unique=True)] if len(cand) < len(dom) else \
            dom[np.isin(dom, cand, assume_unique=True)]
    P = at.P[dom]
    ok = np.all((P >= lo) & (P <= hi), axis=1)
    return dom[ok]


def _take(at: Atlas, arr, dom):
    return arr if dom is None or dom is at.ALL else arr[dom]


def _scatter(n, sub_pos, vals):
    out = np.zeros(n, np.float32)
    out[sub_pos] = vals
    return out


# --- polylines -----------------------------------------------------------------
def densify(points, normals=None, spacing=0.2, closed=False):
    """Resample one polyline at <= spacing (vectorized). Returns (points, normals or None)."""
    P = np.asarray(points, np.float64).reshape(-1, 3)
    N = None
    if normals is not None and len(normals) == len(P) and all(n is not None for n in normals):
        N = np.asarray(normals, np.float64).reshape(-1, 3)
    if closed and len(P) > 2:
        P = np.vstack([P, P[:1]])
        if N is not None:
            N = np.vstack([N, N[:1]])
    if len(P) == 1:
        return P, N
    seg = np.diff(P, axis=0)
    L = np.linalg.norm(seg, axis=1)
    n = np.maximum(1, np.ceil(L / spacing).astype(np.int64))
    si = np.repeat(np.arange(len(seg)), n)
    t = (np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n)
    out = np.vstack([P[si] + seg[si] * t[:, None], P[-1:]])
    if N is None:
        return out, None
    Nn = np.vstack([N[si] * (1 - t[:, None]) + N[si + 1] * t[:, None], N[-1:]])
    Nn /= np.maximum(np.linalg.norm(Nn, axis=1, keepdims=True), 1e-9)
    return out, Nn


def split_long_chords(polylines, factor: float = 4.0, min_points: int = 5, max_gap: float | None = None):
    """Split densely sampled chains where one step is much longer than the chain's typical
    step (a straight 3D chord across hidden geometry, which would paint dotted fragments
    where it grazes the surface). ``max_gap`` (world units) forces a fixed limit."""
    out = []
    for pl in polylines:
        P = np.asarray(pl["points"], np.float64).reshape(-1, 3)
        if len(P) < 2 or (max_gap is None and len(P) < min_points):
            out.append(pl)
            continue
        L = np.linalg.norm(np.diff(P, axis=0), axis=1)
        lim = max_gap if max_gap is not None else factor * max(float(np.median(L)), 1e-9)
        cut = np.nonzero(L > lim)[0]
        if not len(cut):
            out.append(pl)
            continue
        nrm = pl.get("normals")
        edges = np.concatenate([[0], cut + 1, [len(P)]])
        for a, b in zip(edges[:-1], edges[1:]):
            if b - a >= 1:
                piece = {"points": P[a:b].tolist(), "closed": False}
                if nrm is not None:
                    piece["normals"] = list(nrm[a:b])
                out.append(piece)
    return out


class Samples:
    """Densified curve samples with normals and a KD-tree, shared by all texture sets."""

    def __init__(self, polylines, spacing):
        self.spacing = float(spacing)
        self._tree = None
        P, N, seg_ok = [], [], []
        for pl in polylines:
            p = np.asarray(pl["points"], np.float64).reshape(-1, 3)
            nr = pl.get("normals")
            if nr is not None and len(nr) == len(p) and all(x is not None for x in nr):
                n = np.asarray(nr, np.float64).reshape(-1, 3)
            else:
                n = np.full_like(p, np.nan)
            if pl.get("closed") and len(p) > 2:
                p, n = np.vstack([p, p[:1]]), np.vstack([n, n[:1]])
            if not len(p):
                continue
            P.append(p)
            N.append(n)
            ok = np.ones(len(p), bool)
            ok[-1] = False          # no segment from a polyline's last point to the next polyline
            seg_ok.append(ok)
        if not P:
            self.S = np.zeros((0, 3))
            self.SN = np.zeros((0, 3))
            return
        P, N, seg_ok = np.vstack(P), np.vstack(N), np.concatenate(seg_ok)
        i = np.nonzero(seg_ok)[0]
        seg = P[i + 1] - P[i]
        n = np.maximum(1, np.ceil(np.linalg.norm(seg, axis=1) / self.spacing).astype(np.int64))
        si = np.repeat(np.arange(len(i)), n)
        t = ((np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n))[:, None]
        a, b = i[si], i[si] + 1
        S = P[a] + seg[si] * t
        SN = N[a] * (1 - t) + N[b] * t
        ends = np.nonzero(~seg_ok)[0]          # every polyline's last point (and lone points)
        S = np.vstack([S, P[ends]])
        SN = np.vstack([SN, N[ends]])
        with np.errstate(invalid="ignore"):
            SN /= np.maximum(np.linalg.norm(SN, axis=1, keepdims=True), 1e-9)
        self.S, self.SN = S, SN

    @property
    def tree(self):
        if self._tree is None:
            from scipy.spatial import cKDTree

            self._tree = cKDTree(self.S)
        return self._tree

    def __len__(self):
        return len(self.S)


_GATE_SOFT = 0.3


def _gated(dk, ok, ag, gate_cos, ub):
    """Distances through the normal gate, made continuous: a sample that disagrees by less
    than _GATE_SOFT counts as further away (by up to the whole reach) instead of not at all,
    so texels whose normals sit at the gate (dot ~ gate_cos) do not flip one by one into
    pinholes. Samples on an opposite skin (dot ~ -1) stay excluded."""
    pen = np.where(ag > gate_cos, 0.0, ub * (gate_cos - ag) / _GATE_SOFT)
    return np.where(ok & (ag > gate_cos - _GATE_SOFT), dk + pen, np.inf)


def curve_distance_v(at: Atlas, dom, smp: Samples, reach: float, gate_cos: float = 0.0, k: int = 8):
    """World distance from each texel in dom to the nearest curve sample whose normal agrees
    with the texel normal (dot > gate_cos); inf beyond ``reach``. Returns (sub, d): the subset
    of dom that is within reach, and its distances.

    The normal gate stops paint leaking through thin shells (the two skins of a wing
    trailing edge face opposite ways) without needing any UV or part logic.
    """
    dom = _dom(at, dom)
    if not len(smp) or not len(dom):
        return dom[:0], np.zeros(0, np.float32)
    sp = smp.spacing
    ub = reach + sp
    sub = _in_box(at, dom, smp.S.min(0) - ub, smp.S.max(0) + ub)
    if not len(sub):
        return sub, np.zeros(0, np.float32)
    tree = smp.tree

    def q(b0, b1):
        s = sub[b0:b1]
        d, j = tree.query(at.P[s], k=1, distance_upper_bound=ub)
        h = np.isfinite(d)
        return s[h], d[h], j[h]

    sub, d, j = _chunked_map(q, len(sub))
    nrm = at.NRM[sub].astype(np.float64)
    sn = smp.SN[j]
    agree = np.isnan(sn[:, 0]) | (np.einsum("mc,mc->m", np.nan_to_num(sn), nrm) > gate_cos)
    # samples tagged with the part they sit on (rivets) do not paint another part that lies
    # off their tangent plane: two parallel skins a texel apart (a flap beside the wing) pass
    # the normal gate. Another part flush with it (a door in the fuselage, the two wing halves)
    # is the same skin (within a quarter texel of the tangent plane): cutting there left half
    # rivets and dropped some on coincident skins (native16; on the jet: specks 21 -> 10).
    sp_part = getattr(smp, "part", None)
    tp = at.PART[sub] if sp_part is not None else None
    half = 0.25 * at.TEXC[sub].astype(np.float64) if sp_part is not None else None

    def same_skin(jj, rows):
        jj = np.asarray(jj)
        pt = at.P[sub[rows]].astype(np.float64)
        tpr, hr = tp[rows], half[rows]
        if jj.ndim == 2:
            pt, tpr, hr = pt[:, None, :], tpr[:, None], hr[:, None]
        sn = smp.SN[jj]
        off = np.abs(((pt - smp.S[jj]) * np.nan_to_num(sn)).sum(-1))
        flush = ~np.isnan(sn[..., 0]) & (off <= hr)
        return (sp_part[jj] < 0) | (sp_part[jj] == tpr) | flush

    if sp_part is not None:
        agree &= same_skin(j, np.arange(len(sub)))
    bad = np.nonzero(~agree)[0]
    if len(bad):
        # nearest sample is on the wrong skin: look a little further for one that agrees
        dk, jk = tree.query(at.P[sub[bad]], k=k, distance_upper_bound=ub, workers=-1)
        ok = np.isfinite(dk)
        snk = smp.SN[np.where(ok, jk, 0)]
        ag = np.einsum("mkc,mc->mk", np.nan_to_num(snk), nrm[bad])
        ag = np.where(np.isnan(snk[..., 0]), 1.0, ag)
        if sp_part is not None:
            ok &= same_skin(np.where(ok, jk, 0), bad)
        d[bad] = _gated(dk, ok, ag, gate_cos, ub).min(axis=1)
        # dense samples of one wrong-facing edge can fill all k slots while an agreeing edge
        # is only slightly further: look wider wherever a sample beyond the k-th could still
        # beat the result, or those texels become pinholes
        last = np.where(np.isfinite(dk), dk, np.inf).max(axis=1)
        still = bad[~(d[bad] <= last)]
        if len(still):
            K = min(64, len(smp))
            dk, jk = tree.query(at.P[sub[still]], k=K, distance_upper_bound=ub, workers=-1)
            dk, jk = dk.reshape(len(still), -1), jk.reshape(len(still), -1)
            ok = np.isfinite(dk)
            snk = smp.SN[np.where(ok, jk, 0)]
            if sp_part is not None:
                ok &= same_skin(np.where(ok, jk, 0), still)
            ag = np.einsum("mkc,mc->mk", np.nan_to_num(snk), nrm[still])
            ag = np.where(np.isnan(snk[..., 0]), 1.0, ag)
            d[still] = _gated(dk, ok, ag, gate_cos, ub).min(axis=1)
    # nearest sample can sit up to spacing/2 along the line from the true foot point
    d = np.sqrt(np.maximum(d * d - (sp * 0.5) ** 2, 0.0))
    keep = np.isfinite(d)
    return sub[keep], d[keep].astype(np.float32)


_F3_DIAG = 2405.25   # bbox diagonal of the F.3 benchmark mesh, where the old absolute limits were tuned


def curve_spacing(width: float, diag: float = _F3_DIAG) -> float:
    """Sample spacing along curves: width/6, kept within limits relative to the model size
    (exactly the historical 0.05..0.25 units on the F.3)."""
    k = diag / _F3_DIAG
    return float(np.clip(width / 6.0, 0.05 * k, 0.25 * k))


def band_spacing(radius: float, diag: float = _F3_DIAG) -> float:
    k = diag / _F3_DIAG
    return float(np.clip(radius / 8.0, 0.05 * k, 0.3 * k))


def curves_v(at: Atlas, dom, smp: Samples, width: float, gate_cos: float = 0.0, k: int = 8):
    dom = _dom(at, dom)
    reach = width / 2 + 1.5 * at.tex_max
    sub, d = curve_distance_v(at, dom, smp, reach, gate_cos, k)
    out = np.zeros(len(dom), np.float32)
    if len(sub):
        pos = np.searchsorted(dom, sub) if dom is not at.ALL else sub
        out[pos] = _aa(width / 2 - d, at.TEXC[sub])
    return out


def band_v(at: Atlas, dom, smp: Samples, radius: float, power: float = 1.0, gate_cos: float = 0.0):
    dom = _dom(at, dom)
    sub, d = curve_distance_v(at, dom, smp, radius, gate_cos)
    out = np.zeros(len(dom), np.float32)
    if len(sub):
        pos = np.searchsorted(dom, sub) if dom is not at.ALL else sub
        out[pos] = np.clip(1.0 - d / radius, 0, 1) ** power
    return out


def parts_v(at: Atlas, dom, names):
    return np.isin(_take(at, at.PART, dom), at.part_ids(names)).astype(np.float32)


def halfspace_v(at: Atlas, dom, origin, normal, feather: float = 0.0):
    dom = _dom(at, dom)
    n = np.asarray(normal, np.float64)
    n /= np.linalg.norm(n)
    s = (_take(at, at.P, dom) - np.asarray(origin, np.float32)) @ n.astype(np.float32)
    if feather > 0:
        return np.clip(s / feather + 0.5, 0, 1).astype(np.float32)
    return _aa(s, _take(at, at.TEXC, dom))


def box_v(at: Atlas, dom, lo, hi, feather: float = 0.0):
    dom = _dom(at, dom)
    r = np.ones(len(dom), np.float32)
    for ax in range(3):
        e = np.zeros(3)
        e[ax] = 1
        if lo[ax] is not None:
            r = np.minimum(r, halfspace_v(at, dom, [lo[ax]] * 3, e, feather))
        if hi[ax] is not None:
            r = np.minimum(r, halfspace_v(at, dom, [hi[ax]] * 3, -e, feather))
    return r


def gradient_v(at: Atlas, dom, start, end, ease: str = "linear"):
    a, b = np.asarray(start, np.float64), np.asarray(end, np.float64)
    d = b - a
    t = ((_take(at, at.P, dom) - a.astype(np.float32)) @ d.astype(np.float32)) / max(d @ d, 1e-12)
    t = np.clip(t, 0, 1)
    if ease == "smooth":
        t = t * t * (3 - 2 * t)
    return t.astype(np.float32)


def facing_v(at: Atlas, dom, direction, lo: float = 0.0, hi: float = 1.0):
    """How much the surface faces a direction (e.g. up = sun bleaching, down = belly grime)."""
    d = np.asarray(direction, np.float64)
    d /= np.linalg.norm(d)
    c = _take(at, at.NRM, dom) @ d.astype(np.float32)
    return np.clip((c - lo) / max(hi - lo, 1e-6), 0, 1).astype(np.float32)


# --- seam-free 3D value noise ------------------------------------------------
_HX, _HY, _HZ, _HS = 73856093, 19349663, 83492791, 2654435761


def _noise_block(p, scale, octaves, seed):
    tot = np.zeros(len(p))
    amp, norm = 1.0, 0.0
    f = 1.0 / scale
    for o in range(int(octaves)):
        q = p * f
        i = np.floor(q).astype(np.int64)
        t = q - i
        t = t * t * (3 - 2 * t)
        hs = (seed + o) * _HS
        hx = (i[:, 0] * _HX, (i[:, 0] + 1) * _HX)
        hy = (i[:, 1] * _HY, (i[:, 1] + 1) * _HY)
        hz = (i[:, 2] * _HZ ^ hs, (i[:, 2] + 1) * _HZ ^ hs)
        wx = (1 - t[:, 0], t[:, 0])
        wy = (1 - t[:, 1], t[:, 1])
        wz = (1 - t[:, 2], t[:, 2])
        acc = np.zeros(len(p))
        for dx in (0, 1):
            for dy in (0, 1):
                hxy = hx[dx] ^ hy[dy]
                wxy = wx[dx] * wy[dy]
                for dz in (0, 1):
                    h = hxy ^ hz[dz]
                    h = (h ^ (h >> 13)) * 1274126177
                    v = ((h ^ (h >> 16)) & 0xFFFFFF).astype(np.float64) * (1.0 / 0xFFFFFF)
                    acc += (wxy * wz[dz]) * v
        tot += amp * acc
        norm += amp
        amp *= 0.5
        f *= 2.0
    return (tot / norm).astype(np.float32)


def noise_v(at: Atlas, dom, scale: float = 20.0, octaves: int = 4, seed: int = 0, stretch=(1, 1, 1)):
    """fBm value noise in world space (seam-free). scale = feature size in world units.
    stretch=(1,1,4) makes streaks along z (e.g. airflow along the fuselage)."""
    dom = _dom(at, dom)
    p = at.P[dom].astype(np.float64) / np.asarray(stretch, np.float64)
    return _chunked(lambda q: _noise_block(q, float(scale), int(octaves), int(seed)), len(p), p)


_ALPHA_MODES = {"LA", "La", "RGBA", "RGBa", "PA"}


def decal_coverage(im) -> tuple[np.ndarray, str]:
    """How much a decal image paints at each pixel, 0..1, and the rule used ("alpha" or
    "luminance"), for any Pillow mode:

    * an image with transparency (LA, RGBA, PA, or a palette / grey / RGB image with a
      transparent colour) paints its alpha, unless the alpha is opaque everywhere;
    * every other image (L, RGB, P, 1, I;16, I, F, or one whose alpha is all opaque) paints
      its luminance: white paints fully, black not at all. 16-bit images keep their range.

    Converting everything to "LA" (the old rule) gave images without alpha an opaque alpha,
    so a greyscale decal painted its whole rectangle whatever it showed."""
    mode = im.mode
    if mode in _ALPHA_MODES or "transparency" in im.info:
        rgba = im if mode in ("LA", "RGBA") else im.convert("RGBA")
        a = np.asarray(rgba.getchannel("A"), np.float32) / 255.0
        if a.min(initial=1.0) < 1.0:
            return a, "alpha"
        im = rgba.convert("RGB") if mode != "LA" else im.convert("L")
        mode = im.mode
    if mode.startswith("I;16"):
        return np.asarray(im, np.uint16).astype(np.float32) / 65535.0, "luminance"
    if mode == "I":
        a = np.asarray(im, np.float64)
        return np.clip(a / (65535.0 if a.max(initial=0) > 255 else 255.0), 0, 1).astype(np.float32), "luminance"
    if mode == "F":
        a = np.asarray(im, np.float32)
        return np.clip(a / 255.0 if a.max(initial=0) > 1.0 else a, 0, 1).astype(np.float32), "luminance"
    try:
        g = im.convert("L")
    except ValueError:
        g = im.convert("RGB").convert("L")
    return np.asarray(g, np.float32) / 255.0, "luminance"


class Projector:
    """Where a planar decal / text projector lands on the mesh.

    The projector covers the ``size`` rectangle spanned by ``right`` and ``up`` around
    ``center`` and looks along ``-(right x up)``. ``center`` need not lie on the surface:
    the projector snaps to the surface nearest to ``center`` along that axis (in front of
    it or behind it) that faces the projector within ``max_angle``; when nothing under
    ``center`` qualifies (a hole), the nearest such surface anywhere under the rectangle.
    From there it reaches ``depth`` world units forwards and backwards (default: half the
    rectangle's diagonal) and paints, along each ray, only the first surface it meets: a
    surface hidden behind another (the far wall of a hollow part, an inner face) stays clean.

    The old rule took surfaces within half the rectangle's longer side of ``center`` itself,
    so text placed a little off the surface painted or vanished depending on its length."""

    RASTER = 768          # depth-buffer pixels along the rectangle's longer side

    def __init__(self, mesh, center, right, up, size, max_angle: float = 70.0, two_sided: bool = False,
                 depth: float | None = None):
        r = np.asarray(right, np.float64)
        r = r / max(np.linalg.norm(r), 1e-12)
        u = np.asarray(up, np.float64)
        u = u - r * (u @ r)
        if np.linalg.norm(u) < 1e-9:
            raise ValueError("decal/text 'up' must not be parallel to 'right'")
        u = u / np.linalg.norm(u)
        self.r, self.u, self.fwd = r, u, np.cross(r, u)       # the projector looks along -fwd
        self.c0 = np.asarray(center, np.float64).reshape(3)
        self.size = (float(size[0]), float(size[1]))
        if min(self.size) <= 0:
            raise ValueError(f"decal/text size must be positive, got {list(size)}")
        self.max_angle, self.two_sided = float(max_angle), bool(two_sided)
        self.reach = float(depth) if depth is not None else 0.5 * math.hypot(*self.size)
        if self.reach <= 0:
            raise ValueError(f"decal/text 'depth' must be positive, got {depth}")
        hw, hh = 0.5 * self.size[0], 0.5 * self.size[1]
        rel = mesh.V.astype(np.float64) - self.c0
        sv, tv, dv = rel @ r, rel @ u, rel @ self.fwd
        Fv = mesh.F_v
        ts, tt = sv[Fv], tv[Fv]
        over = (ts.max(1) >= -hw) & (ts.min(1) <= hw) & (tt.max(1) >= -hh) & (tt.min(1) <= hh)
        fn = mesh.F_normal
        if mesh.N is not None and mesh.F_n is not None and len(mesh.F_n) and not (mesh.F_n < 0).any():
            # the winding may disagree with the mesh's own normals: they decide what faces where
            fn = fn * np.where(np.einsum("fc,fc->f", fn, mesh.N[mesh.F_n].sum(1)) < 0, -1.0, 1.0)[:, None]
        c = fn @ self.fwd
        if two_sided:
            c = np.abs(c)
        # snap on faces the gate paints at all (its ramp runs 2 degrees past max_angle)
        facing = c > math.cos(math.radians(min(self.max_angle + 2.0, 89.9)))
        cand = np.nonzero(over & facing)[0]
        self.n_facing = int(len(cand))
        self.d0 = None
        self.snapped = None          # "center" or "rectangle"
        if len(cand):
            T2 = np.stack([ts[cand], tt[cand]], -1)
            D = dv[Fv[cand]]
            hit = self._hits(T2, D, np.zeros((1, 2)))
            self.snapped = "center"
            if hit is None:
                gs, gt = np.meshgrid(np.linspace(-hw, hw, 17), np.linspace(-hh, hh, 9))
                hit = self._hits(T2, D, np.stack([gs.ravel(), gt.ravel()], -1))
                self.snapped = "rectangle"
            if hit is not None:
                self.d0 = hit
            else:
                self.snapped = None
        self.zbuf = None
        if self.d0 is None:
            return
        # first-surface test: a depth buffer of everything facing the projector inside the slab
        from types import SimpleNamespace

        from .occlusion import depth_map
        from .render import Camera

        occ = np.nonzero(over & ((fn @ self.fwd > 0) if not two_sided else True))[0]
        px = max(self.size) / self.RASTER
        W, H = max(1, int(math.ceil(self.size[0] / px))), max(1, int(math.ceil(self.size[1] / px)))
        self.cam = Camera.ortho(-self.fwd, u, self.c0, H * px, W, H, name="projector")
        self.px = px
        z0 = -self.d0                                  # camera depth of the snapped surface
        self.zbuf = depth_map(SimpleNamespace(V=mesh.V, F_v=Fv[occ]), self.cam,
                              clip=(z0 - self.reach, z0 + self.reach))

    @staticmethod
    def _hits(T2, D, Q):
        """Depth (along fwd, from center) of the facing surface nearest to the centre plane
        under any of the 2D points Q, or None."""
        a, b, c = T2[:, 0], T2[:, 1], T2[:, 2]
        area = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
        ok = np.abs(area) > 1e-20
        a, b, c, D, area = a[ok], b[ok], c[ok], D[ok], area[ok]
        best = None
        step = max(1, int(1_000_000 // max(len(a), 1)))
        for i in range(0, len(Q), step):
            q = Q[i:i + step, None, :]
            w1 = ((q[..., 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (q[..., 1] - a[:, 1]) * (c[:, 0] - a[:, 0])) / area
            w2 = ((b[:, 0] - a[:, 0]) * (q[..., 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (q[..., 0] - a[:, 0])) / area
            w0 = 1.0 - w1 - w2
            ins = (w0 >= -1e-9) & (w1 >= -1e-9) & (w2 >= -1e-9)
            if not ins.any():
                continue
            d = (w0 * D[:, 0] + w1 * D[:, 1] + w2 * D[:, 2])[ins]
            k = d[np.argmin(np.abs(d))]
            if best is None or abs(k) < abs(best):
                best = float(k)
        return best

    def box(self):
        """World AABB of the slab the projector reaches (None when it lands nowhere)."""
        if self.d0 is None:
            return None
        hw, hh = 0.5 * self.size[0], 0.5 * self.size[1]
        corners = np.array([self.c0 + sx * hw * self.r + sy * hh * self.u + (self.d0 + sz * self.reach) * self.fwd
                            for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)])
        return corners.min(0) - 1e-6, corners.max(0) + 1e-6

    def visible(self, P, texel):
        """For world points P on the surface: (s, t) in the rectangle (0..1, t down) and
        whether the projector reaches them first (inside the slab, nothing in front)."""
        rel = P.astype(np.float64) - self.c0
        s = (rel @ self.r) / self.size[0] + 0.5
        t = 0.5 - (rel @ self.u) / self.size[1]
        d = rel @ self.fwd
        ok = (s >= 0) & (s < 1) & (t >= 0) & (t < 1) & (np.abs(d - self.d0) <= self.reach)
        if self.zbuf is not None and ok.any():
            k = np.nonzero(ok)[0]
            x, y, z = self.cam.project(P[k].astype(np.float64))
            H, W = self.zbuf.shape
            xi = np.clip(np.floor(x).astype(np.int64), 0, W - 1)
            yi = np.clip(np.floor(y).astype(np.int64), 0, H - 1)
            tol = 3.0 * self.px + 2.0 * np.asarray(texel, np.float64)[k]
            ok[k] = (z - self.zbuf[yi, xi]) <= tol           # empty pixels (inf) never hide
        return s, t, ok


_PROJECTORS = weakref.WeakKeyDictionary()      # mesh -> {arguments: Projector}
_PROJ_LOCK = threading.Lock()


def projector(mesh, center, right, up, size, max_angle: float = 70.0, two_sided: bool = False,
              depth: float | None = None) -> Projector:
    """The (cached) Projector of these arguments on this mesh: every texture set and every
    sub-domain of one compile shares the same snap and depth buffer."""
    key = (tuple(np.asarray(center, float).ravel()), tuple(np.asarray(right, float).ravel()),
           tuple(np.asarray(up, float).ravel()), tuple(float(x) for x in size), float(max_angle), bool(two_sided),
           None if depth is None else float(depth), len(mesh.V), len(mesh.F_v))
    with _PROJ_LOCK:
        per = _PROJECTORS.setdefault(mesh, {})
        pj = per.get(key)
    if pj is None:
        pj = Projector(mesh, center, right, up, size, max_angle, two_sided, depth)
        with _PROJ_LOCK:
            if len(per) > 64:
                per.clear()
            per[key] = pj
    return pj


def decal_v(at: Atlas, dom, image, center, right, up, size, max_angle: float = 70.0, two_sided: bool = False,
            depth: float | None = None):
    """Planar projector over dom (see Projector for where it lands). Returns (coverage, rgb
    or None) for dom."""
    dom = _dom(at, dom)
    img = np.asarray(image, np.float32)
    if img.ndim == 2:
        img = img[..., None]
    # prefilter: shrink the source to ~2 samples per texel it lands on, so small text and
    # logos are area-averaged instead of aliased (bilinear alone skips source pixels)
    ts_med = at.tex_med
    want_w = int(max(8, 2.0 * size[0] / ts_med))
    if img.shape[1] > want_w * 1.5:
        from PIL import Image as _I
        want_h = max(8, int(round(img.shape[0] * want_w / img.shape[1])))
        img = np.stack([np.asarray(_I.fromarray(img[..., c]).resize((want_w, want_h), _I.LANCZOS), np.float32)
                        for c in range(img.shape[2])], -1)
    H, W = img.shape[:2]
    C = img.shape[2]
    pj = projector(at.mesh, center, right, up, size, max_angle, two_sided, depth)
    cov = np.zeros(len(dom), np.float32)
    rgb_out = None if C in (1,) or (C == 2) else np.zeros((len(dom), C - (1 if C == 4 else 0)), np.float32)
    box = pj.box()
    if box is None:
        return cov, rgb_out
    sub = _in_box(at, dom, *box)
    if not len(sub):
        return cov, rgb_out
    s, t, ok = pj.visible(at.P[sub], at.TEXC[sub])
    c = at.NRM[sub].astype(np.float64) @ pj.fwd
    if two_sided:
        c = np.abs(c)
    g = _gate(c, max_angle)
    ok &= g > 0
    sub, s, t, g = sub[ok], s[ok], t[ok], g[ok]
    x = np.clip(s * W - 0.5, 0, W - 1)
    y = np.clip(t * H - 0.5, 0, H - 1)
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    x1, y1 = np.minimum(x0 + 1, W - 1), np.minimum(y0 + 1, H - 1)
    fx, fy = (x - x0)[:, None], (y - y0)[:, None]
    smp = (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x1] * fx * (1 - fy) +
           img[y1, x0] * (1 - fx) * fy + img[y1, x1] * fx * fy)
    pos = np.searchsorted(dom, sub) if dom is not at.ALL else sub
    smp = np.clip(smp, 0.0, 1.0)            # the Lanczos prefilter rings below 0 and above 1
    if C in (2, 4):
        cov[pos] = smp[:, -1] * g
        if rgb_out is not None:
            rgb_out[pos] = smp[:, :-1]
    elif C == 1:
        cov[pos] = smp[:, 0] * g
    else:
        cov[pos] = g
        rgb_out[pos] = smp
    return cov, rgb_out


def disc_v(at: Atlas, dom, center, radius: float, normal=None, max_angle: float = 60.0):
    """Round spot of world radius around a surface point (3D distance, so it wraps curved
    skin naturally). normal: only faces within max_angle of it are painted."""
    dom = _dom(at, dom)
    c = np.asarray(center, np.float64)
    m = radius + at.tex_max
    sub = _in_box(at, dom, c - m, c + m)
    out = np.zeros(len(dom), np.float32)
    if not len(sub):
        return out
    d = np.linalg.norm(at.P[sub].astype(np.float64) - c, axis=-1)
    r = _aa(radius - d, at.TEXC[sub])
    if normal is not None:
        n = np.asarray(normal, np.float64)
        n /= np.linalg.norm(n)
        r = r * _gate(at.NRM[sub].astype(np.float64) @ n, max_angle)
    pos = np.searchsorted(dom, sub) if dom is not at.ALL else sub
    out[pos] = r
    return out


# --- image API (unchanged signatures) ------------------------------------------
def _texel(at: Atlas) -> np.ndarray:
    """texel size image, degenerate (near-zero UV area) triangles clamped."""
    return at.image(at.TEXC, fill=np.inf)


def curve_distance(at: Atlas, polylines, reach: float, gate_cos: float = 0.0, spacing: float = 0.2,
                   k: int = 8) -> np.ndarray:
    sub, d = curve_distance_v(at, None, Samples(polylines, spacing), reach, gate_cos, k)
    return at.image(d, sub, fill=np.inf)


def curves(at: Atlas, polylines, width: float, gate_cos: float = 0.0, spacing: float | None = None,
           k: int = 8) -> np.ndarray:
    """Lines of constant world width along 3D polylines on the surface (anti-aliased).

    polylines: list of {"points": (n,3), "normals": (n,3) optional, "closed": bool}
    """
    smp = Samples(polylines, spacing or curve_spacing(width, at.mesh.diag))
    return at.image(curves_v(at, None, smp, width, gate_cos, k))


def band(at: Atlas, polylines, radius: float, power: float = 1.0, gate_cos: float = 0.0) -> np.ndarray:
    """Soft falloff around polylines: 1 on the line, 0 at ``radius`` world units."""
    return at.image(band_v(at, None, Samples(polylines, band_spacing(radius, at.mesh.diag)), radius, power, gate_cos))


def parts(at: Atlas, names) -> np.ndarray:
    return at.part_mask(names).astype(np.float32)


def halfspace(at: Atlas, origin, normal, feather: float = 0.0) -> np.ndarray:
    return at.image(halfspace_v(at, None, origin, normal, feather))


def box(at: Atlas, lo, hi, feather: float = 0.0) -> np.ndarray:
    return at.image(box_v(at, None, lo, hi, feather))


def gradient(at: Atlas, start, end, ease: str = "linear") -> np.ndarray:
    return at.image(gradient_v(at, None, start, end, ease))


def facing(at: Atlas, direction, lo: float = 0.0, hi: float = 1.0) -> np.ndarray:
    return at.image(facing_v(at, None, direction, lo, hi))


def noise(at: Atlas, scale: float = 20.0, octaves: int = 4, seed: int = 0, stretch=(1, 1, 1)) -> np.ndarray:
    return at.image(noise_v(at, None, scale, octaves, seed, stretch))


def decal(at: Atlas, image, center, right, up, size, max_angle: float = 70.0, two_sided: bool = False,
          depth: float | None = None):
    cov, rgb = decal_v(at, None, image, center, right, up, size, max_angle, two_sided, depth)
    if rgb is not None:
        out = np.zeros((at.res * at.res, rgb.shape[1]), np.float32)
        out[at.vflat] = rgb
        rgb = out.reshape(at.res, at.res, -1)
    return at.image(cov), rgb


def disc(at: Atlas, center, radius: float, normal=None, max_angle: float = 60.0) -> np.ndarray:
    return at.image(disc_v(at, None, center, radius, normal, max_angle))


#: mask PNG bit depth: 8, 16, or "auto" (16 for soft masks, see mask_bits). Painter blends
#: colour in linear light, so an 8-bit soft mask between a dark and a light colour steps by up
#: to 13 sRGB levels near the dark end (one mask step of 1/255 is 0.004 linear = sRGB 13):
#: visible bands in fades, soot and grime. Confirmed live (12.x): Painter keeps 16-bit mask
#: precision (ramp error 7.7 vs 36.3 / 65535 with 8 bit) and applies no curve to 16-bit masks.
MASK_BITS: int | str = "auto"


def mask_bits(v: np.ndarray, setting=None) -> int:
    """Bit depth for a mask vector: 16 when it has broad soft areas (more than 1 % of its
    texels strictly between 3 % and 97 %), else 8 (hard masks and thin anti-aliased lines)."""
    setting = MASK_BITS if setting is None else setting
    if setting in (8, 16, "8", "16"):
        return int(setting)
    if not len(v):
        return 8
    soft = np.count_nonzero((v > 0.03) & (v < 0.97))
    return 16 if soft > 0.01 * len(v) else 8


def to_png(cov: np.ndarray, path: str, bits: int = 8):
    from PIL import Image

    if int(bits) == 16:
        Image.fromarray(np.clip(cov * 65535 + 0.5, 0, 65535).astype(np.uint16)).save(path, compress_level=1)
    else:
        Image.fromarray(np.clip(cov * 255 + 0.5, 0, 255).astype(np.uint8), "L").save(path, compress_level=1)


def read_mask(path: str) -> np.ndarray:
    """A mask PNG (8 or 16 bit) as float32 in 0..1."""
    from PIL import Image

    a = np.asarray(Image.open(path))
    if a.ndim == 3:
        a = a[..., 0]
    scale = 65535.0 if a.dtype == np.uint16 or a.max(initial=0) > 255 else 255.0
    return a.astype(np.float32) / scale
