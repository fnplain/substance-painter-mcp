"""Exterior / interior classification by ray casting (pure Python).

A surface point is "exterior" when a good share of the hemisphere above it
is open sky: rays leave the mesh bounding box without hitting anything.
Cockpit tubs, intake ducts, wheel wells and the inside faces of the skin see
little or no sky and are classified interior, so panel lines and rivets can be
kept to the outer skin.

Results are cached per triangle (centroid + face normal) on the MeshIndex.
"""
from __future__ import annotations

import math
from typing import Iterable

from .meshindex import MeshIndex, _cross, _dot, _norm, _sub

Vec3 = tuple


def _hemisphere(n: int) -> list[Vec3]:
    """n roughly uniform directions on the +Z hemisphere (cosine-ish spread)."""
    out = []
    golden = math.pi * (3 - math.sqrt(5))
    for i in range(n):
        z = 1 - (i + 0.5) / n * 0.92  # down to ~ 5 degrees above the horizon
        r = math.sqrt(max(0.0, 1 - z * z))
        a = i * golden
        out.append((r * math.cos(a), r * math.sin(a), z))
    return out


def _frame(nrm: Vec3):
    a = (1.0, 0.0, 0.0) if abs(nrm[0]) < 0.9 else (0.0, 1.0, 0.0)
    t = _norm(_cross(nrm, a))
    b = _cross(nrm, t)
    return t, b


class RayCaster:
    def __init__(self, idx: MeshIndex):
        self.idx = idx
        self.cell = idx._cell
        self.lo = idx.bbox_min
        self.hi = idx.bbox_max
        self.n = idx._cell_of(idx.bbox_max)
        self.grid = idx._grid3
        P = idx.positions
        # precompute edges for Moller-Trumbore
        self.tv = []
        for (pi, _t, _n) in idx.tris:
            a, b, c = P[pi[0]], P[pi[1]], P[pi[2]]
            self.tv.append((a, _sub(b, a), _sub(c, a)))

    def hits(self, o: Vec3, d: Vec3, skip: int = -1, max_t: float = 1e30) -> bool:
        """True if the ray o + t d (t > 0) hits any triangle."""
        cell = self.cell
        lo = self.lo
        nx, ny, nz = self.n
        # start cell
        cx = int((o[0] - lo[0]) // cell)
        cy = int((o[1] - lo[1]) // cell)
        cz = int((o[2] - lo[2]) // cell)
        step = []
        tmax = []
        tdelta = []
        for k, c in enumerate((cx, cy, cz)):
            dk = d[k]
            if dk > 1e-12:
                step.append(1)
                tmax.append(((lo[k] + (c + 1) * cell) - o[k]) / dk)
                tdelta.append(cell / dk)
            elif dk < -1e-12:
                step.append(-1)
                tmax.append(((lo[k] + c * cell) - o[k]) / dk)
                tdelta.append(-cell / dk)
            else:
                step.append(0)
                tmax.append(1e30)
                tdelta.append(1e30)
        grid = self.grid
        tv = self.tv
        tested = set()
        sx, sy, sz = step
        tmx, tmy, tmz = tmax
        tdx, tdy, tdz = tdelta
        dx, dy, dz = d
        ox, oy, oz = o
        t_cell_end = 0.0
        while True:
            if 0 <= cx <= nx and 0 <= cy <= ny and 0 <= cz <= nz:
                t_cell_end = min(tmx, tmy, tmz)
                for t in grid.get((cx, cy, cz), ()):
                    if t == skip or t in tested:
                        continue
                    tested.add(t)
                    a, e1, e2 = tv[t]
                    # p = d x e2
                    px = dy * e2[2] - dz * e2[1]
                    py = dz * e2[0] - dx * e2[2]
                    pz = dx * e2[1] - dy * e2[0]
                    det = e1[0] * px + e1[1] * py + e1[2] * pz
                    if -1e-12 < det < 1e-12:
                        continue
                    inv = 1.0 / det
                    sx_ = ox - a[0]
                    sy_ = oy - a[1]
                    sz_ = oz - a[2]
                    u = (sx_ * px + sy_ * py + sz_ * pz) * inv
                    if u < 0.0 or u > 1.0:
                        continue
                    qx = sy_ * e1[2] - sz_ * e1[1]
                    qy = sz_ * e1[0] - sx_ * e1[2]
                    qz = sx_ * e1[1] - sy_ * e1[0]
                    v = (dx * qx + dy * qy + dz * qz) * inv
                    if v < 0.0 or u + v > 1.0:
                        continue
                    tt = (e2[0] * qx + e2[1] * qy + e2[2] * qz) * inv
                    if 1e-6 < tt < max_t:
                        return True
            else:
                # outside the grid and moving away -> escaped
                if (cx < 0 and sx <= 0) or (cx > nx and sx >= 0) or \
                   (cy < 0 and sy <= 0) or (cy > ny and sy >= 0) or \
                   (cz < 0 and sz <= 0) or (cz > nz and sz >= 0):
                    return False
            if tmx < tmy:
                if tmx < tmz:
                    cx += sx
                    tmx += tdx
                else:
                    cz += sz
                    tmz += tdz
            else:
                if tmy < tmz:
                    cy += sy
                    tmy += tdy
                else:
                    cz += sz
                    tmz += tdz
            if t_cell_end > max_t:
                return False

    def sky(self, p: Vec3, n: Vec3, rays: int = 16, skip: int = -1, eps: float | None = None) -> float:
        """Fraction of hemisphere rays (around normal n) that escape."""
        if eps is None:
            eps = self.cell * 1e-3
        t, b = _frame(n)
        o = (p[0] + n[0] * eps, p[1] + n[1] * eps, p[2] + n[2] * eps)
        free = 0
        for (x, y, z) in _hemisphere(rays):
            d = (t[0] * x + b[0] * y + n[0] * z, t[1] * x + b[1] * y + n[1] * z, t[2] * x + b[2] * y + n[2] * z)
            if not self.hits(o, d, skip):
                free += 1
        return free / rays


def caster(idx: MeshIndex) -> RayCaster:
    rc = getattr(idx, "_raycaster", None)
    if rc is None:
        rc = RayCaster(idx)
        idx._raycaster = rc
    return rc


def triangle_sky(idx: MeshIndex, tris: Iterable[int], rays: int = 16) -> dict[int, float]:
    """Sky fraction per triangle (at its centroid), cached on the index."""
    cache = getattr(idx, "_tri_sky", None)
    if cache is None or cache.get("_rays") != rays:
        cache = {"_rays": rays}
        idx._tri_sky = cache
    rc = caster(idx)
    P = idx.positions
    for t in tris:
        if t in cache or t < 0:
            continue
        pi = idx.tris[t][0]
        c = tuple(sum(P[i][k] for i in pi) / 3 for k in range(3))
        cache[t] = rc.sky(c, idx.face_normals[t], rays, skip=t)
    return {t: cache[t] for t in tris if t in cache}


def point_sky(idx: MeshIndex, sample: dict, rays: int = 16) -> float:
    return caster(idx).sky(sample["pos"], sample["normal"], rays, skip=sample.get("tri", -1))


def exterior_chains(idx: MeshIndex, chains, min_sky: float = 0.3, rays: int = 16,
                    min_length: float = 0.0) -> list[dict]:
    """Keep only the parts of chains that lie on the outer skin.

    Each sample is judged by its triangle's sky fraction (cached). Runs of
    exterior samples become new open chains (a closed chain that is fully
    exterior stays closed). Runs shorter than ``min_length`` are dropped.
    """
    from . import geometry as geo

    if isinstance(chains, dict):
        chains = [chains]
    tris = {p.get("tri", -1) for c in chains for p in c["points"]}
    tris.discard(-1)
    sky = triangle_sky(idx, sorted(tris), rays)
    out = []
    for c in chains:
        pts = c["points"]
        ok = [sky.get(p.get("tri", -1), 1.0) >= min_sky for p in pts]
        if all(ok):
            out.append(c)
            continue
        closed = c.get("closed", False)
        runs = []
        cur: list[dict] = []
        for p, k in zip(pts, ok):
            if k:
                cur.append(p)
            elif cur:
                runs.append(cur)
                cur = []
        if cur:
            if closed and runs and ok[0]:
                runs[0] = cur + runs[0]  # wrap around
            else:
                runs.append(cur)
        for r in runs:
            if len(r) < 2:
                continue
            nc = {"points": r, "closed": False, "kind": c.get("kind", ""), "uv_exact": c.get("uv_exact", False)}
            nc["length"] = geo.chain_length(nc)
            if nc["length"] >= min_length:
                out.append(nc)
    return out


def first_hit(idx: MeshIndex, o: Vec3, d: Vec3, accept=None):
    """Nearest hit of the ray o + t d (t > 0): (t, tri, (w0, w1, w2)) or None.

    ``accept(tri) -> bool`` can skip triangles (e.g. hidden parts).
    """
    rc = caster(idx)
    cell = rc.cell
    lo = rc.lo
    nx, ny, nz = rc.n
    # enter the grid box first (rays may start far outside)
    hi = (lo[0] + (nx + 1) * cell, lo[1] + (ny + 1) * cell, lo[2] + (nz + 1) * cell)
    t0, t1 = 0.0, 1e30
    for k in range(3):
        if abs(d[k]) < 1e-12:
            if o[k] < lo[k] or o[k] > hi[k]:
                return None
            continue
        a = (lo[k] - o[k]) / d[k]
        b = (hi[k] - o[k]) / d[k]
        if a > b:
            a, b = b, a
        t0, t1 = max(t0, a), min(t1, b)
    if t0 > t1:
        return None
    ts = t0 + 1e-6 * cell
    p = (o[0] + d[0] * ts, o[1] + d[1] * ts, o[2] + d[2] * ts)
    cx = min(max(int((p[0] - lo[0]) // cell), 0), nx)
    cy = min(max(int((p[1] - lo[1]) // cell), 0), ny)
    cz = min(max(int((p[2] - lo[2]) // cell), 0), nz)
    step, tmax, tdel = [], [], []
    for k, c in enumerate((cx, cy, cz)):
        dk = d[k]
        if dk > 1e-12:
            step.append(1); tmax.append((lo[k] + (c + 1) * cell - o[k]) / dk); tdel.append(cell / dk)
        elif dk < -1e-12:
            step.append(-1); tmax.append((lo[k] + c * cell - o[k]) / dk); tdel.append(-cell / dk)
        else:
            step.append(0); tmax.append(1e30); tdel.append(1e30)
    grid, tv = rc.grid, rc.tv
    best = None
    tested = set()
    dx, dy, dz = d
    ox, oy, oz = o
    while 0 <= cx <= nx and 0 <= cy <= ny and 0 <= cz <= nz:
        t_exit = min(tmax)
        for t in grid.get((cx, cy, cz), ()):
            if t in tested:
                continue
            tested.add(t)
            if accept is not None and not accept(t):
                continue
            a, e1, e2 = tv[t]
            px = dy * e2[2] - dz * e2[1]; py = dz * e2[0] - dx * e2[2]; pz = dx * e2[1] - dy * e2[0]
            det = e1[0] * px + e1[1] * py + e1[2] * pz
            if -1e-12 < det < 1e-12:
                continue
            inv = 1.0 / det
            sx, sy, sz = ox - a[0], oy - a[1], oz - a[2]
            u = (sx * px + sy * py + sz * pz) * inv
            if u < 0.0 or u > 1.0:
                continue
            qx = sy * e1[2] - sz * e1[1]; qy = sz * e1[0] - sx * e1[2]; qz = sx * e1[1] - sy * e1[0]
            v = (dx * qx + dy * qy + dz * qz) * inv
            if v < 0.0 or u + v > 1.0:
                continue
            tt = (e2[0] * qx + e2[1] * qy + e2[2] * qz) * inv
            if tt > 1e-9 and (best is None or tt < best[0]):
                best = (tt, t, (1 - u - v, u, v))
        if best is not None and best[0] <= t_exit:
            return best
        k = 0 if tmax[0] < tmax[1] and tmax[0] < tmax[2] else (1 if tmax[1] < tmax[2] else 2)
        if k == 0:
            cx += step[0]
        elif k == 1:
            cy += step[1]
        else:
            cz += step[2]
        tmax[k] += tdel[k]
    return best
