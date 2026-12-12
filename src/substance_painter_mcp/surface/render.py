"""Offline renderer: the LLM's "eyes" on the mesh and its textures.

Pure numpy/scipy/PIL, no GPU. Typical use::

    mesh = load_obj("jet.obj")
    cam = Camera.preset(mesh, "top", px=1200)          # or Camera.ortho(...)
    gb = rasterize(mesh, cam)                           # z-buffered G-buffer
    img = shade(mesh, gb, mode="parts")                 # or "clay" / "texture"
    img = annotate(img, mesh, cam, gb)                  # world grid + part labels
    hit = pick(mesh, cam, gb, 600, 400)                 # what is under a pixel?

Conventions
-----------
* Pixel (x, y): x to the right, y down, pixel centres at (i + 0.5).
* ``Camera.project`` returns depth along the view direction; smaller = nearer.
* Textures: row 0 is v = 1, so texel (u * W, (1 - v) * H) (Painter convention).
* ``annotate`` pads the image with margins; a pixel (x, y) of the render is at
  (x + ANN_LEFT, y + ANN_TOP) in the annotated image (``pick(..., annotated=True)``
  takes annotated-image coordinates directly).
* Presets assume the model's up axis is +Y and its nose points to +Z (override
  with ``up=`` / ``forward=``). The aircraft's left is ``up x forward`` (+X).
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage

from .mesh import Mesh, load_obj

ANN_LEFT, ANN_TOP, ANN_RIGHT, ANN_BOTTOM = 64, 56, 24, 34
BACKGROUND = (0.80, 0.83, 0.87)
CLAY = (0.86, 0.84, 0.80)


def _unit(v):
    v = np.asarray(v, np.float64)
    return v / max(np.linalg.norm(v), 1e-12)


# ----------------------------------------------------------------------------
# Camera
# ----------------------------------------------------------------------------
@dataclass
class Camera:
    """Orthographic camera.

    ``forward`` is the viewing direction (from the eye into the scene), ``right``
    and ``up`` span the image plane (screen x grows along ``right``, screen y
    grows along ``-up``). ``scale`` is pixels per world unit.
    """

    forward: np.ndarray
    right: np.ndarray
    up: np.ndarray
    center: np.ndarray
    scale: float
    width: int
    height: int
    name: str = "custom"

    @classmethod
    def ortho(cls, direction, up, center, height_world, width_px, height_px, name="custom"):
        f = _unit(direction)
        upv = np.asarray(up, np.float64)
        if abs(np.dot(_unit(upv), f)) > 0.999:          # degenerate up: pick any orthogonal
            upv = np.array([0.0, 0.0, 1.0]) if abs(f[2]) < 0.9 else np.array([0.0, 1.0, 0.0])
        r = _unit(np.cross(f, upv))
        u = np.cross(r, f)
        return cls(f, r, u, np.asarray(center, np.float64), float(height_px) / float(height_world),
                   int(width_px), int(height_px), name)

    # Named views. Each entry: (view direction, screen-up). F = forward (+Z, Painter's front),
    # U = up (+Y), X = U x F (+X, Painter's right), L = the model's left (X, or -X when parts
    # named "... Left" sit on -X; only the three-quarter views use it).
    # The six axis views are Painter's and painter_capture_views': "right" puts the camera on
    # +X looking along -X (screen right = -Z), "left" on -X looking along +X (screen right =
    # +Z), "front" on +Z (screen right = +X), "back" on -Z (screen right = -X), "top" looks
    # down -Y (screen right = +X, front at the bottom), "bottom" looks up +Y (front at the top).
    PRESETS = {
        "top": ("-U", "-F"),
        "bottom": ("U", "F"),
        "left": ("X", "U"),
        "right": ("-X", "U"),
        "front": ("-F", "U"),
        "back": ("F", "U"),
        "three_quarter_front": ("-0.75F-0.75L-0.6U", "U"),
        "three_quarter_rear": ("0.75F+0.75L-0.6U", "U"),
    }
    ALIASES = {"3q_front": "three_quarter_front", "3/4 front": "three_quarter_front",
               "three-quarter front": "three_quarter_front", "3q_rear": "three_quarter_rear",
               "3/4 rear": "three_quarter_rear", "three-quarter rear": "three_quarter_rear",
               "rear": "back", "nose": "front", "above": "top", "below": "bottom"}

    @classmethod
    def preset(cls, mesh: Mesh, name: str, px: int = 1200, fit=None, margin: float = 1.06,
               up=(0, 1, 0), forward=(0, 0, 1), left=None, aspect: float | None = None):
        """Named view fitted to the mesh bounding box (or ``fit``).

        ``fit``: part name, list of part names, ``(lo, hi)`` box, or an (n, 3)
        point array. ``px`` is the longest image side; the other side follows the
        projected extent (``aspect`` = width / height forces it instead).
        ``left``: the model's left axis, for the three-quarter views; by default inferred
        from parts named "...Left"/"...Right" (models are often mirrored), else
        ``up x forward``. The axis views (left, right, front, back, top, bottom) are fixed
        to the world axes, as in Painter and painter_capture_views (see ``PRESETS``).
        The header written by :func:`annotate` always states the true world axes.
        """
        key = cls.ALIASES.get(name, name).replace("-", "_").replace(" ", "_")
        if key not in cls.PRESETS:
            raise ValueError(f"unknown preset {name!r}; choose from {sorted(cls.PRESETS)}")
        U, F = _unit(up), _unit(forward)
        L = _unit(left) if left is not None else _infer_left(mesh, U, F)
        basis = {"F": F, "U": U, "L": L, "X": _unit(np.cross(U, F))}

        def parse(expr):
            v, tok = np.zeros(3), ""
            for ch in expr + "+":
                if ch in "+-" and tok:
                    coef = tok[:-1]
                    coef = 1.0 if coef in ("", "+") else (-1.0 if coef == "-" else float(coef))
                    v += coef * basis[tok[-1]]
                    tok = ""
                tok += ch
            return v

        d, s_up = (parse(e) for e in cls.PRESETS[key])
        pts = _fit_points(mesh, fit)
        if len(pts) == 2:                                   # a (lo, hi) box: use its 8 corners
            lo, hi = pts.min(0), pts.max(0)
            pts = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])
                            for z in (lo[2], hi[2])])
        cam = cls.ortho(d, s_up, pts.mean(0), 1.0, 1, 1, name=key)
        pr = pts @ cam.right
        pu = pts @ cam.up
        ew, eh = max(np.ptp(pr), 1e-6) * margin, max(np.ptp(pu), 1e-6) * margin
        a = aspect or float(np.clip(ew / eh, 0.6, 2.0))
        W, H = (px, max(1, int(round(px / a)))) if a >= 1 else (max(1, int(round(px * a))), px)
        hw = max(eh, ew * H / W)
        c = cam.right * (0.5 * (pr.min() + pr.max())) + cam.up * (0.5 * (pu.min() + pu.max()))
        c += cam.forward * float(np.dot(pts.mean(0), cam.forward))
        return cls.ortho(d, s_up, c, hw, W, H, name=key)

    # -- mapping --------------------------------------------------------------
    def project(self, points):
        """World points (..., 3) -> (x, y, depth) arrays in pixels (y down)."""
        p = np.asarray(points, np.float64) - self.center
        x = self.width * 0.5 + (p @ self.right) * self.scale
        y = self.height * 0.5 - (p @ self.up) * self.scale
        return x, y, p @ self.forward

    def ray(self, x, y):
        """Pixel -> (origin, direction). Origin lies on the plane through ``center``."""
        x, y = np.asarray(x, np.float64), np.asarray(y, np.float64)
        o = (self.center + ((x - self.width * 0.5) / self.scale)[..., None] * self.right
             - ((y - self.height * 0.5) / self.scale)[..., None] * self.up)
        return o, np.broadcast_to(self.forward, o.shape).copy()

    def screen_axis_world(self):
        """For each screen axis (right, up): (world axis index, sign) if aligned, else None."""
        out = []
        for v in (self.right, self.up):
            k = int(np.argmax(np.abs(v)))
            out.append((k, float(np.sign(v[k]))) if abs(v[k]) > 0.999 else None)
        return out

    def describe(self):
        names = "XYZ"

        def vec(v):
            k = int(np.argmax(np.abs(v)))
            if abs(v[k]) > 0.999:
                return ("+" if v[k] > 0 else "-") + names[k]
            return "(" + ", ".join(f"{c:+.2f}" for c in v) + ")"
        return (f"{self.name.upper()} view, looking {vec(self.forward)}; "
                f"screen right = {vec(self.right)}, screen up = {vec(self.up)}; "
                f"{1.0 / self.scale:.3g} world units/px")


def _infer_left(mesh: Mesh, U, F):
    """Model's left axis: +-(up x forward), signed by where "Left"/"Right" parts sit."""
    L0 = np.cross(U, F)
    side = {"left": [], "right": []}
    for i, n in enumerate(mesh.parts):
        words = n.lower().replace("_", " ").split()
        for k in side:
            if k in words:
                side[k].append(i)
    if side["left"] and side["right"]:
        c = [mesh.tri_pos[np.isin(mesh.F_part, side[k])].reshape(-1, 3).mean(0) for k in ("left", "right")]
        d = float(np.dot(c[0] - c[1], L0))
        if abs(d) > 1e-9:
            return L0 * np.sign(d)
    return L0


def _fit_points(mesh: Mesh, fit):
    if fit is None:
        return mesh.V
    if isinstance(fit, str):
        fit = [fit]
    if isinstance(fit, (list, tuple)) and fit and isinstance(fit[0], str):
        ids = [mesh.part_id(n) for n in fit]
        return mesh.V[np.unique(mesh.F_v[np.isin(mesh.F_part, ids)])]
    a = np.asarray(fit, np.float64)
    if a.shape == (2, 3):
        return a
    return a.reshape(-1, 3)


# ----------------------------------------------------------------------------
# Rasterizer
# ----------------------------------------------------------------------------
@dataclass
class GBuffer:
    """Per-pixel surface data. Background pixels: tri = part = mat = -1, floats NaN."""

    cam: Camera
    tri: np.ndarray        # (H, W) int32
    bary: np.ndarray       # (H, W, 3) float32
    depth: np.ndarray      # (H, W) float32
    pos: np.ndarray        # (H, W, 3) float32 world position
    normal: np.ndarray     # (H, W, 3) float32 smooth normal, flipped to face the camera
    fnormal: np.ndarray    # (H, W, 3) float32 geometric face normal (unflipped)
    uv: np.ndarray         # (H, W, 2) float32
    part: np.ndarray       # (H, W) int32
    mat: np.ndarray        # (H, W) int32
    stats: dict = field(default_factory=dict)

    @property
    def mask(self):
        return self.tri >= 0


def _face_selection(mesh: Mesh, hide_parts=(), only_parts=None):
    sel = np.ones(len(mesh.F_v), bool)
    if only_parts is not None:
        only = [only_parts] if isinstance(only_parts, str) else list(only_parts)
        sel &= np.isin(mesh.F_part, [mesh.part_id(n) for n in only])
    if hide_parts:
        hide = [hide_parts] if isinstance(hide_parts, str) else list(hide_parts)
        sel &= ~np.isin(mesh.F_part, [mesh.part_id(n) for n in hide])
    return sel


def rasterize(mesh: Mesh, cam: Camera, hide_parts=(), only_parts=None,
              budget: int = 1 << 22) -> GBuffer:
    """Z-buffer rasterization of the triangles into a :class:`GBuffer`.

    Triangles are binned by screen bounding-box size and rasterized in chunks of
    ~``budget`` candidate pixels, fully vectorised. Coverage uses an inclusive
    edge test on pixel centres (shared edges are covered by both triangles, the
    depth test resolves it) so there are no cracks. Two-sided: no culling.
    """
    t0 = time.perf_counter()
    W, H = cam.width, cam.height
    sel = _face_selection(mesh, hide_parts, only_parts)
    sx, sy, sd = cam.project(mesh.V)
    fid = np.nonzero(sel)[0]
    Fv = mesh.F_v[fid]
    tx, ty, td = sx[Fv], sy[Fv], sd[Fv]
    eps = 1e-7
    x0 = np.maximum(np.ceil(tx.min(1) - 0.5 - eps), 0).astype(np.int64)
    x1 = np.minimum(np.floor(tx.max(1) - 0.5 + eps), W - 1).astype(np.int64)
    y0 = np.maximum(np.ceil(ty.min(1) - 0.5 - eps), 0).astype(np.int64)
    y1 = np.minimum(np.floor(ty.max(1) - 0.5 + eps), H - 1).astype(np.int64)
    area2 = (tx[:, 1] - tx[:, 0]) * (ty[:, 2] - ty[:, 0]) - (ty[:, 1] - ty[:, 0]) * (tx[:, 2] - tx[:, 0])
    keep = (x1 >= x0) & (y1 >= y0) & (np.abs(area2) > 1e-12)
    fid, tx, ty, td, area2 = fid[keep], tx[keep], ty[keep], td[keep], area2[keep]
    x0, y0 = x0[keep], y0[keep]
    bw, bh = (x1[keep] - x0 + 1), (y1[keep] - y0 + 1)
    order = np.argsort(bw * bh, kind="stable")
    fid, tx, ty, td, area2, x0, y0, bw, bh = (a[order] for a in (fid, tx, ty, td, area2, x0, y0, bw, bh))

    zbuf = np.full(H * W, np.inf)
    tbuf = np.full(H * W, -1, np.int64)
    n, i, nfrag = len(fid), 0, 0
    while i < n:
        cw = np.maximum.accumulate(bw[i:])
        ch = np.maximum.accumulate(bh[i:])
        cost = np.arange(1, n - i + 1) * cw * ch
        j = i + max(1, int(np.searchsorted(cost, budget, side="right")))
        mw, mh = int(cw[j - i - 1]), int(ch[j - i - 1])
        oy, ox = np.divmod(np.arange(mw * mh), mw)
        valid = (ox[None, :] < bw[i:j, None]) & (oy[None, :] < bh[i:j, None])
        k, m = np.nonzero(valid)
        k += i
        px = x0[k] + ox[m]
        py = y0[k] + oy[m]
        cx, cy = px + 0.5, py + 0.5
        ax, ay = tx[k, 0], ty[k, 0]
        bx, by = tx[k, 1], ty[k, 1]
        qx, qy = tx[k, 2], ty[k, 2]
        inv = 1.0 / area2[k]
        # w1: weight of b, w2: weight of c (signed areas; works for either winding)
        w1 = ((cx - ax) * (qy - ay) - (cy - ay) * (qx - ax)) * inv
        w2 = ((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) * inv
        w0 = 1.0 - w1 - w2
        e = -1e-6
        inside = (w0 >= e) & (w1 >= e) & (w2 >= e)
        k, px, py = k[inside], px[inside], py[inside]
        d = (w0[inside] * td[k, 0] + w1[inside] * td[k, 1] + w2[inside] * td[k, 2])
        pix = py * W + px
        front = d < zbuf[pix]
        pix, d, k = pix[front], d[front], k[front]
        nfrag += len(pix)
        np.minimum.at(zbuf, pix, d)
        win = d <= zbuf[pix]
        tbuf[pix[win]] = fid[k[win]]
        i = j
    t1 = time.perf_counter()
    gb = _resolve(mesh, cam, tbuf.reshape(H, W))
    gb.stats = {"raster_s": t1 - t0, "resolve_s": time.perf_counter() - t1,
                "triangles": int(n), "fragments": int(nfrag)}
    return gb


def _resolve(mesh: Mesh, cam: Camera, tri: np.ndarray) -> GBuffer:
    """Fill a GBuffer from the per-pixel triangle ids (exact barycentrics in float64)."""
    H, W = tri.shape
    ys, xs = np.nonzero(tri >= 0)
    ut, inv = np.unique(tri[ys, xs], return_inverse=True)     # per-triangle work once
    tp = mesh.V[mesh.F_v[ut]]                                   # (u, 3, 3)
    sx, sy, sd = cam.project(tp)                                # (u, 3)
    area2 = (sx[:, 1] - sx[:, 0]) * (sy[:, 2] - sy[:, 0]) - (sy[:, 1] - sy[:, 0]) * (sx[:, 2] - sx[:, 0])
    # barycentrics are affine in screen space: w = A @ (x, y, 1) per triangle
    A = np.empty((len(ut), 2, 3))
    A[:, 0] = np.stack([(sy[:, 2] - sy[:, 0]), -(sx[:, 2] - sx[:, 0]),
                        -sx[:, 0] * (sy[:, 2] - sy[:, 0]) + sy[:, 0] * (sx[:, 2] - sx[:, 0])], 1)
    A[:, 1] = np.stack([-(sy[:, 1] - sy[:, 0]), (sx[:, 1] - sx[:, 0]),
                        -(sx[:, 1] - sx[:, 0]) * sy[:, 0] + (sy[:, 1] - sy[:, 0]) * sx[:, 0]], 1)
    A /= area2[:, None, None]
    Ai = A[inv]
    cx, cy = xs + 0.5, ys + 0.5
    w1 = Ai[:, 0, 0] * cx + Ai[:, 0, 1] * cy + Ai[:, 0, 2]
    w2 = Ai[:, 1, 0] * cx + Ai[:, 1, 1] * cy + Ai[:, 1, 2]
    b = np.clip(np.stack([1.0 - w1 - w2, w1, w2], 1), 0.0, None)
    b /= b.sum(1, keepdims=True)

    def img(c, fill, dtype=np.float32):
        return np.full((H, W, c) if c else (H, W), fill, dtype)

    def lerp(per_tri):                                           # (u, 3, k) -> (n, k)
        return np.einsum("nj,njk->nk", b, per_tri[inv])

    bary, depth = img(3, np.nan), img(0, np.nan)
    pos, nrm, fnrm, uv = img(3, np.nan), img(3, np.nan), img(3, np.nan), img(2, np.nan)
    part, mat = img(0, -1, np.int32), img(0, -1, np.int32)
    bary[ys, xs] = b
    depth[ys, xs] = (b * sd[inv]).sum(1)
    pos[ys, xs] = lerp(tp)
    fn_u = mesh.F_normal[ut]
    tn = mesh.tri_nrm()[ut]
    n = lerp(tn)
    fn = fn_u[inv]
    n = np.where((np.linalg.norm(n, axis=1) > 1e-9)[:, None], n, fn)
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    n = np.where(((n @ cam.forward) > 0)[:, None], -n, n)      # two-sided: face the viewer
    nrm[ys, xs] = n
    fnrm[ys, xs] = fn
    uv[ys, xs] = lerp(mesh.UV[mesh.F_t[ut]])
    part[ys, xs] = mesh.F_part[ut][inv]
    mat[ys, xs] = mesh.F_mat[ut][inv]
    return GBuffer(cam, tri.astype(np.int32), bary, depth, pos, nrm, fnrm, uv, part, mat)


# ----------------------------------------------------------------------------
# Shading
# ----------------------------------------------------------------------------
def part_colors(n: int) -> np.ndarray:
    """Deterministic, well separated pastel colours (n, 3) in [0, 1]."""
    import colorsys
    out = []
    for i in range(n):
        h = (i * 0.618033988749895) % 1.0
        s = 0.45 + 0.25 * ((i * 7) % 3) / 2.0
        v = 0.95 - 0.18 * ((i * 5) % 3) / 2.0
        out.append(colorsys.hsv_to_rgb(h, s, v))
    return np.asarray(out)


def _lighting(gb: GBuffer):
    cam = gb.cam
    n = np.nan_to_num(gb.normal)
    v = -cam.forward
    ndv = np.clip(n @ v, 0.0, 1.0)
    key = _unit(v + 0.7 * cam.up - 0.45 * cam.right)
    lam = np.clip(n @ key, 0.0, 1.0)
    diffuse = 0.32 + 0.48 * lam + 0.22 * ndv
    rim = 0.28 * (1.0 - ndv) ** 3
    return diffuse, rim


def _outline(gb: GBuffer, crease_deg: float = 45.0):
    """(H, W) darkening factor: part/silhouette borders and sharp creases."""
    p = gb.part
    n = np.nan_to_num(gb.fnormal)
    edge = np.zeros(p.shape, bool)
    crease = np.zeros(p.shape, bool)
    c = math.cos(math.radians(crease_deg))
    for sl_a, sl_b in (((slice(None), slice(1, None)), (slice(None), slice(None, -1))),
                       ((slice(1, None), slice(None)), (slice(None, -1), slice(None)))):
        dpart = p[sl_a] != p[sl_b]
        edge[sl_a] |= dpart
        edge[sl_b] |= dpart & (p[sl_b] >= 0) & (p[sl_a] < 0)
        same = ~dpart & (p[sl_a] >= 0)
        cr = same & (np.abs((n[sl_a] * n[sl_b]).sum(-1)) < c)
        crease[sl_a] |= cr
    f = np.ones(p.shape, np.float32)
    f[crease] = 0.72
    f[edge & (p >= 0)] = 0.35
    return f


def _to_float_tex(t, keep_alpha: bool = False):
    if isinstance(t, (str, os.PathLike)):
        t = np.asarray(Image.open(t))
    t = np.asarray(t)
    if t.dtype == np.uint8:
        t = t.astype(np.float32) / 255.0
    elif t.dtype == np.uint16:
        t = t.astype(np.float32) / 65535.0
    t = t.astype(np.float32)
    if t.ndim == 3 and t.shape[2] == 4 and not keep_alpha:
        t = t[..., :3]
    if t.ndim == 3 and t.shape[2] == 1:
        t = t[..., 0]
    return t


def _mip_chain(t: np.ndarray, reduce: str = "mean"):
    """Box-filtered pyramid (``reduce`` = "mean" or "max" to keep thin lines visible)."""
    lv = [t]
    while min(lv[-1].shape[:2]) > 4:
        a = lv[-1]
        h, w = (a.shape[0] // 2) * 2, (a.shape[1] // 2) * 2
        a = a[:h, :w]
        q = np.stack([a[0::2, 0::2], a[1::2, 0::2], a[0::2, 1::2], a[1::2, 1::2]])
        lv.append(q.max(0) if reduce == "max" else q.mean(0))
    return lv


def _bilinear(t: np.ndarray, u, v):
    """Sample texture t (h, w[, c]) at uv (row 0 = v 1), clamp-to-edge."""
    h, w = t.shape[:2]
    x = np.clip(u * w - 0.5, 0, w - 1)
    y = np.clip((1.0 - v) * h - 0.5, 0, h - 1)
    xi, yi = np.minimum(x.astype(np.int64), w - 2), np.minimum(y.astype(np.int64), h - 2)
    fx, fy = x - xi, y - yi
    if t.ndim == 3:
        fx, fy = fx[:, None], fy[:, None]
    a, b = t[yi, xi], t[yi, xi + 1]
    c, d = t[yi + 1, xi], t[yi + 1, xi + 1]
    return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy


def _uv_footprint(mesh: Mesh, gb: GBuffer):
    """Per-pixel UV-units-per-pixel (max of |dUV/dx|, |dUV/dy|), from each triangle's affine map."""
    ys, xs = np.nonzero(gb.mask)
    tri_ids, inv_idx = np.unique(gb.tri[ys, xs], return_inverse=True)
    sx, sy, _ = gb.cam.project(mesh.V[mesh.F_v[tri_ids]])
    uv = mesh.UV[mesh.F_t[tri_ids]]
    S = np.stack([np.stack([sx[:, 1] - sx[:, 0], sx[:, 2] - sx[:, 0]], 1),
                  np.stack([sy[:, 1] - sy[:, 0], sy[:, 2] - sy[:, 0]], 1)], 1)   # (n,2,2)
    T = np.stack([uv[:, 1] - uv[:, 0], uv[:, 2] - uv[:, 0]], 2)                # (n,2,2) rows u,v
    det = S[:, 0, 0] * S[:, 1, 1] - S[:, 0, 1] * S[:, 1, 0]
    det = np.where(np.abs(det) < 1e-12, 1e-12, det)
    Si = np.stack([np.stack([S[:, 1, 1], -S[:, 0, 1]], 1),
                   np.stack([-S[:, 1, 0], S[:, 0, 0]], 1)], 1) / det[:, None, None]
    J = T @ Si                                                                  # d(uv)/d(screen)
    rho = np.maximum(np.linalg.norm(J[:, :, 0], axis=1), np.linalg.norm(J[:, :, 1], axis=1))
    return ys, xs, rho[inv_idx]


def shade(mesh: Mesh, gb: GBuffer, textures=None, mode: str = "clay", *,
          mask_color=(0.22, 0.22, 0.24), clay=CLAY, background=BACKGROUND,
          outlines: bool = True, crisp: bool = False, mip: str = "mean",
          part_color=None, flat: bool = False) -> np.ndarray:
    """Shade a G-buffer into an (H, W, 3) uint8 image.

    mode="clay"    lambert + rim on a uniform clay colour.
    mode="parts"   flat colour per part (``part_colors``) with the same lighting.
    mode="texture" ``textures`` = {material name: texture}; texture is an (h, w)
                   mask, (h, w, 3) colour image, (h, w, 4) array or a PNG path. Masks are
                   drawn in ``mask_color`` (or {material: colour}) over clay; colour images
                   replace the clay albedo. A 4-channel array is a layer preview
                   (``compose.flatten(alpha=True)``: sRGB of the layers composited over
                   black, plus coverage) and is drawn over clay by its coverage, so texels
                   no layer covers stay clay. Sampling is trilinear-mipmapped;
                   ``crisp=True`` sharpens magnified masks to a 1-px edge.
    """
    H, W = gb.tri.shape
    m = gb.mask
    diffuse, rim = _lighting(gb)
    albedo = np.empty((H, W, 3), np.float32)
    albedo[:] = clay
    if mode == "parts":
        cols = part_colors(len(mesh.parts)) if part_color is None else np.asarray(part_color)
        albedo[m] = cols[gb.part[m]]
    elif mode == "texture":
        _apply_textures(mesh, gb, albedo, textures or {}, mask_color, crisp, mip)
    elif mode != "clay":
        raise ValueError(f"unknown mode {mode!r}")
    if flat:                                 # unlit: pixel values are the texture's values
        col = albedo.copy()
    else:
        col = albedo * diffuse[..., None] + rim[..., None]
    if outlines:
        col *= _outline(gb)[..., None]
    out = np.empty((H, W, 3), np.float32)
    out[:] = background
    out[m] = col[m]
    return (np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8)


_MIP_CACHE: dict = {}


def _srgb_to_linear(x):
    return np.where(x <= 0.04045, x / 12.92, ((np.clip(x, 0, None) + 0.055) / 1.055) ** 2.4).astype(np.float32)


def _linear_to_srgb(x):
    x = np.clip(x, 0, 1)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055).astype(np.float32)


def _apply_textures(mesh, gb, albedo, textures, mask_color, crisp, mip):
    ys, xs, rho = _uv_footprint(mesh, gb)
    mats = gb.mat[ys, xs]
    for name, tex in textures.items():
        tile = None
        if name in mesh.materials:
            mid = mesh.mat_id(name)
        else:                               # UDIM tile key "material.1002"
            base, _, num = name.rpartition(".")
            if base not in mesh.materials or not num.isdigit():
                continue
            mid, n = mesh.mat_id(base), int(num) - 1001
            tile = (n % 10, n // 10)
        sel = mats == mid
        if tile is not None:
            sel &= (np.floor(gb.uv[ys, xs, 0]) == tile[0]) & (np.floor(gb.uv[ys, xs, 1]) == tile[1])
        if not sel.any():
            continue
        # a 4-channel array is a preview with coverage (a PNG's alpha is not: it is dropped)
        cover = isinstance(tex, np.ndarray) and tex.ndim == 3 and tex.shape[2] == 4
        key = (id(tex), mip, cover)
        if key not in _MIP_CACHE:
            if len(_MIP_CACHE) > 8:
                _MIP_CACHE.clear()
            t = _to_float_tex(tex, keep_alpha=cover)
            if cover:                       # premultiplied in linear light: filters without fringes
                t = np.concatenate([_srgb_to_linear(t[..., :3]), t[..., 3:]], -1)
            _MIP_CACHE[key] = (tex, _mip_chain(t, mip))
        levels = _MIP_CACHE[key][1]
        y, x = ys[sel], xs[sel]
        u, v = gb.uv[y, x, 0], gb.uv[y, x, 1]
        if tile is not None:
            u, v = u - tile[0], v - tile[1]
        else:                               # single-tile sets wrap into 0..1, as in Painter
            u, v = u - np.floor(u), v - np.floor(v)
        r = rho[sel] * max(levels[0].shape[:2])                        # texels per pixel
        lod = np.clip(np.log2(np.maximum(r, 1e-6)), 0, len(levels) - 1)
        l0 = np.floor(lod).astype(int)
        fr = (lod - l0).astype(np.float32)
        val = None
        for lvl in np.unique(l0):
            s = l0 == lvl
            a = _bilinear(levels[lvl], u[s], v[s])
            if lvl + 1 < len(levels):
                b = _bilinear(levels[lvl + 1], u[s], v[s])
                f = fr[s] if a.ndim == 1 else fr[s][:, None]
                a = a * (1 - f) + b * f
            if val is None:
                val = np.zeros((len(u),) + a.shape[1:], np.float32)
            val[s] = a
        if val.ndim == 1:                                               # mask
            if crisp:
                k = np.maximum(1.0, 0.6 / np.maximum(r, 1e-6))
                val = np.clip((val - 0.5) * k + 0.5, 0, 1)
            colr = mask_color.get(name, (0.22, 0.22, 0.24)) if isinstance(mask_color, dict) else mask_color
            a = val[:, None]
            albedo[y, x] = albedo[y, x] * (1 - a) + np.asarray(colr, np.float32) * a
        elif cover:
            a = np.clip(val[:, 3:4], 0, 1)
            col = _linear_to_srgb(val[:, :3] / np.maximum(a, 1e-6))
            albedo[y, x] = albedo[y, x] * (1 - a) + col * a
        else:
            albedo[y, x] = val[:, :3]


# ----------------------------------------------------------------------------
# Annotation
# ----------------------------------------------------------------------------
_FONT_PATHS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
               "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf")
_FONT_CACHE: dict = {}


def _font(size: int, bold: bool = False):
    key = (size, bold)
    if key not in _FONT_CACHE:
        f = None
        paths = _FONT_PATHS
        if bold:
            paths = tuple(p.replace("Sans.ttf", "Sans-Bold.ttf").replace("Regular", "Bold") for p in paths) + paths
        for p in paths:
            if os.path.exists(p):
                f = ImageFont.truetype(p, size)
                break
        _FONT_CACHE[key] = f or ImageFont.load_default(size)
    return _FONT_CACHE[key]


def nice_step(extent: float, target: int = 10) -> float:
    """1/2/5 x 10^k step giving about ``target`` intervals over ``extent``."""
    best = None
    e = 10 ** math.floor(math.log10(max(extent, 1e-9) / target))
    for mult in (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50):
        s = e * mult
        score = abs(extent / s - target)
        if best is None or score < best[0]:
            best = (score, s)
    return best[1]


def _fmt(v: float, step: float) -> str:
    dec = max(0, -int(math.floor(math.log10(step) + 1e-9)))
    return f"{v:.{dec}f}" if dec else f"{int(round(v))}"


def _text_size(draw, s, font):
    l, t, r, b = draw.textbbox((0, 0), s, font=font)
    return r - l, b - t


AXIS_COLORS = {0: (200, 40, 40), 1: (30, 140, 40), 2: (40, 70, 210)}


def annotate(img, mesh: Mesh, cam: Camera, gb: GBuffer, grid=True, labels=True,
             grid_step=None, font_size=None, min_part_px=None, title=None) -> np.ndarray:
    """Overlay a world-coordinate grid and part labels; returns a padded image.

    Axis-aligned views get straight grid lines with world coordinates printed on
    the left (screen-up axis) and bottom (screen-right axis) margins. Oblique
    views get iso-coordinate contours drawn on the surface (colour per world
    axis: X red, Y green, Z blue), each labelled in place. Part names are placed
    at the most interior visible point of each part with a leader dot.
    The header line states view direction and screen axes in world terms.
    """
    img = np.asarray(img)
    H, W = img.shape[:2]
    fs = font_size or int(np.clip(max(W, H) / 75, 11, 20))
    font, small = _font(fs), _font(max(9, fs - 2))
    canvas = Image.new("RGB", (W + ANN_LEFT + ANN_RIGHT, H + ANN_TOP + ANN_BOTTOM), (255, 255, 255))
    canvas.paste(Image.fromarray(img), (ANN_LEFT, ANN_TOP))
    over = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(over)
    head = title or cam.describe()
    hf = _font(max(10, fs - 3))
    if _text_size(od, head, hf)[0] > W + ANN_RIGHT and "; " in head:   # wrap long headers
        head = head.replace("; ", "\n").replace(", screen up", "\nscreen up")
        lines = head.split("\n")
        # merge short neighbours back while they fit
        out = [lines[0]]
        for ln in lines[1:]:
            if _text_size(od, out[-1] + "; " + ln, hf)[0] <= W + ANN_RIGHT:
                out[-1] += "; " + ln
            else:
                out.append(ln)
        head = "\n".join(out)
    od.multiline_text((ANN_LEFT, 2), head, fill=(0, 0, 0, 255), font=hf, spacing=2)

    extent = max(W, H) / cam.scale
    step = grid_step or nice_step(extent, 10)
    aligned = cam.screen_axis_world()
    reserved = []
    if grid and all(a is not None for a in aligned):
        _grid_lines(od, cam, step, aligned, small, W, H)
    elif grid:
        reserved = _grid_contours(od, cam, gb, step, small)
    canvas = Image.alpha_composite(canvas.convert("RGBA"), over)
    if labels:
        over = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        _part_labels(ImageDraw.Draw(over), mesh, gb, font, min_part_px, reserved)
        canvas = Image.alpha_composite(canvas, over)
    return np.asarray(canvas.convert("RGB"))


def _grid_lines(od, cam, step, aligned, font, W, H):
    names = "xyz"
    (kx, sxn), (ky, syn) = aligned
    # world coordinate along axis k for screen x: c_k + sign * (x - W/2) / scale
    cx, cy = cam.center[kx], cam.center[ky]
    lo_x = cx + sxn * (0 - W / 2) / cam.scale
    hi_x = cx + sxn * (W - W / 2) / cam.scale
    lo_y = cy + syn * (H / 2 - H) / cam.scale
    hi_y = cy + syn * (H / 2 - 0) / cam.scale
    col_x, col_y = AXIS_COLORS[kx], AXIS_COLORS[ky]
    for val in np.arange(math.ceil(min(lo_x, hi_x) / step) * step, max(lo_x, hi_x) + 1e-9, step):
        x = W / 2 + (val - cx) * sxn * cam.scale + ANN_LEFT
        strong = abs(val) < 1e-9
        od.line([(x, ANN_TOP), (x, ANN_TOP + H)], fill=col_x + ((170 if strong else 80),), width=2 if strong else 1)
        s = _fmt(val, step)
        tw, th = _text_size(od, s, font)
        od.text((x - tw / 2, ANN_TOP + H + 4), s, fill=col_x + (255,), font=font)
    for val in np.arange(math.ceil(min(lo_y, hi_y) / step) * step, max(lo_y, hi_y) + 1e-9, step):
        y = H / 2 - (val - cy) * syn * cam.scale + ANN_TOP
        strong = abs(val) < 1e-9
        od.line([(ANN_LEFT, y), (ANN_LEFT + W, y)], fill=col_y + ((170 if strong else 80),), width=2 if strong else 1)
        s = _fmt(val, step)
        tw, th = _text_size(od, s, font)
        od.text((ANN_LEFT - tw - 5, y - th / 2 - 2), s, fill=col_y + (255,), font=font)
    # axis captions (direction arrows) in the corner margins
    od.text((4, ANN_TOP + H + 4), f"{names[kx]} {'->' if sxn > 0 else '<-'}", fill=col_x + (255,), font=font)
    th = _text_size(od, "Ag", font)[1]
    od.text((4, ANN_TOP - th - 6), f"{names[ky]} {'^' if syn > 0 else 'v'}", fill=col_y + (255,), font=font)


def _grid_contours(od, cam, gb, step, font):
    """Surface iso-lines for every world axis not (nearly) parallel to the view.

    Lines are written straight into the RGBA overlay ``od`` (an ImageDraw whose
    image we fetch back), labels sit where each line is closest to the top/left.
    """
    m = gb.mask
    pos = np.nan_to_num(gb.pos)
    names = "xyz"
    axes = [k for k in range(3) if abs(cam.forward[k]) < 0.8]
    H, W = m.shape
    over = np.zeros((H, W, 4), np.uint8)
    lines = []
    for k in axes:
        q = np.floor(pos[..., k] / step).astype(np.int64)
        e = np.zeros(m.shape, bool)
        lab = np.full(m.shape, np.iinfo(np.int64).min)
        hx = (q[:, 1:] != q[:, :-1]) & m[:, 1:] & m[:, :-1]
        vy = (q[1:, :] != q[:-1, :]) & m[1:, :] & m[:-1, :]
        e[:, 1:] |= hx
        e[1:, :] |= vy
        lab[:, 1:][hx] = np.maximum(q[:, 1:], q[:, :-1])[hx]
        lab[1:, :][vy] = np.maximum(q[1:, :], q[:-1, :])[vy]
        over[e] = AXIS_COLORS[k] + (230,)
        lines.append((k, e, lab))
    od._image.alpha_composite(Image.fromarray(over), (ANN_LEFT, ANN_TOP))
    placed = []
    for k, e, lab in lines:
        ys, xs = np.nonzero(e)
        qq = lab[ys, xs]
        for val in np.unique(qq):
            s_ = qq == val
            yy, xx = ys[s_], xs[s_]
            if len(yy) < 12:
                continue
            # candidate anchor points along the line: extremes and the middle
            order = np.argsort(yy * W + xx)
            for i in (order[0], order[len(order) // 2], order[-1], int(np.argmin(xx)), int(np.argmax(xx))):
                x, y = xx[i] + ANN_LEFT, yy[i] + ANN_TOP
                s = f"{names[k]}={_fmt(val * step, step)}"
                tw, th = _text_size(od, s, font)
                box = (x + 2, y - th - 4, x + tw + 8, y)
                if any(_overlap(box, b) for b in placed):
                    continue
                placed.append(box)
                od.rectangle(box, fill=(255, 255, 255, 200))
                od.text((x + 5, y - th - 5), s, fill=AXIS_COLORS[k] + (255,), font=font)
                break
    legend = ("surface iso-lines every " + _fmt(step, step) + " units: "
              + ", ".join({0: "x (red)", 1: "y (green)", 2: "z (blue)"}[k] for k in axes))
    od.text((ANN_LEFT, ANN_TOP + H + 6), legend, fill=(0, 0, 0, 255), font=font)
    return placed


def _overlap(a, b, pad=2):
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def _part_labels(od, mesh, gb, font, min_px=None, reserved=()):
    H, W = gb.part.shape
    min_px = min_px or max(25, (H * W) // 6000)
    cols = (part_colors(len(mesh.parts)) * 255).astype(int)
    lab = gb.part + 1
    sizes = np.bincount(lab.ravel(), minlength=len(mesh.parts) + 1)
    objs = ndimage.find_objects(lab)
    items = []
    for pid, sl in enumerate(objs):
        if sl is None or sizes[pid + 1] < min_px:
            continue
        sub = np.pad(lab[sl] == pid + 1, 1)
        dist = ndimage.distance_transform_edt(sub)
        iy, ix = np.unravel_index(np.argmax(dist), dist.shape)
        items.append((sizes[pid + 1], pid, ix - 1 + sl[1].start, iy - 1 + sl[0].start, dist[iy, ix]))
    items.sort(key=lambda t: t[0])                     # small parts first: they need the closest slots
    placed, anchors = list(reserved), [(x, y) for _, _, x, y, _ in items]
    for _, pid, ax, ay, rad in items:
        name = mesh.parts[pid]
        tw, th = _text_size(od, name, font)
        bw, bh = tw + 8, th + 6
        X, Y = ax + ANN_LEFT, ay + ANN_TOP
        cands = []
        if rad > bh:                                   # big enough to hold its own label
            cands.append((X - bw / 2, Y - bh / 2 - bh))
        for dist in (14, 30, 55, 90, 140):
            for ang in range(0, 360, 30):
                a = math.radians(ang)
                cx, cy = X + dist * math.cos(a), Y - dist * math.sin(a)
                cands.append((cx - (0 if math.cos(a) > 0.3 else (bw if math.cos(a) < -0.3 else bw / 2)),
                              cy - (bh if math.sin(a) > 0.3 else (0 if math.sin(a) < -0.3 else bh / 2))))
        best = None
        for bx, by in cands:
            box = (bx, by, bx + bw, by + bh)
            if box[0] < ANN_LEFT or box[1] < ANN_TOP or box[2] > ANN_LEFT + W or box[3] > ANN_TOP + H:
                continue
            if any(_overlap(box, b) for b in placed):
                continue
            if any(box[0] - 3 <= x + ANN_LEFT <= box[2] + 3 and box[1] - 3 <= y + ANN_TOP <= box[3] + 3
                   for (x, y) in anchors if (x, y) != (ax, ay)):
                continue
            best = box
            break
        if best is None:
            continue
        placed.append(best)
        c = tuple(int(v) for v in cols[pid])
        # leader line from the dot to the nearest box point
        px = min(max(X, best[0]), best[2])
        py = min(max(Y, best[1]), best[3])
        od.line([(X, Y), (px, py)], fill=(0, 0, 0, 220), width=1)
        od.rectangle(best, fill=(255, 255, 255, 215), outline=c + (255,), width=2)
        od.text((best[0] + 4, best[1] + 2), name, fill=(0, 0, 0, 255), font=font)
        od.ellipse([X - 3.5, Y - 3.5, X + 3.5, Y + 3.5], fill=c + (255,), outline=(0, 0, 0, 255))


# ----------------------------------------------------------------------------
# Picking
# ----------------------------------------------------------------------------
def pick(mesh: Mesh, cam: Camera, gb: GBuffer, x, y, annotated: bool = False):
    """Surface info under pixel (x, y), or None for background.

    ``annotated=True``: (x, y) are coordinates in an :func:`annotate` output.
    """
    if annotated:
        x, y = x - ANN_LEFT, y - ANN_TOP
    xi, yi = int(math.floor(x)), int(math.floor(y))
    H, W = gb.tri.shape
    if not (0 <= xi < W and 0 <= yi < H) or gb.tri[yi, xi] < 0:
        return None
    t = int(gb.tri[yi, xi])
    return {"pos": gb.pos[yi, xi].astype(float).tolist(),
            "normal": gb.normal[yi, xi].astype(float).tolist(),
            "part": mesh.parts[int(gb.part[yi, xi])],
            "material": mesh.materials[int(gb.mat[yi, xi])],
            "uv": gb.uv[yi, xi].astype(float).tolist(),
            "tri": t, "depth": float(gb.depth[yi, xi])}


def pick_many(mesh: Mesh, cam: Camera, gb: GBuffer, points, annotated: bool = False):
    """``pick`` for a list of (x, y)."""
    return [pick(mesh, cam, gb, x, y, annotated) for x, y in points]


# ----------------------------------------------------------------------------
# Sheets
# ----------------------------------------------------------------------------
def sheet(images, cols: int, titles=None, pad: int = 8, font_size: int = 22,
          background=(255, 255, 255)) -> np.ndarray:
    """Tile images (any sizes) into a grid with a title above each cell."""
    images = [np.asarray(i) for i in images]
    titles = list(titles or [""] * len(images))
    rows = math.ceil(len(images) / cols)
    cw = max(i.shape[1] for i in images)
    chh = max(i.shape[0] for i in images)
    font = _font(font_size, bold=True)
    th = font_size + 10 if any(titles) else 0
    out = Image.new("RGB", (cols * (cw + pad) + pad, rows * (chh + th + pad) + pad), background)
    d = ImageDraw.Draw(out)
    for n, im in enumerate(images):
        r, c = divmod(n, cols)
        x0, y0 = pad + c * (cw + pad), pad + r * (chh + th + pad)
        if titles[n]:
            d.text((x0 + 4, y0 + 2), titles[n], fill=(0, 0, 0), font=font)
        out.paste(Image.fromarray(im[..., :3] if im.ndim == 3 else im), (x0, y0 + th))
    return np.asarray(out)


def save(img, path: str, quality: int = 90):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    Image.fromarray(np.asarray(img)).save(path, quality=quality)
    return path


# ----------------------------------------------------------------------------
# Demo
# ----------------------------------------------------------------------------
def view(mesh, name="top", mode="parts", px=1200, textures=None, fit=None, labels=True,
         grid=True, aspect=None, font_size=None, hide_parts=(), only_parts=None, **shade_kw):
    """One-call convenience: preset camera -> rasterize -> shade -> annotate.

    Returns (annotated image, camera, gbuffer)."""
    cam = Camera.preset(mesh, name, px=px, fit=fit, aspect=aspect)
    gb = rasterize(mesh, cam, hide_parts=hide_parts, only_parts=only_parts)
    img = shade(mesh, gb, textures, mode=mode, **shade_kw)
    return annotate(img, mesh, cam, gb, grid=grid, labels=labels, font_size=font_size), cam, gb


def demo(obj="/tmp/jet/jet.obj", out="/mnt/project-files/benchmark/surface/",
         masks=(("Part A (Fus)", "/tmp/field_Part_A.png"), ("Part B (Wings)", "/tmp/field_Part_B.png"))):
    mesh = load_obj(obj)
    timings = {}
    views = ["top", "bottom", "left", "right", "front", "back", "three_quarter_front", "three_quarter_rear"]
    imgs = []
    t = time.perf_counter()
    for v in views:
        img, cam, gb = view(mesh, v, "parts", px=820, font_size=17)
        imgs.append(img)
    timings["parts_sheet_8x900px"] = time.perf_counter() - t
    timings["parts_sheet_8x820px"] = timings.pop("parts_sheet_8x900px")
    paths = [save(sheet(imgs, 4, [v.replace("_", " ") for v in views], font_size=26),
                  os.path.join(out, "eyes_parts.jpg"))]

    tex = {name: _to_float_tex(p) for name, p in masks if os.path.exists(p)}
    kw = dict(textures=tex, mask_color=(0.18, 0.18, 0.2), clay=(0.93, 0.92, 0.9), crisp=True)
    t = time.perf_counter()
    lviews = ["top", "bottom", "left", "three_quarter_front"]
    limgs = [view(mesh, v, "texture", px=1200, labels=False, font_size=18, **kw)[0]
             for v in lviews]
    timings["lines_sheet_4x1200px"] = time.perf_counter() - t
    paths.append(save(sheet(limgs, 2, [v.replace("_", " ") + " - panel lines" for v in lviews], font_size=26),
                      os.path.join(out, "eyes_lines.jpg")))

    ids = [mesh.part_id(p) for p in ("Canopy Frame", "Cockpit Tub") if p in mesh.parts]
    c = mesh.V[np.unique(mesh.F_v[np.isin(mesh.F_part, ids)])].mean(0) if ids else mesh.V.mean(0)
    box = np.array([c - 60, c + 60])
    t = time.perf_counter()
    img, cam, gb = view(mesh, "top", "texture", px=1200, fit=box, labels=True, **kw)
    timings["closeup_1200px"] = time.perf_counter() - t
    paths.append(save(img, os.path.join(out, "eyes_cockpit.jpg")))
    return paths, timings


if __name__ == "__main__":
    print(demo())
