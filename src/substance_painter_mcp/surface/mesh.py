"""Minimal OBJ loader: triangles with positions, UVs, normals, part (group) and material."""
from __future__ import annotations

import numpy as np


class Mesh:
    def __init__(self, V, UV, N, F_v, F_t, F_n, F_part, F_mat, parts, materials):
        self.V, self.UV, self.N = V, UV, N
        self.F_v, self.F_t, self.F_n = F_v, F_t, F_n
        self.F_part, self.F_mat = F_part, F_mat
        self.parts, self.materials = parts, materials
        a, b, c = (V[F_v[:, k]] for k in range(3))
        fn = np.cross(b - a, c - a)
        self.F_area = 0.5 * np.linalg.norm(fn, axis=1)
        self.F_normal = fn / np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-12)

    def rename_materials(self, mapping: dict[str, str]) -> bool:
        """Rename materials (OBJ names -> Painter texture-set names). Materials that end up with
        the same name are merged. Always applied to the names the OBJ had, so a later map
        replaces an earlier one. Returns True if the names changed."""
        if not hasattr(self, "obj_materials"):
            self.obj_materials, self.obj_F_mat = list(self.materials), self.F_mat.copy()
        names: list[str] = []
        remap = np.zeros(max(len(self.obj_materials), 1), np.int32)
        for i, m in enumerate(self.obj_materials):
            new = str((mapping or {}).get(m, m))
            if new not in names:
                names.append(new)
            remap[i] = names.index(new)
        changed = names != self.materials or not np.array_equal(remap[self.obj_F_mat], self.F_mat)
        self.materials, self.F_mat = names, remap[self.obj_F_mat].astype(np.int32)
        self.material_map = {m: n for m, n in (mapping or {}).items() if m in self.obj_materials}
        return bool(changed)

    @property
    def diag(self) -> float:
        """Bounding-box diagonal: the mesh's own length scale (models range from 7 cm toy cars
        to 30 m aircraft, so tolerances are relative to this, never absolute)."""
        if getattr(self, "_diag", None) is None:
            self._diag = float(np.linalg.norm(self.V.max(0) - self.V.min(0))) if len(self.V) else 1.0
        return max(self._diag, 1e-12)

    def weld_tol(self, weld=None) -> float:
        return float(weld) if weld else 1e-6 * self.diag

    @property
    def tri_pos(self):
        return self.V[self.F_v]  # (F,3,3)

    @property
    def tri_uv(self):
        return self.UV[self.F_t]  # (F,3,2)

    def tri_nrm(self):
        if self.N is None or self.F_n is None or (self.F_n < 0).any():
            return np.repeat(self.F_normal[:, None, :], 3, axis=1)
        return self.N[self.F_n]

    def paint_normals(self, crease: float = 50.0) -> np.ndarray:
        """Per-corner normals (F,3,3) for painting, continuous across UV seams.

        Many assets split their shading normals wherever the UVs split (a side effect of
        exporting for normal-map baking), so a "facing" mask built on them breaks at every
        UV seam. Here each corner averages the shading normals of all corners at the same
        welded position whose face is within ``crease`` degrees of its own face, or whose
        shading normal already agrees with its own. Real hard edges (sharper than ``crease``
        and split by the artist) stay hard. Cached."""
        key = ("_pn", crease)
        if getattr(self, "_pn_key", None) == key:
            return self._pn
        tn = self.tri_nrm().reshape(-1, 3)
        nf = len(self.F_v)
        if nf == 0:
            return tn.reshape(-1, 3, 3)
        wkey = np.round(self.V / self.weld_tol()).astype(np.int64)
        _, wid = np.unique(wkey, axis=0, return_inverse=True)
        w = wid.reshape(-1)[self.F_v.reshape(-1)]                 # welded vertex per corner
        fc = np.repeat(np.arange(nf), 3)
        order = np.argsort(w, kind="stable")
        ws = w[order]
        start = np.nonzero(np.r_[True, ws[1:] != ws[:-1]])[0]
        size = np.diff(np.r_[start, len(ws)])
        size = np.minimum(size, 64)                               # pathological poles: cap pairs
        g = np.repeat(np.arange(len(start)), size * size)
        k = np.arange(int((size * size).sum())) - np.repeat(np.cumsum(size * size) - size * size, size * size)
        sz = np.repeat(size, size * size)
        a = order[start[g] + k // sz]
        b = order[start[g] + k % sz]
        fa, fb = self.F_normal[fc[a]], self.F_normal[fc[b]]
        link = (np.einsum("ij,ij->i", fa, fb) > np.cos(np.radians(crease))) | \
               (np.einsum("ij,ij->i", tn[a], tn[b]) > 0.999)
        # smoothing groups = connected components of linked corners around each vertex, so the
        # two faces of any smooth edge always end up with the same normal there
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components

        n = len(tn)
        G = coo_matrix((np.ones(int(link.sum()), np.int8), (a[link], b[link])), shape=(n, n))
        _, lab = connected_components(G, directed=False)
        acc = np.zeros((lab.max() + 1, 3))
        np.add.at(acc, lab, tn)
        acc = acc[lab]
        nrm = np.linalg.norm(acc, axis=1, keepdims=True)
        out = np.where(nrm > 1e-9, acc / np.maximum(nrm, 1e-12), tn)
        self._pn, self._pn_key = out.reshape(-1, 3, 3), key
        return self._pn

    def part_id(self, name: str) -> int:
        return self.parts.index(name)

    def mat_id(self, name: str) -> int:
        return self.materials.index(name)


def load_obj(path: str) -> Mesh:
    V, UV, N = [], [], []
    Fv, Ft, Fn, Fp, Fm = [], [], [], [], []
    parts, mats = [], []
    pidx = {}
    midx = {}
    cur_p = cur_m = -1

    def _get(d, lst, name):
        if name not in d:
            d[name] = len(lst)
            lst.append(name)
        return d[name]

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line or line[0] == "#":
                continue
            t = line.split(None, 1)
            if not t:
                continue
            k = t[0]
            if k == "v":
                V.append([float(x) for x in t[1].split()[:3]])
            elif k == "vt":
                UV.append([float(x) for x in t[1].split()[:2]])
            elif k == "vn":
                N.append([float(x) for x in t[1].split()[:3]])
            elif k in ("g", "o"):
                cur_p = _get(pidx, parts, t[1].strip() if len(t) > 1 else "default")
            elif k == "usemtl":
                cur_m = _get(midx, mats, t[1].strip())
            elif k == "f":
                vs = t[1].split()
                ids = []
                for tok in vs:
                    s = tok.split("/")
                    vi = int(s[0])
                    ti = int(s[1]) if len(s) > 1 and s[1] else 0
                    ni = int(s[2]) if len(s) > 2 and s[2] else 0
                    ids.append((vi - 1 if vi > 0 else len(V) + vi,
                                ti - 1 if ti > 0 else (len(UV) + ti if ti < 0 else -1),
                                ni - 1 if ni > 0 else (len(N) + ni if ni < 0 else -1)))
                if cur_p < 0:
                    cur_p = _get(pidx, parts, "default")
                if cur_m < 0:
                    cur_m = _get(midx, mats, "default")
                for j in range(1, len(ids) - 1):
                    tri = (ids[0], ids[j], ids[j + 1])
                    Fv.append([x[0] for x in tri])
                    Ft.append([x[1] for x in tri])
                    Fn.append([x[2] for x in tri])
                    Fp.append(cur_p)
                    Fm.append(cur_m)
    return Mesh(np.asarray(V, np.float64), np.asarray(UV, np.float64) if UV else np.zeros((1, 2)),
                np.asarray(N, np.float64) if N else None,
                np.asarray(Fv, np.int64), np.asarray(Ft, np.int64), np.asarray(Fn, np.int64),
                np.asarray(Fp, np.int32), np.asarray(Fm, np.int32), parts, mats)
