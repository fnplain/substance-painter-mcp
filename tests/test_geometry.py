"""Tests for geometry.py (sections, edge chains, UV splitting, rivets)."""

import math
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"))

import geometry as G  # noqa: E402
import meshindex as M  # noqa: E402

JET = "/tmp/jet/jet.obj"


def _write(tmp_path, name, lines):
    p = tmp_path / name
    p.write_text("\n".join(lines) + "\n")
    return M.MeshIndex.from_obj(str(p))


def sphere(tmp_path, nu=48, nv=24):
    """UV sphere, radius 1, Y up; seam at phi=0 (+X) with duplicated vertices."""
    lines = ["usemtl Sphere"]
    for j in range(nv + 1):
        th = math.pi * j / nv
        for i in range(nu + 1):
            ph = 2 * math.pi * i / nu
            lines.append(f"v {math.sin(th)*math.cos(ph)} {math.cos(th)} {math.sin(th)*math.sin(ph)}")
            lines.append(f"vt {i/nu} {1-j/nv}")
    for j in range(nv):
        for i in range(nu):
            a = j * (nu + 1) + i + 1
            b, c, d = a + 1, a + nu + 1, a + nu + 2
            lines.append(f"f {a}/{a} {b}/{b} {d}/{d} {c}/{c}")
    return _write(tmp_path, "sphere.obj", lines)


def cylinder(tmp_path, nu=32, nv=8, h=2.0):
    """Open cylinder radius 1 along Y from 0 to h; UV seam at +X."""
    lines = ["usemtl Cyl"]
    for j in range(nv + 1):
        y = h * j / nv
        for i in range(nu + 1):
            ph = 2 * math.pi * i / nu
            lines.append(f"v {math.cos(ph)} {y} {math.sin(ph)}")
            lines.append(f"vt {i/nu} {j/nv}")
    for j in range(nv):
        for i in range(nu):
            a = j * (nu + 1) + i + 1
            b, c, d = a + 1, a + nu + 1, a + nu + 2
            lines.append(f"f {a}/{a} {c}/{c} {d}/{d} {b}/{b}")
    return _write(tmp_path, "cyl.obj", lines)


def box(tmp_path, n=2, top_material=None, top_group=None):
    """Unit cube [0,1]^3; every face its own vertices (split normals/UVs), n x n quads."""
    lines = []
    faces = [  # origin, du, dv
        ((0, 0, 0), (0, 1, 0), (1, 0, 0)),  # z=0 (outward -z)
        ((0, 0, 1), (1, 0, 0), (0, 1, 0)),  # z=1
        ((0, 0, 0), (0, 0, 1), (0, 1, 0)),  # x=0
        ((1, 0, 0), (0, 1, 0), (0, 0, 1)),  # x=1
        ((0, 0, 0), (1, 0, 0), (0, 0, 1)),  # y=0
        ((0, 1, 0), (0, 0, 1), (1, 0, 0)),  # y=1 (top)
    ]
    vcount = 0
    for fi, (o, du, dv) in enumerate(faces):
        top = fi == 5
        lines.append(f"g {top_group if (top and top_group) else 'Box'}")
        lines.append(f"usemtl {top_material if (top and top_material) else 'BoxMat'}")
        base = vcount
        for j in range(n + 1):
            for i in range(n + 1):
                s, t = i / n, j / n
                p = [o[k] + du[k] * s + dv[k] * t for k in range(3)]
                lines.append(f"v {p[0]} {p[1]} {p[2]}")
                lines.append(f"vt {(fi % 3) / 3 + s * 0.3} {(fi // 3) / 2 + t * 0.45}")
                vcount += 1
        for j in range(n):
            for i in range(n):
                a = base + j * (n + 1) + i + 1
                b, c, d = a + 1, a + n + 1, a + n + 2
                lines.append(f"f {a}/{a} {b}/{b} {d}/{d} {c}/{c}")
    return _write(tmp_path, "box.obj", lines)


# ---------------------------------------------------------------------------
# sections
# ---------------------------------------------------------------------------


def test_sphere_sections_are_circles(tmp_path):
    m = sphere(tmp_path)
    for y in (-0.73, -0.31, 0.12, 0.55, 0.9):
        ch = G.plane_section(m, (0, y, 0), (0, 1, 0))
        assert len(ch) == 1
        c = ch[0]
        assert c["closed"]
        r = math.sqrt(1 - y * y)
        for p in c["points"]:
            assert abs(p["pos"][1] - y) < 1e-9
            rr = math.hypot(p["pos"][0], p["pos"][2])
            assert r * math.cos(math.pi / 48) * 0.985 <= rr <= r + 1e-9
            # smooth normal ~ radial
            assert G._dot(p["normal"], G._norm(p["pos"])) > 0.99
        assert abs(c["length"] - 2 * math.pi * r) / (2 * math.pi * r) < 0.02


def test_section_through_vertices_and_oblique(tmp_path):
    m = sphere(tmp_path)
    # equator: the plane hits a ring of vertices exactly and contains the ring edges
    ch = G.plane_section(m, (0, 0, 0), (0, 1, 0))
    assert len(ch) == 1 and ch[0]["closed"]
    assert len(ch[0]["points"]) == 48  # one sample per ring vertex, no duplicates
    for p in ch[0]["points"]:
        assert abs(math.hypot(p["pos"][0], p["pos"][2]) - 1) < 1e-9
    # tilted great circle through the poles region
    n = G._norm((0.3, 1.0, -0.2))
    ch = G.plane_section(m, (0, 0, 0), n)
    assert len(ch) == 1 and ch[0]["closed"]
    assert abs(ch[0]["length"] - 2 * math.pi) < 0.05
    # plane touching nothing
    assert G.plane_section(m, (0, 2, 0), (0, 1, 0)) == []


def test_section_split_by_uv_at_seam(tmp_path):
    m = cylinder(tmp_path)
    ch = G.plane_section(m, (0, 0.77, 0), (0, 1, 0))
    assert len(ch) == 1 and ch[0]["closed"]
    seams = [p for p in ch[0]["points"] if "uv_in" in p]
    assert len(seams) == 1
    s = seams[0]
    assert abs(s["pos"][0] - 1) < 1e-9 and abs(s["pos"][2]) < 1e-9
    assert {round(s["uv"][0], 6), round(s["uv_in"][0], 6)} == {0.0, 1.0}
    pieces = G.split_by_uv(ch[0])
    assert len(pieces) == 1
    piece = pieces[0]
    assert piece[0]["pos"] == piece[-1]["pos"]  # seam point emitted at both ends
    assert {round(piece[0]["uv"][0], 6), round(piece[-1]["uv"][0], 6)} == {0.0, 1.0}
    # UVs vary smoothly inside the piece
    assert all(abs(a["uv"][0] - b["uv"][0]) < 1.0 / 32 + 1e-9 for a, b in zip(piece, piece[1:]))
    for p in piece:
        assert abs(p["uv"][1] - 0.77 / 2) < 1e-9
    # resampling keeps the seam
    r = G.resample(ch[0], 0.05)
    assert len(G.split_by_uv(r)) == 1
    assert sum(1 for p in r["points"] if "uv_in" in p) == 1


def test_section_material_and_group_filter(tmp_path):
    m = box(tmp_path, top_material="TopMat", top_group="Lid")
    ch = G.plane_section(m, (0.5, 0.5, 0.5), (1, 0, 0))
    assert len(ch) == 1 and ch[0]["closed"] and abs(ch[0]["length"] - 4) < 1e-9
    mats = {p["material"] for p in ch[0]["points"]}
    assert mats == {"BoxMat", "TopMat"}
    # material change is a break for UV drawing
    assert len(G.split_by_uv(ch[0])) >= 2
    only_top = G.plane_section(m, (0.5, 0.5, 0.5), (1, 0, 0), material="TopMat")
    assert len(only_top) == 1 and not only_top[0]["closed"] and abs(only_top[0]["length"] - 1) < 1e-9
    lid = G.plane_section(m, (0.5, 0.5, 0.5), (1, 0, 0), group="lid")
    assert len(lid) == 1 and abs(lid[0]["length"] - 1) < 1e-9
    assert G.plane_section(m, (0.5, 0.5, 0.5), (1, 0, 0), group="Box*")[0]["length"] == pytest.approx(3)


def test_section_series(tmp_path):
    m = cylinder(tmp_path)
    ch = G.section_series(m, "y", spacing=0.25)
    assert len(ch) == 8
    ys = sorted(c["station"] for c in ch)
    assert all(abs((b - a) - 0.25) < 1e-9 for a, b in zip(ys, ys[1:]))
    assert all(c["closed"] for c in ch)


# ---------------------------------------------------------------------------
# edge chains
# ---------------------------------------------------------------------------


def test_box_sharp_edges(tmp_path):
    m = box(tmp_path, n=3)
    ch = G.edge_chains(m, "sharp", 30)
    assert len(ch) == 12
    for c in ch:
        assert not c["closed"]
        assert abs(c["length"] - 1) < 1e-9
        assert len(c["points"]) == 4  # 3 mesh edges chained
    # flat diagonals are never sharp; 89 degrees threshold still finds 90 degree edges
    assert len(G.edge_chains(m, "sharp", 89)) == 12
    assert G.edge_chains(m, "sharp", 91) == []
    # each face has its own UVs: every box edge is also a UV seam
    assert len(G.edge_chains(m, "uv_seam")) == 12
    assert G.edge_chains(m, "open_boundary") == []


def test_box_material_and_group_boundary(tmp_path):
    m = box(tmp_path, top_material="TopMat", top_group="Lid")
    for kind in ("material_boundary", "group_boundary"):
        ch = G.edge_chains(m, kind)
        assert len(ch) == 1 and ch[0]["closed"] and abs(ch[0]["length"] - 4) < 1e-9
        assert all(abs(p["pos"][1] - 1) < 1e-12 for p in ch[0]["points"])
    # restricted to the lid material, the primary side is the lid
    ch = G.edge_chains(m, "material_boundary", material="TopMat")
    assert all(p["material"] == "TopMat" for p in ch[0]["points"])
    assert all(p["material2"] == "BoxMat" for p in ch[0]["points"])


def test_cylinder_uv_seam(tmp_path):
    m = cylinder(tmp_path)
    ch = G.edge_chains(m, "uv_seam")
    seam = [c for c in ch if all(abs(p["pos"][0] - 1) < 1e-9 and abs(p["pos"][2]) < 1e-9 for p in c["points"])]
    assert len(seam) == 1 and abs(seam[0]["length"] - 2.0) < 1e-9
    # the open top/bottom rims are UV borders too
    assert len(ch) == 3
    rims = G.edge_chains(m, "open_boundary")
    assert len(rims) == 2 and all(c["closed"] for c in rims)
    # drawn on both islands: u=0 and u=1
    pieces = G.split_by_uv(seam[0], side="both")
    assert len(pieces) == 2
    us = sorted(round(pc[0]["uv"][0], 6) for pc in pieces)
    assert us == [0.0, 1.0]
    for pc in pieces:
        assert len({round(p["uv"][0], 6) for p in pc}) == 1
    # side 0 only: one piece
    assert len(G.split_by_uv(seam[0], side=0)) == 1


def test_sphere_seam_welds_duplicates(tmp_path):
    m = sphere(tmp_path)
    ch = G.edge_chains(m, "uv_seam")
    # the meridian seam from pole to pole (duplicated seam vertices welded);
    # the pole fans are genuine UV discontinuities too (each pole corner has its own u)
    meridian = [c for c in ch if c["length"] > 1]
    assert len(meridian) == 1
    assert abs(meridian[0]["length"] - math.pi) < 0.01
    assert all(abs(p["pos"][2]) < 1e-9 and p["pos"][0] >= -1e-9 for p in meridian[0]["points"])
    assert all(abs(c["length"] - 2 * math.sin(math.pi / 48)) < 1e-6 for c in ch if c is not meridian[0])
    assert G.edge_chains(m, "open_boundary") == []
    assert G.edge_chains(m, "sharp", 30) == []


# ---------------------------------------------------------------------------
# resample / offset / rivets
# ---------------------------------------------------------------------------


def test_resample_closed_and_open(tmp_path):
    m = sphere(tmp_path)
    c = G.plane_section(m, (0, 0.2, 0), (0, 1, 0))[0]
    r = G.resample(c, 0.1, keep_seams=False)
    assert r["closed"]
    n = len(r["points"])
    assert n == round(c["length"] / 0.1)
    ds = [G._dist(a["pos"], b["pos"]) for a, b in zip(r["points"], r["points"][1:] + r["points"][:1])]
    assert max(ds) - min(ds) < 0.01
    m2 = cylinder(tmp_path)
    seam = G.edge_chains(m2, "uv_seam")
    line = [s for s in seam if not s["closed"] and abs(s["length"] - 2) < 1e-9][0]
    r = G.resample(line, 0.3, exact=True)
    assert len(r["points"]) == 7
    assert all(abs(G._dist(a["pos"], b["pos"]) - 0.3) < 1e-9 for a, b in zip(r["points"], r["points"][1:]))


def test_rivets_spacing(tmp_path):
    m = cylinder(tmp_path)
    seam = [c for c in G.edge_chains(m, "uv_seam") if abs(c["length"] - 2) < 1e-9 and not c["closed"]][0]
    rv = G.rivets(m, seam, 0.3)
    assert len(rv) == 7
    ys = sorted(p["pos"][1] for p in rv)
    assert abs(ys[0] - 0.1) < 1e-9 and abs(ys[-1] - 1.9) < 1e-9
    assert all(abs((b - a) - 0.3) < 1e-9 for a, b in zip(ys, ys[1:]))
    for p in rv:
        assert p["uv"] is not None and p["material"] == "Cyl"
    # closed ring of rivets, offset along the surface by 0.2 (towards +y or -y)
    sec = G.plane_section(m, (0, 1.0, 0), (0, 1, 0))[0]
    rv = G.rivets(m, sec, 0.25, offset=0.2)
    ys = {round(p["pos"][1], 3) for p in rv}
    assert ys in ({1.2}, {0.8})
    for p in rv:
        assert abs(math.hypot(p["pos"][0], p["pos"][2]) - 1) < 0.01
        # uv consistent with position (cylinder: v = y / 2)
        assert abs(p["uv"][1] - p["pos"][1] / 2) < 1e-6
    L = 2 * math.pi
    assert abs(len(rv) - L / 0.25) <= 1


def test_offset_chain_follows_surface_and_keeps_seam(tmp_path):
    m = sphere(tmp_path)
    c = G.plane_section(m, (0, 0, 0), (0, 1, 0))[0]
    off = G.offset_chain(m, c, 0.3)
    ys = [p["pos"][1] for p in off["points"]]
    # geodesic offset of 0.3 from the equator -> latitude 0.3 rad
    assert all(abs(abs(y) - math.sin(0.3)) < 0.02 for y in ys)
    assert len({y > 0 for y in ys}) == 1
    pieces = G.split_by_uv(off)
    assert len(pieces) == 1  # split exactly once at the seam -> one open piece
    assert G._dist(pieces[0][0]["pos"], pieces[0][-1]["pos"]) < 1e-3


def test_surface_polyline_and_uv_strokes(tmp_path):
    m = cylinder(tmp_path)
    pts = [(1.5 * math.cos(a), 1.0, 1.5 * math.sin(a)) for a in (-0.6, -0.2, 0.2, 0.6)]
    pl = G.surface_polyline(m, pts, spacing=0.05)
    assert all(abs(math.hypot(p["pos"][0], p["pos"][2]) - 1) < 0.01 for p in pl["points"])
    strokes = G.uv_strokes([pl])
    assert len(strokes) == 2  # crosses the seam once
    assert all(s["material"] == "Cyl" for s in strokes)


def test_summary_and_filter(tmp_path):
    m = box(tmp_path, top_material="TopMat")
    ch = G.edge_chains(m, "sharp")
    s = G.chain_summary(ch[0])
    assert s["length"] == 1.0 and s["points"] == 3
    assert len(G.filter_chains(ch, material="TopMat")) == 4
    assert len(G.filter_chains(ch, min_length=2)) == 0
    assert len(G.filter_chains(ch, bbox=((-1, 0.9, -1), (2, 2, 2)))) == 4


# ---------------------------------------------------------------------------
# the real jet
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def jet():
    if not os.path.exists(JET):
        pytest.skip("jet mesh not available")
    t = time.perf_counter()
    m = M.MeshIndex.from_obj(JET)
    t1 = time.perf_counter()
    G._topo(m)
    t2 = time.perf_counter()
    print(f"\n[jet] parse+index {t1 - t:.3f}s, topology {t2 - t1:.3f}s")
    return m


def _timed(label, fn, *a, **kw):
    t = time.perf_counter()
    r = fn(*a, **kw)
    dt = time.perf_counter() - t
    print(f"[jet] {label}: {dt * 1000:.1f} ms")
    return r, dt


def test_jet_groups_parsed(jet):
    assert "Fuselage" in jet.group_names and "Flaps Left" in jet.group_names
    assert len(jet.groups) == len(jet.tris)


def test_jet_fuselage_frames(jet):
    zs = range(-700, 900, 80)
    total = 0.0
    for z in zs:
        ch, dt = _timed(f"section z={z} Fuselage", G.plane_section, jet, (0, 0, z), (0, 0, 1), group="Fuselage")
        total += dt
        assert dt < 0.5
        for c in ch:
            for p in c["points"]:
                assert abs(p["pos"][2] - z) < 1e-6
                assert p["material"] == "Part A (Fus)"
                assert p["uv"] is not None
    ch = G.plane_section(jet, (0, 0, 0), (0, 0, 1), group="Fuselage")
    assert ch[0]["closed"] and ch[0]["length"] > 500
    pieces = G.split_by_uv(ch[0])
    assert len(pieces) == sum(1 for p in ch[0]["points"] if "uv_in" in p or "material_in" in p)
    print(f"[jet] {len(list(zs))} fuselage frames total {total * 1000:.1f} ms")


def test_jet_full_section_and_series(jet):
    ch, dt = _timed("full-mesh section z=0", G.plane_section, jet, (0, 0, 0), (0, 0, 1))
    assert dt < 0.5 and ch
    ch, dt = _timed("longitudinal section x=0", G.plane_section, jet, (0, 0, 0), (1, 0, 0), material="Part A (Fus)")
    assert dt < 0.5 and ch
    ser, dt = _timed("section_series z 80cm Fuselage", G.section_series, jet, "z", 80.0, group="Fuselage")
    assert len(ser) > 10


def test_jet_edge_chains(jet):
    for kind in G.EDGE_KINDS:
        ch, dt = _timed(f"edge_chains {kind}", G.edge_chains, jet, kind, 30.0)
        assert dt < 1.0
    ch = G.edge_chains(jet, "uv_seam", group="Fuselage")
    assert ch
    for c in ch[:20]:
        assert G.split_by_uv(c, side="both")


def test_jet_rivets_and_offset(jet):
    sec = G.plane_section(jet, (0, 0, 80), (0, 0, 1), group="Fuselage")[0]
    rv, dt = _timed("rivets 3cm offset 2cm", G.rivets, jet, sec, 3.0, offset=2.0)
    assert dt < 1.0
    assert abs(len(rv) - sec["length"] / 3.0) < sec["length"] / 3.0 * 0.1
    zs = [p["pos"][2] for p in rv]
    # an offset section on a fuselage frame is a parallel frame ~2cm away
    assert sum(1 for z in zs if abs(abs(z - 80) - 2.0) < 0.5) > 0.8 * len(zs)
    _timed("resample 1cm", G.resample, sec, 1.0)
