"""Offline generator previews, rivets and fragment pruning on a small closed mesh."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
pytest.importorskip("scipy")

from substance_painter_mcp.surface import chains as CH
from substance_painter_mcp.surface import compose as C


def test_prune_drops_isolated_fragment_only():
    long = {"points": [[0, 0, 0], [50, 0, 0]], "closed": False}
    joiner = {"points": [[50, 0, 0], [52, 0, 0]], "closed": False}
    orphan = {"points": [[100, 100, 0], [102, 100, 0]], "closed": False}
    kept, n = CH.prune([long, joiner, orphan], 10, 1.0)
    assert n == 1 and orphan not in kept and joiner in kept


def test_rivets_spacing_and_offset():
    pl = [{"points": [[0, 0, 0], [40, 0, 0]], "normals": [[0, 0, 1], [0, 0, 1]]}]
    pts = CH.rivets(pl, 4.0, 1.0, "both")
    P = np.array([p["points"][0] for p in pts])
    assert len(P) == 2 * 10
    assert np.allclose(np.abs(P[:, 1]), 1.0)
    xs = np.sort(np.unique(P[:, 0].round(6)))
    assert np.allclose(np.diff(xs), 4.0)


def _cube(tmp_path):
    # unit cube (10 units), each face its own UV cell in a 3x2 grid
    V = [(-5, -5, -5), (5, -5, -5), (5, 5, -5), (-5, 5, -5), (-5, -5, 5), (5, -5, 5), (5, 5, 5), (-5, 5, 5)]
    quads = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (2, 3, 7, 6), (1, 2, 6, 5), (0, 4, 7, 3)]
    lines = ["mtllib x.mtl"] + [f"v {x} {y} {z}" for x, y, z in V]
    vt = []
    for k in range(6):
        u0, v0 = (k % 3) / 3 + 0.02, (k // 3) / 2 + 0.02
        u1, v1 = u0 + 1 / 3 - 0.04, v0 + 0.5 - 0.04
        vt += [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
    lines += [f"vt {u} {v}" for u, v in vt]
    lines += ["g Box", "usemtl M"]
    for k, q in enumerate(quads):
        t = [4 * k + 1, 4 * k + 2, 4 * k + 3, 4 * k + 4]
        a, b, c, d = (i + 1 for i in q)
        lines.append(f"f {a}/{t[0]} {b}/{t[1]} {c}/{t[2]}")
        lines.append(f"f {a}/{t[0]} {c}/{t[2]} {d}/{t[3]}")
    p = tmp_path / "cube.obj"
    p.write_text("\n".join(lines) + "\n")
    from substance_painter_mcp.surface.atlas import Atlas
    from substance_painter_mcp.surface.mesh import load_obj

    mesh = load_obj(str(p))
    return mesh, {"M": Atlas(mesh, "M", 128, pad=2)}


def test_generator_ops_evaluate(tmp_path):
    mesh, ats = _cube(tmp_path)
    comp = C.Compiler(mesh, ats)
    for expr in ({"cavity": {}}, {"ao": {}}, {"edge_wear": {"level": 0.6}}, {"dirt": {"level": 0.6}},
                 {"curvature": {}}, {"sphere": {"center": [0, 0, 0], "radius": 8.0}}):
        for at in ats.values():
            v = comp.eval(expr, at)
            assert v.shape == (at.res, at.res) and np.isfinite(v).all() and v.min() >= 0 and v.max() <= 1
    # a convex cube is fully open to the sky (AO ~ 1) and its edges are convex (wear > 0)
    at = ats["M"]
    assert comp.eval({"ao": {}}, at)[at.inside].mean() > 0.9
    assert comp.eval({"edge_wear": {"level": 0.9, "grunge": 0.0}}, at)[at.inside].max() > 0.5
    doc = {"layers": [{"name": "a", "anchor": "x", "fill": {"basecolor": "#000000"},
                       "mask": {"sphere": {"center": [0, 0, 0], "radius": 8.0}}},
                      {"name": "b", "fill": {"basecolor": "#ffffff"}, "mask": {"anchor": "x"}}]}
    r = comp.compile(doc, str(tmp_path))
    assert r["layers"][0]["coverage"] == r["layers"][1]["coverage"]
