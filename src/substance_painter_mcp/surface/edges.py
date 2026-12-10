"""Feature edges of a mesh as 3D polylines: sharp convex edges (where paint chips),
concave creases (where dirt collects) and open boundaries (part outlines)."""
from __future__ import annotations

import numpy as np

from .mesh import Mesh


def feature_edges(mesh: Mesh, min_angle: float = 30.0, kind: str = "convex", parts=None,
                  weld: float = 1e-3, boundary: bool = False):
    """Returns polylines (2-point segments) with per-point normals for edges whose dihedral
    angle exceeds ``min_angle`` degrees. kind: convex | concave | any.
    boundary=True also returns open edges (edges used by one triangle: part outlines)."""
    V = mesh.V
    key = np.round(V / weld).astype(np.int64)
    _, wid = np.unique(key, axis=0, return_inverse=True)
    wid = wid.reshape(-1)
    F = wid[mesh.F_v]
    sel = np.ones(len(F), bool)
    if parts is not None:
        ids = [mesh.parts.index(p) for p in ([parts] if isinstance(parts, str) else parts) if p in mesh.parts]
        sel = np.isin(mesh.F_part, ids)
    fidx = np.nonzero(sel)[0]
    e = np.concatenate([F[fidx][:, [0, 1]], F[fidx][:, [1, 2]], F[fidx][:, [2, 0]]])
    opp = np.concatenate([mesh.F_v[fidx][:, 2], mesh.F_v[fidx][:, 0], mesh.F_v[fidx][:, 1]])
    owner = np.concatenate([fidx, fidx, fidx])
    e_s = np.sort(e, axis=1)
    order = np.lexsort((e_s[:, 1], e_s[:, 0]))
    e_s, owner, opp, e = e_s[order], owner[order], opp[order], e[order]
    same = np.all(e_s[1:] == e_s[:-1], axis=1)
    out = []
    # representative vertex position per welded id
    rep = np.zeros((wid.max() + 1, 3))
    rep[wid] = V
    i = 0
    n = len(e_s)
    cos_t = np.cos(np.radians(min_angle))
    while i < n:
        j = i + 1
        while j < n and same[j - 1]:
            j += 1
        if j - i == 2:
            f0, f1 = owner[i], owner[i + 1]
            n0, n1 = mesh.F_normal[f0], mesh.F_normal[f1]
            c = float(n0 @ n1)
            if c < cos_t:
                a, b = rep[e_s[i, 0]], rep[e_s[i, 1]]
                # convex if the other face's far vertex lies below face 0's plane
                far = V[opp[i + 1]]
                s = float((far - a) @ n0)
                convex = s < 0
                if kind == "any" or (kind == "convex") == convex:
                    nn = n0 + n1
                    nn = nn / max(np.linalg.norm(nn), 1e-9)
                    out.append({"points": [a, b], "normals": [nn, nn], "angle": float(np.degrees(np.arccos(np.clip(c, -1, 1))))})
        elif j - i == 1 and boundary:
            a, b = rep[e_s[i, 0]], rep[e_s[i, 1]]
            nn = mesh.F_normal[owner[i]]
            out.append({"points": [a, b], "normals": [nn, nn], "boundary": True})
        i = j
    return out
