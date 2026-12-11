"""Line-work repair: seams traced in pieces from several views become whole seams."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
pytest.importorskip("scipy")

from substance_painter_mcp.surface import linework as LW  # noqa: E402
from substance_painter_mcp.surface.atlas import Atlas  # noqa: E402
from substance_painter_mcp.surface.mesh import load_obj  # noqa: E402

R, H, SEG, RINGS = 20.0, 100.0, 64, 20


@pytest.fixture(scope="module")
def tube(tmp_path_factory):
    """Open cylinder along z, smooth normals, one UV island (seam at angle 0)."""
    lines = ["mtllib x.mtl"]
    for j in range(RINGS + 1):
        for i in range(SEG + 1):
            a = 2 * np.pi * i / SEG
            lines.append(f"v {R * np.cos(a):.6f} {R * np.sin(a):.6f} {H * j / RINGS:.6f}")
    for j in range(RINGS + 1):
        for i in range(SEG + 1):
            lines.append(f"vt {0.02 + 0.96 * i / SEG:.6f} {0.02 + 0.96 * j / RINGS:.6f}")
    for i in range(SEG + 1):
        a = 2 * np.pi * i / SEG
        lines.append(f"vn {np.cos(a):.6f} {np.sin(a):.6f} 0")
    lines += ["g Tube", "usemtl M"]
    for j in range(RINGS):
        for i in range(SEG):
            a, b = j * (SEG + 1) + i + 1, j * (SEG + 1) + i + 2
            c, d = a + SEG + 1, b + SEG + 1
            lines.append(f"f {a}/{a}/{i + 1} {b}/{b}/{i + 2} {d}/{d}/{i + 2}")
            lines.append(f"f {a}/{a}/{i + 1} {d}/{d}/{i + 2} {c}/{c}/{i + 1}")
    p = tmp_path_factory.mktemp("t") / "tube.obj"
    p.write_text("\n".join(lines) + "\n")
    mesh = load_obj(str(p))
    ats = {"M": Atlas(mesh, "M", 512, pad=2)}
    return mesh, ats, LW.Surface(mesh, ats)


def arc(a0, a1, z, src, n=40):
    a = np.radians(np.linspace(a0, a1, n))
    return {"points": np.stack([R * np.cos(a), R * np.sin(a), np.full(n, z)], 1).tolist(),
            "normals": np.stack([np.cos(a), np.sin(a), np.zeros(n)], 1).tolist(), "closed": False, "src": src}


def straight(angle, z0, z1, src, n=30):
    a = np.radians(angle)
    z = np.linspace(z0, z1, n)
    return {"points": np.stack([np.full(n, R * np.cos(a)), np.full(n, R * np.sin(a)), z], 1).tolist(),
            "normals": np.tile([np.cos(a), np.sin(a), 0.0], (n, 1)).tolist(), "closed": False, "src": src}


def test_audit_sees_dangling_ends(tube):
    _, _, surf = tube
    a = LW.audit([arc(20, 160, 50, 0)], surf)
    assert a["free_ends"] == 2 and not a["ok"]


def test_ring_seen_from_two_views_becomes_one_closed_ring(tube):
    _, _, surf = tube
    # the same seam: top view sees 20..160 deg at z=50, bottom view 200..340 deg, misregistered to z=51.2
    out, rep = LW.repair([arc(20, 160, 50, 0), arc(200, 340, 51.2, 1)], surf)
    assert rep["merged_view_groups"] == 1
    assert rep["after"]["free_ends"] == 0 and rep["after"]["double_runs"] == 0
    z = np.concatenate([np.asarray(c["points"])[:, 2] for c in out])
    assert z.max() - z.min() < 0.3                 # one plane, no spiral
    total = sum(LW._length(np.asarray(c["points"])) for c in out)
    assert abs(total - 2 * np.pi * R) < 0.08 * 2 * np.pi * R


def test_free_end_runs_to_the_next_seam_not_further(tube):
    _, _, surf = tube
    ring_a = dict(arc(0, 359.5, 30, 0, 200), closed=True)
    ring_b = dict(arc(0, 359.5, 70, 0, 200), closed=True)
    stub = straight(90, 30, 66, 1)                  # starts on ring a, stops 4 short of ring b
    out, rep = LW.repair([ring_a, ring_b, stub], surf)
    assert rep["after"]["free_ends"] == 0
    zmax = max(np.asarray(c["points"])[:, 2].max() for c in out)
    assert zmax < 71.5


def test_parallel_neighbours_from_different_views_are_not_merged(tube):
    _, _, surf = tube
    # two distinct seams that run side by side over the same arc must stay two seams
    out, rep = LW.repair([arc(20, 160, 50, 0), arc(20, 160, 51.2, 1)], surf)
    assert rep["merged_view_groups"] == 0


def test_near_miss_end_is_welded(tube):
    _, _, surf = tube
    tol = 1.0
    ring = arc(0, 360, 50, 0, n=200)
    ring["closed"] = True
    lines = LW._lines([ring, straight(90, 10, 48, 1)], 0.5)
    assert any(i == 1 for i, _ in LW.free_ends(lines, surf, tol))
    log = []
    assert LW._weld_ends(lines, surf, tol, 2.5 * tol, log) == 1
    assert not [1 for i, e in LW.free_ends(lines, surf, tol) if i == 1 and e != 0]


def test_hook_at_a_line_end_is_cut():
    """A tracer's sideways jump at the start of a line would paint a blob there."""
    pts = [[0.4, 5.0, 0.0], [1.3, 4.8, 0.0]] + [[1.5 + 1.0 * i, 0.0, 0.0] for i in range(60)]
    plain = [[0.0, 20.0, 0.0] for _ in range(1)] + [[1.0 * i, 20.0, 0.0] for i in range(1, 60)]
    lines = LW._lines([{"points": pts, "normals": None, "closed": False},
                       {"points": plain, "normals": None, "closed": False}], 0.5)
    log = []
    assert LW._trim_hooks(lines, 1.0, 8.0, log) == 1
    assert abs(lines[0].P[0][1]) < 0.6 and log[0]["end"] == 0
    assert len(lines[1].P) == len(LW._lines([{"points": plain, "normals": None, "closed": False}], 0.5)[0].P)


def test_rivet_rows_are_thinned_where_seams_meet():
    """Rows of two crossing seams must not leave rivets on the other seam or nearly touching."""
    from substance_painter_mcp.surface import chains as CH

    up = [[0.0, 0.0, 1.0]] * 41
    a = {"points": [[float(i), 0.0, 0.0] for i in range(41)], "normals": up, "closed": False}
    b = {"points": [[20.0, float(i) - 20.0, 0.0] for i in range(41)], "normals": up, "closed": False}
    raw = CH.rivets([a, b], 4.0, 1.6, declutter=False)
    out = CH.rivets([a, b], 4.0, 1.6)
    assert 0 < len(raw) - len(out) <= 8
    C = np.array([o["points"][0] for o in out])
    assert np.all(np.minimum(np.abs(C[:, 1]), np.abs(C[:, 0] - 20.0)) > 0.6 * 1.6 - 1e-6)
    assert len(CH.rivets([a], 4.0, 1.6)) == len(CH.rivets([a], 4.0, 1.6, declutter=False))
