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


def test_reference_registration_and_projection(tmp_path):
    from PIL import Image

    from substance_painter_mcp.surface import register as G
    from substance_painter_mcp.surface.service import Session

    # an L-shaped plate seen from the top, drawn as a reference: rotated, mirrored, rescaled
    obj = "\n".join(["v 0 0 0", "v 20 0 0", "v 20 0 6", "v 6 0 6", "v 6 0 14", "v 0 0 14",
                     "vt 0 0", "vt 1 0", "vt 1 0.3", "vt 0.3 0.3", "vt 0.3 0.7", "vt 0 0.7",
                     "vn 0 1 0", "g Plate", "usemtl M",
                     "f 1/1/1 3/3/1 2/2/1", "f 1/1/1 4/4/1 3/3/1", "f 1/1/1 6/6/1 5/5/1", "f 1/1/1 5/5/1 4/4/1"])
    (tmp_path / "l.obj").write_text(obj + "\n")
    s = Session()
    s.load(str(tmp_path / "l.obj"), {"M": 256})
    cam_v = s.view("top", "clay", px=400)
    cam, gb = s.views[cam_v["view_id"]]
    sil = gb.mask
    ref = np.full(sil.shape + (3,), 235, np.uint8)
    ref[sil] = (90, 90, 90)
    ys, xs = np.nonzero(sil)
    # a red spot on the reference, at the plate's far corner region
    spot = (np.abs(xs - np.percentile(xs, 90)) < 6) & (np.abs(ys - np.percentile(ys, 50)) < 6)
    ref[ys[spot], xs[spot]] = (200, 40, 40)
    im = Image.fromarray(ref).transpose(Image.FLIP_LEFT_RIGHT).rotate(90, expand=True)
    im = im.resize((im.width * 3 // 4, im.height * 3 // 4))
    im.save(tmp_path / "ref.png")
    r = s.reference(str(tmp_path / "ref.png"), "top", px=400)
    assert r["fit"]["iou"] > 0.95
    assert r["fit"]["orientation"]["mirrored"] is True        # the L is not symmetric
    doc = {"layers": [{"name": "red", "mask": {"reference": {"ref_id": r["ref_id"], "mode": "color",
                                                             "color": "#c82828", "tol": 0.1}}}]}
    res = s.compile(doc, str(tmp_path / "o"))
    assert 0.0 < res["layers"][0]["coverage"]["M"] < 0.1
    # a point picked on the reference lands on the plate
    hit = s.pick(None, [[im.width / 2, im.height / 2]], ref_id=r["ref_id"])
    assert G is not None and (hit[0] is None or hit[0]["part"] == "Plate")


def test_line_centrelines_close_junctions():
    from substance_painter_mcp.surface import register as G

    strength = np.zeros((60, 90), np.float32)
    strength[28:31, 8:82] = 1.0          # a horizontal line
    strength[8:52, 43:46] = 1.0          # crossing it
    inside = np.ones_like(strength, bool)
    paths = G.line_centrelines(strength, inside, threshold=0.4, min_len_px=5, edge_margin_px=1, smooth_px=0)
    assert len(paths) == 4
    ends = np.vstack([p[[0, -1]] for p in paths])
    centre = ends[np.linalg.norm(ends - [44.5, 29.5], axis=1) < 3]
    assert len(centre) == 4 and np.ptp(centre, axis=0).max() < 1e-6   # all four meet at one point


def test_edited_chains_file_is_never_served_from_any_cache(tmp_path, monkeypatch):
    """The layer cache (in memory and on disk) keys on the files a mask reads."""
    import json
    import time

    import tempfile
    from substance_painter_mcp.surface.service import Session

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / "m.obj").write_text(quads_obj())
    chains = tmp_path / "c.json"
    chains.write_text(json.dumps([{"points": [[-8, 0, 2], [8, 0, 2]], "closed": False}]))
    doc = {"layers": [{"name": "L", "fill": {"basecolor": "#000000"},
                       "mask": {"curves": {"chains": "c.json", "width": 1.0}}}]}
    s = Session()
    s.load(str(tmp_path / "m.obj"), {"M": 256})
    a = s.compile(doc, str(tmp_path / "o1"), base_dir=str(tmp_path))["layers"][0]
    time.sleep(0.02)
    chains.write_text(json.dumps([{"points": [[-8, 0, 2], [8, 0, 2]], "closed": False},
                                  {"points": [[-8, 0, 6], [8, 0, 6]], "closed": False}]))
    b = s.compile(doc, str(tmp_path / "o2"), base_dir=str(tmp_path))["layers"][0]
    assert not b.get("cached") and b["coverage"]["M"] > 1.8 * a["coverage"]["M"]
    # a fresh session (new process in practice) reuses the compiled layer from disk
    s2 = Session()
    s2.load(str(tmp_path / "m.obj"), {"M": 256})
    c = s2.compile(doc, str(tmp_path / "o3"), base_dir=str(tmp_path))["layers"][0]
    assert c.get("cached") and c["coverage"] == b["coverage"]


def test_paint_warnings_for_thin_lines_small_text_and_stacked_uvs(tmp_path, monkeypatch):
    import tempfile

    from substance_painter_mcp.surface.service import Session, check

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / "m.obj").write_text(quads_obj(stacked=True))
    s = Session()
    s.load(str(tmp_path / "m.obj"), {"M": 128})
    tex = float(np.median(s.atlases["M"].TEX))
    doc = {"layers": [
        {"name": "thin", "fill": {"basecolor": "#000000"},
         "mask": {"curves": {"chains": [{"points": [[-9, 0, 3], [9, 0, 3]]}], "width": 0.5 * tex}}},
        {"name": "label", "fill": {"basecolor": "#ffffff"},
         "mask": {"text": {"text": "AB", "center": [5, 0, 5], "right": [1, 0, 0], "up": [0, 0, -1], "height": 2.0}}}]}
    w = check(s, s.compile(doc, str(tmp_path / "o")), symmetric=False)["warnings"]
    assert any("'thin'" in x and "texels" in x for x in w)
    assert any("'label'" in x and "hard to read" in x for x in w)
    assert any("'label'" in x and "stacked UVs" in x for x in w)
    assert not any("'thin'" in x and "also appear" in x for x in w)   # symmetric paint is fine there


def test_world_region_on_hidden_copy_of_stacked_uvs_paints_and_says_so(tmp_path, monkeypatch):
    """Stacked UVs: the atlas keeps one face per texel (here the Right quad's), so a box on the
    Left copy found no texel and painted nothing. Every copy now counts; the paint shows on
    both copies (as in Painter) and the self-check says which copy was hidden."""
    import tempfile

    from substance_painter_mcp.surface import render as R
    from substance_painter_mcp.surface.service import Session, check

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / "m.obj").write_text(quads_obj(stacked=True))
    s = Session()
    s.load(str(tmp_path / "m.obj"), {"M": 128})
    at = s.atlases["M"]
    assert at.shadow is not None and set(np.unique(at.shadow.PART)) == {s.mesh.parts.index("Left")}
    box_l = {"box": {"lo": [-8, -1, 2], "hi": [-4, 1, 6]}}
    box_r = {"box": {"lo": [4, -1, 2], "hi": [8, 1, 6]}}
    doc = {"layers": [
        {"name": "left", "fill": {"basecolor": "#ff0000"}, "anchor": "l",
         "mask": {"mul": [{"parts": ["Left"]}, box_l]}},
        {"name": "right", "fill": {"basecolor": "#ff0000"}, "mask": box_r},
        {"name": "from anchor", "fill": {"basecolor": "#00ff00"}, "mask": {"mul": [{"anchor": "l"}, box_l]}},
        {"name": "both halves", "fill": {"basecolor": "#0000ff"},
         "mask": {"union": [{"box": {"lo": [-8, -1, 2], "hi": [-6, 1, 6]}}, {"box": {"lo": [6, -1, 2], "hi": [8, 1, 6]}}]}}]}
    res = s.compile(doc, str(tmp_path / "o"))
    cov = {L["name"]: L["coverage"].get("M", 0.0) for L in res["layers"]}
    assert cov["left"] > 0.1 and abs(cov["left"] - cov["right"]) < 0.01
    assert abs(cov["from anchor"] - cov["left"]) < 0.01           # earlier layers seen from the hidden copy
    assert abs(cov["both halves"] - cov["right"]) < 0.01           # the two halves land on the same texels
    w = check(s, res, symmetric=False)["warnings"]
    assert any("'left'" in x and "hidden copy" in x and "Left" in x for x in w)
    assert not any("'right'" in x and "hidden copy" in x for x in w)
    # picking the hidden copy says its texels show the other copy too
    r = s.view("top", px=300)
    cam, _ = s.views[r["view_id"]]
    pts = []
    for p in ([-5, 0, 5], [5, 0, 5]):
        x, y, _ = cam.project(np.array(p, float))
        pts.append([float(x) + R.ANN_LEFT, float(y) + R.ANN_TOP])
    hl, hr = s.pick(r["view_id"], pts)
    assert hl["part"] == "Left" and hl["stacked_uv"]["texel_shows_also"] == "Right"
    assert hr["part"] == "Right" and "stacked_uv" not in hr
