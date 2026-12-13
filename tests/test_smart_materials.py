"""Smart materials applied to a mesh other than the one they were made on: painted and
polygon-fill content is reported (it is stored on the source mesh's faces / UVs), and
triplanar / 3D projection scale, which Painter normalises by the mesh's longest side, is
reported and can be compensated."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import fake_painter as F
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

M4A1 = "V2_area51(m4a1)"


@pytest.fixture()
def P(monkeypatch, tmp_path):
    monkeypatch.setenv("PAINTER_MCP_DATA", str(tmp_path / "data"))
    F.install()
    from substance_painter_mcp_bridge import ops, registry

    rs = sys.modules["substance_painter.resource"]
    F.STATE["shelf"].append(rs.Resource(rs.ResourceID("user", M4A1), rs.Usage.SMART_MATERIAL))

    class Api:
        OpError = registry.OpError
        ls = sys.modules["substance_painter.layerstack"]

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def use_undo():
            hist = F.install_undo()
            monkeypatch.setattr(ops, "_undo_stack", lambda: hist)
            return hist

    return Api


# --------------------------------------------------------------------------- mesh-dependent content


def test_insert_names_the_mesh_dependent_parts(P):
    out = P.call("layers.insert_smart_material", material_name=M4A1)
    found = out["mesh_dependent"]
    assert [m["name"] for m in found["masks"]] == [M4A1]  # the polygon-fill group mask
    assert found["masks"][0]["uid"] == out["uid"]
    assert [p["name"] for p in found["paint_layers"]] == ["Decals"]
    effect = found["paint_effects"][0]
    assert (effect["name"], effect["in"], effect["of"]["name"]) == ("Touch-up", "mask", "Edges")
    # 'Dirt' has a black mask too, but its effects explain it: not listed
    assert "Dirt" not in json.dumps(found)
    (warning,) = [w for w in out["warnings"] if "Mesh-dependent" in w]
    assert warning.startswith("If this smart material was made on another mesh")
    assert f"'Decals' (uid {found['paint_layers'][0]['uid']})" in warning
    assert "faces / UVs" in warning


def test_a_smart_material_without_painted_content_has_no_mesh_warning(P, monkeypatch):
    def plain(pos, rid):
        g = P.ls.insert_group(pos)
        P.ls.insert_fill(P.ls.InsertPosition.inside_node(g, P.ls.NodeStack.Substack))
        return g

    monkeypatch.setattr(P.ls, "insert_smart_material", plain)
    out = P.call("layers.insert_smart_material", material_name=M4A1)
    assert "mesh_dependent" not in out
    assert not any("Mesh-dependent" in w for w in out.get("warnings", []))


def test_a_dry_run_batch_shows_the_warning_at_the_top(P):
    """Live: a dry-run batch inserting the smart material reported 65 added nodes and no
    warning, although all 8 group masks were polygon-fill selections."""
    P.use_undo()
    before = set(F.STATE["nodes"])
    out = P.call("bridge.batch", dry_run=True, calls=[
        {"op": "layers.insert_smart_material", "params": {"material_name": M4A1}}])
    assert out["dry_run"] is True and out["changes"]
    assert any(w.startswith("call 0 (layers.insert_smart_material): If this smart material")
               for w in out["warnings"])
    assert set(F.STATE["nodes"]) == before


def test_asset_apply_of_a_smart_material_passes_the_warning_on(P, monkeypatch):
    from substance_painter_mcp import tools_assets

    def call_raw(op, params, timeout=None):
        if op == "project.info":
            return {"open": True, "texture_sets": [{"name": "Body"}]}, ""
        got = P.call(op, **params)
        return got, json.dumps(got)

    monkeypatch.setattr(tools_assets, "_call_raw", call_raw)
    monkeypatch.setattr(tools_assets, "_call",
                        lambda op, params=None, timeout=None: call_raw(op, params or {})[1])
    out = json.loads(tools_assets.asset_apply(f"painter:resource://user/{M4A1}?smart"))
    assert out["mesh_dependent"]["paint_layers"][0]["name"] == "Decals"
    assert any("Mesh-dependent" in w for w in out["warnings"])


# --------------------------------------------------------------------------- projection scale

RIFLE = [24.0, 80.0, 329.58]     # the mesh the material was made on (cm)
RECEIVER = 120.87                # the live target's longest side (fake default scene)
FACTOR = RECEIVER / 329.58       # 0.36674, what the user multiplied 20 fills by


def _scales(root_uid):
    """{name: uv scale} of every fill under a node, by walking the fake's nodes."""
    out = {}
    for n in F.STATE["nodes"].values():
        p = getattr(n, "proj", None)
        t = getattr(p, "uv_transformation", None)
        up, inside = n, False
        while up is not None:
            inside = inside or up.uid() == root_uid
            up = up.parent
        if inside and t is not None and t.scale is not None:
            out[n.get_name()] = list(t.scale)
    return out


def test_scale_projections_multiplies_every_3d_fill_in_one_undo_step(P):
    hist = P.use_undo()
    g = P.call("layers.insert_smart_material", material_name=M4A1)["uid"]
    before, entries = _scales(g), hist.count()
    out = P.call("projections.scale", uids=[g], factor=FACTOR)
    after = _scales(g)
    assert out["changed"] == 4 and out["single_undo_step"] is True and hist.count() == entries + 1
    by_name = {n["name"]: n for n in out["nodes"]}
    # triplanar layers, the triplanar fill in Dirt's mask and the planar fill; not UV
    assert set(by_name) == {"Base metal", "Dirt", "FillEffect", "Stencil"}
    assert by_name["Base metal"]["scale"] == {"before": [12.92, 12.92],
                                              "after": [round(12.92 * FACTOR, 6)] * 2}
    assert after["Base metal"] == pytest.approx([4.7383] * 2, abs=1e-4)
    assert after["Scratches"] == before["Scratches"] == [3.0, 3.0]
    # a physical size does not follow the mesh: skipped and said so
    skipped = out["skipped"][0]
    assert skipped["name"] == "Physical" and "physical size" in skipped["reason"]
    assert after["Physical"] == [1.0, 1.0]
    hist.undo()
    assert _scales(g) == before


def test_scale_projections_modes_dry_run_and_scale_3d(P):
    g = P.call("layers.insert_smart_material", material_name=M4A1)["uid"]
    before = _scales(g)
    dry = P.call("projections.scale", uid=g, factor=2, modes=["triplanar"], dry_run=True)
    assert dry["dry_run"] is True and _scales(g) == before
    assert "Stencil" not in {n["name"] for n in dry["nodes"]}
    base = next(n for n in F.STATE["nodes"].values() if n.get_name() == "Base metal")
    base.proj.projection_3d.scale = [1.0, 1.0, 1.0]
    out = P.call("projections.scale", uids=[base.uid()], factor=2, scale_3d=True)
    assert out["nodes"][0]["scale_3d"] == {"before": [1.0] * 3, "after": [2.0] * 3}
    assert base.proj.projection_3d.scale == [2.0] * 3
    assert base.proj.uv_transformation.scale == [25.84] * 2
    with pytest.raises(P.OpError, match="greater than 0"):
        P.call("projections.scale", uids=[g], factor=0)
    with pytest.raises(P.OpError, match="Unknown projection mode 'cubic'"):
        P.call("projections.scale", uids=[g], factor=2, modes=["cubic"])


def test_insert_reports_the_size_and_warns_about_a_mismatch(P):
    out = P.call("layers.insert_smart_material", material_name=M4A1, source_size=329.58)
    rep = out["projection_scale"]
    assert rep["target_size"] == RECEIVER and rep["source_size"] == 329.58
    assert rep["factor"] == pytest.approx(FACTOR, abs=1e-6) and rep["source_from"] == "given"
    assert rep["fills_3d"] == {"Triplanar": 4, "Planar": 1} and "scaled" not in rep
    (size,) = [w for w in out["warnings"] if w.startswith("Size mismatch")]
    assert "2.73x denser" in size
    assert f"painter_scale_projections(uids=[{out['uid']}], factor=0.36674)" in size
    assert any("Position map" in w for w in out["warnings"])     # the Metal Edge Wear generator
    assert _scales(out["uid"])["Base metal"] == [12.92, 12.92]   # nothing changed


def test_match_scale_compensates_in_the_same_undo_step(P):
    hist = P.use_undo()
    entries = hist.count()
    out = P.call("layers.insert_smart_material", material_name=M4A1, source_size=329.58,
                 match_scale=True)
    assert hist.count() == entries + 1                  # insert and scaling: one Ctrl+Z
    rep = out["projection_scale"]
    assert {n["name"] for n in rep["scaled"]} == {"Base metal", "Dirt", "FillEffect", "Stencil"}
    assert rep["not_scaled"][0]["name"] == "Physical"
    assert _scales(out["uid"])["Base metal"] == pytest.approx([4.7383] * 2, abs=1e-4)
    assert not any(w.startswith("Size mismatch") for w in out["warnings"])
    hist.undo()
    assert out["uid"] not in F.STATE["nodes"]


def test_match_scale_without_a_source_size_inserts_nothing(P):
    before = set(F.STATE["nodes"])
    with pytest.raises(P.OpError, match="pass source_size"):
        P.call("layers.insert_smart_material", material_name=M4A1, match_scale=True)
    assert set(F.STATE["nodes"]) == before


def test_an_unknown_source_size_gives_a_note_not_a_warning(P):
    out = P.call("layers.insert_smart_material", material_name=M4A1)
    rep = out["projection_scale"]
    assert "source_size" not in rep and "factor" not in rep and "source_size" in rep["note"]
    assert not any(w.startswith("Size mismatch") or "Position map" in w for w in out["warnings"])


def test_sizes_within_five_percent_are_left_alone(P):
    out = P.call("layers.insert_smart_material", material_name=M4A1, source_size=RECEIVER * 1.04,
                 match_scale=True)
    rep = out["projection_scale"]
    assert rep["scaled"] == [] and "within 5%" in rep["note"]
    assert not any(w.startswith("Size mismatch") for w in out["warnings"])


def test_saving_a_smart_material_records_the_source_size(P, tmp_path):
    """A .spsm carries no mesh size: the bridge records it when it saves the material, and an
    insert on a smaller mesh then knows the factor."""
    F.STATE["scene_dimensions"] = RIFLE
    g = P.call("layers.insert_group", at="top", texture_set="Body", name=M4A1)["uid"]
    P.call("layers.insert_fill", at="inside", uid=g, name="Base")
    saved = P.call("resource.save_smart", uid=g, kind="material", name=M4A1)
    assert saved["source_size"] == 329.58
    spsm = P.call("resource.save_smart", uid=g, kind="material", name="Rifle copy",
                  path=str(tmp_path / "out" / "rifle_v3.spsm"))
    assert spsm["source_size"] == 329.58
    sizes = json.loads((tmp_path / "data" / "smart_material_sizes.json").read_text())
    assert {M4A1.lower(), "rifle copy", "rifle_v3"} <= set(sizes)
    assert sizes["rifle_v3"]["dimensions"] == RIFLE
    F.STATE["scene_dimensions"] = [19.73, 103.08, RECEIVER]
    out = P.call("layers.insert_smart_material", material_name=M4A1)
    rep = out["projection_scale"]
    assert rep["source_size"] == 329.58
    assert rep["source_from"].startswith("recorded when it was saved")
    assert any(w.startswith("Size mismatch") for w in out["warnings"])
    out = P.call("layers.insert_smart_material", material_name=M4A1, match_scale=True)
    assert _scales(out["uid"])["Base metal"] == pytest.approx([4.7383] * 2, abs=1e-4)


# --------------------------------------------------------------------------- the MCP tools


def test_the_tools_pass_their_parameters_on(monkeypatch):
    from substance_painter_mcp import server, tools_pro

    sent = []
    def fake_call(op, params=None, timeout=None):
        sent.append((op, params))
        return "{}"

    monkeypatch.setattr(server, "_call", fake_call)
    monkeypatch.setattr(tools_pro, "_call", fake_call)
    server.painter_insert_smart_material(material_name=M4A1, source_size=329.58, match_scale=True)
    tools_pro.painter_scale_projections("[5, 6]", 0.5, '["Triplanar"]')
    tools_pro.painter_scale_projections(7, 2.0, "Planar", scale_3d=True, dry_run=True)
    assert sent[0] == ("layers.insert_smart_material", {
        "at": "top", "stack": "Substack", "source_size": 329.58, "match_scale": True,
        "material_name": M4A1})
    assert sent[1] == ("projections.scale", {"uids": [5, 6], "factor": 0.5, "scale_3d": False,
                                              "dry_run": False, "modes": ["Triplanar"]})
    assert sent[2][1]["uids"] == [7] and sent[2][1]["modes"] == "Planar" and sent[2][1]["dry_run"]
