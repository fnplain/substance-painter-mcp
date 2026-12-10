"""Surface engine on a tiny cube with a deliberate UV seam."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
pytest.importorskip("scipy")
pytest.importorskip("PIL")

from substance_painter_mcp.surface import compose as C  # noqa: E402
from substance_painter_mcp.surface import fields as F  # noqa: E402
from substance_painter_mcp.surface import verify as V  # noqa: E402
from substance_painter_mcp.surface.atlas import Atlas  # noqa: E402
from substance_painter_mcp.surface.mesh import load_obj  # noqa: E402

# two 10x10 quads side by side in 3D (sharing the edge x=0), but placed apart in UV
OBJ = """mtllib x.mtl
v -10 0 0
v 0 0 0
v 0 0 10
v -10 0 10
v 10 0 0
v 10 0 10
vt 0.05 0.05
vt 0.45 0.05
vt 0.45 0.45
vt 0.05 0.45
vt 0.55 0.55
vt 0.95 0.55
vt 0.95 0.95
vt 0.55 0.95
vn 0 1 0
g Left
usemtl M
f 1/1/1 2/2/1 3/3/1
f 1/1/1 3/3/1 4/4/1
g Right
f 2/5/1 5/6/1 6/7/1
f 2/5/1 6/7/1 3/8/1
"""


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    p = tmp_path_factory.mktemp("m") / "q.obj"
    p.write_text(OBJ)
    mesh = load_obj(str(p))
    return mesh, {"M": Atlas(mesh, "M", 256, pad=4)}


def test_atlas_positions(scene):
    mesh, A = scene
    a = A["M"]
    assert a.inside.mean() > 0.25
    ys, xs = np.nonzero(a.inside)
    assert np.allclose(a.pos[ys, xs, 1], 0, atol=1e-4)
    assert a.pos[..., 0][a.inside].min() > -10.01 and a.pos[..., 0][a.inside].max() < 10.01


def test_line_crosses_uv_seam_without_break(scene, tmp_path):
    mesh, A = scene
    line = [{"points": [[-8, 0, 5], [8, 0, 5]], "normals": [[0, 1, 0], [0, 1, 0]]}]
    cov = F.curves(A["M"], line, 1.0)
    path = str(tmp_path / "l.png")
    F.to_png(C.dilate(cov, A["M"], 4), path)
    r = V.seams(mesh, {"M": path}, res=256)
    assert r["painted_seam_edges"] >= 1
    assert r["breaks"] == 0


def test_compile_document(scene, tmp_path):
    mesh, A = scene
    doc = {"layers": [
        {"name": "base", "fill": {"basecolor": "#808080"}, "mask": "all"},
        {"name": "right half", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Right"]}},
        {"name": "spot", "fill": {"basecolor": "#00ff00"},
         "mask": {"mul": [{"disc": {"center": [5, 0, 5], "radius": 2}}, {"not_parts": ["Left"]}]}},
    ]}
    res = C.Compiler(mesh, A).compile(doc, str(tmp_path))
    cov = {L["name"]: L["coverage"]["M"] for L in res["layers"]}
    assert cov["base"] == 1.0
    assert 0.45 < cov["right half"] < 0.55
    assert 0.0 < cov["spot"] < 0.1
    tex = C.flatten(res, A)["M"]
    assert tex.shape == (256, 256, 3)


def test_symmetry_check(scene, tmp_path):
    mesh, A = scene
    sym = F.disc(A["M"], [-5, 0, 5], 2) + F.disc(A["M"], [5, 0, 5], 2)
    one = F.disc(A["M"], [5, 0, 5], 2)
    for name, m, expect in (("sym", sym, 0.1), ("one", one, 0.9)):
        p = str(tmp_path / f"{name}.png")
        F.to_png(m, p)
        r = V.symmetry(A, {"M": p})
        assert (r["mirror_missing_fraction"] < expect) if name == "sym" else (r["mirror_missing_fraction"] > expect)
