"""Feature edges of a mesh as 3D polylines: sharp convex edges (where paint chips),
concave creases (where dirt collects) and open boundaries (part outlines)."""
from __future__ import annotations

import numpy as np

from .mesh import Mesh


def edge_table(mesh: Mesh, weld: float | None = None):
    """Unique welded edges with their two faces. Cached on the mesh.
    Returns dict with a, b (welded vertex ids), f0, f1 (f1 = -1 for open edges),
    opp1 (vertex of f1 opposite the edge), k0/k1 (edge slot in each face), rep (positions)."""
    weld = mesh.weld_tol(weld)
    c = getattr(mesh, "_edge_table", None)
    if c is not None and c["weld"] == weld:
        return c
    V = mesh.V
    key = np.round(V / weld).astype(np.int64)
    _, wid = np.unique(key, axis=0, return_inverse=True)
    wid = wid.reshape(-1)
    F = wid[mesh.F_v]
    nf = len(F)
    f = np.repeat(np.arange(nf), 3)
    k = np.tile(np.arange(3), nf)
    a, b = F[f, k], F[f, (k + 1) % 3]
    lo, hi = np.minimum(a, b), np.maximum(a, b)
    o = np.lexsort((hi, lo))
    lo, hi, f, k = lo[o], hi[o], f[o], k[o]
    first = np.ones(len(lo), bool)
    first[1:] = (lo[1:] != lo[:-1]) | (hi[1:] != hi[:-1])
    start = np.nonzero(first)[0]
    cnt = np.diff(np.append(start, len(lo)))
    rep = np.zeros((wid.max() + 1, 3))
    rep[wid] = V
    s1 = np.minimum(start + 1, len(lo) - 1)
    two = cnt == 2
    c = {"weld": weld, "a": lo[start], "b": hi[start], "f0": f[start], "k0": k[start],
         "f1": np.where(two, f[s1], -1), "k1": np.where(two, k[s1], 0), "count": cnt, "rep": rep, "wid": wid}
    mesh._edge_table = c
    return c


def _smooth_shared(mesh: Mesh, et, idx):
    """True where both faces use the same shading normal at both edge ends (artist-smoothed)."""
    if mesh.N is None or mesh.F_n is None or (mesh.F_n < 0).any():
        return np.zeros(len(idx), bool)
    wid = et["wid"]
    f0, f1, k0 = et["f0"][idx], et["f1"][idx], et["k0"][idx]
    ok = np.ones(len(idx), bool)
    for end in (0, 1):
        v0 = mesh.F_v[f0, (k0 + end) % 3]
        w = wid[v0]
        n0 = mesh.N[mesh.F_n[f0, (k0 + end) % 3]]
        # the same welded vertex in f1
        n1 = np.zeros_like(n0)
        for j in range(3):
            m = wid[mesh.F_v[f1, j]] == w
            n1[m] = mesh.N[mesh.F_n[f1[m], j]]
        ok &= np.einsum("ij,ij->i", n0, n1) > 0.995
    return ok


def feature_edges(mesh: Mesh, min_angle: float = 30.0, kind: str = "convex", parts=None,
                  weld: float | None = None, boundary: bool = False, respect_smoothing: bool = True,
                  hard_angle: float = 89.0):
    """Returns 2-point polylines with per-point normals for edges whose dihedral angle
    exceeds ``min_angle`` degrees. kind: convex | concave | any.
    boundary=True also returns open edges (edges used by one triangle: part outlines).

    respect_smoothing: an edge the model shades smoothly (both faces share their vertex
    normals) is a curved surface drawn with facets, not a real edge, so it is skipped unless
    sharper than ``hard_angle``. This stops edge wear painting dashes along the facets of a
    low-poly but smooth-shaded mesh."""
    et = edge_table(mesh, weld)
    f0, f1 = et["f0"], et["f1"]
    sel = np.ones(len(f0), bool)
    if parts is not None:
        ids = [mesh.parts.index(p) for p in ([parts] if isinstance(parts, str) else parts) if p in mesh.parts]
        inp = np.isin(mesh.F_part, ids)
        sel = inp[f0] | np.where(f1 >= 0, inp[np.maximum(f1, 0)], False)
    rep = et["rep"]
    out = []
    two = np.nonzero(sel & (et["count"] == 2))[0]
    n0, n1 = mesh.F_normal[f0[two]], mesh.F_normal[f1[two]]
    c = np.einsum("ij,ij->i", n0, n1)
    keep = c < np.cos(np.radians(min_angle))
    two, n0, n1, c = two[keep], n0[keep], n1[keep], c[keep]
    A, B = rep[et["a"][two]], rep[et["b"][two]]
    # convex if f1's far vertex lies below f0's plane
    k1 = et["k1"][two]
    far = mesh.V[mesh.F_v[f1[two], (k1 + 2) % 3]]
    convex = np.einsum("ij,ij->i", far - A, n0) < 0
    ang = np.degrees(np.arccos(np.clip(c, -1, 1)))
    m = np.ones(len(two), bool) if kind == "any" else (convex if kind == "convex" else ~convex)
    if respect_smoothing:
        m &= ~_smooth_shared(mesh, et, two) | (ang > hard_angle)
    nn = n0 + n1
    nn /= np.maximum(np.linalg.norm(nn, axis=1, keepdims=True), 1e-9)
    for i in np.nonzero(m)[0]:
        out.append({"points": [A[i], B[i]], "normals": [nn[i], nn[i]], "angle": float(ang[i])})
    if boundary:
        one = np.nonzero(sel & (et["count"] == 1))[0]
        for i in one:
            nb = mesh.F_normal[f0[i]]
            out.append({"points": [rep[et["a"][i]], rep[et["b"][i]]], "normals": [nb, nb], "boundary": True})
    return out


def drop_short_chains(polylines, min_length: float, tol: float | None = None):
    """Drop feature edges that belong to connected edge chains shorter than ``min_length``
    in total (the short concave rims of bumps, fasteners and other small details)."""
    if not polylines or min_length <= 0:
        return polylines
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    P = np.array([[e["points"][0], e["points"][-1]] for e in polylines], np.float64)
    L = np.linalg.norm(P[:, 1] - P[:, 0], axis=1)
    tol = tol or max(float(np.median(L)) * 1e-3, 1e-6)
    _, vid = np.unique(np.round(P.reshape(-1, 3) / tol).astype(np.int64), axis=0, return_inverse=True)
    vid = vid.reshape(-1, 2)
    n = int(vid.max()) + 1
    g = coo_matrix((np.ones(len(vid)), (vid[:, 0], vid[:, 1])), shape=(n, n))
    _, lab = connected_components(g, directed=False)
    comp = lab[vid[:, 0]]
    total = np.bincount(comp, L)
    return [e for e, c in zip(polylines, comp) if total[c] >= min_length]
