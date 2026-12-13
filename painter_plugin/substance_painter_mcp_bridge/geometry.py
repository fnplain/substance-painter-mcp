"""Surface line work on a ``MeshIndex``: panel lines, edge lines, rivet rows.

Pure Python (no numpy), so it runs inside Painter's bundled CPython. This
module only produces geometry; rendering (native brush strokes or a UV-space
mask) happens elsewhere.

Chains
------
Every line producer returns *chains*::

    {"points": [sample, ...], "closed": bool, "length": float (3D), "kind": str}

A closed chain does NOT repeat its first point; the closing segment runs from
the last point back to the first. Consecutive points are joined by straight
segments that lie on one triangle each (for sections and edge chains), so the
polyline is exactly on the surface.

Samples
-------
A sample is a dict::

    pos       (x, y, z)        world position
    normal    (x, y, z)        interpolated (smooth) surface normal
    uv        (u, v) | None    UV in the triangle of the segment that STARTS here
                               (for the last point of an open chain: of the
                               segment that ends here)
    tri       int              that triangle
    material  str              its texture set
    uv_in     (u, v) | None    only present when the segment that ENDS here has
                               a different UV at this point, i.e. the point sits
                               on a UV seam (uv_in = UV on the incoming side)
    material_in str            only present when the texture set changes here

Edge chains (``edge_chains``) run along mesh edges, which have a face on each
side; the second face is described by the same keys with a ``2`` suffix
(``uv2``, ``uv2_in``, ``tri2``, ``material2``, ``material2_in``; ``uv2`` is None
where the edge has no second face). The primary side is the face on the left
of the walking direction, when the mesh winding allows it.

Rendering in UV space
---------------------
Use ``split_by_uv`` (or ``uv_strokes`` for plain lists): it cuts a chain into
UV-continuous polylines and duplicates seam points, so each UV island gets a
line that reaches the island border. For edge chains, ``side="both"`` also
draws the line on the island on the other side of the edge (needed so that a
seam line shows on both neighbouring islands).
"""

from __future__ import annotations

import fnmatch
import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence

try:  # package import inside Painter, flat import in tests/scripts
    from .meshindex import MeshIndex, _closest_on_triangle, _cross, _dot, _norm, _sub
except ImportError:  # pragma: no cover
    from meshindex import MeshIndex, _closest_on_triangle, _cross, _dot, _norm, _sub  # type: ignore

Vec3 = tuple[float, float, float]
UV = tuple[float, float]

EDGE_KINDS = ("uv_seam", "sharp", "material_boundary", "open_boundary", "group_boundary")
_UV_EPS = 1e-6

__all__ = [
    "EDGE_KINDS",
    "plane_section",
    "section_series",
    "edge_chains",
    "split_by_uv",
    "uv_strokes",
    "resample",
    "offset_chain",
    "rivets",
    "surface_polyline",
    "chain_length",
    "chain_bbox",
    "chain_summary",
    "filter_chains",
    "uv_islands",
]


# ---------------------------------------------------------------------------
# small vector helpers
# ---------------------------------------------------------------------------


def _lerp3(a: Vec3, b: Vec3, t: float) -> Vec3:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _lerp2(a, b, t: float):
    if a is None or b is None:
        return a if t < 0.5 else b
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _dist(a: Vec3, b: Vec3) -> float:
    dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _uv_differs(a, b, eps: float = _UV_EPS) -> bool:
    if a is None or b is None:
        return a is not b
    return abs(a[0] - b[0]) > eps or abs(a[1] - b[1]) > eps


def _axis_vec(axis) -> Vec3:
    if isinstance(axis, str):
        a = axis.strip().lower()
        sign = -1.0 if a.startswith("-") else 1.0
        a = a.lstrip("+-")
        return {"x": (sign, 0.0, 0.0), "y": (0.0, sign, 0.0), "z": (0.0, 0.0, sign)}[a]
    return _norm(tuple(float(c) for c in axis))


def _matcher(spec) -> Callable[[str], bool] | None:
    """None, a name / glob pattern ("Flaps*"), or a list of them; case-insensitive."""
    if spec is None:
        return None
    pats = [spec] if isinstance(spec, str) else list(spec)
    pats = [p.lower() for p in pats]
    cache: dict[str, bool] = {}

    def match(name: str) -> bool:
        r = cache.get(name)
        if r is None:
            low = name.lower()
            r = any(low == p or fnmatch.fnmatchcase(low, p) for p in pats)
            cache[name] = r
        return r

    return match


# ---------------------------------------------------------------------------
# cached topology: welded vertices, edge -> faces, UV islands
# ---------------------------------------------------------------------------


class _Topo:
    def __init__(self, idx: MeshIndex, weld_tol: float):
        self.idx = idx
        self.weld_tol = weld_tol
        pos = idx.positions
        # weld by position: cells of 2*tol, so a partner within tol is in one of
        # the 8 cells on the near side of each axis
        cell = 2.0 * weld_tol if weld_tol > 0 else 0.0
        wid = [0] * len(pos)
        wpos: list[Vec3] = []
        if cell > 0:
            grid: dict[tuple[int, int, int], list[int]] = {}
            tol2 = weld_tol * weld_tol
            for i, p in enumerate(pos):
                fx, fy, fz = p[0] / cell, p[1] / cell, p[2] / cell
                cx, cy, cz = math.floor(fx), math.floor(fy), math.floor(fz)
                hit = -1
                own = grid.get((cx, cy, cz))
                if own:
                    for w in own:
                        q = wpos[w]
                        if (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2 + (q[2] - p[2]) ** 2 <= tol2:
                            hit = w
                            break
                if hit < 0:
                    ox = -1 if fx - cx < 0.5 else 1
                    oy = -1 if fy - cy < 0.5 else 1
                    oz = -1 if fz - cz < 0.5 else 1
                    for key in (
                        (cx + ox, cy, cz), (cx, cy + oy, cz), (cx, cy, cz + oz),
                        (cx + ox, cy + oy, cz), (cx + ox, cy, cz + oz), (cx, cy + oy, cz + oz),
                        (cx + ox, cy + oy, cz + oz),
                    ):
                        lst = grid.get(key)
                        if not lst:
                            continue
                        for w in lst:
                            q = wpos[w]
                            if (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2 + (q[2] - p[2]) ** 2 <= tol2:
                                hit = w
                                break
                        if hit >= 0:
                            break
                if hit < 0:
                    hit = len(wpos)
                    wpos.append(p)
                    grid.setdefault((cx, cy, cz), []).append(hit)
                wid[i] = hit
        else:
            ids: dict[Vec3, int] = {}
            for i, p in enumerate(pos):
                w = ids.get(p)
                if w is None:
                    w = ids[p] = len(wpos)
                    wpos.append(p)
                wid[i] = w
        self.wid = wid
        self.wpos = wpos

        # welded corners + degenerate flags
        tw: list[tuple[int, int, int]] = []
        valid: list[bool] = []
        for (pi, _ti, _ni) in idx.tris:
            a, b, c = wid[pi[0]], wid[pi[1]], wid[pi[2]]
            tw.append((a, b, c))
            if a == b or b == c or a == c:
                valid.append(False)
                continue
            pa, pb, pc = wpos[a], wpos[b], wpos[c]
            e1, e2 = _sub(pb, pa), _sub(pc, pa)
            cr = _cross(e1, e2)
            l2 = max(_dot(e1, e1), _dot(e2, e2), _dot(_sub(pc, pb), _sub(pc, pb)))
            valid.append(_dot(cr, cr) > 1e-20 * l2 * l2)
        self.tw = tw
        self.valid = valid

        # undirected welded edge -> [(tri, k)] where the edge is corner k -> k+1
        edges: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
        for t, (a, b, c) in enumerate(tw):
            if not valid[t]:
                continue
            edges[(a, b) if a < b else (b, a)].append((t, 0))
            edges[(b, c) if b < c else (c, b)].append((t, 1))
            edges[(c, a) if c < a else (a, c)].append((t, 2))
        self.edges = dict(edges)
        self._islands: list[int] | None = None
        self._cont_nbrs: list[list[int]] | None = None
        self._select_cache: dict = {}

    # -- per-corner attributes ------------------------------------------
    def corner_uv(self, t: int, k: int) -> UV | None:
        ti = self.idx.tris[t][1][k]
        return self.idx.uvs[ti] if ti >= 0 else None

    def corner_normal(self, t: int, k: int) -> Vec3:
        ni = self.idx.tris[t][2][k]
        if ni >= 0 and self.idx.normals:
            return self.idx.normals[ni]
        return self.idx.face_normals[t]

    def edge_uv_continuous(self, f1: tuple[int, int], f2: tuple[int, int]) -> bool:
        """Do two faces sharing an edge agree on its UVs (and texture set)?"""
        idx = self.idx
        t1, k1 = f1
        t2, k2 = f2
        if idx.materials[t1] != idx.materials[t2]:
            return False
        a1, b1 = self.tw[t1][k1], self.tw[t1][(k1 + 1) % 3]
        a2 = self.tw[t2][k2]
        if a1 == a2:  # same direction in both (inconsistent winding)
            pairs = ((k1, k2), ((k1 + 1) % 3, (k2 + 1) % 3))
        else:
            pairs = ((k1, (k2 + 1) % 3), ((k1 + 1) % 3, k2))
        del b1
        for c1, c2 in pairs:
            if _uv_differs(self.corner_uv(t1, c1), self.corner_uv(t2, c2)):
                return False
        return True

    def islands(self) -> list[int]:
        """UV island id per triangle (connected through UV-continuous edges)."""
        if self._islands is not None:
            return self._islands
        n = len(self.tw)
        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for faces in self.edges.values():
            if len(faces) < 2:
                continue
            f0 = faces[0]
            for f in faces[1:]:
                if self.edge_uv_continuous(f0, f):
                    ra, rb = find(f0[0]), find(f[0])
                    if ra != rb:
                        parent[ra] = rb
        roots: dict[int, int] = {}
        out = [0] * n
        for t in range(n):
            r = find(t)
            out[t] = roots.setdefault(r, len(roots))
        self._islands = out
        return out

    def cont_nbrs(self) -> list[list[int]]:
        """Per triangle: neighbours across UV-continuous edges."""
        if self._cont_nbrs is None:
            nb: list[list[int]] = [[] for _ in self.tw]
            for faces in self.edges.values():
                if len(faces) < 2:
                    continue
                for x in range(len(faces)):
                    for y in range(x + 1, len(faces)):
                        if self.edge_uv_continuous(faces[x], faces[y]):
                            nb[faces[x][0]].append(faces[y][0])
                            nb[faces[y][0]].append(faces[x][0])
            self._cont_nbrs = nb
        return self._cont_nbrs

    def uv_connected(self, ta: int, tb: int, max_visit: int = 96) -> bool:
        """Is ``tb`` reachable from ``ta`` through UV-continuous edges nearby?

        (A cylinder is one UV island whose two borders meet at the seam, so
        island ids alone cannot tell whether two nearby faces are UV-adjacent.)
        """
        if ta == tb:
            return True
        nb = self.cont_nbrs()
        seen = {ta}
        frontier = [ta]
        while frontier and len(seen) < max_visit:
            nxt = []
            for t in frontier:
                for u in nb[t]:
                    if u == tb:
                        return True
                    if u not in seen:
                        seen.add(u)
                        nxt.append(u)
            frontier = nxt
        return False

    def select(self, material=None, group=None) -> list[int]:
        key = (repr(material), repr(group))
        got = self._select_cache.get(key)
        if got is not None:
            return got
        mm, gm = _matcher(material), _matcher(group)
        idx = self.idx
        groups = getattr(idx, "groups", None) or [""] * len(idx.tris)
        out = [
            t for t in range(len(self.tw))
            if self.valid[t]
            and (mm is None or mm(idx.materials[t]))
            and (gm is None or gm(groups[t]))
        ]
        self._select_cache[key] = out
        return out


def _topo(idx: MeshIndex, weld_tol: float | None = None) -> _Topo:
    if weld_tol is None:
        weld_tol = 1e-6 * max(idx.radius, 1e-9)
    cache = idx.__dict__.setdefault("_geometry_topo", {})
    t = cache.get(weld_tol)
    if t is None:
        t = cache[weld_tol] = _Topo(idx, weld_tol)
    return t


def uv_islands(idx: MeshIndex) -> list[int]:
    """UV island id per triangle (islands never span texture sets)."""
    return _topo(idx).islands()


# ---------------------------------------------------------------------------
# chaining
# ---------------------------------------------------------------------------


def _chain_graph(segs: list[tuple]) -> list[tuple[list, list[tuple[int, bool]], bool]]:
    """Chain segments (keyA, keyB, ...) into (nodes, [(seg, forward)], closed).

    Breaks at nodes whose valence is not 2; leftovers are closed loops.
    """
    adj: dict = defaultdict(list)
    for si, s in enumerate(segs):
        adj[s[0]].append(si)
        adj[s[1]].append(si)
    used = [False] * len(segs)
    out = []

    def walk(start, si):
        nodes = [start]
        path = []
        cur = start
        while True:
            used[si] = True
            ka, kb = segs[si][0], segs[si][1]
            fwd = ka == cur
            cur = kb if fwd else ka
            path.append((si, fwd))
            nodes.append(cur)
            lst = adj[cur]
            if len(lst) != 2:
                break
            nxt = lst[0] if lst[1] == si else lst[1]
            if used[nxt]:
                break
            si = nxt
        return nodes, path

    for key, lst in adj.items():
        if len(lst) != 2:
            for si in lst:
                if not used[si]:
                    nodes, path = walk(key, si)
                    out.append((nodes, path, False))
    for si in range(len(segs)):
        if not used[si]:
            nodes, path = walk(segs[si][0], si)
            closed = len(nodes) > 2 and nodes[-1] == nodes[0]
            if closed:
                nodes.pop()
            out.append((nodes, path, closed))
    return out


def _build_samples(positions: list[Vec3], sides_per_seg: list[list], closed: bool) -> list[dict]:
    """Samples from node positions and oriented per-segment side data.

    ``sides_per_seg[i]`` = [side0, side1?] for the segment from node i to i+1;
    a side is (tri, material, uv_start, uv_end, n_start, n_end) or None.
    """
    n = len(positions)
    nseg = len(sides_per_seg)
    nsides = max((len(s) for s in sides_per_seg), default=1)
    samples = []
    for i in range(n):
        out = sides_per_seg[i] if i < nseg else None
        if i > 0:
            inn = sides_per_seg[i - 1]
        elif closed and nseg:
            inn = sides_per_seg[-1]
        else:
            inn = None
        s: dict = {"pos": positions[i]}
        nacc = [0.0, 0.0, 0.0]
        for k in range(nsides):
            sfx = "" if k == 0 else str(k + 1)
            so = out[k] if out is not None and k < len(out) else None
            si = inn[k] if inn is not None and k < len(inn) else None
            if so is not None:
                s["uv" + sfx], s["tri" + sfx], s["material" + sfx] = so[2], so[0], so[1]
                nv = so[4]
                nacc[0] += nv[0]; nacc[1] += nv[1]; nacc[2] += nv[2]
            elif si is not None and out is None:
                s["uv" + sfx], s["tri" + sfx], s["material" + sfx] = si[3], si[0], si[1]
            else:
                s["uv" + sfx], s["tri" + sfx], s["material" + sfx] = None, -1, ""
            if si is not None:
                nv = si[5]
                nacc[0] += nv[0]; nacc[1] += nv[1]; nacc[2] += nv[2]
            if out is not None and inn is not None:
                in_uv = si[3] if si is not None else None
                in_mat = si[1] if si is not None else ""
                if _uv_differs(in_uv, s["uv" + sfx]) or (in_uv is None) != (s["uv" + sfx] is None):
                    s["uv" + sfx + "_in"] = in_uv
                if in_mat != s["material" + sfx]:
                    s["material" + sfx + "_in"] = in_mat
        s["normal"] = _norm(tuple(nacc))
        # keep keys in a friendly order
        samples.append(s)
    return samples


def _join_samples(a_end: dict, b0: dict) -> dict:
    """Merge the last sample of one chain with the first of the next."""
    m = dict(b0)
    for sfx in ("", "2"):
        if ("uv" + sfx) not in b0 and ("uv" + sfx) not in a_end:
            continue
        ua, ub = a_end.get("uv" + sfx), b0.get("uv" + sfx)
        if _uv_differs(ua, ub):
            m["uv" + sfx + "_in"] = ua
        ma, mb = a_end.get("material" + sfx, ""), b0.get("material" + sfx, "")
        if ma != mb:
            m["material" + sfx + "_in"] = ma
    m["normal"] = _norm(tuple(a_end["normal"][k] + b0["normal"][k] for k in range(3)))
    return m


def _reverse_samples(pts: list[dict], closed: bool) -> list[dict]:
    """Reverse an (open) sample list, moving per-segment data accordingly."""
    n = len(pts)
    if n < 2:
        return [dict(p) for p in pts]
    out = []
    for j in range(n):
        i = n - 1 - j
        s = dict(pts[i])
        for sfx in ("", "2"):
            ku = "uv" + sfx
            if ku not in s:
                continue
            for key in (ku + "_in", "material" + sfx + "_in"):
                s.pop(key, None)
            # new outgoing segment = old segment i-1 (ending here): its end data
            if i > 0:
                prev = pts[i]
                s[ku] = prev.get(ku + "_in", prev[ku])
                s["material" + sfx] = prev.get("material" + sfx + "_in", prev.get("material" + sfx, ""))
                s["tri" + sfx] = pts[i - 1].get("tri" + sfx, -1)
                # new incoming = old segment i (starting here)
                if i < n - 1:
                    if _uv_differs(pts[i][ku], s[ku]):
                        s[ku + "_in"] = pts[i][ku]
                    if pts[i].get("material" + sfx, "") != s["material" + sfx]:
                        s["material" + sfx + "_in"] = pts[i].get("material" + sfx, "")
            else:
                # old first point becomes the last: its uv is the old seg 0 start = fine
                pass
        out.append(s)
    return out


def _stitch(chains: list[dict], tol: float) -> list[dict]:
    """Join open chains whose end points coincide (within ``tol``) when exactly
    two chain ends meet there (gaps left by skipped degenerate faces); real
    junctions (3+ ends) are left alone."""
    if tol <= 0:
        return chains
    closed = [c for c in chains if c["closed"]]
    opened = [c for c in chains if not c["closed"] and len(c["points"]) >= 2]
    cell = tol * 2

    def key(p):
        return (math.floor(p[0] / cell), math.floor(p[1] / cell), math.floor(p[2] / cell))

    while opened:
        ends: dict = defaultdict(list)
        for ci, c in enumerate(opened):
            ends[key(c["points"][0]["pos"])].append((ci, 0))
            ends[key(c["points"][-1]["pos"])].append((ci, 1))

        def near(p):
            kx, ky, kz = key(p)
            found = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for (cj, end) in ends.get((kx + dx, ky + dy, kz + dz), ()):
                            q = opened[cj]["points"][0 if end == 0 else -1]["pos"]
                            if _dist(p, q) <= tol:
                                found.append((cj, end))
            return found

        merged = False
        for ci, c in enumerate(opened):
            group = near(c["points"][-1]["pos"])
            if len(group) != 2:
                continue
            cj, end = next(g for g in group if g != (ci, 1))
            pts = c["points"]
            if cj == ci:  # tail meets own head -> close the loop
                if len(pts) < 4:
                    continue
                pts[0] = _join_samples(pts[-1], pts[0])
                pts.pop()
                c["closed"] = True
                closed.append(c)
                opened.pop(ci)
            else:
                other = opened[cj]["points"]
                if end == 1:
                    other = _reverse_samples(other, False)
                c["points"] = pts[:-1] + [_join_samples(pts[-1], other[0])] + other[1:]
                opened.pop(cj)
            merged = True
            break
        if not merged:
            break
    return closed + opened


def _finish(chains: list[dict], kind: str) -> list[dict]:
    for c in chains:
        c["kind"] = kind
        c["uv_exact"] = True  # seams are annotated (uv_in), no guessing needed
        c["length"] = chain_length(c)
    chains.sort(key=lambda c: -c["length"])
    return chains


# ---------------------------------------------------------------------------
# plane sections
# ---------------------------------------------------------------------------


def plane_section(
    idx: MeshIndex,
    origin: Sequence[float],
    normal: Sequence[float],
    material=None,
    group=None,
    min_length: float = 0.0,
) -> list[dict]:
    """Intersect the mesh with a plane; returns chains (see module docstring).

    ``material`` / ``group`` restrict to triangles of those texture sets / OBJ
    groups (exact names or glob patterns, case-insensitive, or lists).
    Chains follow shared (welded) mesh edges, so they are continuous across UV
    seams; seam points carry ``uv_in``. Vertices lying exactly on the plane
    are shared, in-plane edges are emitted once, degenerate faces skipped and
    remaining gaps stitched.
    """
    T = _topo(idx)
    nrm = _norm(tuple(float(c) for c in normal))
    o = tuple(float(c) for c in origin)
    eps = 1e-9 * max(idx.radius, 1e-9)
    nx, ny, nz = nrm
    off = nx * o[0] + ny * o[1] + nz * o[2]
    d = []
    for p in T.wpos:
        v = nx * p[0] + ny * p[1] + nz * p[2] - off
        d.append(0.0 if -eps < v < eps else v)
    tris = T.select(material, group)
    idxt = idx.tris
    uvs = idx.uvs
    mats = idx.materials
    wpos = T.wpos
    edge_pos: dict = {}
    segs = []
    seen_inplane = set()
    for t in tris:
        a, b, c = T.tw[t]
        da, db, dc = d[a], d[b], d[c]
        if (da > 0 and db > 0 and dc > 0) or (da < 0 and db < 0 and dc < 0):
            continue
        corners = (a, b, c)
        ds = (da, db, dc)
        pts = []  # (key, weights)
        for k in range(3):
            i, j = corners[k], corners[(k + 1) % 3]
            di, dj = ds[k], ds[(k + 1) % 3]
            if di == 0.0:
                w = [0.0, 0.0, 0.0]
                w[k] = 1.0
                pts.append((("v", i), w))
            elif dj != 0.0 and (di < 0) != (dj < 0):
                s = di / (di - dj)
                w = [0.0, 0.0, 0.0]
                w[k] = 1.0 - s
                w[(k + 1) % 3] = s
                key = ("e", i, j) if i < j else ("e", j, i)
                if key not in edge_pos:
                    # canonical position from the ordered pair, identical for both faces
                    lo, hi = key[1], key[2]
                    dl, dh = d[lo], d[hi]
                    edge_pos[key] = _lerp3(wpos[lo], wpos[hi], dl / (dl - dh))
                pts.append((key, w))
        if len(pts) != 2 or pts[0][0] == pts[1][0]:
            continue  # touches in one point, or the whole triangle is in-plane
        if pts[0][0][0] == "v" and pts[1][0][0] == "v":
            ek = frozenset((pts[0][0], pts[1][0]))
            if ek in seen_inplane:
                continue
            seen_inplane.add(ek)
        ti = idxt[t][1]
        side = []
        for key, w in pts:
            uv = None
            if ti[0] >= 0:
                u0, u1, u2 = uvs[ti[0]], uvs[ti[1]], uvs[ti[2]]
                uv = (u0[0] * w[0] + u1[0] * w[1] + u2[0] * w[2], u0[1] * w[0] + u1[1] * w[1] + u2[1] * w[2])
            side.append((uv, idx._normal_at(t, w)))
        segs.append((pts[0][0], pts[1][0], t, side[0], side[1]))

    def kpos(key):
        return wpos[key[1]] if key[0] == "v" else edge_pos[key]

    chains = []
    for nodes, path, closed in _chain_graph(segs):
        sides = []
        for si, fwd in path:
            _ka, _kb, t, sa, sb = segs[si]
            if not fwd:
                sa, sb = sb, sa
            sides.append([(t, mats[t], sa[0], sb[0], sa[1], sb[1])])
        pos = [kpos(k) for k in nodes]
        chains.append({"points": _build_samples(pos, sides, closed), "closed": closed})
    chains = _stitch(chains, 1e-5 * max(idx.radius, 1e-9))
    chains = _finish(chains, "section")
    if min_length > 0:
        chains = [c for c in chains if c["length"] >= min_length]
    return chains


def section_series(
    idx: MeshIndex,
    axis="z",
    spacing: float | None = None,
    count: int | None = None,
    start: float | None = None,
    end: float | None = None,
    material=None,
    group=None,
    min_length: float = 0.0,
) -> list[dict]:
    """Parallel plane sections perpendicular to ``axis`` ("x"/"y"/"z" or a vector).

    Positions are measured along the axis (dot(p, axis)); default range is
    the extent of the selected triangles, inset by half a spacing. Each chain
    gets an extra ``station`` key (its plane position along the axis).
    """
    T = _topo(idx)
    ax = _axis_vec(axis)
    tris = T.select(material, group)
    if not tris:
        return []
    lo, hi = math.inf, -math.inf
    for t in tris:
        for w in T.tw[t]:
            p = T.wpos[w]
            v = p[0] * ax[0] + p[1] * ax[1] + p[2] * ax[2]
            lo = min(lo, v)
            hi = max(hi, v)
    a = lo if start is None else start
    b = hi if end is None else end
    if spacing is None:
        count = count or 10
        spacing = (b - a) / (count + 1)
        stations = [a + spacing * (i + 1) for i in range(count)]
    else:
        n = int(math.floor((b - a) / spacing + 1e-9))
        if start is None:
            n = max(n, 1)
            first = a + ((b - a) - (n - 1) * spacing) / 2  # centred, ~half a step inset
        else:
            first = a
            n += 1
        stations = [first + i * spacing for i in range(n)]
        stations = [s for s in stations if lo < s < hi and s <= b + 1e-9]
    out = []
    for s in stations:
        origin = (ax[0] * s, ax[1] * s, ax[2] * s)
        for c in plane_section(idx, origin, ax, material=material, group=group, min_length=min_length):
            c["station"] = s
            out.append(c)
    return out


# ---------------------------------------------------------------------------
# edge chains
# ---------------------------------------------------------------------------


def edge_chains(
    idx: MeshIndex,
    kind="sharp",
    angle_deg: float = 30.0,
    material=None,
    group=None,
    min_length: float = 0.0,
) -> list[dict]:
    """Chains along mesh edges of a given kind (or a list of kinds, united).

    kinds: "uv_seam" (faces disagree on the edge's UVs, or open UV border),
    "sharp" (dihedral angle > ``angle_deg``), "material_boundary",
    "open_boundary", "group_boundary" (between OBJ groups that share welded
    vertices). Chains break where the selected edge set does not have exactly
    two edges at a vertex. Samples carry the second face in ``uv2``/``tri2``...
    """
    kinds = [kind] if isinstance(kind, str) else list(kind)
    for k in kinds:
        if k not in EDGE_KINDS:
            raise ValueError(f"unknown edge kind {k!r}; expected one of {EDGE_KINDS}")
    T = _topo(idx)
    mm, gm = _matcher(material), _matcher(group)
    mats = idx.materials
    groups = getattr(idx, "groups", None) or [""] * len(idx.tris)
    fn = idx.face_normals
    cos_lim = math.cos(math.radians(angle_deg))
    want_seam = "uv_seam" in kinds
    want_sharp = "sharp" in kinds
    want_mat = "material_boundary" in kinds
    want_open = "open_boundary" in kinds
    want_grp = "group_boundary" in kinds

    def face_ok(t):
        return (mm is None or mm(mats[t])) and (gm is None or gm(groups[t]))

    segs = []
    for (a, b), faces in T.edges.items():
        nf = len(faces)
        hit = False
        if nf == 1:
            hit = want_open or want_seam
        else:
            if want_seam:
                f0 = faces[0]
                hit = any(not T.edge_uv_continuous(f0, f) for f in faces[1:])
            if not hit and want_mat:
                hit = any(mats[f[0]] != mats[faces[0][0]] for f in faces[1:])
            if not hit and want_grp:
                hit = any(groups[f[0]] != groups[faces[0][0]] for f in faces[1:])
            if not hit and want_sharp and nf == 2:
                (t1, k1), (t2, k2) = faces
                n1, n2 = fn[t1], fn[t2]
                c = _dot(n1, n2)
                if T.tw[t1][k1] == T.tw[t2][k2]:  # inconsistent winding: flip one
                    c = -c
                hit = c < cos_lim
        if not hit:
            continue
        sel = [f for f in faces if face_ok(f[0])]
        if not sel:
            continue
        # primary = a selected face where the edge runs a -> b (left side)
        prim = next((f for f in sel if T.tw[f[0]][f[1]] == a), sel[0])
        others = [f for f in faces if f is not prim]
        twin = None
        if others:
            twin = next((f for f in others if not T.edge_uv_continuous(prim, f)), others[0])
        segs.append((a, b, prim, twin))

    def side_data(face, frm, to):
        if face is None:
            return None
        t, k = face
        ka = k if T.tw[t][k] == frm else (k + 1) % 3
        kb = (k + 1) % 3 if ka == k else k
        return (t, mats[t], T.corner_uv(t, ka), T.corner_uv(t, kb),
                T.corner_normal(t, ka), T.corner_normal(t, kb))

    chains = []
    for nodes, path, closed in _chain_graph(segs):
        sides = []
        for i, (si, _fwd) in enumerate(path):
            _a, _b, prim, twin = segs[si]
            frm, to = nodes[i], nodes[i + 1] if i + 1 < len(nodes) else nodes[0]
            sides.append([side_data(prim, frm, to), side_data(twin, frm, to)])
        # keep the primary side consistent along the chain: prefer the face on
        # the left of the walk (edge a->b in that face) where both exist
        for i, sd in enumerate(sides):
            p, q = sd
            if q is None:
                continue
            frm = nodes[i]
            t, _m = p[0], p[1]
            # face is on the left if it contains frm -> to in its winding
            k = [kk for kk in range(3) if T.tw[t][kk] == frm]
            if k and T.tw[t][(k[0] + 1) % 3] != (nodes[i + 1] if i + 1 < len(nodes) else nodes[0]):
                sd[0], sd[1] = q, p
                if mm is not None and not face_ok(sd[0][0]):
                    sd[0], sd[1] = p, q
        pos = [T.wpos[w] for w in nodes]
        chains.append({"points": _build_samples(pos, sides, closed), "closed": closed})
    chains = _stitch(chains, 1e-5 * max(idx.radius, 1e-9))
    chains = _finish(chains, "+".join(kinds))
    if min_length > 0:
        chains = [c for c in chains if c["length"] >= min_length]
    return chains


# ---------------------------------------------------------------------------
# chain utilities
# ---------------------------------------------------------------------------


def _pts(chain) -> list[dict]:
    return chain["points"] if isinstance(chain, dict) else list(chain)


def _closed(chain) -> bool:
    return bool(chain.get("closed")) if isinstance(chain, dict) else False


def chain_length(chain) -> float:
    pts = _pts(chain)
    total = 0.0
    for a, b in zip(pts, pts[1:]):
        total += _dist(a["pos"], b["pos"])
    if _closed(chain) and len(pts) > 2:
        total += _dist(pts[-1]["pos"], pts[0]["pos"])
    return total


def chain_bbox(chain) -> tuple[Vec3, Vec3]:
    ps = [p["pos"] for p in _pts(chain)]
    return (
        (min(p[0] for p in ps), min(p[1] for p in ps), min(p[2] for p in ps)),
        (max(p[0] for p in ps), max(p[1] for p in ps), max(p[2] for p in ps)),
    )


def chain_summary(chain, ndigits: int = 2) -> dict:
    """Compact JSON-friendly description (for showing an LLM what was found)."""
    pts = _pts(chain)
    lo, hi = chain_bbox(chain)
    mats = sorted({p.get("material", "") for p in pts})
    seams = sum(1 for p in pts if "uv_in" in p)
    return {
        "kind": chain.get("kind", "") if isinstance(chain, dict) else "",
        "closed": _closed(chain),
        "points": len(pts),
        "length": round(chain_length(chain), ndigits),
        "bbox_min": [round(c, ndigits) for c in lo],
        "bbox_max": [round(c, ndigits) for c in hi],
        "start": [round(c, ndigits) for c in pts[0]["pos"]],
        "end": [round(c, ndigits) for c in pts[-1]["pos"]],
        "materials": mats,
        "uv_seam_crossings": seams,
    }


def filter_chains(
    chains: Iterable[dict],
    min_length: float = 0.0,
    max_length: float = math.inf,
    material=None,
    group=None,
    idx: MeshIndex | None = None,
    closed: bool | None = None,
    bbox: tuple[Sequence[float], Sequence[float]] | None = None,
    max_count: int | None = None,
) -> list[dict]:
    """Keep chains by length, texture set, OBJ group (needs ``idx``), closedness,
    or whose bbox centre lies inside ``bbox`` (min, max)."""
    mm, gm = _matcher(material), _matcher(group)
    if gm is not None and idx is None:
        raise ValueError("group filtering needs idx")
    out = []
    for c in chains:
        L = c.get("length", None) or chain_length(c)
        if not (min_length <= L <= max_length):
            continue
        if closed is not None and bool(c.get("closed")) != closed:
            continue
        pts = c["points"]
        if mm is not None and not any(mm(p.get("material", "")) or mm(p.get("material2") or "") for p in pts):
            continue
        if gm is not None and not any(p.get("tri", -1) >= 0 and gm(idx.groups[p["tri"]]) for p in pts):
            continue
        if bbox is not None:
            lo, hi = chain_bbox(c)
            ctr = [(lo[k] + hi[k]) / 2 for k in range(3)]
            if not all(bbox[0][k] <= ctr[k] <= bbox[1][k] for k in range(3)):
                continue
        out.append(c)
        if max_count is not None and len(out) >= max_count:
            break
    return out


# ---------------------------------------------------------------------------
# per-segment access
# ---------------------------------------------------------------------------


def _segments(pts: list[dict], closed: bool) -> list[tuple[int, int]]:
    n = len(pts)
    segs = [(i, i + 1) for i in range(n - 1)]
    if closed and n > 2:
        segs.append((n - 1, 0))
    return segs


def _end_uv(s: dict, sfx: str = ""):
    k = "uv" + sfx
    return s[k + "_in"] if (k + "_in") in s else s.get(k)


def _end_mat(s: dict, sfx: str = ""):
    k = "material" + sfx
    return s[k + "_in"] if (k + "_in") in s else s.get(k, "")


def _is_break(s: dict, sfx: str = "") -> bool:
    return ("uv" + sfx + "_in") in s or ("material" + sfx + "_in") in s


def _side_view(pts: list[dict], side: int) -> list[dict]:
    if side == 0:
        return pts
    sfx = str(side + 1)
    out = []
    for p in pts:
        q = {"pos": p["pos"], "normal": p["normal"], "uv": p.get("uv" + sfx),
             "tri": p.get("tri" + sfx, -1), "material": p.get("material" + sfx, "")}
        if ("uv" + sfx + "_in") in p:
            q["uv_in"] = p["uv" + sfx + "_in"]
        if ("material" + sfx + "_in") in p:
            q["material_in"] = p["material" + sfx + "_in"]
        out.append(q)
    return out


def _plain(p: dict, uv, tri, material) -> dict:
    return {"pos": p["pos"], "normal": p["normal"], "uv": uv, "tri": tri, "material": material}


# ---------------------------------------------------------------------------
# UV splitting
# ---------------------------------------------------------------------------


def split_by_uv(
    chain,
    max_uv_jump: float = 0.05,
    side=0,
    idx: MeshIndex | None = None,
) -> list[list[dict]]:
    """Cut a chain into UV-continuous polylines (lists of plain samples).

    Breaks at seam points (``uv_in``/``material_in``; the point is emitted at
    the end of one piece with its incoming UV and at the start of the next with
    its own UV, so lines meet the island borders), at segments without UVs,
    and — for chains without seam information (hand-made point lists) — where
    a segment jumps more than ``max_uv_jump`` in UV and is far out of
    proportion to its 3D length, or (with ``idx``) changes UV island.

    ``side``: 0 (primary faces), 1 (second faces of edge chains) or "both"
    (side 1 pieces are only added where they differ from side 0). A closed
    chain without breaks yields one piece whose last point repeats the first.
    """
    if side == "both":
        pieces = split_by_uv(chain, max_uv_jump, 0, idx)
        pts = _pts(chain)
        if any(("uv2" in p) for p in pts):
            pieces += _split_side(pts, _closed(chain), max_uv_jump, 1, idx, dedupe_against=pts,
                                  exact=bool(chain.get("uv_exact")) if isinstance(chain, dict) else False)
        return pieces
    return _split_side(_pts(chain), _closed(chain), max_uv_jump, int(side), idx,
                       exact=bool(chain.get("uv_exact")) if isinstance(chain, dict) else False)


def _split_side(pts, closed, max_uv_jump, side, idx, dedupe_against=None, exact=False):
    n = len(pts)
    if n < 2:
        return []
    view = _side_view(pts, side)
    segs = _segments(view, closed)
    topo = _topo(idx) if (idx is not None and not exact) else None
    # per-segment (valid, uv_a, uv_b) and break-before flag
    info = []
    ratios = []
    for i, j in segs:
        a, b = view[i], view[j]
        ua, ub = a.get("uv"), _end_uv(b)
        ok = ua is not None and ub is not None
        if ok and dedupe_against is not None:
            pa, pb = dedupe_against[i], dedupe_against[j]
            if (not _uv_differs(ua, pa.get("uv")) and not _uv_differs(ub, _end_uv(pb))
                    and a.get("material") == pa.get("material")):
                ok = False  # same line as on side 0
        d3 = _dist(a["pos"], b["pos"])
        duv = math.hypot(ub[0] - ua[0], ub[1] - ua[1]) if (ua is not None and ub is not None) else 0.0
        if ok and d3 > 0:
            ratios.append(duv / d3)
        info.append([ok, ua, ub, d3, duv])
    if ratios:
        ratios.sort()
        med = ratios[len(ratios) // 2]
    else:
        med = 0.0
    for k, (i, j) in enumerate(segs):
        ok, ua, ub, d3, duv = info[k]
        if not ok or exact:
            continue
        a, b = view[i], view[j]
        has_seam_info = _is_break(b)  # the end point is an annotated seam: trust it
        if not has_seam_info and duv > max_uv_jump and duv > 4.0 * med * max(d3, 1e-12) + 1e-9:
            info[k][0] = False
        elif (topo is not None and not has_seam_info and a.get("tri", -1) >= 0
              and b.get("tri", -1) >= 0 and not topo.uv_connected(a["tri"], b["tri"])
              and duv > max_uv_jump * 0.25):
            info[k][0] = False
    nseg = len(segs)
    brk = [False] * nseg  # break before segment k
    for k in range(nseg):
        i = segs[k][0]
        if k == 0 and not closed:
            continue
        if _is_break(view[i]) or not info[k - 1][0] or not info[k][0]:
            brk[k] = True
    order = list(range(nseg))
    if closed and any(brk):
        s0 = brk.index(True)
        order = order[s0:] + order[:s0]
    pieces: list[list[dict]] = []
    cur: list[dict] = []
    for k in order:
        if brk[k] and cur:
            if len(cur) >= 2:
                pieces.append(cur)
            cur = []
        ok, ua, ub, _d3, _duv = info[k]
        if not ok:
            if len(cur) >= 2:
                pieces.append(cur)
            cur = []
            continue
        i, j = segs[k]
        a, b = view[i], view[j]
        if not cur:
            cur.append(_plain(a, ua, a.get("tri", -1), a.get("material", "")))
        cur.append(_plain(b, ub, a.get("tri", -1), a.get("material", "")))
    if len(cur) >= 2:
        pieces.append(cur)
    return pieces


def uv_strokes(
    chains, side="both", max_uv_jump: float = 0.05, idx: MeshIndex | None = None, ndigits: int = 6
) -> list[dict]:
    """Flatten chains to ``[{"material": str, "uv": [[u, v], ...], "closed": bool}]``
    ready for a UV-space rasterizer."""
    if isinstance(chains, dict):
        chains = [chains]
    out = []
    for c in chains:
        for piece in split_by_uv(c, max_uv_jump, side, idx):
            uv = [[round(p["uv"][0], ndigits), round(p["uv"][1], ndigits)] for p in piece]
            closed = len(uv) > 2 and uv[0] == uv[-1]
            out.append({"material": piece[0]["material"], "uv": uv, "closed": closed})
    return out


# ---------------------------------------------------------------------------
# resampling, offsetting, rivets
# ---------------------------------------------------------------------------


def _interp(a: dict, b: dict, t: float, nsides: int) -> dict:
    """Point at fraction t of the segment a -> b (inside a's triangle(s))."""
    s = {
        "pos": _lerp3(a["pos"], b["pos"], t),
        "normal": _norm(_lerp3(a["normal"], b["normal"], t)),
    }
    for k in range(nsides):
        sfx = "" if k == 0 else str(k + 1)
        s["uv" + sfx] = _lerp2(a.get("uv" + sfx), _end_uv(b, sfx), t)
        s["tri" + sfx] = a.get("tri" + sfx, -1)
        s["material" + sfx] = a.get("material" + sfx, "")
    return s


def resample(chain, spacing: float, keep_seams: bool = True, exact: bool = False,
             start_offset: float = 0.0, end_offset: float = 0.0) -> dict:
    """Resample by 3D arc length; returns a new chain.

    Default: spacing adjusted so samples are evenly spread and both ends (or
    the whole loop) are covered. ``exact``: use exactly ``spacing`` starting at
    ``start_offset`` (the remainder at the end is left over). ``keep_seams``
    keeps the original seam points (with their ``uv_in``) so ``split_by_uv``
    still splits exactly; the spacing around them is then slightly irregular.
    """
    pts = _pts(chain)
    closed = _closed(chain)
    kind = chain.get("kind", "") if isinstance(chain, dict) else ""
    exact_uv = bool(chain.get("uv_exact")) if isinstance(chain, dict) else False
    if len(pts) < 2 or spacing <= 0:
        return {"points": [dict(p) for p in pts], "closed": closed, "kind": kind,
                "length": chain_length(chain), "uv_exact": exact_uv}
    nsides = 2 if any("uv2" in p for p in pts) else 1
    segs = _segments(pts, closed)
    cum = [0.0]
    for i, j in segs:
        cum.append(cum[-1] + _dist(pts[i]["pos"], pts[j]["pos"]))
    L = cum[-1]
    tol = 1e-9 * max(L, 1.0)
    if exact:
        targets = []
        k = 0
        while True:
            s = start_offset + k * spacing
            if s > L - end_offset + tol:
                break
            targets.append(min(s, L))
            k += 1
    else:
        usable = max(L - start_offset - end_offset, 0.0)
        if closed:
            n = max(3, int(round(usable / spacing)))
            if start_offset == 0.0 and end_offset == 0.0:
                targets = [L * i / n for i in range(n)]
            else:
                targets = [start_offset + usable * i / n for i in range(n + 1)]
        else:
            n = max(1, int(round(usable / spacing)))
            targets = [start_offset + usable * i / n for i in range(n + 1)]
    if closed:
        targets = [t for t in targets if t < L - tol] or targets[:1]
    out: list[tuple[float, dict]] = []
    k = 0
    for s in targets:
        while k < len(segs) - 1 and cum[k + 1] < s:
            k += 1
        i, j = segs[k]
        segl = cum[k + 1] - cum[k]
        t = min(max((s - cum[k]) / segl, 0.0), 1.0) if segl > 0 else 0.0
        out.append((s, _interp(pts[i], pts[j], t, nsides)))
    if keep_seams:
        for i, p in enumerate(pts):
            if _is_break(p) or (nsides > 1 and _is_break(p, "2")):
                s = cum[i]
                out = [(ss, q) for ss, q in out if abs(ss - s) > tol]
                out.append((s, dict(p)))
        out.sort(key=lambda x: x[0])
    res = {"points": [q for _s, q in out], "kind": kind,
           "uv_exact": exact_uv and keep_seams}
    res["closed"] = closed and len(res["points"]) > 2 and not (exact and (start_offset or end_offset))
    res["length"] = chain_length(res)
    return res


def _nearest(idx: MeshIndex, p: Vec3, accept: Callable[[int], bool] | None = None,
             max_dist: float | None = None):
    """Closest surface point among accepted triangles: (pos, tri, bary) or None."""
    hi = idx._cell_of(idx.bbox_max)
    cx, cy, cz = (min(max(c, 0), h) for c, h in zip(idx._cell_of(p), hi))
    max_rings = max(hi) + 1
    if max_dist is not None:
        max_rings = min(max_rings, int(max_dist / idx._cell) + 2)
    best = None
    seen: set[int] = set()
    grid = idx._grid3
    positions = idx.positions
    tris = idx.tris
    for ring in range(max_rings + 1):
        for x in range(cx - ring, cx + ring + 1):
            ex = x == cx - ring or x == cx + ring
            for y in range(cy - ring, cy + ring + 1):
                ey = ex or y == cy - ring or y == cy + ring
                zs = range(cz - ring, cz + ring + 1) if ey else (cz - ring, cz + ring)
                for z in zs:
                    for t in grid.get((x, y, z), ()):
                        if t in seen:
                            continue
                        seen.add(t)
                        if accept is not None and not accept(t):
                            continue
                        pi = tris[t][0]
                        q, w = _closest_on_triangle(p, positions[pi[0]], positions[pi[1]], positions[pi[2]])
                        dd = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2 + (q[2] - p[2]) ** 2
                        if best is None or dd < best[0]:
                            best = (dd, t, q, w)
        # ring * cell + distance to the box overstated the bound off the mesh (see nearest_surface)
        if best is not None and math.sqrt(best[0]) <= idx._unseen_bound(p, (cx, cy, cz), ring, hi):
            break
    if best is None:
        return None
    if max_dist is not None and best[0] > max_dist * max_dist:
        return None
    return best[2], best[1], best[3]


def _surface_sample(idx: MeshIndex, pos: Vec3, t: int, w) -> dict:
    ti = idx.tris[t][1]
    uv = None
    if ti[0] >= 0:
        uv = (sum(idx.uvs[ti[k]][0] * w[k] for k in range(3)),
              sum(idx.uvs[ti[k]][1] * w[k] for k in range(3)))
    return {"pos": pos, "normal": idx._normal_at(t, w), "uv": uv, "tri": t, "material": idx.materials[t]}


def _vertex_tris(idx: MeshIndex) -> list[list[int]]:
    vt = getattr(idx, "_vertex_tris", None)
    if vt is None:
        vt = [[] for _ in idx.positions]
        for t, (pi, _ti, _ni) in enumerate(idx.tris):
            for v in pi:
                vt[v].append(t)
        idx._vertex_tris = vt
    return vt


def _local_candidates(idx: MeshIndex, t: int, rings: int = 2) -> set[int]:
    vt = _vertex_tris(idx)
    cand = {t}
    frontier = {t}
    for _ in range(rings):
        nxt = set()
        for f in frontier:
            for v in idx.tris[f][0]:
                nxt.update(vt[v])
        nxt -= cand
        cand |= nxt
        frontier = nxt
    return cand


def _snap(idx, p, material=None, near_normal=None, max_dist=None, hint_tri=None, fast_tol=None):
    mats = idx.materials
    fn = idx.face_normals

    if hint_tri is not None and hint_tri >= 0:
        # fast path: closest point among the triangles around the hint; valid
        # when it lies strictly inside that neighbourhood (not on its rim)
        cand = _local_candidates(idx, hint_tri)
        best = None
        for t in cand:
            if material is not None and mats[t] != material:
                continue
            if near_normal is not None and _dot(fn[t], near_normal) < 0.0:
                continue
            pi = idx.tris[t][0]
            q, w = _closest_on_triangle(p, idx.positions[pi[0]], idx.positions[pi[1]], idx.positions[pi[2]])
            dd = _dist(p, q)
            if best is None or dd < best[0]:
                best = (dd, t, q, w)
        if best is not None:
            d, t, q, w = best
            tol = fast_tol if fast_tol is not None else 1e-3 * idx.radius
            if d <= tol:
                return _surface_sample(idx, q, t, w)

    def accept(t):
        if material is not None and mats[t] != material:
            return False
        if near_normal is not None and _dot(fn[t], near_normal) < 0.0:
            return False
        return True

    r = _nearest(idx, p, accept, max_dist)
    if r is None and near_normal is not None:
        r = _nearest(idx, p, (lambda t: mats[t] == material) if material is not None else None, max_dist)
    if r is None:
        return None
    q, t, w = r
    return _surface_sample(idx, q, t, w)


def _fill_seams(idx: MeshIndex, pts: list[dict], closed: bool, iters: int = 14) -> list[dict]:
    """Insert seam points (with ``uv_in``) where consecutive surface samples are
    not UV-adjacent; the crossing is found by bisection along the chord."""
    if len(pts) < 2:
        return pts
    T = _topo(idx)
    conn = T.uv_connected
    out = []
    for (i, j) in _segments(pts, closed):
        a, b = pts[i], pts[j]
        out.append(a)
        ta, tb = a.get("tri", -1), b.get("tri", -1)
        if ta < 0 or tb < 0 or conn(ta, tb):
            continue
        lo, hi = 0.0, 1.0
        hit_a, hit_b = a, b
        for _ in range(iters):
            mid = (lo + hi) / 2
            sp = _snap(idx, _lerp3(a["pos"], b["pos"], mid), None, a["normal"],
                       hint_tri=hit_a["tri"], fast_tol=0.05 * _dist(a["pos"], b["pos"]) + 1e-6)
            if sp is None:
                break
            if conn(hit_a["tri"], sp["tri"]):
                lo, hit_a = mid, sp
            else:
                hi, hit_b = mid, sp
        if conn(hit_a["tri"], hit_b["tri"]):
            continue  # false alarm (faces too far apart for the local search)
        # seam point = hit_b, with the UV it has in hit_a's triangle
        t = hit_a["tri"]
        pi = idx.tris[t][0]
        q, w = _closest_on_triangle(hit_b["pos"], *(idx.positions[k] for k in pi))
        sa = _surface_sample(idx, q, t, w)
        s = dict(hit_b)
        if _uv_differs(sa["uv"], s["uv"]):
            s["uv_in"] = sa["uv"]
        if sa["material"] != s["material"]:
            s["material_in"] = sa["material"]
        if hit_a is not a and _dist(hit_a["pos"], s["pos"]) > 1e-9:
            out.append(hit_a)
        if "uv_in" in s or "material_in" in s:
            out.append(s)
    if not closed:
        out.append(pts[-1])
    return out


def _tangents(pts: list[dict], closed: bool) -> list[Vec3]:
    n = len(pts)
    out = []
    for i in range(n):
        if closed:
            a, b = pts[(i - 1) % n]["pos"], pts[(i + 1) % n]["pos"]
        else:
            a, b = pts[max(i - 1, 0)]["pos"], pts[min(i + 1, n - 1)]["pos"]
        out.append(_norm(_sub(b, a)))
    return out


def offset_chain(idx: MeshIndex, chain, distance: float, spacing: float | None = None,
                 steps: int | None = None, same_material: bool = True, seams: bool = True) -> dict:
    """Offset a chain sideways along the surface by ``distance`` (world units).

    Positive = to the left of the walking direction seen from outside
    (direction normal x tangent). Each point walks in ``steps`` sub-steps,
    re-projected onto the surface (same texture set, facing the same way), so
    it follows curvature. The chain is first resampled at ``spacing`` (default
    ~ chain length / 200, at most |distance|). Seam points are re-inserted, so
    ``split_by_uv`` still works.
    """
    pts = _pts(chain)
    closed = _closed(chain)
    if spacing is None:
        L = chain_length(chain)
        spacing = max(L / 200.0, 1e-9)
        if distance:
            spacing = min(spacing, max(abs(distance), L / 2000.0))
    base = resample(chain, spacing, keep_seams=False)["points"] if len(pts) > 1 else pts
    tang = _tangents(base, closed)
    if steps is None:
        steps = max(1, int(math.ceil(abs(distance) / (0.02 * max(idx.radius, 1e-9)))))
    out = []
    for p, tg in zip(base, tang):
        cur = p
        mat = p.get("material") if same_material else None
        for _ in range(steps):
            n = cur["normal"]
            side = _norm(_cross(n, tg))
            target = _add3(cur["pos"], side, distance / steps)
            sp = _snap(idx, target, mat, n, max_dist=abs(distance) * 2 + 1e-9,
                       hint_tri=cur.get("tri"), fast_tol=0.2 * abs(distance) / steps)
            if sp is None:
                break
            # keep the tangent perpendicular to the new normal
            tg = _norm(_sub(tg, tuple(c * _dot(tg, sp["normal"]) for c in sp["normal"])))
            cur = sp
        out.append(cur)
    if seams:
        out = _fill_seams(idx, out, closed)
    res = {"points": out, "closed": closed, "uv_exact": True,
           "kind": (chain.get("kind", "") if isinstance(chain, dict) else "") + "+offset"}
    res["length"] = chain_length(res)
    return res


def _add3(a: Vec3, d: Vec3, s: float) -> Vec3:
    return (a[0] + d[0] * s, a[1] + d[1] * s, a[2] + d[2] * s)


def rivets(idx: MeshIndex, chain, spacing: float, offset: float = 0.0,
           start_offset: float | None = None, end_offset: float | None = None) -> list[dict]:
    """Rivet centres every ``spacing`` (3D arc length) along a chain.

    ``offset`` shifts the row sideways on the surface (see ``offset_chain``).
    Open chains: the row is centred (equal margins) unless ``start_offset`` /
    ``end_offset`` are given. Closed chains: evenly spread around the loop
    (spacing adjusted by < half a step). Returns plain samples
    (pos, normal, uv, tri, material).
    """
    if offset:
        chain = offset_chain(idx, chain, offset, seams=False)
    closed = _closed(chain)
    L = chain_length(chain)
    if L <= 0:
        return []
    if closed:
        r = resample(chain, spacing, keep_seams=False, start_offset=start_offset or 0.0)
    else:
        if start_offset is None and end_offset is None:
            n = int(math.floor(L / spacing + 1e-9))
            start = (L - n * spacing) / 2
        else:
            start = start_offset or 0.0
        r = resample(chain, spacing, keep_seams=False, exact=True, start_offset=start,
                     end_offset=end_offset or 0.0)
    out = []
    for p in r["points"]:
        # re-project: interpolated samples may sit on a chord or straddle a UV seam
        sp = _snap(idx, p["pos"], p.get("material") or None, p.get("normal"),
                   hint_tri=p.get("tri", -1), fast_tol=0.02 * spacing + 1e-6)
        if sp is None:
            sp = p
        out.append(_plain(sp, sp.get("uv"), sp.get("tri", -1), sp.get("material", "")))
    return out


def surface_polyline(idx: MeshIndex, points: Sequence[Sequence[float]], spacing: float | None = None,
                     closed: bool = False, material=None) -> dict:
    """Chain from arbitrary 3D control points (e.g. chosen by an LLM): densified
    with straight segments, snapped to the surface, seams annotated."""
    ctrl = [tuple(float(c) for c in p) for p in points]
    if closed and ctrl:
        ctrl = ctrl + [ctrl[0]]
    if spacing is None:
        L = sum(_dist(a, b) for a, b in zip(ctrl, ctrl[1:]))
        spacing = max(L / 200.0, 1e-9)
    dense = []
    for a, b in zip(ctrl, ctrl[1:]):
        k = max(1, int(math.ceil(_dist(a, b) / spacing)))
        for j in range(k):
            dense.append(_lerp3(a, b, j / k))
    if not closed and ctrl:
        dense.append(ctrl[-1])
    if not dense and ctrl:
        dense = ctrl[:1]
    mm = _matcher(material)
    mats = idx.materials
    acc = (lambda t: mm(mats[t])) if mm is not None else None
    out = []
    for p in dense:
        r = _nearest(idx, p, acc)
        if r is None:
            continue
        q, t, w = r
        out.append(_surface_sample(idx, q, t, w))
    out = _fill_seams(idx, out, closed)
    res = {"points": out, "closed": closed, "kind": "polyline", "uv_exact": True}
    res["length"] = chain_length(res)
    return res
