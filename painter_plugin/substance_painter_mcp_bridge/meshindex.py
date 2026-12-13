"""Pure-Python mesh lookup used to place strokes precisely.

Painter's Python API has no access to mesh geometry, but it can export the
current mesh (``export.export_mesh``). This module parses that OBJ and answers
the two questions stroke placement needs:

* ``uv_to_surface(u, v)``  -> world position + normal for a UV coordinate
* ``nearest_surface(p)``   -> closest surface point + normal for a world point

No numpy (Painter's bundled Python does not ship it), so lookups go through
uniform grids. Indexing a ~100k triangle mesh takes a second or two and is
cached per project by the caller.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

Vec3 = tuple[float, float, float]


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _mul(a: Vec3, s: float) -> Vec3:
    return (a[0] * s, a[1] * s, a[2] * s)


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _norm(a: Vec3) -> Vec3:
    n = math.sqrt(_dot(a, a))
    return (a[0] / n, a[1] / n, a[2] / n) if n > 1e-20 else (0.0, 0.0, 1.0)


@dataclass
class SurfacePoint:
    position: Vec3
    normal: Vec3
    uv: tuple[float, float] | None = None
    triangle: int = -1

    def as_dict(self) -> dict:
        d = {
            "position": [round(c, 6) for c in self.position],
            "normal": [round(c, 6) for c in self.normal],
            "triangle": self.triangle,
        }
        if self.uv is not None:
            d["uv"] = [round(c, 6) for c in self.uv]
        return d


class MeshIndex:
    """Triangles with positions, UVs and normals, plus UV and 3D grids."""

    def __init__(
        self,
        positions: list[Vec3],
        uvs: list[tuple[float, float]],
        normals: list[Vec3],
        tris: list[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]],
        uv_grid: int = 256,
        materials: list[str] | None = None,
        groups: list[str] | None = None,
    ):
        #: per-triangle material (= Painter texture set) name; UVs only mean
        #: something within one texture set, so UV lookups filter on it.
        self.materials = materials or [""] * len(tris)
        #: the material names exactly as the OBJ wrote them (``usemtl``); ``materials`` may be
        #: renamed to Painter's texture-set names by apply_material_map
        self.obj_materials = list(self.materials)
        self.material_names = sorted(set(self.materials))
        self.material_map: dict[str, str] = {}
        #: per-triangle OBJ group/object name (``g``/``o`` lines), "" if none
        self.groups = groups or [""] * len(tris)
        self.group_names = sorted(set(self.groups))
        self.positions = positions
        self.uvs = uvs
        self.normals = normals
        # each tri: (pos idx x3, uv idx x3 (-1 if none), normal idx x3 (-1 if none))
        self.tris = tris
        self.face_normals = []
        for (pi, _ti, _ni) in tris:
            a, b, c = (positions[i] for i in pi)
            self.face_normals.append(_norm(_cross(_sub(b, a), _sub(c, a))))
        self._uv_grid_n = uv_grid
        self._uv_cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        self._build_uv_grid()
        self._build_3d_grid()

    # -- construction ------------------------------------------------------

    @classmethod
    def from_obj(cls, path: str) -> MeshIndex:
        positions: list[Vec3] = []
        uvs: list[tuple[float, float]] = []
        normals: list[Vec3] = []
        tris = []
        mats: list[str] = []
        grps: list[str] = []
        current = ""
        group = ""
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.startswith("v "):
                    p = line.split()
                    positions.append((float(p[1]), float(p[2]), float(p[3])))
                elif line.startswith("vt "):
                    p = line.split()
                    uvs.append((float(p[1]), float(p[2])))
                elif line.startswith("vn "):
                    p = line.split()
                    normals.append((float(p[1]), float(p[2]), float(p[3])))
                elif line.startswith(("g ", "o ")):
                    group = line[2:].strip()
                elif line.startswith("usemtl "):
                    current = line.split(None, 1)[1].strip()
                elif line.startswith("f "):
                    corners = []
                    for tok in line.split()[1:]:
                        parts = tok.split("/")
                        vi = _obj_index(parts[0], len(positions))
                        ti = _obj_index(parts[1], len(uvs)) if len(parts) > 1 and parts[1] else -1
                        ni = _obj_index(parts[2], len(normals)) if len(parts) > 2 and parts[2] else -1
                        corners.append((vi, ti, ni))
                    for k in range(1, len(corners) - 1):  # fan triangulation
                        a, b, c = corners[0], corners[k], corners[k + 1]
                        tris.append(((a[0], b[0], c[0]), (a[1], b[1], c[1]), (a[2], b[2], c[2])))
                        mats.append(current)
                        grps.append(group)
        if not tris:
            raise ValueError(f"No faces found in {path}")
        return cls(positions, uvs, normals, tris, materials=mats, groups=grps)

    def _build_uv_grid(self) -> None:
        n = self._uv_grid_n
        for t, (_pi, ti, _ni) in enumerate(self.tris):
            if ti[0] < 0:
                continue
            us = [self.uvs[i][0] for i in ti]
            vs = [self.uvs[i][1] for i in ti]
            x0, x1 = math.floor(min(us) * n), math.floor(max(us) * n)
            y0, y1 = math.floor(min(vs) * n), math.floor(max(vs) * n)
            if (x1 - x0 + 1) * (y1 - y0 + 1) > 4096:  # degenerate / huge UV tri
                x1, y1 = min(x1, x0 + 63), min(y1, y0 + 63)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    self._uv_cells[(x, y)].append(t)

    def _build_3d_grid(self) -> None:
        xs = [p[0] for p in self.positions]
        ys = [p[1] for p in self.positions]
        zs = [p[2] for p in self.positions]
        self.bbox_min: Vec3 = (min(xs), min(ys), min(zs))
        self.bbox_max: Vec3 = (max(xs), max(ys), max(zs))
        ext = _sub(self.bbox_max, self.bbox_min)
        self.radius = 0.5 * math.sqrt(_dot(ext, ext))
        # ~ cube-root(tris) cells per axis on the longest side
        cells = max(4, min(128, int(round(len(self.tris) ** (1 / 3) * 1.5))))
        self._cell = max(max(ext) / cells, 1e-9)
        self._grid3: dict[tuple[int, int, int], list[int]] = defaultdict(list)
        for t, (pi, _ti, _ni) in enumerate(self.tris):
            ps = [self.positions[i] for i in pi]
            lo = self._cell_of((min(p[0] for p in ps), min(p[1] for p in ps), min(p[2] for p in ps)))
            hi = self._cell_of((max(p[0] for p in ps), max(p[1] for p in ps), max(p[2] for p in ps)))
            for x in range(lo[0], hi[0] + 1):
                for y in range(lo[1], hi[1] + 1):
                    for z in range(lo[2], hi[2] + 1):
                        self._grid3[(x, y, z)].append(t)

    def _cell_of(self, p: Vec3) -> tuple[int, int, int]:
        c = self._cell
        m = self.bbox_min
        return (int((p[0] - m[0]) // c), int((p[1] - m[1]) // c), int((p[2] - m[2]) // c))

    # -- queries -----------------------------------------------------------

    def _normal_at(self, t: int, w: tuple[float, float, float]) -> Vec3:
        ni = self.tris[t][2]
        if ni[0] >= 0 and self.normals:
            n = (0.0, 0.0, 0.0)
            for k in range(3):
                n = _add(n, _mul(self.normals[ni[k]], w[k]))
            return _norm(n)
        return self.face_normals[t]

    def uv_to_surface(
        self, u: float, v: float, material: str | None = None
    ) -> SurfacePoint | None:
        """Surface point whose UV is (u, v), or None if (u, v) is not on any island.

        ``material`` restricts the search to one texture set, since different
        texture sets reuse the same UV space.
        """
        n = self._uv_grid_n
        cand = self._uv_cells.get((math.floor(u * n), math.floor(v * n)), ())
        best = None
        for t in cand:
            if material is not None and self.materials[t] != material:
                continue
            ti = self.tris[t][1]
            a, b, c = (self.uvs[i] for i in ti)
            w = _barycentric_2d((u, v), a, b, c)
            if w is None:
                continue
            slack = min(w)
            if best is None or slack > best[0]:
                best = (slack, t, w)
            if slack >= 0:
                break
        if best is None or best[0] < -1e-4:
            return None
        _, t, w = best
        pi = self.tris[t][0]
        pos = (0.0, 0.0, 0.0)
        for k in range(3):
            pos = _add(pos, _mul(self.positions[pi[k]], w[k]))
        return SurfacePoint(pos, self._normal_at(t, w), (u, v), t)

    def nearest_surface(self, p: Vec3, max_rings: int | None = None) -> SurfacePoint | None:
        """Closest point on the mesh to ``p`` (searches outward through grid rings).

        The search stops once no cell outside the rings searched can hold anything closer.
        That bound used to be ``ring * cell + distance to the bounding box``, which overstates
        it for a point outside the box (the two distances combine in quadrature, not by
        adding), so points off the mesh stopped at the first triangle near the clamped cell:
        different far points came back as the same, not the nearest, surface point."""
        hi = self._cell_of(self.bbox_max)
        c = tuple(min(max(v, 0), h) for v, h in zip(self._cell_of(p), hi))
        if max_rings is None:
            max_rings = max(hi) + 1
        best: tuple[float, int, Vec3, tuple[float, float, float]] | None = None
        seen: set[int] = set()
        for ring in range(max_rings + 1):
            for cell in self._shell(c, ring, hi):
                for t in self._grid3.get(cell, ()):
                    if t in seen:
                        continue
                    seen.add(t)
                    a, b, cc = (self.positions[i] for i in self.tris[t][0])
                    q, w = _closest_on_triangle(p, a, b, cc)
                    d = _dot(_sub(q, p), _sub(q, p))
                    if best is None or d < best[0]:
                        best = (d, t, q, w)
            if best is not None and math.sqrt(best[0]) <= self._unseen_bound(p, c, ring, hi):
                break
        if best is None:
            return None
        _, t, q, w = best
        uv = None
        ti = self.tris[t][1]
        if ti[0] >= 0:
            uv = (
                sum(self.uvs[ti[k]][0] * w[k] for k in range(3)),
                sum(self.uvs[ti[k]][1] * w[k] for k in range(3)),
            )
        return SurfacePoint(q, self._normal_at(t, w), uv, t)

    @staticmethod
    def _shell(c, ring: int, hi):
        """Grid cells at Chebyshev distance ``ring`` from cell ``c``, inside the grid."""
        rng = [range(max(c[k] - ring, 0), min(c[k] + ring, hi[k]) + 1) for k in range(3)]
        for x in rng[0]:
            for y in rng[1]:
                if ring == 0 or abs(x - c[0]) == ring or abs(y - c[1]) == ring:
                    for z in rng[2]:
                        yield (x, y, z)
                else:
                    for z in (c[2] - ring, c[2] + ring):
                        if 0 <= z <= hi[2]:
                            yield (x, y, z)

    def _unseen_bound(self, p: Vec3, c, ring: int, hi) -> float:
        """Lower bound of the distance from ``p`` to any grid cell further than ``ring`` from
        cell ``c``: the nearest of the (up to six) slabs of the grid beyond the searched cube."""
        m, s = self.bbox_min, self._cell
        best = math.inf
        for k in range(3):
            for lo_k, hi_k in ((0, c[k] - ring - 1), (c[k] + ring + 1, hi[k])):
                if lo_k > hi_k:
                    continue
                d2 = 0.0
                for j in range(3):
                    a, b = (lo_k, hi_k) if j == k else (0, hi[j])
                    lo, up = m[j] + a * s, m[j] + (b + 1) * s
                    g = lo - p[j] if p[j] < lo else (p[j] - up if p[j] > up else 0.0)
                    d2 += g * g
                best = min(best, math.sqrt(d2))
        return best

    def _clamp_to_bbox(self, p: Vec3) -> Vec3:
        return tuple(min(max(p[k], self.bbox_min[k]), self.bbox_max[k]) for k in range(3))

    def groups_by_material(self) -> dict[str, set[str]]:
        """OBJ material -> the OBJ groups (mesh names) that have faces in it."""
        out: dict[str, set[str]] = defaultdict(set)
        for m, g in zip(self.obj_materials, self.groups):
            out[m].add(g)
        return dict(out)

    def apply_material_map(self, mapping: dict[str, str]) -> None:
        """Rename per-triangle materials from the OBJ's names to Painter's texture-set names
        (see material_map). Always starts from the OBJ names, so a new map replaces the old."""
        self.material_map = dict(mapping)
        self.materials = [mapping.get(m, m) for m in self.obj_materials]
        self.material_names = sorted(set(self.materials))

    def summary(self) -> dict:
        return {
            "triangles": len(self.tris),
            "vertices": len(self.positions),
            "has_uvs": bool(self.uvs),
            "materials": self.material_names,
            "bbox_min": list(self.bbox_min),
            "bbox_max": list(self.bbox_max),
        }


def _norm_name(name: str) -> str:
    """Mesh names as exporters mangle them: case, spaces, dots and dashes become one form."""
    return "".join(ch if ch.isalnum() else "_" for ch in str(name).strip().lower()).strip("_")


def material_map(groups_by_material: dict[str, set[str]] | dict[str, list[str]],
                 texture_sets: dict[str, list[str]]) -> tuple[dict[str, str], dict[str, str]]:
    """Which Painter texture set each OBJ material is.

    Painter's mesh export writes ``usemtl <material>`` with the material name the mesh was
    imported with (often "DefaultMaterial"), not the texture set's current name: a set renamed
    after import keeps the old material in the OBJ. So materials are matched by what they hold:
    the texture set whose meshes (``TextureSet.all_mesh_names``) the material's OBJ groups are.

    Order of evidence: most shared meshes (exact names, then names compared case- and
    punctuation-blind); the same name; and when exactly one material and one texture set are
    left over, those two. Returns ({obj material: texture set}, {obj material: why unmapped}).
    """
    sets = {str(k): list(v or ()) for k, v in texture_sets.items()}
    mats = {str(k): set(v or ()) for k, v in groups_by_material.items()}
    out: dict[str, str] = {}
    for m, groups in mats.items():
        best, tie = None, False
        for key in (lambda n: n, _norm_name):
            mine = {key(g) for g in groups if g}
            scores = {t: len(mine & {key(n) for n in names}) for t, names in sets.items()}
            top = max(scores.values(), default=0)
            if top:
                winners = [t for t, n in scores.items() if n == top]
                best, tie = (winners[0], False) if len(winners) == 1 else (None, True)
                break
        if best is None and m in sets:
            best = m
        if best is not None:
            out[m] = best
        elif tie:
            out[m] = None  # type: ignore[assignment]  # resolved below if possible
    unmapped = {m: "" for m in mats if out.get(m) is None}
    for m in unmapped:
        out.pop(m, None)
    left_sets = [t for t in sets if t not in out.values()]
    if len(unmapped) == 1 and len(left_sets) == 1:
        out[next(iter(unmapped))] = left_sets[0]
        unmapped = {}
    for m in unmapped:
        unmapped[m] = (f"no texture set holds the meshes of OBJ material {m!r} and none is named "
                       f"so (texture sets: {sorted(sets)})")
    return out, unmapped


def _obj_index(tok: str, count: int) -> int:
    i = int(tok)
    return i - 1 if i > 0 else count + i


def _barycentric_2d(p, a, b, c) -> tuple[float, float, float] | None:
    v0 = (b[0] - a[0], b[1] - a[1])
    v1 = (c[0] - a[0], c[1] - a[1])
    v2 = (p[0] - a[0], p[1] - a[1])
    den = v0[0] * v1[1] - v1[0] * v0[1]
    if abs(den) < 1e-18:
        return None
    w1 = (v2[0] * v1[1] - v1[0] * v2[1]) / den
    w2 = (v0[0] * v2[1] - v2[0] * v0[1]) / den
    return (1.0 - w1 - w2, w1, w2)


def _closest_on_triangle(p: Vec3, a: Vec3, b: Vec3, c: Vec3):
    """Ericson, Real-Time Collision Detection 5.1.5. Returns (point, barycentric)."""
    ab, ac, ap = _sub(b, a), _sub(c, a), _sub(p, a)
    d1, d2 = _dot(ab, ap), _dot(ac, ap)
    if d1 <= 0 and d2 <= 0:
        return a, (1.0, 0.0, 0.0)
    bp = _sub(p, b)
    d3, d4 = _dot(ab, bp), _dot(ac, bp)
    if d3 >= 0 and d4 <= d3:
        return b, (0.0, 1.0, 0.0)
    vc = d1 * d4 - d3 * d2
    if vc <= 0 and d1 >= 0 and d3 <= 0:
        v = d1 / (d1 - d3) if d1 != d3 else 0.0
        return _add(a, _mul(ab, v)), (1 - v, v, 0.0)
    cp = _sub(p, c)
    d5, d6 = _dot(ab, cp), _dot(ac, cp)
    if d6 >= 0 and d5 <= d6:
        return c, (0.0, 0.0, 1.0)
    vb = d5 * d2 - d1 * d6
    if vb <= 0 and d2 >= 0 and d6 <= 0:
        w = d2 / (d2 - d6) if d2 != d6 else 0.0
        return _add(a, _mul(ac, w)), (1 - w, 0.0, w)
    va = d3 * d6 - d5 * d4
    if va <= 0 and (d4 - d3) >= 0 and (d5 - d6) >= 0:
        den_e = (d4 - d3) + (d5 - d6)
        w = (d4 - d3) / den_e if den_e else 0.0
        return _add(b, _mul(_sub(c, b), w)), (0.0, 1 - w, w)
    total = va + vb + vc
    if abs(total) < 1e-30:  # degenerate triangle
        return a, (1.0, 0.0, 0.0)
    den = 1.0 / total
    v, w = vb * den, vc * den
    return _add(a, _add(_mul(ab, v), _mul(ac, w))), (1 - v - w, v, w)


# ---------------------------------------------------------------------------
# camera maths. Painter: Y up, camera looks down -Z at rotation 0, and
# rotation = [x, y, z] degrees composed as R = Rx(x) * Ry(y) (roll left at 0).
# The composition order was measured live on 12.2 by pointing the camera with
# both candidate orders and checking which one kept the mesh centred.
# ---------------------------------------------------------------------------


def camera_angles_for_direction(forward: Vec3) -> tuple[float, float]:
    """(x_deg, y_deg) rotation so that the camera looks along ``forward``."""
    f = _norm(forward)
    x = math.degrees(math.atan2(f[1], -f[2]))
    y = math.degrees(math.atan2(-f[0], math.sqrt(f[1] * f[1] + f[2] * f[2])))
    return x, y


def camera_basis(x_deg: float, y_deg: float) -> tuple[Vec3, Vec3, Vec3]:
    """(right, up, forward) for rotation [x, y, 0] with R = Rx(x) * Ry(y)."""
    p, y = math.radians(x_deg), math.radians(y_deg)
    right = (math.cos(y), math.sin(y) * math.sin(p), -math.sin(y) * math.cos(p))
    up = (0.0, math.cos(p), math.sin(p))
    forward = (-math.sin(y), math.cos(y) * math.sin(p), -math.cos(y) * math.cos(p))
    return right, up, forward


def project_ortho(
    p: Vec3, center: Vec3, right: Vec3, up: Vec3, ortho_height: float, width: float, height: float
) -> tuple[float, float]:
    """World point -> viewport pixel for an orthographic camera centred on ``center``.

    ``ortho_height`` is the world height spanned by the viewport (verified live
    on 12.2 against exported texture pixels).
    """
    s = height / ortho_height
    d = _sub(p, center)
    return (width / 2 + _dot(d, right) * s, height / 2 - _dot(d, up) * s)


def mean_normal(normals: Iterable[Vec3]) -> Vec3:
    acc = (0.0, 0.0, 0.0)
    for n in normals:
        acc = _add(acc, n)
    return _norm(acc)


def angle_deg(a: Vec3, b: Vec3) -> float:
    return math.degrees(math.acos(max(-1.0, min(1.0, _dot(_norm(a), _norm(b))))))


def distance(a: Vec3, b: Vec3) -> float:
    d = _sub(a, b)
    return math.sqrt(_dot(d, d))


def densify(
    points: list[tuple[float, ...]], step: float, dims: int = 2, smooth: bool = True
) -> list[tuple[float, ...]]:
    """Resample a polyline so consecutive samples are <= ``step`` apart.

    The first ``dims`` values are coordinates; any further values (pressure) are
    interpolated linearly. With ``smooth`` the curve is a Catmull-Rom spline
    through the control points, so a handful of LLM-provided points give a
    smooth stroke; otherwise straight segments.
    """
    if len(points) < 2:
        return list(points)
    out: list[tuple[float, ...]] = []
    n = len(points)
    for i in range(n - 1):
        p0 = points[max(i - 1, 0)]
        p1, p2 = points[i], points[i + 1]
        p3 = points[min(i + 2, n - 1)]
        seg = math.sqrt(sum((p2[d] - p1[d]) ** 2 for d in range(dims)))
        k = max(1, int(math.ceil(seg / step)))
        for j in range(k):
            t = j / k
            t2, t3 = t * t, t * t * t
            if smooth:
                xy = [
                    0.5 * (2 * p1[d] + (-p0[d] + p2[d]) * t
                           + (2 * p0[d] - 5 * p1[d] + 4 * p2[d] - p3[d]) * t2
                           + (-p0[d] + 3 * p1[d] - 3 * p2[d] + p3[d]) * t3)
                    for d in range(dims)
                ]
            else:
                xy = [p1[d] + (p2[d] - p1[d]) * t for d in range(dims)]
            extra = [p1[d] + (p2[d] - p1[d]) * t for d in range(dims, len(p1))]
            out.append(tuple(xy + extra))
    out.append(tuple(points[-1]))
    return out
