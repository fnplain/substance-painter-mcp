"""The texturing ops (stackops / projectops) against an in-memory imitation of Painter's API."""
from __future__ import annotations

import ast
import re
import json
from pathlib import Path

import fake_painter as F
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def P():
    F.install()
    from substance_painter_mcp_bridge import registry

    class Api:
        state = F.STATE
        OpError = registry.OpError

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def node(uid):
            return F.STATE["nodes"][uid]

        @staticmethod
        def names(stack_index=0):
            return [n.get_name() for n in F.STATE["sets"][stack_index].stack.roots]

    return Api


def fill(P, name="Fill", **kw):
    return P.call("layers.insert_fill", name=name, **kw)["uid"]


# ---------------------------------------------------------------------------
# fills
# ---------------------------------------------------------------------------


def test_fill_channels_survive_the_active_channel_reset(P):
    uid = fill(P)
    out = P.call("fill.set", uid=uid, channels={"BaseColor": "#7a5c3e", "Roughness": 0.65, "Metallic": 1})
    # aliases resolved to the OpenPBR channels this texture set has
    assert out["active_channels"] == ["BaseColor", "BaseMetalness", "SpecularRoughness"]
    assert out["channels"]["BaseColor"] == {"color": "#7a5c3e"}
    assert out["channels"]["SpecularRoughness"] == {"value": 0.65}
    assert out["channels"]["BaseMetalness"] == {"value": 1.0}


def test_fill_rejects_missing_channel_with_the_list(P):
    uid = fill(P)
    with pytest.raises(P.OpError, match="no 'Emissive' channel.*BaseColor"):
        P.call("fill.set", uid=uid, channels={"Emissive": "#ffffff"})


def test_fill_material_parameters_by_label_and_projection(P):
    uid = fill(P)
    out = P.call("fill.set", uid=uid, material="Iron Raw", parameters={"roughness": 0.2},
                 projection={"mode": "Triplanar", "scale": 2, "rotation": 30, "hardness": 0.4,
                             "filtering": "BilinearSharp"})
    assert out["material"]["parameters"] == {"Roughness": 0.2}
    p = out["projection"]
    assert p["mode"] == "Triplanar" and p["hardness"] == 0.4
    assert p["uv_transformation"]["scale"] == [2.0, 2.0] and p["uv_transformation"]["rotation"] == 30
    assert p["filtering_mode"] == "BilinearSharp"
    with pytest.raises(P.OpError, match="no 'depth'"):
        P.call("fill.set", uid=uid, projection={"depth": 1})


def test_fill_symmetry_needs_3d_projection(P):
    uid = fill(P)
    P.call("fill.set", uid=uid, channels={"BaseColor": "#ffffff"})
    with pytest.raises(P.OpError, match="3D projection"):
        P.call("fill.set", uid=uid, symmetry={"axis": "X"})
    out = P.call("fill.set", uid=uid, projection="Planar", symmetry={"mode": "Radial", "axis": "Y", "count": 6})
    assert out["symmetry"]["mode"] == "Radial" and out["symmetry"]["count"] == 6


def test_procedural_channel_with_parameters(P):
    uid = fill(P)
    out = P.call("fill.set", uid=uid, channels={"Height": {"resource": "Grunge Map 003",
                                                           "parameters": {"Balance": 0.3}}})
    assert out["channels"]["Height"]["parameters"]["Balance"] == 0.3


# ---------------------------------------------------------------------------
# effects
# ---------------------------------------------------------------------------


def test_generator_in_new_mask_with_label_and_combobox(P):
    uid = fill(P)
    out = P.call("effects.insert", uid=uid, kind="generator", resource="Metal Edge Wear",
                 parameters={"Wear Level": 0.8, "Seed": 7.0, "Mode": "soft"}, blending_mode="Multiply")
    node = out["inserted"][0]
    assert node["parameters"] == {"Level": 0.8, "Seed": 7, "Mode": 0}   # int slider coerced
    assert node["blending_mode"] == "Multiply"
    assert P.node(uid).mask_bg.name == "Black"


def test_color_selection_uses_the_baked_id_map(P):
    uid = fill(P)
    with pytest.raises(P.OpError, match="no baked ID map"):
        P.call("effects.insert", uid=uid, kind="color_selection", parameters={"colors": ["#ff0000"]})
    import substance_painter.resource as rs
    import substance_painter.textureset as ts

    F.STATE["sets"][0].mesh_maps[ts.MeshMapUsage.ID] = rs.ResourceID("project", "Body_id")
    out = P.call("effects.insert", uid=uid, kind="color_selection",
                 parameters={"colors": ["#ff0000", [0, 1, 0]], "tolerance": 0.02})
    p = out["inserted"][0]["parameters"]
    assert p["colors"] == ["#ff0000", "#00ff00"] and p["tolerance"] == 0.02
    assert p["id_map"].endswith("Body_id")


def test_compare_mask_levels_anchor_and_misplaced_effects(P):
    uid = fill(P)
    cm = P.call("effects.insert", uid=uid, kind="compare_mask",
                parameters={"channel": "Height", "operation": "LesserThan", "constant": 0.3})
    assert cm["inserted"][0]["parameters"]["operation"] == "LesserThan"
    with pytest.raises(P.OpError, match="goes in a mask stack"):
        P.call("effects.insert", uid=uid, kind="compare_mask", stack="content")
    lv = P.call("effects.insert", uid=uid, kind="levels", stack="content", channel="Roughness",
                parameters={"gamma": 1.4})
    assert lv["inserted"][0]["channel"] == "SpecularRoughness"
    a = P.call("effects.insert", uid=uid, kind="anchor", name="Wear")["inserted"][0]
    other = fill(P, "Rust")
    out = P.call("fill.set", uid=other, channels={"BaseColor": {"anchor": "Wear"}})
    assert out["channels"]["BaseColor"] == {"anchor": "Wear", "anchor_uid": a["uid"]}
    with pytest.raises(P.OpError, match="Unknown parameter"):
        P.call("effects.insert", uid=uid, kind="anchor", name="x", bogus=1)


def test_fill_effect_in_mask_and_smart_mask(P):
    uid = fill(P)
    out = P.call("effects.insert", uid=uid, kind="fill",
                 fill={"value": {"resource": "Grunge Map 003", "parameters": {"Contrast": 0.9}},
                       "projection": "Triplanar"})
    f = out["inserted"][0]["fill"]
    assert f["source_mode"] == "mono" and f["value"]["parameters"]["Contrast"] == 0.9
    assert f["projection"]["mode"] == "Triplanar"
    sm = P.call("effects.insert", uid=uid, kind="smart_mask", resource="Dirt Mask")
    assert len(sm["inserted"]) == 2


# ---------------------------------------------------------------------------
# layer edits, find, inspect
# ---------------------------------------------------------------------------


def test_edit_per_channel_opacity_mask_and_geometry_mask(P):
    uid = fill(P)
    P.call("fill.set", uid=uid, channels={"BaseColor": "#ff0000", "Roughness": 0.3})
    out = P.call("layers.edit", uid=uid, opacity=0.5, blending_mode={"Roughness": "Multiply"},
                 mask="white", geometry_mask={"meshes": ["canopy", "/wheel/"]})
    ch = out["edited"][0]["changed"]
    assert ch["geometry_mask"] == {"meshes": ["Canopy", "Wheel_L", "Wheel_R"]}
    assert ch["mask"] == {"background": "White", "enabled": True}
    info = P.call("layers.inspect", uid=uid)
    assert info["opacity"] == 0.5
    assert info["blending_mode"] == {"BaseColor": "Normal", "SpecularRoughness": "Multiply"}
    P.call("layers.edit", uid=uid, mask="invert")
    assert P.node(uid).mask_bg.name == "Black"
    with pytest.raises(P.OpError, match="No mesh part matching.*Parts"):
        P.call("layers.edit", uid=uid, geometry_mask={"meshes": ["Engine"]})
    gm = P.call("layers.edit", uid=uid, geometry_mask=None)["edited"][0]["changed"]["geometry_mask"]
    assert gm is None


def test_may_hold_paint_follows_what_the_mask_holds(P):
    """Painted and empty masks look the same through the API; may_hold_paint is the recipe
    heuristic: a mask with a paint effect, or with no effects at all, may hold strokes."""
    under = P.call("layers.insert_fill", name="Under")["uid"]
    top = P.call("layers.insert_fill", name="Top")["uid"]
    P.call("layers.add_mask", uid=top, background="Black")
    info = P.call("layers.inspect", uid=top)
    assert info["mask"]["may_hold_paint"] is True and "almost certainly" in info["mask"]["paint_hint"]
    assert "Polygon Fill" in info["mask_note"] and "another mesh" in info["mask_note"]
    P.call("layers.edit", uid=under, mask="white")
    info = P.call("layers.inspect", uid=under)
    assert info["mask"]["may_hold_paint"] is True and "may hold" in info["mask"]["paint_hint"]
    P.call("effects.insert", uid=under, kind="generator", resource="Metal Edge Wear")
    info = P.call("layers.inspect", uid=under)
    assert info["mask"]["may_hold_paint"] is False and "mask_note" not in info
    P.call("effects.insert", uid=under, kind="paint")
    assert P.call("layers.inspect", uid=under)["mask"]["may_hold_paint"] is True
    tree = P.call("layers.tree", texture_set="Body")
    by = {n["name"]: n for n in tree["layers"]}
    assert by["Top"]["mask"]["background"] == "Black" and by["Top"]["mask"]["may_hold_paint"]
    assert by["Under"]["mask"]["background"] == "White" and "paint effect" in by["Under"]["mask"]["paint_hint"]
    assert "mask_note" in tree


def test_uv_tile_geometry_mask_accepts_udim_numbers(P):
    uid = fill(P, texture_set="Wings")
    out = P.call("layers.edit", uid=uid, geometry_mask={"exclude_uv_tiles": [1002]})
    assert out["edited"][0]["changed"]["geometry_mask"] == {"exclude_uv_tiles": [[1, 0]]}


def test_move_keeps_order_and_settings_and_refuses_strokes(P):
    a, b, c = fill(P, "A"), fill(P, "B"), fill(P, "C")          # stack top-first: C B A
    P.call("fill.set", uid=a, channels={"BaseColor": "#112233"})
    P.call("effects.insert", uid=a, kind="generator", resource="Metal Edge Wear", parameters={"Level": 0.9})
    out = P.call("layers.edit", uid=a, move={"above": c})
    new = out["edited"][0]["new_uid"]
    assert P.names() == ["A", "C", "B"]
    info = P.call("layers.inspect", uid=new, deep=True)
    assert info["fill"]["channels"]["BaseColor"] == {"color": "#112233"}
    assert info["mask_effects"][0]["parameters"]["Level"] == 0.9
    assert a not in F.STATE["nodes"]
    p = P.call("layers.insert_paint", name="Strokes")["uid"]
    with pytest.raises(P.OpError, match="paint strokes"):
        P.call("layers.edit", uid=p, move={"below": b})


def test_blending_inside_a_normal_group_warns_that_it_blends_in_isolation(P):
    g = P.call("layers.insert_group", name="metal")["uid"]
    base = P.call("layers.insert_fill", at="inside", uid=g, name="base")["uid"]
    out = P.call("layers.edit", uid=base, blending_mode="Multiply")["edited"][0]
    assert len(out["warnings"]) == 1
    w = out["warnings"][0]
    assert "'base' blends Multiply in" in w and "inside group 'metal'" in w
    assert "blends with nothing" in w and f"uid={g} blending_mode='PassThrough'" in w
    top = P.call("layers.insert_fill", at="inside", uid=g, name="dark")["uid"]
    w = P.call("layers.edit", uid=top, blending_mode={"BaseColor": "Multiply"})["edited"][0]["warnings"]
    assert "Multiply in BaseColor inside" in w[0] and "only the 1 layer(s) below it" in w[0]
    P.call("layers.edit", uid=g, blending_mode="PassThrough")
    out = P.call("layers.edit", uid=base, blending_mode="Overlay")["edited"][0]
    assert "warnings" not in out
    root = P.call("layers.insert_fill", name="root")["uid"]
    assert "warnings" not in P.call("layers.edit", uid=root, blending_mode="Multiply")["edited"][0]


def test_copy_to_another_texture_set_and_select_after_scope(P):
    a = fill(P, "Paint")
    P.call("fill.set", uid=a, channels={"BaseColor": "#abcdef"})
    out = P.call("layers.edit", uid=a, copy={"top": "Wings"}, select=True)
    new = out["edited"][0]["new_uid"]
    assert P.node(new).get_texture_set().name() == "Wings"
    assert F.STATE["selected"] == [new]
    assert a in F.STATE["nodes"]


def test_find_across_texture_sets(P):
    fill(P, "Rust base")
    w = fill(P, "Rust wings", texture_set="Wings")
    P.call("effects.insert", uid=w, kind="generator", resource="Metal Edge Wear")
    hits = P.call("layers.find", name="/^rust/")["nodes"]
    assert {h["texture_set"] for h in hits} == {"Body", "Wings"}
    gens = P.call("layers.find", type="generator", resource="edge wear")["nodes"]
    assert len(gens) == 1 and gens[0]["path"] == "Rust wings > GeneratorEffect"
    assert gens[0]["where"] == "mask"


# ---------------------------------------------------------------------------
# recipes
# ---------------------------------------------------------------------------


def _build_look(P):
    g = P.call("layers.insert_group", name="Painted metal")["uid"]
    base = P.call("layers.insert_fill", at="inside", uid=g, name="Base")["uid"]
    P.call("fill.set", uid=base, channels={"BaseColor": "#5a6a50", "Roughness": 0.45},
           projection={"mode": "Triplanar", "scale": 3})
    wear = P.call("layers.insert_fill", at="inside", uid=g, name="Wear")["uid"]
    P.call("fill.set", uid=wear, material="Iron Raw")
    P.call("effects.insert", uid=wear, kind="anchor", name="WearMask")
    P.call("effects.insert", uid=wear, kind="generator", resource="Metal Edge Wear",
           parameters={"Level": 0.7}, blending_mode="Multiply", opacity=0.8)
    P.call("effects.insert", uid=wear, kind="levels", parameters={"gamma": 0.8})
    dirt = P.call("layers.insert_fill", at="inside", uid=g, name="Dirt")["uid"]
    P.call("fill.set", uid=dirt, channels={"BaseColor": "#2a2a20", "Height": {"anchor": "WearMask"}})
    P.call("layers.edit", uid=g, geometry_mask={"exclude_meshes": ["Canopy"]})
    return g


def _strip(recipe):
    return json.loads(json.dumps(recipe))


def test_recipe_round_trip_is_exact(P):
    g = _build_look(P)
    first = P.call("stack.capture", uids=[g])
    assert first["warnings"] == []
    applied = P.call("stack.apply", recipe=first["recipe"], texture_sets=["Body"])
    created = applied["applied"][0]["created"]
    again = P.call("stack.capture", uids=created)
    assert _strip(again["recipe"]) == _strip(first["recipe"])
    assert applied["applied"][0]["warnings"] == []


def test_capture_warns_about_strokes_painted_on_masks(P):
    """Strokes painted on a mask (straight on it, or in a paint effect) cannot be read: the
    capture says so for the mask, not only for paint layers."""
    g = P.call("layers.insert_group", name="metal (darker)")["uid"]
    P.call("layers.edit", uid=g, mask="black")                 # painted straight on the mask
    inner = P.call("layers.insert_fill", at="inside", uid=g, name="Base")["uid"]
    P.call("effects.insert", uid=inner, kind="paint", name="scratches")  # a paint effect
    white = P.call("layers.insert_fill", name="Lighter")["uid"]
    P.call("layers.edit", uid=white, mask="white")
    out = P.call("stack.capture", uids=[g, white])
    assert out["recipe"][0]["mask"] == "black" and "mask_effects" not in out["recipe"][0]
    w = out["warnings"]
    assert any(x.startswith("mask of 'metal (darker)' has no effects") and "almost certainly" in x
               and "paint strokes" in x for x in w)
    assert any(x.startswith("mask of 'Base' has paint strokes (paint effect 'scratches') that "
                            "cannot be captured") for x in w)
    assert any(x.startswith("mask of 'Lighter' has no effects: it may hold paint strokes") for x in w)
    with pytest.raises(P.OpError, match="paint strokes.*mask of 'metal \\(darker\\)'"):
        P.call("layers.edit", uid=g, move={"top": "Wings"})


def _f32(v):
    """Painter keeps substance parameters as float32: compare recipes at that precision."""
    import struct

    if isinstance(v, float):
        return struct.unpack("<f", struct.pack("<f", v))[0]
    if isinstance(v, list):
        return [_f32(x) for x in v]
    if isinstance(v, dict):
        return {k: _f32(x) for k, x in v.items()}
    return v


def _big_look(P):
    """Several layers that use the same substances with mostly the same, float32-read values."""
    g = _build_look(P)
    level = 0.30000001192092896  # how Painter hands back a float32 0.3
    for i in range(6):
        uid = P.call("layers.insert_fill", at="inside", uid=g, name=f"Grunge {i}")["uid"]
        P.call("fill.set", uid=uid, channels={"BaseColor": "#303030", "Height": {
            "resource": "Grunge Map 003", "parameters": {"Balance": 0.6000000238418579,
                                                         "Contrast": 0.25 + (i == 3) * 0.5}}})
        P.call("effects.insert", uid=uid, kind="generator", resource="Metal Edge Wear",
               parameters={"Level": level, "Seed": 3 + (i % 2), "Mode": "Soft"})
    return g


def test_compact_capture_is_smaller_and_applies_the_same(P):
    g = _big_look(P)
    full = P.call("stack.capture", uids=[g])
    compact = P.call("stack.capture", uids=[g], detail="compact")
    full_text, small_text = json.dumps(full, indent=2), json.dumps(compact, separators=(",", ":"))
    assert len(small_text) < 0.55 * len(full_text)  # a few parameters each here; real ones have dozens
    assert "0.30000001192092896" in full_text and "0.30000001192092896" not in small_text
    assert compact["shared"]["Metal Edge Wear"] == {"Level": 0.3, "Mode": 0, "Seed": 3}
    assert compact["warnings"] == full["warnings"]
    applied = P.call("stack.apply", recipe=json.loads(small_text), texture_sets=["Body"])
    again = P.call("stack.capture", uids=applied["applied"][0]["created"])
    assert _f32(_strip(again["recipe"])) == _f32(_strip(full["recipe"]))
    # the sharing needs the "shared" table: a bare recipe list is refused, not half-applied
    with pytest.raises(P.OpError, match="refers to shared parameters .* pass the whole capture"):
        P.call("stack.apply", recipe=compact["recipe"])


def _realistic_stack(P):
    """What a textured asset looks like: three smart materials (groups of triplanar / planar /
    UV fills, masks with generators and fill effects, paint layers) and a hand-built look."""
    import sys

    rs = sys.modules["substance_painter.resource"]
    F.STATE["shelf"].append(rs.Resource(rs.ResourceID("user", "Gun Metal"), rs.Usage.SMART_MATERIAL))
    for _ in range(3):
        P.call("layers.insert_smart_material", material_name="Gun Metal")
    _big_look(P)


def _count(nodes):
    return sum(1 + _count(n.get("layers", []) + n.get("content", []) + n.get("mask_effects", []))
               for n in nodes)


def test_summary_capture_is_genuinely_compact(P):
    """Seen on Painter 12.2: detail=summary still returned ~30 KB, every projection block and
    channel list of every layer. A summary keeps uids, names, kinds, sources, masks and
    warnings (each once), and stays within a small budget per node."""
    _realistic_stack(P)
    full = P.call("stack.capture", texture_set="Body")
    summary = P.call("stack.capture", texture_set="Body", detail="summary")
    full_text = json.dumps(full, separators=(",", ":"))
    text = json.dumps(summary, separators=(",", ":"))
    nodes = _count(summary["recipe"])
    assert nodes == _count(full["recipe"]) > 40
    assert len(text) < 0.5 * len(full_text), (len(text), len(full_text))   # was 96 %
    assert len(json.dumps(summary["recipe"], separators=(",", ":"))) < 110 * nodes
    assert len(summary["warnings"]) == len(set(full["warnings"])) < len(full["warnings"])
    assert any(w.endswith("(3 times)") for w in summary["warnings"])

    def walk(ns):
        for n in ns:
            yield n
            yield from walk(n.get("layers", []) + n.get("content", []) + n.get("mask_effects", []))

    every = list(walk(summary["recipe"]))
    assert all(isinstance(n["uid"], int) and n["kind"] and "name" in n for n in every)
    assert not any("active_channels" in n or isinstance(n.get("projection"), dict) for n in every)
    look = next(n for n in summary["recipe"] if n["name"] == "Painted metal")
    by_name = {n["name"]: n for n in walk([look])}
    assert by_name["Base"]["sources"] == {"BaseColor": "#5a6a50", "SpecularRoughness": 0.45}
    assert by_name["Base"]["projection"] == "Triplanar" and by_name["Wear"]["material"] == "Iron Raw"
    assert by_name["Dirt"]["sources"]["Height"] == "anchor:WearMask"
    assert by_name["Grunge 3"]["sources"]["Height"] == "Grunge Map 003"
    assert look["geometry_mask"] == {"exclude_meshes": ["Canopy"]}
    gen = by_name["Wear"]["mask_effects"][1]
    assert (gen["kind"], gen["resource"], gen["parameters"]) == ("generator", "Metal Edge Wear",
                                                                  "omitted (3)")
    assert P.node(gen["uid"]).get_name() == gen["name"]          # the uids are real
    # a summary is never applied, even as a bare list with no parameters in it
    for recipe in (summary, summary["recipe"], [{k: v for k, v in by_name["Base"].items()}]):
        with pytest.raises(P.OpError, match="summary capture"):
            P.call("stack.apply", recipe=recipe)


def test_summary_capture_reads_small_and_cannot_be_applied(P):
    g = _big_look(P)
    summary = P.call("stack.capture", uids=[g], detail="summary")
    gen = summary["recipe"][0]["layers"][0]["mask_effects"][0]
    assert gen["resource"] and gen["parameters"] == "omitted (3)"
    with pytest.raises(P.OpError, match="summary capture"):
        P.call("stack.apply", recipe=summary)
    with pytest.raises(P.OpError, match="summary capture"):
        P.call("stack.apply", recipe=summary["recipe"])
    with pytest.raises(P.OpError, match="detail: full, compact or summary"):
        P.call("stack.capture", uids=[g], detail="tiny")


def test_recipe_on_every_texture_set_with_mesh_mask_warning(P):
    g = _build_look(P)
    recipe = P.call("stack.capture", uids=[g])["recipe"]
    out = P.call("stack.apply", recipe=recipe, texture_sets="*")["applied"]
    assert [o["texture_set"] for o in out] == ["Body", "Wings"]
    # 'Canopy' does not exist on the wings: reported, everything else built
    assert any("geometry mask" in w for w in out[1]["warnings"])
    assert out[1]["nodes"] == out[0]["nodes"]


def test_recipe_validation(P):
    with pytest.raises(P.OpError, match="kind fill, paint, group or instance"):
        P.call("stack.apply", recipe=[{"kind": "generator"}])


# ---------------------------------------------------------------------------
# project level
# ---------------------------------------------------------------------------


def test_display_shader_parameters_and_tone_mapping(P):
    st = P.call("display.get")
    assert st["shaders"][0]["parameters"]["height_force"] == 1.0
    out = P.call("display.set", shader_parameters={"Height Force": 2.5}, tone_mapping="ACES",
                 environment="Studio White Soft")
    assert out["set"]["shader"]["set"] == {"height_force": 2.5} and out["set"]["shader"]["not_applied"] is None
    assert F.STATE["display"]["tm"].name == "ACES"
    with pytest.raises(P.OpError, match="no parameter"):
        P.call("display.set", shader_parameters={"exposure": 1})


def test_validate_rules(P):
    fill(P, "Fill layer 2")
    fill(P, "rust")
    out = P.call("project.validate", name_pattern="^[A-Z]", required_channels=["Roughness", "Emissive"],
                 max_texture_mb=10)
    rules = sorted({p["rule"] for p in out["problems"]})
    assert rules == ["forbidden_names", "max_texture_mb", "name_pattern", "required_channels"]
    assert not out["ok"]
    with pytest.raises(P.OpError, match="Unknown parameter"):
        P.call("project.validate", max_textures=3)


def test_tile_resolution_metadata_active_set_and_files(P, tmp_path):
    out = P.call("textureset.tile_resolution", texture_set="Wings", tiles={"1002": 1024})
    assert out["overrides"] == {"1002": [1024, 1024]}
    with pytest.raises(P.OpError, match="power of two"):
        P.call("textureset.tile_resolution", texture_set="Wings", tiles={"1001": 1000})
    assert P.call("textureset.active", texture_set="Wings")["active"] == "Wings"
    assert P.call("project.metadata", set={"brief": "weathered RAF grey"})["metadata"]["brief"] == "weathered RAF grey"
    copy = P.call("project.file", action="save_copy", path=str(tmp_path / "b.spp"))
    assert copy["exists"]
    mesh = P.call("project.file", action="export_mesh", path=str(tmp_path / "m.obj"), mesh="triangulated")
    assert mesh["exists"]
    assert P.call("project.file", action="reload_mesh", path=str(tmp_path / "m.obj"))["status"] == "SUCCESS"


def test_every_new_op_refuses_unknown_parameters(P):
    from substance_painter_mcp_bridge import registry

    for name in ("layers.edit", "fill.set", "effects.insert", "layers.instance", "layers.find", "layers.inspect",
                 "stack.capture", "stack.apply", "display.get", "display.set", "project.file", "project.metadata",
                 "resource.shelves", "resource.save_smart", "resource.import_shelf", "textureset.active",
                 "textureset.tile_resolution", "textureset.mesh_map", "baking.queue", "baking.link",
                 "project.idle", "project.validate", "resource.update_outdated"):
        assert registry._KNOWN.get(name) is not None, name


def test_mcp_tools_only_send_accepted_parameters():
    """Every literal key the new MCP tools send to an op must be one the op accepts."""
    F.install()
    from substance_painter_mcp_bridge import registry

    known = registry._KNOWN
    sent_bad = []
    for path in (ROOT / "src" / "substance_painter_mcp" / "tools_pro.py", ROOT / "src" / "substance_painter_mcp" / "server.py",
                 ROOT / "src" / "substance_painter_mcp" / "tools_channels.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            keys = set()
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_put" \
                        and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    keys.add(node.args[1].value)
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == "params" \
                                and isinstance(t.slice, ast.Constant):
                            keys.add(t.slice.value)
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Dict):
                    tgt = node.targets[0] if isinstance(node, ast.Assign) else node.target
                    if isinstance(tgt, ast.Name) and tgt.id == "params":
                        keys |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
            ops = {n.args[0].value for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id in ("_call", "_call_raw") and n.args and isinstance(n.args[0], ast.Constant)}
            if len(ops) != 1:
                continue                       # several ops share the keys: checked by hand
            for op_name in ops:
                acc = known.get(op_name)
                if acc is None or op_name not in ("layers.edit", "fill.set", "effects.insert", "layers.find",
                                                  "display.set", "project.file", "textureset.tile_resolution",
                                                  "textureset.mesh_map", "resource.save_smart",
                                                  "resource.import_shelf", "channels.set", "channels.layer",
                                                  "textureset.resolution", "display.channel_view",
                                                  "bake.run", "bake.maps", "textureset.uv_tiles",
                                                  "textureset.rename"):
                    continue
                extra = keys - acc - {"uids"} if op_name == "layers.edit" else keys - acc
                if extra:
                    sent_bad.append((fn.name, op_name, sorted(extra)))
    assert sent_bad == []


# ---------------------------------------------------------------------------
# ID map colours (server side)
# ---------------------------------------------------------------------------


def test_id_colors_fold_antialiased_borders():
    from substance_painter_mcp.idmap import colors_by_part, id_colors

    img = np.zeros((64, 64, 4), np.uint8)
    img[..., 3] = 255
    img[:, :32, :3] = (255, 0, 0)
    img[:, 32:, :3] = (0, 0, 255)
    img[:, 31, :3] = (128, 0, 127)          # anti-aliased seam
    img[:, 32, :3] = (60, 0, 195)
    img[:4, :4, 3] = 0                       # unused texels
    cols = id_colors(img)
    assert [c["color"] for c in cols] == ["#0000ff", "#ff0000"] or [c["color"] for c in cols] == ["#ff0000", "#0000ff"]
    assert abs(sum(c["fraction"] for c in cols) - 1.0) < 1e-6
    res = 64
    vflat = np.arange(res * res)
    part = (np.arange(res * res) % res >= 32).astype(np.int32)
    colors_by_part(img, cols, vflat, res, part, ["Left", "Right"])
    by = {c["color"]: c["parts"] for c in cols}
    assert set(by["#ff0000"]) == {"Left"} and set(by["#0000ff"]) == {"Right"}


def test_pbr_metal_preset_with_override(P):
    uid = fill(P)
    out = P.call("fill.set", uid=uid, material="pbr:gold", channels={"Roughness": 0.15})
    assert out["channels"]["BaseColor"] == {"color": "#ffe39d"}
    assert out["channels"]["SpecularRoughness"] == {"value": 0.15}
    assert out["channels"]["BaseMetalness"] == {"value": 1.0}
    with pytest.raises(P.OpError, match="pbr:iron"):
        P.call("fill.set", uid=uid, material="pbr:unobtainium")


def test_recipe_library_save_list_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("PAINTER_MCP_RECIPES", str(tmp_path))
    from substance_painter_mcp import tools_pro

    calls = []

    def fake_raw(op, params, timeout=None):
        calls.append((op, params))
        return {"recipe": [{"kind": "fill", "name": "Gold"}], "warnings": []}, ""

    monkeypatch.setattr(tools_pro, "_call_raw", fake_raw)
    monkeypatch.setattr(tools_pro, "_call", lambda op, params, timeout=None: json.dumps({"op": op, **params}))
    saved = json.loads(tools_pro.painter_stack_recipe("save", uids_json=[5], name="Gold/trim"))
    assert saved["layers"] == ["Gold"] and calls[0] == ("stack.capture", {"uids": [5]})
    listed = json.loads(tools_pro.painter_stack_recipe("list"))
    assert [r["name"] for r in listed["recipes"]] == ["Gold_trim"]
    applied = json.loads(tools_pro.painter_stack_recipe("apply", recipe_json="Gold_trim", texture_sets_json="*"))
    assert applied["op"] == "stack.apply" and applied["recipe"]["recipe"][0]["name"] == "Gold"
    assert "no saved recipe" in tools_pro.painter_stack_recipe("apply", recipe_json="nope")
    assert json.loads(tools_pro.painter_stack_recipe("delete", name="Gold_trim"))["deleted"]


def test_recipe_tool_compact_capture_is_unindented(monkeypatch):
    from substance_painter_mcp import tools_pro

    calls = []

    def fake_raw(op, params, timeout=None):
        calls.append((op, params))
        return {"recipe": [{"kind": "fill", "name": "Gold"}], "warnings": [], "detail": "compact"}, ""

    monkeypatch.setattr(tools_pro, "_call_raw", fake_raw)
    text = tools_pro.painter_stack_recipe("capture", uids_json=[5], detail="compact")
    assert calls == [("stack.capture", {"uids": [5], "detail": "compact"})]
    assert "\n" not in text and json.loads(text)["detail"] == "compact"


def test_move_keeps_references_to_anchors_inside_the_moved_layer(P):
    a, b = fill(P, "Wear"), fill(P, "Dirt")
    P.call("effects.insert", uid=a, kind="anchor", name="WearMask")
    P.call("fill.set", uid=b, channels={"Height": {"anchor": "WearMask"}})
    with pytest.raises(P.OpError, match="Not moved: layers that read anchor"):
        P.call("layers.edit", uid=a, move={"above": b})          # Dirt would read from above
    assert P.names() == ["Dirt", "Wear"] and a in F.STATE["nodes"]
    fill(P, "Top")
    new = P.call("layers.edit", uid=a, move={"below": b})["edited"][0]["new_uid"]
    assert P.names() == ["Top", "Dirt", "Wear"]
    h = P.call("layers.inspect", uid=b)["fill"]["channels"]["Height"]
    anchor_uid = P.call("layers.inspect", uid=new, deep=True)["mask_effects"][0]["uid"]
    assert h == {"anchor": "WearMask", "anchor_uid": anchor_uid}


def test_capture_reports_a_dangling_anchor_reference(P):
    a, b = fill(P, "Wear"), fill(P, "Dirt")
    anchor = P.call("effects.insert", uid=a, kind="anchor", name="WearMask")["inserted"][0]["uid"]
    P.call("fill.set", uid=b, channels={"BaseColor": "#202020", "Height": {"anchor": "WearMask"}})
    F.STATE["nodes"].pop(anchor)
    P.node(a).mask.clear()
    cap = P.call("stack.capture", uids=[b])
    assert cap["recipe"][0]["channels"] == {"BaseColor": "#202020"}
    assert "deleted anchor" in cap["warnings"][0]


def test_reload_plugin_works_on_first_upgrade_and_again(P):
    import sys

    import substance_painter_mcp_bridge as pkg
    from substance_painter_mcp_bridge import registry

    for name in ("substance_painter_mcp_bridge.stackops", "substance_painter_mcp_bridge.projectops"):
        sys.modules.pop(name, None)                 # an older plugin without these modules
        if hasattr(pkg, name.rsplit(".", 1)[1]):
            delattr(pkg, name.rsplit(".", 1)[1])
    pkg.reload_plugin()
    pkg.reload_plugin()
    reg = sys.modules["substance_painter_mcp_bridge.registry"]
    assert {"fill.set", "display.set", "layers.tree"} <= set(reg.op_names())
    assert reg._KNOWN.get("fill.set") is not None
    del registry


def test_material_by_name_skips_smart_materials_of_the_same_name(P):
    uid = fill(P)
    out = P.call("fill.set", uid=uid, material="copper")
    assert out["material"]["resource"] == "resource://starter_assets/Copper"
    with pytest.raises(P.OpError, match="No substance material matching 'Bronze'"):
        P.call("fill.set", uid=uid, material="Bronze")


def test_material_error_points_to_smart_material_and_similar_names(P):
    F.STATE["shelf"][:] = [r for r in F.STATE["shelf"] if r.rid.name != "Copper" or r.rid.context == "user"]
    import substance_painter.resource as rs

    F.STATE["shelf"].append(rs.Resource(rs.ResourceID("starter_assets", "Copper Worn"), rs.Usage.BASE_MATERIAL))
    uid = fill(P)
    with pytest.raises(P.OpError, match="smart material: apply it with painter_insert_smart_material.*Copper Worn"):
        P.call("fill.set", uid=uid, material="Copper")


def _tools_through_fake_painter(P, monkeypatch):
    """Route the MCP tools' bridge calls straight into the plugin's ops on the fake Painter."""
    from substance_painter_mcp import server

    class Bridge:
        @staticmethod
        def call(op, params, timeout=None):
            try:
                return P.call(op, **params)
            except P.OpError as exc:
                return {"error": str(exc)}

    monkeypatch.setattr(server, "_bridge", Bridge())
    return server


@pytest.mark.parametrize("word", ["keep", "all", " Keep ", '"keep"', '"all"', "*"])
def test_set_fill_accepts_the_documented_active_channel_words(P, monkeypatch, word):
    # "keep" and "all" were passed to json.loads first: "active_channels is not valid JSON".
    _tools_through_fake_painter(P, monkeypatch)
    from substance_painter_mcp import tools_pro

    uid = fill(P)
    P.call("fill.set", uid=uid, channels={"BaseColor": "#00ff00", "Roughness": 0.4})
    out = json.loads(tools_pro.painter_set_fill(uid, channels_json={"Roughness": 0.7},
                                                active_channels_json=word))
    assert "error" not in out, out
    assert out["channels"]["SpecularRoughness"] == {"value": 0.7}
    # not narrowed to the given channel (the default), kept or widened as asked
    assert {"BaseColor", "SpecularRoughness"} <= set(out["active_channels"])
    if "keep" in word.lower():
        assert out["active_channels"] == ["BaseColor", "SpecularRoughness"]
    else:
        assert len(out["active_channels"]) > 2


def test_bare_word_json_arguments_of_other_tools(P, monkeypatch):
    server = _tools_through_fake_painter(P, monkeypatch)
    from substance_painter_mcp import tools_channels, tools_pro

    uid = fill(P)
    out = json.loads(tools_pro.painter_set_fill(uid, projection_json="Triplanar"))
    assert out["projection"]["mode"] == "Triplanar", out
    out = json.loads(server.painter_set_layer(uid, active_channels_json='"all"'))
    assert "error" not in out and len(out.get("changed", out)) > 0, out
    assert "not valid JSON" in tools_pro.painter_set_fill(uid, active_channels_json="[BaseColor")
    out = json.loads(tools_pro.painter_add_effect("generator", uid=uid, stack="content",
                                                  resource="Metal Edge Wear", active_channels_json="all"))
    assert "error" not in out, out
    assert tools_channels._list('"all"', "channels_json") == "all"
    assert tools_channels._list('"Roughness"', "channels_json") == ["Roughness"]

    seen = {}

    class Surface:
        def view(self, view, mode, fit, hide, **kw):
            seen["fit"] = fit
            return {"image": None}

    monkeypatch.setattr(server, "_surface", lambda: Surface())
    out = server.painter_surface_view(fit_json="Canopy")
    assert "error" not in out[0] and seen["fit"] == "Canopy", out
    server.painter_surface_view(fit_json='["Canopy", "Wing"]')
    assert seen["fit"] == ["Canopy", "Wing"]


def test_every_import_gets_a_fresh_name(P, tmp_path):
    # Without a name the import kept the file's name ("m_bolt_bg"), so importing the file a
    # second time clashed with the first and left its layers on a spinner (P10).
    png = tmp_path / "m_bolt_bg.png"
    png.write_bytes(b"png")
    names = [P.call("resource.import", file_path=str(png))["name"] for _ in range(3)]
    assert all(re.fullmatch(r"m_bolt_bg_\d{13,}", n) for n in names), names
    assert len(set(names)) == 3
    named = P.call("resource.import", file_path=str(png), name="m_marks_v2")["name"]
    assert re.fullmatch(r"m_marks_v2_\d{13,}", named) and named not in names
    assert P.call("resource.import", file_path=str(png), name="exact", keep_name=True)["name"] == "exact"
    assert P.call("resource.import", file_path=str(png), keep_name=True)["name"] == "m_bolt_bg"
    # a fill source given as a file path is imported the same way
    uid = fill(P)
    P.call("fill.set", uid=uid, channels={"BaseColor": {"file": str(png)}})
    P.call("fill.set", uid=uid, channels={"BaseColor": {"file": str(png)}})
    fills = [r.identifier().name for r in F.STATE["project_resources"]][-2:]
    assert len(set(fills)) == 2 and all(n.startswith("m_bolt_bg_") for n in fills), fills


def test_texture_set_names_are_read_as_properties_without_the_deprecated_call(P, monkeypatch):
    # Painter 11+ made TextureSet.name a property; the string it returns can still be called
    # for old scripts, and each call puts "This method is deprecated, use the property with
    # the same name instead." in Painter's status bar. The bridge called it everywhere.
    deprecated = []

    class Name(str):
        def __call__(self):
            deprecated.append(str.__str__(self))
            return self

    cls = type(F.STATE["sets"][0])
    monkeypatch.setattr(cls, "name", property(lambda self: Name(self._name)))
    tile = type(F.STATE["sets"][1].tiles[0])
    monkeypatch.setattr(tile, "name", property(lambda self: Name(f"tile{self.u}")))
    import types

    import substance_painter.project as project

    box = types.SimpleNamespace(center=[0, 0, 0], radius=1.0, dimensions=[1, 1, 1])
    monkeypatch.setattr(project, "get_scene_bounding_box", lambda: box, raising=False)
    uid = fill(P, "Paint here")
    P.call("selection.set", uids=[uid])
    reads = {
        "textureset.list": {}, "layers.tree": {}, "layers.find": {"name": "Paint"},
        "selection.get": {}, "channels.usage": {},
    }
    for op, params in reads.items():
        P.call(op, **params)
    assert set(P.call("surface.scene")["meshes"]) == {"Body", "Wings"}
    tiles = P.call("textureset.uv_tiles", texture_set="Wings")["uv_tiles"]
    assert [t["name"] for t in tiles] == ["tile0", "tile1"]
    from substance_painter_mcp_bridge import native, ops, surfacelayers

    assert native._active_texture_set_name() == "Body"
    assert surfacelayers._udim_key("Wings.1002") == ("Wings", 1, 0, 1002)
    assert surfacelayers._legacy_tile_set("Body.1002") is None
    assert deprecated == [], f"deprecated TextureSet.name() called for {sorted(set(deprecated))}"
    assert type(ops._tsname(F.STATE["sets"][0])) is str
    # older Painter: name is only a method, and it is still called
    monkeypatch.undo()
    assert ops._tsname(F.STATE["sets"][1]) == "Wings"


def test_surface_paint_names_its_mask_effect_after_the_mask(P, tmp_path, monkeypatch):
    """The mask effect of every painter_surface_paint layer was called "lines (bitmap)",
    also for text and decals. It is now named after what it holds, and a layer is still found
    by name (server restarted, no uid) whether it was made before or after the change."""
    from substance_painter_mcp.surface.compose import effect_name
    from substance_painter_mcp_bridge import panels

    monkeypatch.setattr(panels, "_apply_fill", lambda node, spec: [])   # channels: not under test

    png = tmp_path / "m.png"
    png.write_bytes(b"\x89PNG")
    name = effect_name({"text": {"text": "AREA-51 ARMORY", "center": [0, 0, 0], "right": [1, 0, 0],
                                 "up": [0, 1, 0], "height": 1}})
    assert name == "text 'AREA-51 ARMORY' (bitmap)"
    layer = {"name": "Markings", "masks": {"Body": str(png)}, "fill": {"basecolor": "#ffffff"}, "effect_name": name}
    first = P.call("surface.apply", layers=[layer])["layers"][0]["texture_sets"]["Body"]
    effects = P.node(first).mask_effects()
    assert [e.get_name() for e in effects] == [name]
    # a re-send without the uid finds the same layer, and the effect follows the new mask
    new = effect_name({"union": [{"text": {"text": "SAFE"}}, {"text": {"text": "SEMI"}}]})
    again = P.call("surface.apply", layers=[dict(layer, effect_name=new)])["layers"][0]["texture_sets"]["Body"]
    assert again == first and [e.get_name() for e in P.node(first).mask_effects()] == [new]
    # a layer painted before the change ("lines (bitmap)") is still recognised as ours
    P.node(first).mask_effects()[0].set_name("lines (bitmap)")
    assert P.call("surface.apply", layers=[layer])["layers"][0]["texture_sets"]["Body"] == first
    # painter_surface_build's layers are not taken over
    P.node(first).mask_effects()[0].set_name("shape (bitmap)")
    assert P.call("surface.apply", layers=[layer])["layers"][0]["texture_sets"]["Body"] != first


def test_surface_paint_never_relinks_to_a_build_layer_of_the_same_name(P, tmp_path, monkeypatch):
    """painter_surface_build named its leftover bitmap effect like painter_surface_paint's
    ("text 'X' (bitmap)"), so a paint re-send (no uid) with a build layer's name relinked to the
    build layer inside "Claude stack" and overwrote its bitmap, and surface.find counted it."""
    from substance_painter_mcp_bridge import panels, surfacelayers

    from substance_painter_mcp.surface import native

    monkeypatch.setattr(panels, "_apply_fill", lambda node, spec: [])   # channels: not under test
    png = tmp_path / "m.png"
    png.write_bytes(b"\x89PNG")
    text = {"text": {"text": "X", "center": [0, 0, 0], "right": [1, 0, 0], "up": [0, 1, 0], "height": 1}}
    plan, residual = native.plan_layer({"name": "Markings", "mask": text}, native.SceneFrame([0, 0, 0], 1.0),
                                       {"Body": ["Body"]})
    assert residual == text
    bitmap = plan["effects"][0]
    assert bitmap["kind"] == "bitmap" and bitmap["name"] == "text 'X' (build bitmap)"
    assert not surfacelayers._our_effect(bitmap["name"])
    assert surfacelayers._our_effect("text 'X' (bitmap)") and not surfacelayers._our_effect("shape (bitmap)")
    bitmap["png"] = {"Body": str(png)}
    plan["texture_sets"] = ["Body"]
    built = P.call("surface.build_native", layers=[plan])["layers"][0]["layers"]["Body"]
    assert [e.get_name() for e in P.node(built).mask_effects()] == ["text 'X' (build bitmap)"]
    # a nameless build effect (no name sent) is a build effect too
    assert not surfacelayers._our_effect("shape (build bitmap)")
    # surface.find does not count the build layer, and a paint re-send makes its own layer
    found = P.call("surface.find", layers=[{"name": "Markings"}])["layers"][0]
    assert found["found"] == {}
    found = P.call("surface.find", layers=[{"name": "Markings", "texture_sets": ["Body"]}])["layers"][0]
    assert found["found"] == {} and found["missing"] == ["Body"]
    layer = {"name": "Markings", "masks": {"Body": str(png)}, "fill": {"basecolor": "#ffffff"},
             "effect_name": "text 'X' (bitmap)"}
    r = P.call("surface.apply", layers=[layer])["layers"][0]
    assert r["texture_sets"]["Body"] != built and "recreated" not in r
    assert [e.get_name() for e in P.node(built).mask_effects()] == ["text 'X' (build bitmap)"]
