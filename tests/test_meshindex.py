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


def _scattered(seed=3, n=300):
    """Triangles scattered in a long thin box (a receiver's proportions)."""
    rnd = random.Random(seed)
    P, T = [], []
    for _ in range(n):
        c = (rnd.uniform(0, 25), rnd.uniform(0, 3), rnd.uniform(0, 8))
        b = (c[0] + rnd.uniform(-1, 1), c[1] + rnd.uniform(-0.3, 0.3), c[2] + rnd.uniform(-1, 1))
        d = (c[0] + rnd.uniform(-1, 1), c[1], c[2] + rnd.uniform(-1, 1))
        k = len(P)
        P += [c, b, d]
        T.append(((k, k + 1, k + 2), (-1, -1, -1), (-1, -1, -1)))
    return P, T, rnd


def test_nearest_surface_is_nearest_for_points_off_the_mesh():
    """The ring search stopped at `ring * cell + distance to the box`, too generous for points
    outside the box: they came back as a nearby-but-not-nearest point (often the same one for
    different inputs). Checked against brute force, inside and far outside the box."""
    import geometry as G

    P, T, rnd = _scattered()
    idx = M.MeshIndex(P, [], [], T)
    bad = []
    for _ in range(200):
        p = (rnd.uniform(-60, 85), rnd.uniform(-60, 63), rnd.uniform(-60, 68))
        best = min(M.distance(p, M._closest_on_triangle(p, *[P[i] for i in t[0]])[0]) for t in T)
        got = M.distance(p, idx.nearest_surface(p).position)
        got_g = M.distance(p, G._nearest(idx, p)[0])
        if got > best + 1e-9 or got_g > best + 1e-9:
            bad.append((p, got, got_g, best))
    assert not bad, bad[:3]
