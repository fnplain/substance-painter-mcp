"""Generality of the surface engine: scale, UDIM tiles, stacked UVs, pruning, caching."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
pytest.importorskip("scipy")
pytest.importorskip("PIL")

from substance_painter_mcp.surface import compose as C  # noqa: E402
from substance_painter_mcp.surface import verify as V  # noqa: E402
from substance_painter_mcp.surface.atlas import Atlas, build_all  # noqa: E402
from substance_painter_mcp.surface.mesh import load_obj  # noqa: E402


def quads_obj(scale=1.0, uv_shift_right=(0.5, 0.5), uv_left=(0.0, 0.0), stacked=False):
    """Two 10x10 quads sharing the edge x=0 (scaled), each its own UV island."""
    s = scale
    ul = np.array(uv_left)
    ur = np.array(uv_left) if stacked else np.array(uv_shift_right)
    vts = [ul + [0.05, 0.05], ul + [0.45, 0.05], ul + [0.45, 0.45], ul + [0.05, 0.45],
           ur + [0.05, 0.05], ur + [0.45, 0.05], ur + [0.45, 0.45], ur + [0.05, 0.45]]
    lines = [f"v {-10*s} 0 0", "v 0 0 0", f"v 0 0 {10*s}", f"v {-10*s} 0 {10*s}", f"v {10*s} 0 0",
             f"v {10*s} 0 {10*s}"]
    lines += [f"vt {u} {v}" for u, v in vts] + ["vn 0 1 0", "g Left", "usemtl M",
              "f 1/1/1 2/2/1 3/3/1", "f 1/1/1 3/3/1 4/4/1", "g Right",
              "f 2/5/1 5/6/1 6/7/1", "f 2/5/1 6/7/1 3/8/1"]
    return "\n".join(lines) + "\n"


def _mesh(tmp_path, text, name="m.obj"):
    p = tmp_path / name
    p.write_text(text)
    return load_obj(str(p))


@pytest.mark.parametrize("scale", [0.001, 1.0, 1000.0])
def test_line_across_seam_any_scale(tmp_path, scale):
    mesh = _mesh(tmp_path, quads_obj(scale))
    A = {"M": Atlas(mesh, "M", 256, pad=4)}
    s = scale
    doc = {"layers": [{"name": "line", "mask": {"curves": {
        "chains": [{"points": [[-8 * s, 0, 5 * s], [8 * s, 0, 5 * s]], "normals": [[0, 1, 0], [0, 1, 0]]}],
        "width": 1.0 * s}}}]}
    res = C.Compiler(mesh, A).compile(doc, str(tmp_path / f"o{scale}"))
    cov = res["layers"][0]["coverage"]["M"]
    assert 0.05 < cov < 0.13               # a 1-unit line across 10-unit-tall islands: ~10%
    r = V.seams(mesh, res["layers"][0]["masks"], res=256)
    assert r["painted_seam_edges"] >= 1 and r["breaks"] == 0


def test_udim_tiles_become_atlases(tmp_path):
    mesh = _mesh(tmp_path, quads_obj(uv_shift_right=(1.0, 0.0)))   # right quad in tile 1002
    A = build_all(mesh, 128, 2)
    assert set(A) == {"M.1001", "M.1002"}
    assert A["M.1001"].part_ids("Left")[0] in set(A["M.1001"].PART.tolist())
    assert set(A["M.1002"].PART.tolist()) == {mesh.parts.index("Right")}
    disc = {"disc": {"center": [5, 0, 5], "radius": 2}}
    res = C.Compiler(mesh, A).compile({"layers": [{"name": "d", "mask": disc}]}, str(tmp_path / "u"))
    assert set(res["layers"][0]["masks"]) == {"M.1002"}


def test_single_offset_tile_wraps(tmp_path):
    mesh = _mesh(tmp_path, quads_obj(uv_left=(0.0, -1.0), uv_shift_right=(0.5, -0.5)))
    A = build_all(mesh, 128, 2)
    assert list(A) == ["M"] and A["M"].INS.mean() > 0.2


def test_stacked_uvs_are_reported(tmp_path):
    mesh = _mesh(tmp_path, quads_obj(stacked=True))
    a = Atlas(mesh, "M", 128, 2)
    rep = a.overlap_report()
    assert rep["overlap_fraction"] > 0.5
    clean = Atlas(_mesh(tmp_path, quads_obj(), "c.obj"), "M", 128, 2)
    assert clean.overlap_report()["overlap_fraction"] == 0.0


def test_product_pruning_matches_full_evaluation(tmp_path):
    mesh = _mesh(tmp_path, quads_obj())
    at = Atlas(mesh, "M", 256, 4)
    comp = C.Compiler(mesh, {"M": at})
    terms = [{"noise": {"scale": 3, "seed": 1}}, {"disc": {"center": [2, 0, 5], "radius": 4}},
             {"gradient": {"start": [-10, 0, 0], "end": [10, 0, 0]}}, {"not_parts": ["Left"]}]
    pruned = comp.eval({"mul": terms}, at)
    full = np.ones_like(pruned)
    for t in terms:
        full *= comp.eval(t, at)
    assert np.abs(pruned - full).max() < 1e-5
    assert pruned.max() > 0.1


def test_memo_sees_edited_chain_file(tmp_path):
    import json
    import time

    mesh = _mesh(tmp_path, quads_obj())
    A = {"M": Atlas(mesh, "M", 128, 2)}
    f = tmp_path / "c.json"
    f.write_text(json.dumps([{"points": [[-8, 0, 2], [8, 0, 2]]}]))
    doc = {"layers": [{"name": "l", "mask": {"curves": {"chains": "c.json", "width": 1}}}]}
    a = C.Compiler(mesh, A, base_dir=str(tmp_path)).eval(doc["layers"][0]["mask"], A["M"])
    time.sleep(0.02)
    f.write_text(json.dumps([{"points": [[-8, 0, 8], [8, 0, 8]]}]))
    os.utime(f, (time.time() + 5, time.time() + 5))
    b = C.Compiler(mesh, A, base_dir=str(tmp_path)).eval(doc["layers"][0]["mask"], A["M"])
    assert np.abs(a - b).max() > 0.5
