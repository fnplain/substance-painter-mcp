"""Texture sets renamed after import (or meshes whose material has another name).

Painter's mesh export writes ``usemtl <material>`` with the material the mesh was imported
with ("DefaultMaterial"), not the texture set's current name ("m4a1_300"). The surface engine
used the OBJ name everywhere: it reported a set Painter does not have, built its atlas at a
guessed 2048 instead of the set's 1024, could not install paint ("Texture Set
'DefaultMaterial' not found") and read back nothing while saying "anomalies": "none".
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import fake_painter as F
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "painter_plugin" / "substance_painter_mcp_bridge"))
pytest.importorskip("scipy")
PIL = pytest.importorskip("PIL.Image")

import meshindex as MI  # noqa: E402

from substance_painter_mcp.surface.service import Session  # noqa: E402

OBJ = """\
v -10 0 -10
v 10 0 -10
v 10 0 10
v -10 0 10
v 20 0 -10
v 20 0 10
vt 0.05 0.05
vt 0.45 0.05
vt 0.45 0.45
vt 0.05 0.45
vt 0.55 0.55
vt 0.95 0.55
vt 0.95 0.95
vt 0.55 0.95
vn 0 1 0
g Receiver
usemtl DefaultMaterial
f 1/1/1 2/2/1 3/3/1
f 1/1/1 3/3/1 4/4/1
g .300 mag
usemtl DefaultMaterial
f 2/5/1 5/6/1 6/7/1
f 2/5/1 6/7/1 3/8/1
"""


@pytest.fixture()
def obj(tmp_path):
    p = tmp_path / "mesh.obj"
    p.write_text(OBJ)
    return str(p)


# ---------------------------------------------------------------------------
# which texture set each OBJ material is
# ---------------------------------------------------------------------------


def test_renamed_texture_set_is_found_by_its_meshes():
    m, un = MI.material_map({"DefaultMaterial": {"Receiver", ".300 mag"}},
                            {"m4a1_300": ["Receiver", ".300 mag"]})
    assert m == {"DefaultMaterial": "m4a1_300"} and un == {}


def test_mapping_by_meshes_beats_names_and_tolerates_mangled_names():
    # two sets swapped names after import; the exporter changed spaces and case
    m, un = MI.material_map({"Body": {"wing left", "wing right"}, "Wings": {"Hull"}},
                            {"Body": ["Hull"], "Wings": ["Wing_Left", "Wing_Right"]})
    assert m == {"Body": "Wings", "Wings": "Body"} and un == {}


def test_mapping_falls_back_to_name_then_to_the_one_left_over():
    m, un = MI.material_map({"Body": {"x"}, "Old": {"y"}}, {"Body": [], "New": []})
    assert m == {"Body": "Body", "Old": "New"} and un == {}


def test_unmatchable_material_is_reported_not_guessed():
    m, un = MI.material_map({"A": {"p"}, "B": {"q"}}, {"X": [], "Y": []})
    assert m == {} and set(un) == {"A", "B"} and "texture sets: ['X', 'Y']" in un["A"]


def test_mesh_index_lookups_use_the_texture_set_name(obj):
    idx = MI.MeshIndex.from_obj(obj)
    assert idx.material_names == ["DefaultMaterial"]
    idx.apply_material_map({"DefaultMaterial": "m4a1_300"})
    assert idx.material_names == ["m4a1_300"] and set(idx.materials) == {"m4a1_300"}
    assert idx.uv_to_surface(0.25, 0.25, "m4a1_300") is not None
    # a later map replaces the earlier one (applied to the OBJ names, not stacked)
    idx.apply_material_map({"DefaultMaterial": "renamed_again"})
    assert idx.material_names == ["renamed_again"]


# ---------------------------------------------------------------------------
# the bridge: surface.mesh reports the map (fake Painter)
# ---------------------------------------------------------------------------


@pytest.fixture()
def P(obj, monkeypatch):
    F.install()
    from substance_painter_mcp_bridge import native, registry

    ts = sys.modules["substance_painter.textureset"]
    base = {ts.ChannelType.BaseColor: ts.ChannelFormat.sRGB8}
    F.STATE["sets"] = [ts.TextureSet("m4a1_300", base, ["Receiver", ".300 mag"])]
    F.STATE["sets"][0].res = ts.Resolution(1024, 1024)
    F.STATE["active"] = F.STATE["sets"][0].stack
    text = Path(obj).read_text()

    def export_mesh(path, option):
        Path(path).write_text(text)
        return type("R", (), {"status": "Success", "message": ""})()

    monkeypatch.setattr(sys.modules["substance_painter.export"], "export_mesh", export_mesh)
    native.invalidate_mesh()
    return registry


def test_bridge_reports_the_material_map(P):
    info = P.dispatch("surface.mesh", {"refresh": True})
    assert info["texture_sets"] == {"m4a1_300": 1024}
    assert info["material_map"] == {"DefaultMaterial": "m4a1_300"}
    assert "unmapped_materials" not in info
    from substance_painter_mcp_bridge import native

    # stroke placement and line masks filter by texture-set name too
    assert native.mesh_index().material_names == ["m4a1_300"]


def test_bridge_follows_a_rename_without_a_new_export(P):
    P.dispatch("surface.mesh", {"refresh": True})
    F.STATE["sets"][0]._name = "m4a1_final"
    info = P.dispatch("surface.mesh", {})
    assert info["material_map"] == {"DefaultMaterial": "m4a1_final"}
    assert info["texture_sets"] == {"m4a1_final": 1024}


def test_installing_into_a_missing_set_names_the_sets_there_are(P, tmp_path):
    from substance_painter_mcp_bridge import panels

    png = tmp_path / "m.png"
    PIL.new("L", (8, 8)).save(png)
    want = r"'DefaultMaterial' not found \(this project has \['m4a1_300'\]\)"
    with pytest.raises(ValueError, match=want):
        panels._install_mask("DefaultMaterial", str(png), "box")
    assert panels._texture_set("m4a1_300").get_resolution().width == 1024


# ---------------------------------------------------------------------------
# the engine: names, resolution, read-back
# ---------------------------------------------------------------------------


def test_load_uses_texture_set_names_and_their_resolution(obj):
    s = Session()
    r = s.load(obj, {"m4a1_300": 1024}, material_map={"DefaultMaterial": "m4a1_300"})
    assert r["texture_sets"] == {"m4a1_300": 1024}
    assert s.atlases["m4a1_300"].res == 1024          # not a guessed 2048
    assert "atlas_resolution" not in r and "unmatched_materials" not in r
    assert r["material_map"] == {"DefaultMaterial": "m4a1_300"}


def test_load_without_a_match_says_so(obj):
    s = Session()
    r = s.load(obj, {"m4a1_300": 1024})
    assert r["atlas_resolution"] == {"DefaultMaterial": 2048}
    assert "DefaultMaterial" in r["unmatched_materials"] and "warning" in r
    assert r["texture_sets_without_mesh"] == ["m4a1_300"]


def test_reload_with_a_new_map_renames_atlases(obj):
    s = Session()
    s.load(obj, {"DefaultMaterial": 512})
    assert list(s.atlases) == ["DefaultMaterial"]
    s.load(obj, {"m4a1_300": 1024}, material_map={"DefaultMaterial": "m4a1_300"})
    assert list(s.atlases) == ["m4a1_300"] and s.atlases["m4a1_300"].material == "m4a1_300"


def _png(tmp_path, name, rgb):
    p = tmp_path / name
    PIL.fromarray(np.full((64, 64, 3), rgb, np.uint8)).save(p)
    return str(p)


def test_readback_loads_maps_of_a_renamed_set(obj, tmp_path):
    s = Session()
    s.load(obj, {"m4a1_300": 1024}, material_map={"DefaultMaterial": "m4a1_300"})
    r = s.readback([{"texture_set": "m4a1_300", "map": "basecolor",
                     "files": {"": _png(tmp_path, "m4a1_300__doc-basecolor.png", (200, 30, 30))}}])
    assert r["maps"] == {"basecolor": ["m4a1_300"]}
    assert "not_loaded" not in r


def test_readback_that_matches_nothing_fails_loudly(obj, tmp_path):
    s = Session()
    s.load(obj, {"m4a1_300": 1024})          # old behaviour: engine only knows DefaultMaterial
    with pytest.raises(RuntimeError) as e:
        s.readback([{"texture_set": "m4a1_300", "map": "basecolor",
                     "files": {"": _png(tmp_path, "b.png", (1, 2, 3))}}])
    msg = str(e.value)
    assert "read-back loaded no maps" in msg
    detail = json.loads(msg.split(": ", 1)[1])
    assert detail["exported_texture_sets"] == ["m4a1_300"]
    assert detail["engine_texture_sets"] == ["DefaultMaterial"]
    assert "painter_surface_load(refresh=true)" in detail["reasons"]["m4a1_300"]
    with pytest.raises(RuntimeError, match="exported no files"):
        s.readback([])


def test_bridge_reports_which_sets_have_baked_maps(P):
    """clay views hide detail that only the bake has: the engine needs to know there is a bake
    to say where that detail can be seen."""
    ts = sys.modules["substance_painter.textureset"]
    assert P.dispatch("surface.mesh", {"refresh": True})["baked_mesh_maps"] == {"m4a1_300": []}
    F.STATE["sets"][0].set_mesh_map_resource(ts.MeshMapUsage.Curvature, "curv")
    assert P.dispatch("surface.mesh", {})["baked_mesh_maps"] == {"m4a1_300": ["curvature"]}


def test_surface_lookup_takes_exact_points_and_says_when_they_are_off_the_mesh(P):
    """4-number world points passed silently (the 4th was read as stroke pressure), and a
    point off the mesh came back as a surface position with nothing saying it was far away."""
    from substance_painter_mcp.server import _check_lookup_points

    from substance_painter_mcp_bridge.registry import OpError

    got = P.dispatch("paint.surface_lookup", {"points": [[1, 0.5, 2], {"position": [15, -0.25, 0]}, [5, 40, 5]],
                                              "space": "world", "refresh": True})
    a, b, c = got["points"]
    assert a["position"] == [1, 0, 2] and a["distance"] == 0.5
    assert b["position"] == [15, 0, 0] and b["distance"] == 0.25
    assert c["distance"] == 40 and "points [2] lie off the mesh" in got["warning"]
    uv = P.dispatch("paint.surface_lookup", {"points": [[0.25, 0.25], [0.5, 0.5]], "space": "uv"})["points"]
    assert uv[0]["position"] == [0, 0, 0] and uv[1] is None
    for bad, space, why in (([[1, 0, 2, 1]], "world", "point 0: a world point is exactly 3 numbers"),
                            ([[0.2, 0.3, 1.0]], "uv", "exactly 2 numbers"),
                            ([1, 0, 2], "world", "wrap a single point"),
                            ([[1, "0", 2]], "world", "exactly 3 numbers"),
                            ([], "world", "non-empty list"),
                            ([[0.2, 0.3]], "screen", "space must be")):
        with pytest.raises(OpError, match=why):
            P.dispatch("paint.surface_lookup", {"points": bad, "space": space})
        with pytest.raises(ValueError, match=why):
            _check_lookup_points(bad, space)
    _check_lookup_points([[1, 2, 3], {"position": [0, 0, 0]}], "world")
    _check_lookup_points([[0.1, 0.2]], "UV")
