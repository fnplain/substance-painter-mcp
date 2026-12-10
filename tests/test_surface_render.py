"""Tests for surface/render.py (offline rasterizer, shading, annotation, picking)."""
import os
import time

import numpy as np
import pytest

from substance_painter_mcp.surface import render as R
from substance_painter_mcp.surface.mesh import load_obj

JET = "/tmp/jet/jet.obj"


def _quads(tmp_path):
    """Two unit quads facing +Y: 'near' at y=1 (x,z in [0,1]) and 'far' at y=0 (x,z in [-1,2]).

    UVs: u = x, v = z on the near quad (fan-triangulated, so a shared diagonal).
    """
    obj = """
v 0 1 0
v 1 1 0
v 1 1 1
v 0 1 1
v -1 0 -1
v 2 0 -1
v 2 0 2
v -1 0 2
vt 0 0
vt 1 0
vt 1 1
vt 0 1
vn 0 1 0
g near
usemtl A
f 1/1/1 2/2/1 3/3/1 4/4/1
g far
usemtl B
f 5/1/1 6/2/1 7/3/1 8/4/1
"""
    p = tmp_path / "quads.obj"
    p.write_text(obj)
    return load_obj(str(p))


def _top_cam(px=64):
    # looking down -Y, screen up = +Z, so screen right = -X
    return R.Camera.ortho((0, -1, 0), (0, 0, 1), (0.5, 0, 0.5), 1.0, px, px)


def test_camera_project_and_ray_roundtrip():
    cam = R.Camera.ortho((1, -1, 0.3), (0, 1, 0), (5, 2, -3), 40.0, 300, 200)
    p = np.array([[6.0, 1.0, -2.0], [5.0, 2.0, -3.0]])
    x, y, d = cam.project(p)
    assert np.allclose([x[1], y[1]], [150, 100])
    o, dirn = cam.ray(x, y)
    t = ((p - o) * dirn).sum(1)
    assert np.allclose(o + t[:, None] * dirn, p)


def test_no_cracks_and_occlusion(tmp_path):
    mesh = _quads(tmp_path)
    cam = _top_cam(64)                         # view exactly covers the near quad
    gb = R.rasterize(mesh, cam)
    near = mesh.part_id("near")
    assert (gb.part == near).all(), "near quad must cover every pixel, no cracks on the diagonal"
    gb2 = R.rasterize(mesh, cam, hide_parts=["near"])
    assert (gb2.part == mesh.part_id("far")).all()
    assert np.nanmax(np.abs(gb.pos[..., 1] - 1.0)) < 1e-5
    assert np.allclose(np.nan_to_num(gb.normal) @ np.array([0, 1, 0]), 1.0, atol=1e-5)


def test_pick_matches_projection(tmp_path):
    mesh = _quads(tmp_path)
    cam = R.Camera.ortho((0, -1, 0), (0, 0, 1), (0.5, 0, 0.5), 4.0, 100, 100)
    gb = R.rasterize(mesh, cam)
    target = np.array([0.3, 1.0, 0.7])
    x, y, _ = cam.project(target)
    hit = R.pick(mesh, cam, gb, x, y)
    assert hit["part"] == "near" and hit["material"] == "A"
    assert np.allclose(hit["pos"], target, atol=4.0 / 100)
    assert np.allclose(hit["uv"], [0.3, 0.7], atol=4.0 / 100)
    hit2 = R.pick(mesh, cam, gb, x + R.ANN_LEFT, y + R.ANN_TOP, annotated=True)
    assert hit2["tri"] == hit["tri"]
    assert R.pick(mesh, cam, gb, 15, 50)["part"] == "far"
    assert R.pick_many(mesh, cam, gb, [(x, y), (-5, -5)])[1] is None


def test_texture_uv_orientation(tmp_path):
    """Image row 0 is v = 1: a mask white in its top half must land where z (= v) > 0.5."""
    mesh = _quads(tmp_path)
    cam = _top_cam(64)
    gb = R.rasterize(mesh, cam)
    tex = np.zeros((64, 64), np.float32)
    tex[:32] = 1.0                              # top image rows -> v in (0.5, 1]
    img = R.shade(mesh, gb, {"A": tex}, mode="texture", mask_color=(1, 0, 0), outlines=False).astype(int)
    red = (img[..., 0] - img[..., 1]) > 60
    z = gb.pos[..., 2]
    assert red[z > 0.55].mean() > 0.95
    assert red[z < 0.45].mean() < 0.05


def test_annotate_and_sheet_shapes(tmp_path):
    mesh = _quads(tmp_path)
    cam = R.Camera.preset(mesh, "top", px=200)
    gb = R.rasterize(mesh, cam)
    img = R.shade(mesh, gb, mode="parts")
    ann = R.annotate(img, mesh, cam, gb)
    H, W = img.shape[:2]
    assert ann.shape == (H + R.ANN_TOP + R.ANN_BOTTOM, W + R.ANN_LEFT + R.ANN_RIGHT, 3)
    cam3 = R.Camera.preset(mesh, "three_quarter_front", px=200)
    gb3 = R.rasterize(mesh, cam3)
    R.annotate(R.shade(mesh, gb3), mesh, cam3, gb3)      # oblique path: surface iso-lines
    sh = R.sheet([ann, img], 2, ["a", "b"])
    assert sh.ndim == 3 and sh.shape[1] >= ann.shape[1] + img.shape[1]


def test_nice_step():
    assert R.nice_step(1000) == 100
    assert R.nice_step(120) in (10, 20)


@pytest.mark.skipif(not os.path.exists(JET), reason="jet test mesh not available")
def test_jet_presets_speed_and_picking():
    mesh = load_obj(JET)
    cam = R.Camera.preset(mesh, "top", px=1200)
    t = time.perf_counter()
    gb = R.rasterize(mesh, cam)
    assert time.perf_counter() - t < 10.0
    assert 0.1 < gb.mask.mean() < 0.9
    # the canopy top is the highest thing near the cockpit: a top-view pick there hits it
    cid = mesh.part_id("Canopy Frame")
    v = mesh.V[np.unique(mesh.F_v[mesh.F_part == cid])]
    top = v[np.argmax(v[:, 1])]
    x, y, _ = cam.project(top)
    hit = R.pick(mesh, cam, gb, x, y)
    assert hit is not None and abs(hit["pos"][0] - top[0]) < 3 and abs(hit["pos"][2] - top[2]) < 3
    # model's left is inferred from part names: the "left" view looks at the Wings Left side
    left = R.Camera.preset(mesh, "left", px=300)
    wl = mesh.tri_pos[mesh.F_part == mesh.part_id("Wings Left")].reshape(-1, 3).mean(0)
    assert np.dot(wl - mesh.V.mean(0), -left.forward) > 0
    for name in R.Camera.PRESETS:
        c = R.Camera.preset(mesh, name, px=200)
        assert max(c.width, c.height) == 200
