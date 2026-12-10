"""Pure-Python tests for the stroke placement maths (no Painter needed)."""

import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"))

import meshindex as M  # noqa: E402


def _sphere_obj(tmp_path, nu=32, nv=16):
    lines = []
    for j in range(nv + 1):
        th = math.pi * j / nv
        for i in range(nu + 1):
            ph = 2 * math.pi * i / nu
            lines.append(f"v {math.sin(th)*math.cos(ph)} {math.cos(th)} {math.sin(th)*math.sin(ph)}")
            lines.append(f"vt {i/nu} {1-j/nv}")
    lines.append("usemtl Sphere")
    for j in range(nv):
        for i in range(nu):
            a = j * (nu + 1) + i + 1
            b, c, d = a + 1, a + nu + 1, a + nu + 2
            lines.append(f"f {a}/{a} {b}/{b} {d}/{d} {c}/{c}")
    p = tmp_path / "sphere.obj"
    p.write_text("\n".join(lines))
    return M.MeshIndex.from_obj(str(p))


def test_uv_roundtrip(tmp_path):
    m = _sphere_obj(tmp_path)
    for _ in range(200):
        u, v = random.uniform(0.01, 0.99), random.uniform(0.07, 0.93)
        sp = m.uv_to_surface(u, v, "Sphere")
        assert sp is not None
        assert abs(math.sqrt(M._dot(sp.position, sp.position)) - 1) < 0.02
        back = m.nearest_surface(sp.position)
        assert abs(back.uv[0] - u) < 1e-3 and abs(back.uv[1] - v) < 1e-3


def test_wrong_texture_set_misses(tmp_path):
    m = _sphere_obj(tmp_path)
    assert m.uv_to_surface(0.5, 0.5, "Other") is None


def test_nearest_from_outside(tmp_path):
    m = _sphere_obj(tmp_path)
    sp = m.nearest_surface((0.0, 0.0, 3.0))
    assert abs(sp.position[2] - 1) < 0.01


def test_camera_basis_inverts():
    for _ in range(500):
        f = M._norm((random.uniform(-1, 1), random.uniform(-1, 1), random.uniform(-1, 1)))
        r, u, g = M.camera_basis(*M.camera_angles_for_direction(f))
        assert max(abs(g[k] - f[k]) for k in range(3)) < 1e-9
        assert abs(M._dot(r, u)) < 1e-9


def test_densify_hits_endpoints_and_spacing():
    pts = [(0, 0, 1), (10, 0, 1), (20, 10, 0.5)]
    out = M.densify(pts, 1.0)
    assert out[0] == (0, 0, 1) and out[-1] == (20, 10, 0.5)
    assert all(math.dist(a[:2], b[:2]) < 1.6 for a, b in zip(out, out[1:]))
