"""UV geometry atlas: for every texel of a texture set, the 3D surface point it shows.

atlas.tri[y, x]   triangle index (-1 = empty)
atlas.bary[y, x]  barycentric weights in that triangle
atlas.pos / nrm / part / texel  derived per texel (world position, smooth normal,
                  part id, world units per texel)
atlas.inside      True where the texel centre is really inside a UV triangle;
                  the ``pad`` ring around islands is filled from the nearest
                  triangle (clamped onto it) so filtering never sees background.

Image convention matches Painter/QPainter: row 0 is v = 1.
"""
from __future__ import annotations

import numpy as np

from .mesh import Mesh


class Atlas:
    def __init__(self, mesh: Mesh, material: str | int, res: int = 2048, pad: int = 6):
        self.mesh = mesh
        self.res = R = int(res)
        self.material = mesh.materials[material] if isinstance(material, int) else material
        mid = mesh.mat_id(self.material)
        faces = np.nonzero(mesh.F_mat == mid)[0]
        tri = np.full((R, R), -1, np.int32)
        bary = np.zeros((R, R, 3), np.float32)
        uv = mesh.tri_uv[faces]                     # (F,3,2)
        P = np.empty_like(uv)
        P[..., 0] = uv[..., 0] * R - 0.5
        P[..., 1] = (1.0 - uv[..., 1]) * R - 0.5
        lo = np.floor(P.min(axis=1)).astype(int)
        hi = np.ceil(P.max(axis=1)).astype(int)
        lo = np.clip(lo, 0, R - 1)
        hi = np.clip(hi, 0, R - 1)
        eps = 1e-6
        for k, f in enumerate(faces):
            x0, y0 = lo[k]
            x1, y1 = hi[k]
            if x1 < x0 or y1 < y0:
                continue
            (ax, ay), (bx, by), (cx, cy) = P[k]
            den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
            if abs(den) < 1e-12:
                continue
            xs = np.arange(x0, x1 + 1)
            ys = np.arange(y0, y1 + 1)
            X, Y = np.meshgrid(xs, ys)
            w0 = ((by - cy) * (X - cx) + (cx - bx) * (Y - cy)) / den
            w1 = ((cy - ay) * (X - cx) + (ax - cx) * (Y - cy)) / den
            w2 = 1.0 - w0 - w1
            m = (w0 >= -eps) & (w1 >= -eps) & (w2 >= -eps)
            if not m.any():
                continue
            yy, xx = Y[m], X[m]
            tri[yy, xx] = f
            bary[yy, xx, 0] = w0[m]
            bary[yy, xx, 1] = w1[m]
            bary[yy, xx, 2] = w2[m]
        self.inside = tri >= 0
        self._pad(tri, bary, P, faces, pad)
        self.tri, self.bary = tri, bary
        self.valid = tri >= 0
        self._derive()

    # ------------------------------------------------------------------
    def _pad(self, tri, bary, P, faces, pad):
        if pad <= 0:
            return
        from scipy import ndimage

        d, (iy, ix) = ndimage.distance_transform_edt(~self.inside, return_indices=True)
        ring = (~self.inside) & (d <= pad)
        ys, xs = np.nonzero(ring)
        src = tri[iy[ys, xs], ix[ys, xs]]
        local = {int(f): k for k, f in enumerate(faces)}
        kk = np.array([local[int(f)] for f in src], np.int64)
        A, Bp, C = P[kk, 0], P[kk, 1], P[kk, 2]
        den = (Bp[:, 1] - C[:, 1]) * (A[:, 0] - C[:, 0]) + (C[:, 0] - Bp[:, 0]) * (A[:, 1] - C[:, 1])
        w0 = ((Bp[:, 1] - C[:, 1]) * (xs - C[:, 0]) + (C[:, 0] - Bp[:, 0]) * (ys - C[:, 1])) / den
        w1 = ((C[:, 1] - A[:, 1]) * (xs - C[:, 0]) + (A[:, 0] - C[:, 0]) * (ys - C[:, 1])) / den
        w = np.stack([w0, w1, 1 - w0 - w1], 1)
        w = np.clip(w, 0, None)
        w /= np.maximum(w.sum(1, keepdims=True), 1e-9)
        tri[ys, xs] = src
        bary[ys, xs] = w

    def _derive(self):
        m = self.mesh
        t = np.where(self.valid, self.tri, 0)
        b = self.bary[..., None]
        tp = m.tri_pos[t]                       # (R,R,3,3)
        self.pos = (tp * b).sum(axis=2).astype(np.float32)
        tn = m.tri_nrm()[t]
        n = (tn * b).sum(axis=2)
        n /= np.maximum(np.linalg.norm(n, axis=-1, keepdims=True), 1e-9)
        self.nrm = n.astype(np.float32)
        self.fnrm = m.F_normal[t].astype(np.float32)
        self.part = np.where(self.valid, m.F_part[t], -1).astype(np.int32)
        uv = m.tri_uv
        e1, e2 = uv[:, 1] - uv[:, 0], uv[:, 2] - uv[:, 0]
        a_uv = 0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) * self.res ** 2
        ts = np.sqrt(m.F_area / np.maximum(a_uv, 1e-12))
        self.texel = np.where(self.valid, ts[t], np.inf).astype(np.float32)
        for a in ("pos", "nrm", "fnrm"):
            getattr(self, a)[~self.valid] = np.nan

    def valid_index(self):
        if getattr(self, "_vidx", None) is None:
            self._vidx = np.nonzero(self.valid)
        return self._vidx

    # ------------------------------------------------------------------
    def part_mask(self, names) -> np.ndarray:
        if isinstance(names, str):
            names = [names]
        ids = [self.mesh.parts.index(n) for n in names if n in self.mesh.parts]
        return np.isin(self.part, ids)

    def save_npz(self, path):
        np.savez_compressed(path, tri=self.tri, bary=self.bary, inside=self.inside)


def build_all(mesh: Mesh, res: int = 2048, pad: int = 6) -> dict[str, Atlas]:
    return {m: Atlas(mesh, m, res, pad) for m in mesh.materials}
