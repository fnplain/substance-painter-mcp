"""Paint a standard layer document on any OBJ and run the anomaly checker on every layer.

    python scripts/anomaly_bench.py model.obj [more.obj ...] [--res 2048] [--out DIR]

The document is built from the mesh's own size, so it means the same on a 2 cm toy and a
30 m aircraft: a facing mask, 3D noise, edge wear, a panel line and rivets along a plane
section, a crisp halfspace, a gradient, a disc and a text decal on the surface. Prints one
line per layer (kind, issues) and writes report.json. Exit status 1 if anything is flagged.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from substance_painter_mcp.surface import anomaly as A  # noqa: E402
from substance_painter_mcp.surface.service import Session  # noqa: E402


def section_chain(mesh, axis: int, at: float):
    """The longest closed-ish polyline where the plane x[axis] = at cuts the mesh."""
    P = mesh.V[mesh.F_v]                                    # (F,3,3)
    s = P[..., axis] - at
    segs = []
    for f in np.nonzero((s.min(1) < 0) & (s.max(1) > 0))[0]:
        pts = []
        for i in range(3):
            a, b = P[f, i], P[f, (i + 1) % 3]
            sa, sb = s[f, i], s[f, (i + 1) % 3]
            if (sa < 0) != (sb < 0):
                pts.append(a + (b - a) * (sa / (sa - sb)))
        if len(pts) == 2:
            segs.append(pts)
    if not segs:
        return None
    # chain segments greedily by shared endpoints
    tol = 1e-5 * mesh.diag
    from scipy.spatial import cKDTree

    ends = np.array([p for s_ in segs for p in s_])
    tree = cKDTree(ends)
    used = np.zeros(len(segs), bool)
    best = []
    for start in range(len(segs)):
        if used[start]:
            continue
        used[start] = True
        chain = [segs[start][0], segs[start][1]]
        grow = True
        while grow:
            grow = False
            for j in tree.query_ball_point(chain[-1], tol):
                k = j // 2
                if not used[k]:
                    used[k] = True
                    chain.append(ends[j ^ 1])
                    grow = True
                    break
        if len(chain) > len(best):
            best = chain
    return np.array(best)


def surface_point(mesh, direction):
    """The vertex furthest along ``direction``, and its normal."""
    d = np.asarray(direction, float)
    i = int(np.argmax(mesh.V @ d))
    f = np.nonzero((mesh.F_v == i).any(1))[0]
    n = mesh.F_normal[f].mean(0)
    return mesh.V[i], n / max(np.linalg.norm(n), 1e-12)


def document(mesh):
    lo, hi = mesh.V.min(0), mesh.V.max(0)
    c, D = (lo + hi) / 2, mesh.diag
    ext = hi - lo
    ax = int(np.argmax(ext))
    chain = section_chain(mesh, ax, float(c[ax] + 0.13 * ext[ax]))
    p, n = surface_point(mesh, [0.3, 0.2, 1.0])
    right = np.cross([0, 1, 0], n)
    if np.linalg.norm(right) < 1e-6:
        right = np.cross([1, 0, 0], n)
    right /= np.linalg.norm(right)
    up = np.cross(n, right)
    tex = D / 2048 / 1.2                                     # rough texel size; widths are 3-4 texels
    layers = [
        {"name": "Facing up", "mask": {"facing": {"dir": [0, 1, 0], "lo": -0.1, "hi": 0.4}}},
        {"name": "Noise", "mask": {"levels": [{"noise": {"scale": D / 8}}, 0.4, 0.6]}},
        {"name": "Edge wear", "mask": {"edges": {"kind": "convex", "min_angle": 35, "radius": 3 * tex}}},
        {"name": "Halfspace", "mask": {"halfspace": {"origin": c.tolist(), "normal": [1, 0, 0]}}},
        {"name": "Gradient", "mask": {"gradient": {"start": lo.tolist(), "end": hi.tolist()}}},
        {"name": "Disc", "mask": {"disc": {"center": p.tolist(), "radius": D * 0.04, "normal": n.tolist()}}},
        {"name": "Text", "mask": {"text": {"text": "AB-12", "center": p.tolist(), "right": right.tolist(),
                                           "up": up.tolist(), "height": D * 0.03}}},
    ]
    if chain is not None and len(chain) > 4:
        ch = [{"points": chain.tolist(), "closed": False}]
        layers.append({"name": "Panel line", "mask": {"curves": {"chains": ch, "width": 3.5 * tex}}})
        layers.append({"name": "Rivets", "mask": {"rivets": {"chains": ch, "radius": 1.6 * tex,
                                                             "pitch": 12 * tex, "offset": 5 * tex}}})
    return {"layers": layers}


def run(obj, res, out_dir):
    S = Session()
    t = time.time()
    S.load(obj, {}, 6)
    for at in S.atlases.values():
        assert at.res == 2048 or res != 2048
    if res != 2048:
        S.load(obj, {m: res for m in S.mesh.materials}, 6)
    doc = document(S.mesh)
    comp = S.compile(doc, out_dir=os.path.join(out_dir, os.path.splitext(os.path.basename(obj))[0]))
    rep = {"obj": os.path.basename(obj), "diag": round(S.mesh.diag, 6), "load_compile_s": round(time.time() - t, 1),
           "layers": {}}
    for L in comp["layers"]:
        if not L["masks"]:
            continue
        r = A.inspect(S.mesh, S.atlases, L["masks"])
        rep["layers"][L["name"]] = {"kind": r["kind"], "issues": {k: {"count": v["count"], "where": v["where"][:3]}
                                                                    for k, v in r["issues"].items()}}
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("obj", nargs="+")
    ap.add_argument("--res", type=int, default=2048)
    ap.add_argument("--out", default=os.path.join(tempfile.gettempdir(), "anomaly_bench"))
    a = ap.parse_args()
    reps, bad = [], False
    for obj in a.obj:
        rep = run(obj, a.res, a.out)
        reps.append(rep)
        print(f"== {rep['obj']} (diag {rep['diag']}, {rep['load_compile_s']} s)")
        for name, r in rep["layers"].items():
            iss = ", ".join(f"{k} {v['count']}" for k, v in r["issues"].items()) or "clean"
            bad |= bool(r["issues"])
            print(f"   {name:<11} {r['kind']:<6} {iss}")
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "report.json"), "w") as fh:
        json.dump(reps, fh, indent=1)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
