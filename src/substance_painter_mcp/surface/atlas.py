"""UV geometry atlas: for every texel of a texture set, the 3D surface point it shows.

Compact (per valid texel, length N) arrays are the working representation:

atlas.vflat       flat image index (y * res + x) of each valid texel
atlas.P / NRM / FN  world position, smooth normal, face normal  (N, 3) float32
atlas.PART        part id (N,) int32
atlas.TEX         world units per texel (N,) float32
atlas.INS         True where the texel centre is really inside a UV triangle; the
                  ``pad`` ring around islands is filled from the nearest triangle
                  (clamped onto it) so filtering never sees background.

Image-shaped views (``pos``, ``nrm``, ``fnrm``, ``part``, ``texel``, ``valid``,
``inside``, ``tri``, ``bary``) are still available; they are built on first use.

UDIM / tiles: ``tile=(tu, tv)`` selects the faces whose UVs lie in that unit tile
(1001 = (0, 0)). ``build_all`` makes one atlas per texture set and tile in use.

Image convention matches Painter/QPainter: row 0 is v = 1.
"""
from __future__ import annotations

import numpy as np

from .mesh import Mesh

_BIG_FACE = 1 << 20     # faces whose UV bbox holds more texels than this are rasterized alone
_CHUNK = 6_000_000      # candidate texels per vectorized rasterization batch


def face_tiles(mesh: Mesh) -> np.ndarray:
    """UV tile of each face (tu, tv) from its UV centroid, as an (F, 2) int array."""
    c = mesh.tri_uv.mean(axis=1)
    return np.floor(c + 1e-9).astype(np.int64)


def udim_number(tile) -> int:
    return 1001 + int(tile[0]) + 10 * int(tile[1])


def _raster_faces(P, faces, R, tri, bary, cover=None):
    """Write face ids + barycentrics of every texel centre inside each UV triangle.
    P: (F, 3, 2) pixel-space triangle corners (texel centres at integers)."""
    lo = np.floor(P.min(axis=1)).astype(np.int64)
    hi = np.ceil(P.max(axis=1)).astype(np.int64)
    lo = np.clip(lo, 0, R - 1)
    hi = np.clip(hi, 0, R - 1)
    w = hi[:, 0] - lo[:, 0] + 1
    h = hi[:, 1] - lo[:, 1] + 1
    ok = (w > 0) & (h > 0)
    a, b, c = P[:, 0], P[:, 1], P[:, 2]
    den = (b[:, 1] - c[:, 1]) * (a[:, 0] - c[:, 0]) + (c[:, 0] - b[:, 0]) * (a[:, 1] - c[:, 1])
    ok &= np.abs(den) > 1e-12
    n = np.where(ok, w * h, 0)
    eps = 1e-6
    big = np.nonzero(n > _BIG_FACE)[0]
    small = np.nonzero((n > 0) & (n <= _BIG_FACE))[0]

    # barycentrics as affine functions of the pixel offset from each face's bbox corner
    # (small numbers, so float32 is exact enough and twice as fast)
    with np.errstate(divide="ignore", invalid="ignore"):
        ax0 = (b[:, 1] - c[:, 1]) / den
        ay0 = (c[:, 0] - b[:, 0]) / den
        ax1 = (c[:, 1] - a[:, 1]) / den
        ay1 = (a[:, 0] - c[:, 0]) / den
        c0 = ax0 * (lo[:, 0] - c[:, 0]) + ay0 * (lo[:, 1] - c[:, 1])     # inf * 0 on faces with no UV area
        c1 = ax1 * (lo[:, 0] - c[:, 0]) + ay1 * (lo[:, 1] - c[:, 1])
    coef = np.stack([ax0, ay0, c0, ax1, ay1, c1], 1).astype(np.float32)
    flat_tri = tri.reshape(-1)
    flat_bary = bary.reshape(-1, 3)

    def emit(k, xl, yl):
        cf = coef[k]
        xl = xl.astype(np.float32)
        yl = yl.astype(np.float32)
        w0 = cf[:, 0] * xl + cf[:, 1] * yl + cf[:, 2]
        w1 = cf[:, 3] * xl + cf[:, 4] * yl + cf[:, 5]
        w2 = 1.0 - w0 - w1
        m = (w0 >= -eps) & (w1 >= -eps) & (w2 >= -eps)
        flat = (lo[k[m], 1] + yl[m].astype(np.int64)) * R + lo[k[m], 0] + xl[m].astype(np.int64)
        flat_tri[flat] = faces[k[m]]
        flat_bary[flat] = np.stack([w0[m], w1[m], w2[m]], 1)
        if cover is not None:
            # strictly-inside coverage count, to report stacked / overlapping UV islands
            s = (w0 > 0.02) & (w1 > 0.02) & (w2 > 0.02)
            cover[:] += np.bincount((lo[k[s], 1] + yl[s].astype(np.int64)) * R + lo[k[s], 0] + xl[s].astype(np.int64),
                                 minlength=R * R).astype(cover.dtype)

    # batches of small faces, fully vectorized
    cs = np.cumsum(n[small])
    start = 0
    while start < len(small):
        base = cs[start - 1] if start else 0
        stop = int(np.searchsorted(cs, base + _CHUNK, side="right"))
        stop = max(stop, start + 1)
        kk = small[start:stop]
        cnt = n[kk]
        k = np.repeat(kk, cnt)
        off = np.arange(int(cnt.sum())) - np.repeat(np.cumsum(cnt) - cnt, cnt)
        wk = w[k]
        emit(k, off % wk, off // wk)
        start = stop
    for k in big:
        X, Y = np.meshgrid(np.arange(w[k]), np.arange(h[k]))
        emit(np.full(X.size, k), X.reshape(-1), Y.reshape(-1))


_CACHE_VERSION = 3


class Atlas:
    def __init__(self, mesh: Mesh, material: str | int, res: int = 2048, pad: int = 6, tile=(0, 0),
                 cache_path: str | None = None):
        self.mesh = mesh
        self.res = R = int(res)
        self.pad = int(pad)
        self.material = mesh.materials[material] if isinstance(material, int) else material
        self.tile = (int(tile[0]), int(tile[1]))
        self.cache: dict = {}
        mid = mesh.mat_id(self.material)
        sel = mesh.F_mat == mid
        ft = face_tiles(mesh)
        tiles = {tuple(t) for t in np.unique(ft[sel], axis=0)} if sel.any() else set()
        if len(tiles) > 1:          # UDIM texture set: this atlas is one tile
            sel &= (ft[:, 0] == self.tile[0]) & (ft[:, 1] == self.tile[1])
            shift = np.asarray(self.tile, np.float64)
        elif tiles:                 # single tile: UVs wrap into 0..1 (Painter's non-UDIM behaviour)
            shift = np.asarray(next(iter(tiles)), np.float64)
        else:
            shift = np.zeros(2)
        faces = np.nonzero(sel)[0]
        self.faces = faces
        self.cache_path = cache_path
        if cache_path and self._load(cache_path):
            self._derive()
            return
        tri = np.full((R, R), -1, np.int32)
        bary = np.zeros((R, R, 3), np.float32)
        uv = mesh.tri_uv[faces] - shift                 # (F,3,2)
        P = np.empty_like(uv)
        P[..., 0] = uv[..., 0] * R - 0.5
        P[..., 1] = (1.0 - uv[..., 1]) * R - 0.5
        cover = np.zeros(R * R, np.int32)
        _raster_faces(P, faces, R, tri, bary, cover)
        self.inside_img = tri >= 0
        nover = int((cover > 1).sum())
        self.overlap_fraction = nover / max(int(self.inside_img.sum()), 1)
        self._overlap_flat = np.nonzero(cover > 1)[0] if nover else np.zeros(0, np.int64)
        self._pad(tri, bary, P, faces, pad)
        self.tri_img, self.bary_img = tri, bary
        if cache_path:
            self._save(cache_path)
        self._derive()

    # -- derived data kept beside the atlas on disk (ambient occlusion...), keyed by name --
    def aux_load(self, name: str):
        import os

        p = f"{self.cache_path}.{name}.npy" if self.cache_path else None
        if p and os.path.exists(p):
            try:
                a = np.load(p, allow_pickle=False)
                if a.shape[0] == self.N:
                    return a
            except Exception:  # noqa: BLE001 - a broken cache file is just a miss
                pass
        return None

    def aux_save(self, name: str, arr) -> None:
        import os

        if not self.cache_path:
            return
        p = f"{self.cache_path}.{name}.npy"
        tmp = p + f".{os.getpid()}.tmp.npy"
        try:
            np.save(tmp, np.asarray(arr))
            os.replace(tmp, p)
        except OSError:
            pass

    # -- disk cache (tri/bary per texel; everything else is derived in ~1 s) --
    def _save(self, path):
        import os

        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        dil = getattr(self, "_dil", None) or (np.zeros(0, np.int64),) * 2 + (np.zeros(0, np.float32),)
        tmp = path + ".tmp.npz"
        np.savez(tmp, v=_CACHE_VERSION, tri=self.tri_img, bary=self.bary_img, inside=self.inside_img,
                 over=self._overlap_flat, of=self.overlap_fraction, d0=dil[0], d1=dil[1], d2=dil[2])
        os.replace(tmp, path)

    def _load(self, path) -> bool:
        import os

        if not os.path.exists(path):
            return False
        try:
            z = np.load(path)
            if int(z["v"]) != _CACHE_VERSION or z["tri"].shape != (self.res, self.res):
                return False
            self.tri_img, self.bary_img, self.inside_img = z["tri"], z["bary"], z["inside"]
            self._overlap_flat, self.overlap_fraction = z["over"], float(z["of"])
            if len(z["d0"]):
                self._dil = (z["d0"], z["d1"], z["d2"])
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    def _pad(self, tri, bary, P, faces, pad):
        if pad <= 0:
            return
        from scipy import ndimage

        d, (iy, ix) = ndimage.distance_transform_edt(~self.inside_img, return_indices=True)
        # kept for mask dilation: every empty texel within pad + 16 and its nearest inside texel
        far = (~self.inside_img) & (d <= pad + 16)
        fy, fx = np.nonzero(far)
        self._dil = (fy * self.res + fx, iy[fy, fx] * self.res + ix[fy, fx], d[fy, fx].astype(np.float32))
        ring = (~self.inside_img) & (d <= pad)
        ys, xs = np.nonzero(ring)
        if not len(ys):
            return
        src = tri[iy[ys, xs], ix[ys, xs]]
        local = np.full(int(faces.max()) + 1 if len(faces) else 1, -1, np.int64)
        local[faces] = np.arange(len(faces))
        kk = local[src]
        A, Bp, C = P[kk, 0], P[kk, 1], P[kk, 2]
        den = (Bp[:, 1] - C[:, 1]) * (A[:, 0] - C[:, 0]) + (C[:, 0] - Bp[:, 0]) * (A[:, 1] - C[:, 1])
        w0 = ((Bp[:, 1] - C[:, 1]) * (xs - C[:, 0]) + (C[:, 0] - Bp[:, 0]) * (ys - C[:, 1])) / den
        w1 = ((C[:, 1] - A[:, 1]) * (xs - C[:, 0]) + (A[:, 0] - C[:, 0]) * (ys - C[:, 1])) / den
        w = np.stack([w0, w1, 1 - w0 - w1], 1)
        wc = np.clip(w, 0, None)
        wc /= np.maximum(wc.sum(1, keepdims=True), 1e-9)
        # The first texels outside an island are what bilinear filtering blends in at the
        # island border: they must show the surface continued past the edge (extrapolated
        # barycentrics), or a boundary lying on a UV seam reads 0.75 on one side and 0.25 on
        # the other. Farther out, and on triangles with near-zero UV area (where extrapolation
        # would leap across the model), the point is clamped onto the triangle instead.
        mesh = self.mesh
        uv = mesh.tri_uv[src]
        a_uv = 0.5 * np.abs((uv[:, 1, 0] - uv[:, 0, 0]) * (uv[:, 2, 1] - uv[:, 0, 1])
                            - (uv[:, 1, 1] - uv[:, 0, 1]) * (uv[:, 2, 0] - uv[:, 0, 0])) * self.res ** 2
        ts = np.sqrt(mesh.F_area[src] / np.maximum(a_uv, 1e-12))
        med = float(np.median(ts)) if len(ts) else 0.0
        ext = (d[ys, xs] <= 2.5) & (ts <= 3.0 * med) & (w.min(1) > -4.0)
        w = np.where(ext[:, None], w, wc)
        tri[ys, xs] = src
        bary[ys, xs] = w

    def _derive(self):
        m = self.mesh
        tri = self.tri_img.reshape(-1)
        self.vflat = np.nonzero(tri >= 0)[0]
        t = tri[self.vflat]
        b = self.bary_img.reshape(-1, 3)[self.vflat].astype(np.float64)
        Vt = m.V[m.F_v[t]]                                  # (N,3,3)
        self.P = np.einsum("nkc,nk->nc", Vt, b).astype(np.float32)
        Nt = m.paint_normals()[t]
        n = np.einsum("nkc,nk->nc", Nt, b)
        n /= np.maximum(np.linalg.norm(n, axis=-1, keepdims=True), 1e-9)
        self.NRM = n.astype(np.float32)
        self.FN = m.F_normal[t].astype(np.float32)
        self.PART = m.F_part[t].astype(np.int32)
        self.TRI = t.astype(np.int32)
        uv = m.tri_uv
        e1, e2 = uv[:, 1] - uv[:, 0], uv[:, 2] - uv[:, 0]
        a_uv = 0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) * self.res ** 2
        ts = np.sqrt(m.F_area / np.maximum(a_uv, 1e-12))
        self.TEX = ts[t].astype(np.float32)
        self.INS = self.inside_img.reshape(-1)[self.vflat]
        self.N = len(self.vflat)
        self.ALL = np.arange(self.N, dtype=np.int64)
        tin = self.TEX[self.INS]
        med = float(np.median(tin)) if len(tin) else 1.0
        self.tex_med = med
        self.TEXC = np.clip(self.TEX, 0.05 * med, 3.0 * med)   # clamped for anti-aliasing
        self.tex_max = float(self.TEXC.max()) if self.N else 1.0
        self.lo = self.P.min(0) if self.N else np.zeros(3, np.float32)
        self.hi = self.P.max(0) if self.N else np.zeros(3, np.float32)
        self._grid = None

    # -- spatial index ------------------------------------------------------
    def _build_grid(self, G: int = 48):
        ext = np.maximum(self.hi - self.lo, 1e-6).astype(np.float64)
        cell = float(ext.max()) / G
        dims = np.maximum(1, np.ceil(ext / cell).astype(np.int64))
        c = np.minimum(((self.P - self.lo) / cell).astype(np.int64), dims - 1)
        key = (c[:, 0] * dims[1] + c[:, 1]) * dims[2] + c[:, 2]
        order = np.argsort(key, kind="stable")
        starts = np.searchsorted(key[order], np.arange(int(np.prod(dims)) + 1))
        self._grid = (cell, dims, order, starts)

    def query_box(self, lo, hi) -> np.ndarray:
        """Sorted indices of the texels whose position lies inside the world box [lo, hi]."""
        if self._grid is None:
            self._build_grid()
        cell, dims, order, starts = self._grid
        lo = np.asarray(lo, np.float64)
        hi = np.asarray(hi, np.float64)
        a = np.clip(np.floor((lo - self.lo) / cell).astype(np.int64), 0, dims - 1)
        b = np.clip(np.floor((hi - self.lo) / cell).astype(np.int64), 0, dims - 1)
        if np.any(hi < self.lo) or np.any(lo > self.hi):
            return np.zeros(0, np.int64)
        ix, iy = np.meshgrid(np.arange(a[0], b[0] + 1), np.arange(a[1], b[1] + 1), indexing="ij")
        row = (ix.reshape(-1) * dims[1] + iy.reshape(-1)) * dims[2]
        s, e = starts[row + a[2]], starts[row + b[2] + 1]
        cnt = e - s
        tot = int(cnt.sum())
        if not tot:
            return np.zeros(0, np.int64)
        idx = order[np.repeat(s - np.cumsum(cnt) + cnt, cnt) + np.arange(tot)]
        P = self.P[idx]
        ok = np.all((P >= lo.astype(np.float32)) & (P <= hi.astype(np.float32)), axis=1)
        return np.sort(idx[ok])

    # -- compact <-> image ------------------------------------------------
    def image(self, vals, dom=None, fill=0.0, dtype=np.float32):
        """Scatter per-texel values (over ``dom`` or all texels) into a res x res image."""
        out = np.full(self.res * self.res, fill, dtype)
        idx = self.vflat if dom is None else self.vflat[dom]
        out[idx] = vals
        return out.reshape(self.res, self.res)

    def _img3(self, arr):
        out = np.full((self.res * self.res, 3), np.nan, np.float32)
        out[self.vflat] = arr
        return out.reshape(self.res, self.res, 3)

    def _lazy(self, key, fn):
        if key not in self.__dict__:
            self.__dict__[key] = fn()
        return self.__dict__[key]

    @property
    def valid(self):
        return self._lazy("_valid", lambda: self.tri_img >= 0)

    @property
    def inside(self):
        return self.inside_img

    @property
    def tri(self):
        return self.tri_img

    @property
    def bary(self):
        return self.bary_img

    @property
    def pos(self):
        return self._lazy("_pos", lambda: self._img3(self.P))

    @property
    def nrm(self):
        return self._lazy("_nrm", lambda: self._img3(self.NRM))

    @property
    def fnrm(self):
        return self._lazy("_fnrm", lambda: self._img3(self.FN))

    @property
    def part(self):
        return self._lazy("_part", lambda: self.image(self.PART, fill=-1, dtype=np.int32))

    @property
    def texel(self):
        return self._lazy("_texel", lambda: self.image(self.TEX, fill=np.inf))

    def valid_index(self):
        return self._lazy("_vidx", lambda: np.nonzero(self.valid))

    # ------------------------------------------------------------------
    def part_ids(self, names) -> list[int]:
        if isinstance(names, str):
            names = [names]
        return [self.mesh.parts.index(n) for n in names if n in self.mesh.parts]

    def part_mask(self, names) -> np.ndarray:
        return np.isin(self.part, self.part_ids(names))

    def overlap_report(self, top: int = 6) -> dict:
        """Stacked / overlapping UV islands: those texels can show only one of the 3D points
        mapped to them, so asymmetric paint (text, decals) appears on every stacked copy."""
        if not len(self._overlap_flat):
            return {"overlap_fraction": 0.0}
        tri = self.tri_img.reshape(-1)[self._overlap_flat]
        parts = np.bincount(self.mesh.F_part[tri[tri >= 0]], minlength=len(self.mesh.parts))
        order = np.argsort(-parts)[:top]
        return {"overlap_fraction": round(self.overlap_fraction, 4),
                "parts": {self.mesh.parts[i]: int(parts[i]) for i in order if parts[i]}}

    def save_npz(self, path):
        np.savez_compressed(path, tri=self.tri_img, bary=self.bary_img, inside=self.inside_img)


def texture_set_tiles(mesh: Mesh) -> dict[str, list[tuple[int, int]]]:
    ft = face_tiles(mesh)
    out = {}
    for i, m in enumerate(mesh.materials):
        sel = mesh.F_mat == i
        out[m] = sorted({tuple(int(v) for v in t) for t in np.unique(ft[sel], axis=0)}) if sel.any() else []
    return out


def atlas_key(material: str, tile, tiles) -> str:
    """Texture-set key: the material name, or ``"name.1002"`` for UDIM tiles."""
    return material if len(tiles) <= 1 else f"{material}.{udim_number(tile)}"


def build_all(mesh: Mesh, res: int | dict = 2048, pad: int = 6, cache_dir: str | None = None,
              mesh_key: str = "", existing: dict | None = None) -> dict[str, Atlas]:
    """One Atlas per texture set (and UDIM tile), built in parallel threads.
    cache_dir + mesh_key (e.g. obj path + mtime + size): reuse rasterized atlases on disk.
    existing: atlases to keep when their resolution is unchanged."""
    import hashlib
    import os
    from concurrent.futures import ThreadPoolExecutor

    jobs = []
    for m, tiles in texture_set_tiles(mesh).items():
        r = int(res.get(m, 2048) if isinstance(res, dict) else res)
        for t in (tiles or [(0, 0)]):
            k = atlas_key(m, t, tiles)
            old = (existing or {}).get(k)
            if old is not None and old.res == r and old.pad == pad:
                jobs.append((k, old))
                continue
            path = None
            if cache_dir and mesh_key:
                h = hashlib.sha1(f"{mesh_key}|{m}|{t}|{r}|{pad}|{_CACHE_VERSION}".encode()).hexdigest()[:20]
                path = os.path.join(cache_dir, f"atlas_{h}.npz")
            jobs.append((k, (m, r, t, path)))

    def run(job):
        k, spec = job
        if isinstance(spec, Atlas):
            return k, spec
        m, r, t, path = spec
        return k, Atlas(mesh, m, r, pad, t, cache_path=path)

    with ThreadPoolExecutor(min(4, max(1, len(jobs)))) as ex:
        return dict(ex.map(run, jobs))
