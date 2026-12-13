"""One test per past defect that had none (docs/ERRORS.md names the test for each row).

Each test fails if its fix is reverted."""
import os
import re
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "painter_plugin"))
pkg = types.ModuleType("smb")
pkg.__path__ = [str(ROOT / "painter_plugin" / "substance_painter_mcp_bridge")]
sys.modules.setdefault("smb", pkg)
pytest.importorskip("scipy")
pytest.importorskip("PIL")

from substance_painter_mcp.surface import anomaly as A  # noqa: E402
from substance_painter_mcp.surface import compose as C  # noqa: E402
from substance_painter_mcp.surface import fields as F  # noqa: E402
from substance_painter_mcp.surface import verify as V  # noqa: E402
from substance_painter_mcp.surface.atlas import Atlas  # noqa: E402
from substance_painter_mcp.surface.mesh import load_obj  # noqa: E402

PLUGIN = ROOT / "painter_plugin" / "substance_painter_mcp_bridge"


def _quads(tmp_path, scale=1.0):
    """Two 10x10 quads sharing the edge x=0, each its own UV island (a UV seam on x=0)."""
    s = scale
    vt = [(0.05, 0.05), (0.45, 0.05), (0.45, 0.45), (0.05, 0.45),
          (0.55, 0.55), (0.95, 0.55), (0.95, 0.95), (0.55, 0.95)]
    L = [f"v {-10*s} 0 0", "v 0 0 0", f"v 0 0 {10*s}", f"v {-10*s} 0 {10*s}", f"v {10*s} 0 0", f"v {10*s} 0 {10*s}"]
    L += [f"vt {u} {v}" for u, v in vt] + ["vn 0 1 0", "g Left", "usemtl M", "f 1/1/1 3/3/1 2/2/1",
                                           "f 1/1/1 4/4/1 3/3/1", "g Right", "f 2/5/1 6/7/1 5/6/1", "f 2/5/1 3/8/1 6/7/1"]
    # wound counter-clockwise seen from +y, so geometric and shading normals agree (the seam
    # check skips samples whose texel faces away from the face: the other skin of a thin shell)
    p = tmp_path / "q.obj"
    p.write_text("\n".join(L) + "\n")
    m = load_obj(str(p))
    return m, {"M": Atlas(m, "M", 256, pad=6)}


def _compile(mesh, atlases, mask, tmp_path, name="L"):
    return C.Compiler(mesh, atlases).compile({"layers": [{"name": name, "mask": mask}]}, str(tmp_path / name))


# -- Painter crash (round 2): never read QImage memory directly --------------------------------
def test_plugin_never_reads_raw_image_memory():
    raw = re.compile(r"\.(constBits|bits|scanLine|constScanLine)\(")
    hits = [f"{p.name}:{i}" for p in PLUGIN.glob("*.py") if p.name != "pixels.py"
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if raw.search(line)]
    assert not hits, f"raw QImage memory read (crashed Painter before): {hits}"


def test_ppm_copy_parses():
    from smb.pixels import parse_ppm

    body = bytes(range(2 * 3 * 3))
    w, h, rgb = parse_ppm(b"P6\n# comment\n3 2\n255\n" + body)
    assert (w, h, rgb) == (3, 2, body)
    with pytest.raises(ValueError):
        parse_ppm(b"P6\n3 2\n255\n" + body[:-1])


# -- TextureSet.name is a method on Painter 12: never str() the bound method --------------------
def test_texture_set_name_is_called():
    src = (PLUGIN / "ops.py").read_text(encoding="utf-8")
    assert "str(ts.name)" not in src


# -- island gutters continue the surface (a boundary on a UV seam broke 0.75 | 0.25) -------------
def test_crisp_edge_on_uv_seam_is_continuous(tmp_path):
    mesh, at = _quads(tmp_path)
    res = _compile(mesh, at, {"halfspace": {"origin": [0, 0, 0], "normal": [1, 0, 0]}}, tmp_path)
    r = V.seams(mesh, res["layers"][0]["masks"], threshold=0.2, atlases=at)
    assert r["painted_seam_edges"] >= 1 and r["breaks"] == 0
    # the first gutter texel left of the right island shows the continued surface (x < 0)
    a = at["M"]
    row = 256 - int(0.75 * 256)
    x_edge = int(0.55 * 256)
    assert a.pos[row, x_edge - 1, 0] < 0 < a.pos[row, x_edge + 1, 0]


# -- degenerate UV/3D triangles: anti-aliasing uses the clamped texel size everywhere ------------
def test_halfspace_survives_zero_area_faces(tmp_path):
    mesh, at = _quads(tmp_path)
    a = at["M"]
    a.TEX[:] = 0.0                                   # what zero-area 3D faces produce
    v = F.halfspace_v(a, a.ALL, [0, 0, 0], [1, 0, 0])
    assert np.isfinite(v).all()
    big = a.TEXC.copy()
    a.TEX[:] = 1e6                                   # zero-UV-area faces: huge texels
    assert np.array_equal(a.TEXC, big)               # the clamp, not the raw size, drives the ramp


# -- chains without normals were silently skipped by repair and rivets ---------------------------
def test_rivets_on_chains_without_normals(tmp_path):
    mesh, at = _quads(tmp_path)
    chains = [{"points": [[-8, 0, 5], [8, 0, 5]]}]
    res = _compile(mesh, at, {"rivets": {"chains": chains, "radius": 0.3, "pitch": 2, "offset": 0.6}}, tmp_path)
    assert res["layers"][0]["coverage"].get("M", 0) > 0


# -- long 3D chords across hidden geometry painted dotted fragments ------------------------------
def test_long_chords_are_split():
    pl = [{"points": [[0, 0, 0], [1, 0, 0], [2, 0, 0], [3, 0, 0], [40, 0, 0], [41, 0, 0], [42, 0, 0]],
           "normals": [[0, 1, 0]] * 7}]
    out = F.split_long_chords(pl, factor=4.0, min_points=2)
    assert len(out) == 2 and max(len(c["points"]) for c in out) == 4


# -- bridge: never draw a straight UV chord longer than max_uv_jump (stray wing line) ------------
def test_uv_mask_never_draws_long_uv_chord(tmp_path):
    import smb.meshindex as M
    import smb.uvmask as U

    n, size = 10, 100.0
    L = []
    for j in range(n + 1):
        for i in range(n + 1):
            L += [f"v {i * size / n} 0 {j * size / n}", f"vt {i / n} {j / n}"]
    for j in range(n):
        for i in range(n):
            a = j * (n + 1) + i + 1
            b, c, d = a + 1, a + n + 2, a + n + 1
            L += [f"f {a}/{a} {d}/{d} {c}/{c}", f"f {a}/{a} {c}/{c} {b}/{b}"]
    p = tmp_path / "plane.obj"
    p.write_text("\n".join(L))
    idx = M.MeshIndex.from_obj(str(p))
    import smb.geometry as G

    pts = [G._snap(idx, q, None, (0, 1, 0)) for q in [(5, 0, 5), (6, 0, 5), (95, 0, 95), (96, 0, 95)]]
    items = U.lines_from_chains(idx, {"points": pts, "closed": False}, width=1.0)
    for it in items:
        uv = np.asarray(it["uv"])
        assert np.linalg.norm(np.diff(uv, axis=0), axis=1).max() <= 0.05


# -- the checker finds each defect it claims to, and passes clean output -------------------------
def _disc_line_mask(at):
    """A clean anti-aliased line and disc from the engine itself."""
    w = F.curves_v(at, at.ALL, F.Samples([{"points": [[-8, 0, 3], [8, 0, 7]], "normals": [[0, 1, 0]] * 2}], 0.05),
                   1.2)
    d = F.disc_v(at, at.ALL, [-5, 0, 7], 1.5, [0, 1, 0])
    return C.dilate(at.image(np.maximum(w, d)), at, 8)


def test_checker_passes_clean_engine_output(tmp_path):
    mesh, at = _quads(tmp_path)
    r = A.inspect(mesh, at, {"M": _disc_line_mask(at["M"])})
    assert r["ok"], r["issues"]
    assert r["kind"] == "crisp"


@pytest.mark.parametrize("defect", ["pinhole", "speck", "hard_edges", "out_of_range", "edge_fringe",
                                    "seam_break", "subtexel_dots"])
def test_checker_finds_seeded_defect(tmp_path, defect):
    mesh, at = _quads(tmp_path)
    a = at["M"]
    img = _disc_line_mask(a)
    ins = a.inside_img
    if defect == "pinhole":
        ys, xs = np.nonzero(ins & (img > 0.99))
        k = len(ys) // 2
        img[ys[k], xs[k]] = 0.0
    elif defect == "speck":
        img[100:102, 228:230] = 1.0                      # a 2x2 blob far from everything
    elif defect == "hard_edges":
        img = (img > 0.5).astype(np.float32)             # no anti-aliasing
    elif defect == "out_of_range":
        img = img * 1.5
    elif defect == "edge_fringe":
        dst, src, d = a._dil
        far = d > a.pad + 1
        img.reshape(-1)[src[far]] = 1.0
        img.reshape(-1)[dst[far]] = 0.0                  # gutter not copied
    elif defect == "seam_break":
        right = a.part == mesh.parts.index("Right")
        img[right] = 0.0                                 # the line stops dead at the seam
    elif defect == "subtexel_dots":
        ys, xs = np.nonzero(ins & (img == 0))
        for k in range(0, 40, 4):
            y, x = ys[len(ys) // 3 + k * 97], xs[len(xs) // 3 + k * 97]
            img[y, x] = 1.0
    r = A.inspect(mesh, at, {"M": img})
    assert defect in r["issues"], r["issues"]


def test_checker_flags_lines_thinner_than_two_texels(tmp_path):
    mesh, at = _quads(tmp_path)
    a = at["M"]
    lines = [{"points": [[-9, 0, z], [9, 0, z + 0.7]], "normals": [[0, 1, 0]] * 2} for z in (1, 3, 5, 7)]
    v = F.curves_v(a, a.ALL, F.Samples(lines, 0.02), 0.4 * a.tex_med)
    r = A.inspect(mesh, at, {"M": C.dilate(a.image(v), a, 8)})
    assert "thin_lines" in r["issues"]


def test_checker_flags_width_set_in_texels(tmp_path):
    """The bridge once sized lines in UV units: width followed texel density."""
    p = tmp_path / "d.obj"
    # three quads of equal size whose UV islands differ 1x / 2x / 3x in texel density
    L, k = [], 0
    for i, s in enumerate((0.3, 0.15, 0.1)):
        x0 = i * 12.0
        L += [f"v {x0} 0 0", f"v {x0+10} 0 0", f"v {x0+10} 0 10", f"v {x0} 0 10"]
        u0 = 0.02 + i * 0.33
        L += [f"vt {u0} 0.02", f"vt {u0+s} 0.02", f"vt {u0+s} {0.02+s}", f"vt {u0} {0.02+s}"]
        b = 4 * i
        L += [f"g P{i}", "usemtl M", f"f {b+1}/{b+1} {b+2}/{b+2} {b+3}/{b+3}", f"f {b+1}/{b+1} {b+3}/{b+3} {b+4}/{b+4}"]
        k += 4
    p.write_text("\n".join(L) + "\n")
    mesh = load_obj(str(p))
    a = Atlas(mesh, "M", 512, pad=6)
    img = np.zeros((512, 512), np.float32)
    for i, s in enumerate((0.3, 0.15, 0.1)):     # 3-texel-wide bars, same in texels everywhere
        x0 = int((0.02 + i * 0.33) * 512) + 4
        for yy in (60, 90, 120):
            img[512 - yy - 2:512 - yy + 1, x0:x0 + int(s * 512) - 8] = 1.0
    r = A.inspect(mesh, {"M": a}, {"M": C.dilate(img, a, 8)}, seams=False)
    assert "uneven_width" in r["issues"], r["stats"]


# -- cavity from Painter's 8-bit AO bake showed ~90 visible bands (steps x2.86 by contrast) ------
def test_eight_bit_bake_is_dequantized_before_stretching(tmp_path):
    from substance_painter_mcp.surface.service import dequantize

    mesh, at = _quads(tmp_path)
    a = at["M"]
    ramp = np.where(a.inside_img, np.clip((a.pos[..., 2] + a.pos[..., 0]) / 40 + 0.4, 0, 1), 0)
    q = np.round(ramp * 255) / 255                                   # what an 8-bit export holds
    stretch = lambda v: np.clip((v - 0.4) / 0.35, 0, 1).astype(np.float32)
    before = A.inspect(mesh, at, {"M": C.dilate(stretch(q), a, 8)}, kind="soft", seams=False)
    assert "banding" in before["issues"]
    d = dequantize(q, a.inside_img, 1 / 255)
    assert np.array_equal(np.round(d * 255), np.round(q * 255))   # still what Painter exported
    after = A.inspect(mesh, at, {"M": C.dilate(stretch(d), a, 8)}, kind="soft", seams=False)
    assert "banding" not in after["issues"], after["issues"]


# -- masks are disk-cached across sessions: a re-bake must never be served an older bake's mask -----
def test_new_bake_is_not_served_a_cached_mask(tmp_path):
    from PIL import Image

    from substance_painter_mcp.surface.service import Session

    mesh, _ = _quads(tmp_path)
    doc = {"layers": [{"name": "Cav", "mask": {"cavity": {"balance": 0.5, "contrast": 0.3}}}]}
    out = []
    for i, level in enumerate((90, 170)):             # a fresh session each time, like a restart
        S = Session()
        S.load(str(tmp_path / "q.obj"), resolutions={"M": 256})
        p = tmp_path / f"ao{i}.png"
        Image.fromarray(np.full((256, 256), level, np.uint8)).save(p)
        S.readback([{"map": "mesh:ambient_occlusion", "texture_set": "M", "files": {"": str(p)}}])
        res = S.compile(doc, str(tmp_path / f"o{i}"))
        out.append(np.asarray(Image.open(res["layers"][0]["masks"]["M"])).astype(float).mean())
    assert abs(out[0] - out[1]) > 10, out


# -- native13: a bake breaking on 2-4 % of seam edges still "agreed" at 5 %, so cavity and dirt were
#    painted by Painter's generators from it (181 and 114 seam breaks against 13 and 8 from the engine)
def test_bake_that_breaks_at_seams_routes_cavity_ao_dirt_to_engine(tmp_path):
    from PIL import Image

    from substance_painter_mcp.surface.service import Session, compile_native

    mesh, _ = _quads(tmp_path)
    S = Session()
    S.load(str(tmp_path / "q.obj"), resolutions={"M": 256})
    at = S.atlases["M"]
    scene = {"center": [0, 0, 5], "radius": 100.0, "meshes": {"M": list(S.mesh.parts)}}
    doc = {"layers": [{"name": n, "fill": {"basecolor": "#303030"}, "mask": {n: {}}} for n in ("cavity", "ao", "dirt")]}
    kinds = lambda p: [e["kind"] for L in p["layers"] for e in L["effects"]]  # noqa: E731

    def bake(name, right_level):
        img = np.full((256, 256), 200, np.uint8)
        img[at.part == S.mesh.parts.index("Right")] = right_level   # one island darker: a seam jump
        Image.fromarray(img).save(tmp_path / name)
        return S.readback([{"map": "mesh:ambient_occlusion", "texture_set": "M", "files": {"": str(tmp_path / name)}}])

    bake("good.png", 200)
    assert S.baked_health["ambient_occlusion"]["M"]["agrees"]
    assert ("baked", "ambient_occlusion") in at.cache
    assert set(kinds(compile_native(S, doc, scene, str(tmp_path / "a")))) == {"generator"}

    bake("bad.png", 60)
    assert not S.baked_health["ambient_occlusion"]["M"]["agrees"]
    assert ("baked", "ambient_occlusion") not in at.cache        # a broken bake never feeds the engine
    plan = compile_native(S, doc, scene, str(tmp_path / "b"))
    assert kinds(plan) == ["bitmap"] * 3
    assert any("cavity, ao, dirt" in n for n in plan["notes"])
    keep = compile_native(S, dict(doc, native_terms=["cavity", "ao", "dirt"]), scene, str(tmp_path / "c"))
    assert set(kinds(keep)) == {"generator"}



# -- Q26: rivets on a flap painted the wing a texel below; tagging rivets by part then cut rivets
#    in half where two parts are flush (a door in the fuselage)
def _three_skins(tmp_path):
    """A (x<0) and B (x>0) flush at y=0, C parallel to A one texel above it; four UV islands."""
    t = 10 / (0.4 * 256)                                   # world size of a texel
    V = [(-10, 0, 0), (0, 0, 0), (0, 0, 10), (-10, 0, 10), (10, 0, 0), (10, 0, 10),
         (-10, t, 0), (0, t, 0), (0, t, 10), (-10, t, 10)]
    isl = [(0.05, 0.05), (0.55, 0.05), (0.05, 0.55)]
    vt = [(u0 + du, v0 + dv) for u0, v0 in isl for du, dv in ((0, 0), (0.4, 0), (0.4, 0.4), (0, 0.4))]
    L = [f"v {x} {y} {z}" for x, y, z in V] + [f"vt {u} {v}" for u, v in vt] + ["vn 0 1 0", "usemtl M"]
    L += ["g A", "f 1/1/1 3/3/1 2/2/1", "f 1/1/1 4/4/1 3/3/1",
          "g B", "f 2/5/1 6/7/1 5/6/1", "f 2/5/1 3/8/1 6/7/1",
          "g C", "f 7/9/1 9/11/1 8/10/1", "f 7/9/1 10/12/1 9/11/1"]
    p = tmp_path / "s.obj"
    p.write_text("\n".join(L) + "\n")
    m = load_obj(str(p))
    return m, Atlas(m, "M", 256, pad=4), t


def test_rivets_paint_their_skin_not_a_parallel_one(tmp_path):
    mesh, at, t = _three_skins(tmp_path)
    smp = F.Samples([{"points": [[-0.3, 0, 5], [-0.3, 0, 5.001]], "normals": [[0, 1, 0]] * 2}], 0.05)
    part = lambda n: at.part == mesh.parts.index(n)  # noqa: E731
    untagged = at.image(F.curves_v(at, at.ALL, smp, 1.0, 0.3))
    assert untagged[part("C")].max() > 0.9 and untagged[part("B")].max() > 0.9
    smp.part = np.full(len(smp.S), mesh.parts.index("A"), np.int32)
    tagged = at.image(F.curves_v(at, at.ALL, smp, 1.0, 0.3))
    assert tagged[part("C")].max() == 0                    # the parallel skin a texel away
    assert tagged[part("B")].max() > 0.9                   # the flush neighbour: not cut in half
    assert tagged[part("A")].max() > 0.9


# -- Suzanne: rivets were sized from the median texel, so on stretched UVs they were 1-texel dots
def _stretched(tmp_path):
    """Two quads like _quads, the Right island 4x sparser in texels."""
    vt = [(0.05, 0.05), (0.45, 0.05), (0.45, 0.45), (0.05, 0.45),          # Left: dense
          (0.55, 0.55), (0.65, 0.55), (0.65, 0.65), (0.55, 0.65)]          # Right: 4x sparser
    L = ["v -10 0 0", "v 0 0 0", "v 0 0 10", "v -10 0 10", "v 10 0 0", "v 10 0 10"]
    L += [f"vt {u} {v}" for u, v in vt] + ["vn 0 1 0", "g Left", "usemtl M", "f 1/1/1 3/3/1 2/2/1",
                                           "f 1/1/1 4/4/1 3/3/1", "g Right", "f 2/5/1 6/7/1 5/6/1",
                                           "f 2/5/1 3/8/1 6/7/1"]
    p = tmp_path / "s.obj"
    p.write_text("\n".join(L) + "\n")
    mesh = load_obj(str(p))
    return mesh, {"M": Atlas(mesh, "M", 256, pad=6)}


def test_rivets_hold_their_size_in_texels_on_stretched_uvs(tmp_path):
    mesh, at = _stretched(tmp_path)
    ch = [{"points": [[x, 0, 5] for x in np.linspace(-9, 9, 37)], "normals": [[0, 1, 0]] * 37}]
    comp = C.Compiler(mesh, at)
    res = comp.compile({"layers": [{"name": "R", "mask": {"rivets": {"chains": ch, "radius": 0.15, "pitch": 1.5,
                                                                     "offset": 1.0, "repair": False}}}]},
                       str(tmp_path / "o"))
    r = A.inspect(mesh, at, res["layers"][0]["masks"])
    assert "subtexel_dots" not in r["issues"], r["issues"]
    assert "speck" not in r["issues"], r["issues"]
    assert res["adjusted"]["rivets"]["painted_diameter_max"] >= 2.5 * 10 / (0.1 * 256) * 0.95
    assert "rivets_too_small_for_uvs" not in res["adjusted"]
    assert 0 < res["adjusted"]["rivets"]["grown_past_typical"] < res["adjusted"]["rivets"]["rivets"]


def test_lines_hold_their_width_in_texels_on_stretched_uvs(tmp_path):
    mesh, at = _stretched(tmp_path)
    ch = [{"points": [[x, 0, 3 + x / 9] for x in np.linspace(-9, 9, 37)], "normals": [[0, 1, 0]] * 37}]
    res = C.Compiler(mesh, at).compile({"layers": [{"name": "L", "mask": {"curves": {
        "chains": ch, "width": 0.25, "repair": False}}}]}, str(tmp_path / "o"))
    r = A.inspect(mesh, at, res["layers"][0]["masks"])
    assert not {"subtexel_dots", "speck", "thin_lines", "beading"} & set(r["issues"]), r["issues"]
    v = A._as_float(res["layers"][0]["masks"]["M"])[0]
    left = at["M"].part == mesh.parts.index("Left")
    assert v[left].max() > 0.99                            # the dense side keeps the asked width
    right = at["M"].part == mesh.parts.index("Right")
    # 0.64 texels wide there before: it never reached full strength and beaded into dots
    assert v[right].max() > 0.99


# -- background work: Painter covered or minimised while the person uses other apps -----------
def test_capture_crop_box_maps_widget_into_printwindow_bitmap():
    from smb.capture import crop_box

    # window rect with an 8 px invisible frame, client at (108, 131), viewport at (40, 60)
    # logical in the client area, 150 % scaling
    assert crop_box((100, 100, 1900, 1100), (108, 131), (40, 60), (800, 600), 1.5) == (68, 121, 1200, 879)
    assert crop_box((0, 0, 100, 100), (0, 0), (90, 90), (50, 50), 1.0) == (90, 90, 10, 10)   # clipped


def test_no_capture_reads_the_screen_without_checking_for_covering_windows():
    # a screen grab of a covered Painter returned another application's pixels
    for name in ("views.py", "ops.py"):
        src = (PLUGIN / name).read_text(encoding="utf-8")
        for m in re.finditer(r"grabWindow\(", src):
            before = src[max(0, m.start() - 1500):m.start()]
            assert "_covered(" in before and ("widget_image(" in before or "window_image(" in before), \
                f"{name}: screen grab without a PrintWindow attempt and a covered check"
            assert "_covered(" in before, f"{name}: screen grab without a covered check"
    assert "_set_topmost" not in (PLUGIN / "views.py").read_text(encoding="utf-8")  # no pop-to-front


# -- P10: a resource re-imported under a name the project holds left its layer on a spinner -----
def test_imports_get_fresh_names():
    src = (PLUGIN / "ops.py").read_text(encoding="utf-8")
    calls = re.findall(r"(?:importer|import_project_resource)\(\s*[^)]*\)", src)
    named = [c for c in calls if 'params.get("name")' in c]
    assert not named, f"import with the caller's name as is: {named}"
    assert "_fresh_name(params)" in src


def _smooth_octagon(tmp_path):
    """An open octagonal tube (r 5, h 10) with smooth vertex normals: shaded round, faceted."""
    n = 8
    L, vt, vn = [], [], []
    for k in range(n + 1):
        a = 2 * np.pi * k / n
        c, s = np.cos(a), np.sin(a)
        L += [f"v {5 * c} 0 {5 * s}", f"v {5 * c} 10 {5 * s}"]
        vt += [f"vt {0.05 + 0.9 * k / n} 0.05", f"vt {0.05 + 0.9 * k / n} 0.95"]
        vn += [f"vn {c} 0 {s}"]
    F_ = []
    for k in range(n):
        a0, a1, b0, b1 = 2 * k + 1, 2 * k + 2, 2 * k + 3, 2 * k + 4
        F_ += [f"f {a0}/{a0}/{k + 1} {a1}/{a1}/{k + 1} {b1}/{b1}/{k + 2}",
               f"f {a0}/{a0}/{k + 1} {b1}/{b1}/{k + 2} {b0}/{b0}/{k + 2}"]
    p = tmp_path / "oct.obj"
    p.write_text("\n".join(L + vt + vn + ["g Tube", "usemtl M"] + F_) + "\n")
    m = load_obj(str(p))
    return m, {"M": Atlas(m, "M", 256, pad=6)}


# -- Q11: edge wear painted white dashes along the facets of smoothly shaded curves --------------
def test_edge_wear_ignores_facets_of_smooth_curves(tmp_path):
    from substance_painter_mcp.surface import edges as E

    mesh, _ = _smooth_octagon(tmp_path)
    assert E.feature_edges(mesh, 35.0, "convex", respect_smoothing=False)      # the facets are 45°
    assert not E.feature_edges(mesh, 35.0, "convex", respect_smoothing=True)



def test_capture_guards_minimised_stub_and_gives_focus_back():
    src = (PLUGIN / "capture.py").read_text(encoding="utf-8")
    body = src[src.index("def window_image"):src.index("def widget_image")]
    assert "IsIconic" in body                  # live: a minimised window rendered a 160x28 stub
    beh = src[src.index("def behind"):]
    assert "SetForegroundWindow" in beh and "GetForegroundWindow" in beh


# -- decals: an image without alpha painted its whole rectangle; an empty decal was silent -------
def _decal_images(tmp_path, arr, tag):
    """The same picture (white = paint) saved in every Pillow mode a decal may come in."""
    from PIL import Image

    white = np.full_like(arr, 255)
    ims = {"L": Image.fromarray(arr), "LA": Image.fromarray(np.dstack([white, arr]), "LA"),
           "RGB": Image.fromarray(np.dstack([arr] * 3)),
           "RGBA": Image.fromarray(np.dstack([white] * 3 + [arr]), "RGBA"),
           "P": Image.fromarray(arr).convert("P"),
           "P+tRNS": Image.fromarray(np.dstack([white] * 3 + [arr]), "RGBA").quantize(4),
           "I;16": Image.fromarray(arr.astype(np.uint16) * 257), "1": Image.fromarray(arr).convert("1")}
    out = {}
    for mode, im in ims.items():
        p = tmp_path / f"{tag}_{mode.replace(';', '_').replace('+', '_')}.png"
        im.save(p)
        out[mode] = str(p)
    return out


def _decal(path, **kw):
    return {"decal": {"image": path, "center": [-5, 0, 5], "right": [1, 0, 0], "up": [0, 0, -1], "size": [8, 8], **kw}}


def test_decal_paints_its_image_in_every_pil_mode(tmp_path):
    from PIL import Image

    mesh, at = _quads(tmp_path)
    square = np.zeros((64, 64), np.uint8)
    square[16:48, 16:48] = 255                      # a quarter of the rectangle
    bar = np.zeros((64, 64), np.uint8)
    bar[:, :20] = 255                               # 20/64 of it
    full = tmp_path / "full.png"
    Image.fromarray(np.full((64, 64), 255, np.uint8)).save(full)

    def cov(path, name):
        return _compile(mesh, at, _decal(path), tmp_path, name)["layers"][0]["coverage"].get("M", 0.0)

    rect = cov(str(full), "full")
    assert rect > 0.2
    sq, br = _decal_images(tmp_path, square, "sq"), _decal_images(tmp_path, bar, "bar")
    for mode in sq:
        assert Image.open(sq[mode]).mode in (mode.split("+")[0], "PA"), mode
        assert abs(cov(sq[mode], "s" + mode) / rect - 0.25) < 0.03, mode
        assert abs(cov(br[mode], "b" + mode) / rect - 20 / 64) < 0.03, mode
    # an RGBA image whose alpha is opaque everywhere carries no shape there: its brightness paints
    rgb_only = tmp_path / "opaque.png"
    Image.fromarray(np.dstack([square] * 3 + [np.full_like(square, 255)]), "RGBA").save(rgb_only)
    assert abs(cov(str(rgb_only), "opaque") / rect - 0.25) < 0.03


def test_decal_that_paints_nothing_says_why(tmp_path):
    from PIL import Image

    from substance_painter_mcp.surface.service import warnings

    mesh, at = _quads(tmp_path)
    clear = tmp_path / "clear.png"
    Image.fromarray(np.zeros((32, 32, 4), np.uint8), "RGBA").save(clear)
    black = tmp_path / "black.png"
    Image.fromarray(np.zeros((32, 32), np.uint8)).save(black)
    white = tmp_path / "white.png"
    Image.fromarray(np.full((32, 32), 255, np.uint8)).save(white)
    doc = {"layers": [{"name": "clear", "mask": _decal(str(clear))},
                      {"name": "black", "mask": _decal(str(black))},
                      {"name": "away", "mask": _decal(str(white), center=[-50, 0, 5])},
                      {"name": "cut", "mask": {"mul": [_decal(str(white)), {"parts": ["Right"]}]}},
                      {"name": "box", "mask": {"box": {"lo": [50, 50, 50], "hi": [60, 60, 60]}}}]}
    res = C.Compiler(mesh, at).compile(doc, str(tmp_path / "o"))
    w = {L["name"]: " ".join(L.get("warnings", [])) for L in res["layers"]}
    assert all(not L["coverage"] for L in res["layers"])
    assert "alpha is 0 everywhere" in w["clear"]
    assert "black everywhere" in w["black"]
    assert "lands on no surface" in w["away"]
    assert "rest of the mask removes it" in w["cut"]
    assert "paints nothing" in w["box"]
    session = types.SimpleNamespace(atlases=at)
    assert len(warnings(session, res)) == 5


# -- island gutters: bounded continuation (slivers flew to the far corner, bary -3.99 .. 8.09) ----
def _slivers_and_squash(tmp_path, cols=300):
    """A 10x10 strip of 600 triangles a third of a texel wide (their far corners lie 10 units
    apart) and a quad squashed 10:1 in UV: the triangles whose gutters went wild."""
    V, T, F = [], [], []
    for i in range(cols + 1):
        V += [f"v {10.0 * i / cols} 0 0", f"v {10.0 * i / cols} 0 10"]
        u = 0.05 + 0.4 * i / cols
        T += [f"vt {u} 0.05", f"vt {u} 0.45"]
    for i in range(cols):
        a, b, c, d = 2 * i + 1, 2 * i + 3, 2 * i + 4, 2 * i + 2
        F += [f"f {a}/{a}/1 {d}/{d}/1 {c}/{c}/1", f"f {a}/{a}/1 {c}/{c}/1 {b}/{b}/1"]
    n = len(V)
    V += ["v 20 0 0", "v 30 0 0", "v 30 0 10", "v 20 0 10"]
    T += ["vt 0.6 0.6", "vt 0.9 0.6", "vt 0.9 0.63", "vt 0.6 0.63"]
    q = [n + 1, n + 2, n + 3, n + 4]
    F += ["g Squash", f"f {q[0]}/{q[0]}/1 {q[3]}/{q[3]}/1 {q[2]}/{q[2]}/1",
          f"f {q[0]}/{q[0]}/1 {q[2]}/{q[2]}/1 {q[1]}/{q[1]}/1"]
    p = tmp_path / "slivers.obj"
    p.write_text("\n".join(V + T + ["vn 0 1 0", "g Strip", "usemtl M"] + F) + "\n")
    m = load_obj(str(p))
    return m, Atlas(m, "M", 256, 6)


def test_gutter_texels_stay_next_to_their_island(tmp_path):
    from scipy import ndimage

    mesh, a = _slivers_and_squash(tmp_path)
    b = a.bary[a.valid]
    assert b.min() >= -1.5 - 1e-5 and b.max() <= 2.5 + 1e-5          # was -2.9 .. 3.9 here
    d, (iy, ix) = ndimage.distance_transform_edt(~a.inside, return_indices=True)
    ys, xs = np.nonzero(a.valid & ~a.inside)
    gap = np.linalg.norm(a.pos[ys, xs] - a.pos[iy[ys, xs], ix[ys, xs]], axis=1)
    # a gutter point lies within a few of its own texels per texel of UV distance from the
    # island texel it continues (was up to 41x: the far end of a sliver, 9 units away)
    assert (gap / (a.texel[ys, xs] * np.maximum(d[ys, xs], 1.0))).max() < 3.5
    # beyond the 2.5-texel band the continuation holds still: no jump back onto the triangle
    row = int(256 - 0.25 * 256)
    x0 = int(np.ceil(0.45 * 256 - 0.5))                # first gutter column right of the strip
    xs_out = a.pos[row, x0:x0 + 6, 0]
    assert np.all(np.diff(xs_out) >= -1e-4) and xs_out.max() <= 10.0 + 3.0 * a.tex_med
    # Q2 is kept (test_crisp_edge_on_uv_seam_is_continuous): along the slivers' long sides
    # the first gutter texels above the strip continue the surface past its edge (z = 10)
    y1 = int(np.floor((1 - 0.45) * 256 - 0.5))
    z = a.pos[y1 - 2:y1 + 1, 60, 2]
    assert 10.0 < z[2] < z[1] < z[0] < 10.0 + 3.0 * a.texel[y1, 60]


# -- paint preview: a layer covering 2 % drew the whole model in the fill's black ----------------
def test_paint_preview_shows_fill_only_where_painted(tmp_path, monkeypatch):
    import tempfile

    from substance_painter_mcp.surface import render as R
    from substance_painter_mcp.surface.service import Session

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    mesh, _ = _quads(tmp_path)
    s = Session()
    s.load(str(tmp_path / "q.obj"), {"M": 256})
    res = s.compile({"layers": [{"name": "spot", "fill": {"basecolor": "#000000"},
                                 "mask": {"box": {"lo": [-6, -1, 4], "hi": [-4, 1, 6]}}}]}, str(tmp_path / "o"))
    assert 0.0 < res["layers"][0]["coverage"]["M"] < 0.05
    s.view("top", "painted", labels=False, grid=False, px=300)
    cam, gb = s.views["s1"]
    image = R.shade(s.mesh, gb, s.preview, mode="texture", outlines=False)
    painted = image[gb.mask].astype(int)
    clay = R.shade(s.mesh, gb, None, mode="clay", outlines=False)[gb.mask].astype(int)
    assert (np.abs(painted - clay).max(1) <= 2).mean() > 0.9     # was 0: all drawn in the fill colour
    # the painted square itself shows the fill (black), over about its share of the model
    x, y, _ = cam.project(np.array([-5.0, 0, 5]))
    assert image[int(y), int(x)].max() < 20
    assert 0.01 < (painted.max(1) < 20).mean() < 0.05


# -- view names: painter_capture_views "right" looked along -X, painter_surface_view "right" +X ---
@pytest.mark.parametrize("parts", [("A", "B"), ("Wing Left", "Wing Right"), ("Wing Right", "Wing Left")])
def test_surface_and_capture_views_agree_for_every_shared_name(tmp_path, parts):
    import fake_painter

    from substance_painter_mcp.surface import render as R

    fake_painter.install()
    from substance_painter_mcp_bridge import views as BV

    # part names that suggest a side must not turn the axis views around
    path = tmp_path / "q.obj"
    _quads(tmp_path)
    obj = path.read_text().replace("g Left", f"g {parts[0]}").replace("g Right", f"g {parts[1]}")
    path.write_text(obj)
    mesh = load_obj(str(path))
    shared = sorted(set(BV.NAMED) & set(R.Camera.PRESETS))
    assert set(shared) == {"front", "back", "left", "right", "top", "bottom"}
    for name in shared:
        cam = R.Camera.preset(mesh, name, px=200)
        _, _, right, up, fwd = BV.view_basis(BV.NAMED[name])
        assert np.allclose(cam.forward, fwd, atol=1e-6), name
        assert np.allclose(cam.right, right, atol=1e-6), name
        assert np.allclose(cam.up, up, atol=1e-6), name
    # Painter's convention: a right view has the camera on +X, looking along -X
    assert np.allclose(R.Camera.preset(mesh, "right").forward, [-1, 0, 0])
    # every named capture view is upright (the back views were upside down)
    for name, d in BV.NAMED.items():
        if abs(d[0]) + abs(d[2]) > 0:
            assert BV.view_basis(d)[3][1] > 0, name


# -- text/decal projector: it reached only surfaces within half the rectangle's longer side of
# `center` itself, so text 2.8 units off the surface painted at h >= 1 and vanished at h = 0.8,
# and a term dropped inside a union was silent (only a whole empty layer was flagged) ---------
def _plates(tmp_path, gap=3.0):
    """Two 20x10 plates facing +y, one above the other (y = 0 and y = -gap), each its own UV
    island: the lower one stands for the far wall of a hollow part, or a second object."""
    L = []
    for y in (0.0, -gap):
        L += [f"v -10 {y} 0", f"v 10 {y} 0", f"v 10 {y} 10", f"v -10 {y} 10"]
    vt = [(0.05, 0.05), (0.45, 0.05), (0.45, 0.45), (0.05, 0.45), (0.55, 0.55), (0.95, 0.55), (0.95, 0.95), (0.55, 0.95)]
    L += [f"vt {u} {v}" for u, v in vt] + ["vn 0 1 0", "usemtl M", "g Top", "f 1/1/1 3/3/1 2/2/1",
                                           "f 1/1/1 4/4/1 3/3/1", "g Bottom", "f 5/5/1 7/7/1 6/6/1",
                                           "f 5/5/1 8/8/1 7/7/1"]
    p = tmp_path / "plates.obj"
    p.write_text("\n".join(L) + "\n")
    m = load_obj(str(p))
    return m, {"M": Atlas(m, "M", 256, pad=4)}


def _text(word, y, h, **kw):
    return {"text": {"text": word, "center": [0, y, 5], "right": [1, 0, 0], "up": [0, 0, -1], "height": h, **kw}}


def _per_part(mesh, at, res):
    v = F.read_mask(res["layers"][0]["masks"]["M"]).reshape(-1)[at["M"].vflat] if res["layers"][0]["masks"] else None
    if v is None:
        return {"Top": 0.0, "Bottom": 0.0}
    a = at["M"]
    return {n: float(v[a.INS & (a.PART == mesh.parts.index(n))].sum()) for n in ("Top", "Bottom")}


@pytest.mark.parametrize("y", [2.8, 1.4, 0.0, -1.0, 40.0])
@pytest.mark.parametrize("h", [0.8, 1.0, 2.0])
def test_text_snaps_to_the_surface_whatever_its_height_and_offset(tmp_path, y, h):
    mesh, at = _plates(tmp_path)
    ref = _per_part(mesh, at, _compile(mesh, at, _text("SAFE", 0.0, h), tmp_path, "ref"))
    got = _per_part(mesh, at, _compile(mesh, at, _text("SAFE", y, h), tmp_path, f"t{y}_{h}"))
    assert ref["Top"] > 0 and ref["Bottom"] == 0
    # the same paint wherever center sits along the axis (in front, on, or behind the surface)
    assert got["Bottom"] == 0 and abs(got["Top"] - ref["Top"]) <= 0.02 * ref["Top"], (got, ref)


def test_projector_paints_only_the_first_surface_it_meets(tmp_path):
    mesh, at = _plates(tmp_path)
    # a depth that reaches the lower plate: it is hidden behind the upper one, so stays clean
    got = _per_part(mesh, at, _compile(mesh, at, _text("SAFE", 1.0, 1.0, depth=10.0), tmp_path, "deep"))
    assert got["Top"] > 0 and got["Bottom"] == 0
    # nearest surface to center along the axis: just above the lower plate it is the lower one
    low = _per_part(mesh, at, _compile(mesh, at, _text("SAFE", -2.5, 1.0), tmp_path, "low"))
    assert low["Bottom"] > 0 and low["Top"] == 0
    pj = F.projector(mesh, [0, -2.5, 5], [1, 0, 0], [0, 0, -1], (3, 1))
    assert abs(pj.d0 - (-0.5)) < 1e-9 and pj.snapped == "center"


def test_every_empty_term_of_a_mask_is_named(tmp_path):
    from substance_painter_mcp.surface.service import warnings

    mesh, at = _plates(tmp_path)
    off = {"text": {"text": "SEMI", "center": [60, 0, 5], "right": [1, 0, 0], "up": [0, 0, -1], "height": 0.8}}
    doc = {"layers": [
        {"name": "Markings", "mask": {"union": [_text("AUTO", 2.8, 1.0), off,
                                                {"box": {"lo": [50, 50, 50], "hi": [60, 60, 60]}},
                                                {"mul": [{"parts": ["Bottom"]}, _text("SAFE", 0.0, 1.0)]},
                                                {"parts": ["Barrel"]}]}},
        {"name": "Clean", "mask": {"union": [_text("AUTO", 2.8, 1.0), {"parts": ["Top"]}]}}]}
    comp = C.Compiler(mesh, at)
    for rnd in range(2):                     # the second compile serves the masks from the cache
        res = comp.compile(doc, str(tmp_path / f"o{rnd}"))
        mark, clean = res["layers"]
        assert rnd == 0 or mark.get("cached")
        assert mark["coverage"]["M"] > 0 and "warnings" not in clean
        w = mark["warnings"]
        assert len(w) == 4, w
        assert any("text 'SEMI'" in x and "union item 2" in x and "lands on no surface" in x for x in w)
        assert any("box" in x and "union item 3" in x and "paints nothing" in x for x in w)
        # the factor that empties a product is named, not the product as well
        assert any("text 'SAFE'" in x and "union item 4 > mul item 2" in x and "rest of the mask" in x for x in w)
        assert not any(x.split("covers nothing")[0].endswith("(mul of parts [Bottom], text 'SAFE') ") for x in w)
        assert any("parts [Barrel]" in x and "no part is named ['Barrel']" in x for x in w)
        assert not any("AUTO" in x for x in w)
    assert sum("'Markings'" in x for x in warnings(types.SimpleNamespace(atlases=at), res)) == 4

# -- read-back at another size than the atlas: 2048 crashed (index 1066 out of bounds for 1024),
# -- and a smaller export looked the atlas up in the wrong texels and hid seam breaks ----------
@pytest.mark.parametrize("size", [128, 512])
def test_seam_check_reads_images_of_any_size(tmp_path, size):
    from PIL import Image

    mesh, at = _quads(tmp_path)
    res = _compile(mesh, at, {"halfspace": {"origin": [0, 0, 0], "normal": [1, 0, 0]}}, tmp_path)
    smooth = F.read_mask(res["layers"][0]["masks"]["M"])
    broken = np.full((256, 256), 0.2, np.float32)
    broken[:, 128:] = 0.8                       # each UV island its own value: a break on the seam

    def at_size(img):
        return np.asarray(Image.fromarray(np.asarray(img, np.float32)).resize((size, size), Image.BILINEAR),
                          np.float32)

    r = V.seams(mesh, {"M": at_size(smooth)}, threshold=0.2, atlases=at)
    assert r["painted_seam_edges"] == 1 and r["breaks"] == 0 and r["unresolved_seam_edges"] == 0
    r = V.seams(mesh, {"M": at_size(broken)}, threshold=0.2, atlases=at)
    assert r["breaks"] == 1 and r["unresolved_seam_edges"] == 0
