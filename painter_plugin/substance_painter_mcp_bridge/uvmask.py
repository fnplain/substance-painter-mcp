"""Vector-to-UV mask rasterizer.

Turns 3D line work (chains from ``geometry``) and dots (rivets) into a
black/white bitmap at texture-set resolution, then wires it into a layer mask
through a fill effect. Widths are given in world units and converted per UV
piece with the local texel density, so a 2 cm panel line is 2 cm wide on every
UV island, whatever its scale.

Pure-Python geometry; rendering uses QPainter (antialiased, round caps/joins).
Every piece of line is clipped to (a slightly dilated copy of) its own UV
island so lines never bleed into neighbouring islands in the atlas.
"""
from __future__ import annotations

import math
import os
import tempfile
import time
from typing import Any, Iterable

from . import geometry as geo
from .meshindex import MeshIndex


# ---------------------------------------------------------------------------
# texel density
# ---------------------------------------------------------------------------


def tri_ratio(idx: MeshIndex, t: int) -> float:
    """UV units per world unit on triangle t (sqrt of area ratio)."""
    pi, ti, _ni = idx.tris[t]
    if min(ti) < 0:
        return 0.0
    pa, pb, pc = (idx.positions[i] for i in pi)
    ua, ub, uc = (idx.uvs[i] for i in ti)
    e1 = [pb[i] - pa[i] for i in range(3)]
    e2 = [pc[i] - pa[i] for i in range(3)]
    cx = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
    wa = 0.5 * math.sqrt(cx[0] ** 2 + cx[1] ** 2 + cx[2] ** 2)
    ua_ = 0.5 * abs((ub[0] - ua[0]) * (uc[1] - ua[1]) - (uc[0] - ua[0]) * (ub[1] - ua[1]))
    if wa <= 1e-12:
        return 0.0
    return math.sqrt(ua_ / wa)


def _piece_ratio(idx: MeshIndex, piece: list[dict]) -> float:
    """Robust UV/world scale for a polyline piece: median of segment ratios,
    falling back to the triangles it lies on."""
    rs = []
    for p, q in zip(piece, piece[1:]):
        dw = geo._dist(p["pos"], q["pos"])
        if dw > 1e-9 and p.get("uv") and q.get("uv"):
            du = math.hypot(q["uv"][0] - p["uv"][0], q["uv"][1] - p["uv"][1])
            if du > 0:
                rs.append(du / dw)
    tr = [tri_ratio(idx, p["tri"]) for p in piece if p.get("tri", -1) >= 0]
    tr = [r for r in tr if r > 0]
    # segment ratios follow the line direction (anisotropic UVs); triangle
    # ratio is isotropic. Use the triangle ratio for width (perpendicular).
    if tr:
        tr.sort()
        return tr[len(tr) // 2]
    if rs:
        rs.sort()
        return rs[len(rs) // 2]
    return 0.0


# ---------------------------------------------------------------------------
# items
# ---------------------------------------------------------------------------


def lines_from_chains(idx: MeshIndex, chains, width: float = 0.0, side: str = "both",
                      value: float = 1.0, max_uv_jump: float = 0.05,
                      width_px: float | None = None) -> list[dict]:
    """Chains -> line items. ``width`` is in world units (Painter's scene units: cm for FBX);
    ``width_px`` instead gives a constant width in texels."""
    if isinstance(chains, dict):
        chains = [chains]
    out = []
    for c in chains:
        for piece in geo.split_by_uv(c, max_uv_jump, side, idx):
            if len(piece) < 2:
                continue
            r = _piece_ratio(idx, piece)
            if r <= 0:
                continue
            uv = [(p["uv"][0], p["uv"][1]) for p in piece]
            # safety net: never draw a straight UV chord longer than max_uv_jump (a bad seam
            # point would otherwise paint a long stray line across other surfaces of the island)
            runs, cur = [], [0]
            for k in range(1, len(uv)):
                if math.hypot(uv[k][0] - uv[k - 1][0], uv[k][1] - uv[k - 1][1]) > max_uv_jump:
                    runs.append(cur)
                    cur = []
                cur.append(k)
            runs.append(cur)
            for run in runs:
                if len(run) < 2:
                    continue
                out.append({
                    "kind": "line",
                    "material": piece[run[0]].get("material", ""),
                    "uv": [uv[k] for k in run],
                    "width_uv": width * r,
                    "width_px": width_px,
                    "tri": piece[run[len(run) // 2]].get("tri", -1),
                    "value": value,
                })
    return out


def dots_from_points(idx: MeshIndex, points: Iterable[dict], diameter: float = 0.0,
                     value: float = 1.0, shape: str = "circle",
                     diameter_px: float | None = None) -> list[dict]:
    """Surface samples (e.g. ``geometry.rivets``) -> dot items."""
    out = []
    for p in points:
        t = p.get("tri", -1)
        if t < 0 or not p.get("uv"):
            continue
        r = tri_ratio(idx, t)
        if r <= 0 and not diameter_px:
            continue
        out.append({
            "kind": "dot",
            "material": p.get("material", ""),
            "uv": (p["uv"][0], p["uv"][1]),
            "width_uv": diameter * r,
            "width_px": diameter_px,
            "tri": t,
            "value": value,
            "shape": shape,
        })
    return out


# ---------------------------------------------------------------------------
# island clip paths
# ---------------------------------------------------------------------------


class _Islands:
    def __init__(self, idx: MeshIndex):
        self.idx = idx
        self.island = geo.uv_islands(idx)
        self._paths: dict[tuple[int, int, float], Any] = {}
        self._members: dict[int, list[int]] | None = None

    def members(self, isl: int) -> list[int]:
        if self._members is None:
            m: dict[int, list[int]] = {}
            for t, i in enumerate(self.island):
                m.setdefault(i, []).append(t)
            self._members = m
        return self._members.get(isl, [])

    def path(self, isl: int, res: int, pad_px: float):
        key = (isl, res, pad_px)
        if key in self._paths:
            return self._paths[key]
        from PySide6 import QtCore, QtGui

        idx = self.idx
        p = QtGui.QPainterPath()
        p.setFillRule(QtCore.Qt.WindingFill)
        for t in self.members(isl):
            ti = idx.tris[t][1]
            if min(ti) < 0:
                continue
            pts = [idx.uvs[i] for i in ti]
            poly = QtGui.QPolygonF([QtCore.QPointF(u * res, (1 - v) * res) for u, v in pts])
            p.addPolygon(poly)
            p.closeSubpath()
        p = p.simplified()
        if pad_px > 0:
            st = QtGui.QPainterPathStroker()
            st.setWidth(2 * pad_px)
            st.setJoinStyle(QtCore.Qt.RoundJoin)
            p = p.united(st.createStroke(p)).simplified()
        self._paths[key] = p
        return p


_ISLANDS: dict[int, _Islands] = {}


def _islands(idx: MeshIndex) -> _Islands:
    k = id(idx)
    if k not in _ISLANDS:
        _ISLANDS.clear()
        _ISLANDS[k] = _Islands(idx)
    return _ISLANDS[k]


# ---------------------------------------------------------------------------
# rasterize
# ---------------------------------------------------------------------------


def rasterize(idx: MeshIndex, items: list[dict], resolution: int, material: str,
              clip_islands: bool = True, pad_px: float = 2.0, min_width_px: float = 1.0,
              background: float = 0.0, base=None, supersample: int = 1):
    """Render items of one material into a Grayscale8 QImage (white on black).

    ``base``: optional QImage to draw over (to add to an existing mask).
    """
    from PySide6 import QtCore, QtGui

    out_res = int(resolution)
    ss = max(1, int(supersample))
    res = out_res * ss
    pad_px = pad_px * ss
    min_width_px = min_width_px * ss
    if base is not None and ss > 1:
        base = base.scaled(res, res, QtCore.Qt.IgnoreAspectRatio, QtCore.Qt.SmoothTransformation)
    if base is not None:
        img = base.convertToFormat(QtGui.QImage.Format_Grayscale8)
    else:
        img = QtGui.QImage(res, res, QtGui.QImage.Format_Grayscale8)
        g = int(round(max(0.0, min(1.0, background)) * 255))
        img.fill(QtGui.QColor(g, g, g))
    painter = QtGui.QPainter(img)
    painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
    isl = _islands(idx) if clip_islands else None
    n = 0
    try:
        for it in items:
            if it.get("material", "") != material:
                continue
            w = it["width_px"] * ss if it.get("width_px") else it["width_uv"] * res
            w = max(w, min_width_px) if it["kind"] != "poly" else 0.0
            g = int(round(max(0.0, min(1.0, it.get("value", 1.0))) * 255))
            col = QtGui.QColor(g, g, g)
            if isl is not None and it.get("tri", -1) >= 0:
                painter.setClipPath(isl.path(isl.island[it["tri"]], res, pad_px))
            else:
                painter.setClipping(False)
            if it["kind"] == "poly":
                painter.setPen(QtGui.QPen(col, 0.75))  # tiny pen closes hairline gaps between pieces
                painter.setBrush(col)
                painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(u * res, (1 - v) * res) for u, v in it["uv"]]))
            elif it["kind"] == "line":
                pen = QtGui.QPen(col, w, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap, QtCore.Qt.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(QtCore.Qt.NoBrush)
                poly = QtGui.QPolygonF([QtCore.QPointF(u * res, (1 - v) * res) for u, v in it["uv"]])
                painter.drawPolyline(poly)
            else:
                painter.setPen(QtCore.Qt.NoPen)
                painter.setBrush(col)
                u, v = it["uv"]
                c = QtCore.QPointF(u * res, (1 - v) * res)
                r = w / 2
                if it.get("shape") == "square":
                    painter.drawRect(QtCore.QRectF(c.x() - r, c.y() - r, w, w))
                else:
                    painter.drawEllipse(c, r, r)
            n += 1
    finally:
        painter.end()
    if ss > 1:
        img = img.scaled(out_res, out_res, QtCore.Qt.IgnoreAspectRatio, QtCore.Qt.SmoothTransformation)
        img = img.convertToFormat(QtGui.QImage.Format_Grayscale8)
    return img, n


def default_dir() -> str:
    d = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_masks")
    os.makedirs(d, exist_ok=True)
    return d


def save(img, name: str, directory: str | None = None) -> str:
    d = directory or default_dir()
    os.makedirs(d, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)
    path = os.path.join(d, f"{safe}_{int(time.time() * 1000)}.png")
    if not img.save(path, "PNG"):
        raise RuntimeError(f"could not write {path}")
    return path


def overlap_report(idx: MeshIndex, items: list[dict], material: str, max_samples: int = 200000) -> dict:
    """Parts that share UV space with the drawn items (overlapping UVs).

    Paint in a texture shows on every surface mapped to that texel, so
    lines drawn on one part also appear on any part whose UVs overlap it.
    Returns {part: sample count} for parts other than the intended ones.
    """
    from .meshindex import _barycentric_2d

    isl = _islands(idx).island
    pts = []
    for it in items:
        if it.get("material", "") != material:
            continue
        own = isl[it["tri"]] if it.get("tri", -1) >= 0 else None
        uvs = it["uv"] if it["kind"] in ("line", "poly") else [it["uv"]]
        for uv in uvs:
            pts.append((uv, own, idx.groups[it["tri"]] if it.get("tri", -1) >= 0 else ""))
    # every drawn point used to be subsampled to 4000, which missed small overlaps (Q20):
    # points on the same 1/4096 UV cell and island are one test, so keep one of each and
    # subsample only past ``max_samples`` distinct cells
    uniq = {}
    for (u, v), own, own_part in pts:
        uniq.setdefault((math.floor(u * 4096), math.floor(v * 4096), own), ((u, v), own, own_part))
    pts = list(uniq.values())
    if len(pts) > max_samples:
        step = len(pts) / max_samples
        pts = [pts[int(i * step)] for i in range(max_samples)]
    n = idx._uv_grid_n
    hits: dict[str, int] = {}
    for (u, v), own, own_part in pts:
        seen = set()
        for t in idx._uv_cells.get((math.floor(u * n), math.floor(v * n)), ()):
            if idx.materials[t] != material or isl[t] == own or isl[t] in seen:
                continue
            ti = idx.tris[t][1]
            w = _barycentric_2d((u, v), *(idx.uvs[i] for i in ti))
            if w is None or min(w) < -1e-6:
                continue
            seen.add(isl[t])
            g = idx.groups[t]
            if g != own_part:
                hits[g] = hits.get(g, 0) + 1
    return dict(sorted(hits.items(), key=lambda kv: -kv[1]))
