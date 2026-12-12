"""Wear presets: plan building (pure) and the wear.add op against the fake Painter."""
from __future__ import annotations

import sys
from pathlib import Path

import fake_painter as F
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from substance_painter_mcp import wear  # noqa: E402

# parameter names / labels as Painter 12.2 reports them (probe 2026-12-11)
REAL = {
    "mg_metal_edge_wear/mg_metal_edge_wear": {
        "$randomseed": (0, "Seed"), "Wear_Level": (0.75, "Wear Level"), "Wear_Contrast": (0.5, "Wear Contrast"),
        "Grunge_Amount": (0.3, "Grunge Amount"), "grunge_scale": (4.0, "Grunge Scale"),
        "Edges_Smoothness": (1.0, "Edges Smoothness"), "Curvature_Weight": (1.0, "Curvature Weight"),
        "Ambient_Occlusion_Masking": (0.5, "Ambient Occlusion Masking"), "Use_Triplanar": (0, "Use Triplanar")},
    "mg_fiber_glass_edge_wear/mg_fiber_glass_edge_wear": {
        "$randomseed": (0, "Seed"), "Wear_Level": (0.75, "Wear Level"), "Wear_Contrast": (0.5, "Wear Contrast"),
        "Grunge_Amount": (0.3, "Grunge Amount"), "Edges_Smoothness": (1.0, "Edges Smoothness")},
    "mg_dirt/mg_dirt": {
        "$randomseed": (0, "Seed"), "dirt_level": (0.75, "Dirt Level"), "dirt_contrast": (0.5, "Dirt Contrast"),
        "grunge_amount": (0.3, "Grunge Amount"), "Grunge_Scale": (4.0, "Grunge Scale"),
        "edges_masking": (0.5, "Edges Masking")},
    "mg_dripping_rust/mg_dripping_rust": {
        "$randomseed": (0, "Seed"), "Rust_Spreading": (0.5, "Rust Spreading"),
        "Rust_Contrast": (0.5, "Rust Contrast"), "Drips_Intensity": (0.1, "Drips Intensity")},
    "mg_ambient_occlusion/mg_ambient_occlusion": {
        "global_invert": (0, "Global Invert"), "global_balance": (0.5, "Global Balance"),
        "global_contrast": (0.0, "Global Contrast"), "global_blur": (0.0, "Global Blur")},
    "mg_world_space_normals/mg_world_space_normals": {
        k: (0.0, k) for k in ("ws_balance", "ws_contrast", "ws_direction_rightleft_opacity",
                              "ws_direction_topbottom_opacity", "ws_direction_frontback_opacity")} | {
        k: (0, k) for k in ("ws_direction_rightleft_invert", "ws_direction_topbottom_invert",
                            "ws_direction_frontback_invert")},
    "mg_position/mg_position": {
        k: (0.0, k) for k in ("position_direction_topbottom_opacity", "position_direction_rightleft_opacity",
                              "position_direction_frontback_opacity", "position_balance", "position_contrast")} | {
        "position_invert": (0, "Invert")},
    "Edges Scratched": {"level": (0.5, "Level"), "contrast": (0.5, "Contrast")},
}


@pytest.fixture()
def P():
    F.install()
    from substance_painter_mcp_bridge import registry

    rs = sys.modules["substance_painter.resource"]
    F.STATE["substance_params"].update(REAL)
    for name in REAL:
        usage = rs.Usage.SMART_MASK if " " in name else rs.Usage.GENERATOR
        F.STATE["shelf"].append(rs.Resource(rs.ResourceID("starter_assets", name), usage))

    class Api:
        OpError = registry.OpError

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def node(uid):
            return F.STATE["nodes"][uid]

    return Api


def run(P, kind, **o):
    return P.call("wear.add", **wear.plan(kind, o))


def params_of(P, uid):
    return {k: p.value() for k, p in P.node(uid).get_source().get_properties().items()}


# --------------------------------------------------------------------------- plans (pure)


def test_every_preset_plans_and_names_real_parameters():
    for kind in wear.PRESETS:
        p = wear.plan(kind)
        assert p["mask"] and p["mask"][0]["blend"] == "Normal"
        assert all(e["blend"] == "Multiply" for e in p["mask"][1:])
        for e in p["mask"]:
            for knob in e.get("knobs", {}).values():
                res = e["resource"] + "/" + e["resource"]
                assert set(knob["names"]) & set(REAL[res]), (kind, knob)


def test_plan_rejects_bad_input():
    with pytest.raises(ValueError, match="Presets"):
        wear.plan("mud_splash")
    with pytest.raises(ValueError, match="amount is 0..1"):
        wear.plan("dirt", {"amount": 5})
    with pytest.raises(ValueError, match="facing"):
        wear.plan("dust", {"facing": "sideways"})


def test_material_overrides():
    assert wear.plan("edge_wear", {"material": "pbr:copper"})["fill"]["material"] == "pbr:copper"
    f = wear.plan("edge_wear", {"color": "#c0c0c0"})["fill"]
    assert "material" not in f and f["channels"]["BaseColor"] == "#c0c0c0"
    assert wear.plan("dirt", {"material": "Mud"})["fill"] == {"material": "Mud"}
    assert wear.plan("dirt", {"fill": {"channels": {"Roughness": 1}}})["fill"] == {"channels": {"Roughness": 1}}


def test_facing_direction_and_amount():
    up = wear.facing_effect("up", 0.5)["parameters"]
    assert up["ws_direction_topbottom_opacity"] == 1 and up["ws_direction_topbottom_invert"] == 0
    down = wear.facing_effect("down", 0.5)["parameters"]
    assert down["ws_direction_topbottom_invert"] == 1
    # more amount -> lower balance threshold region reaches further round the side
    # balance is the cut along (n.up + 1) / 2: more amount, lower cut, more faces covered
    assert wear.facing_effect("up", 0.9)["parameters"]["ws_balance"] < up["ws_balance"]


def test_inverted_cavity_amount_runs_the_right_way():
    k = wear.plan("grime", {"amount": 0.8})["mask"][0]["knobs"]["amount"]
    assert k["value"] == pytest.approx(0.2)


def test_height_cut_in_position_map_units():
    # flat model: y from -1 to 1 inside a bounding sphere of radius 10 centred at 0
    scene = {"center": [0, 0, 0], "radius": 10.0, "minimum": [-10, -1, -3], "maximum": [10, 1, 3]}
    bottom = wear.height_effect({"from": "bottom", "amount": 0.25}, scene)["parameters"]
    top = wear.height_effect({"from": "top", "amount": 0.25}, scene)["parameters"]
    g = wear.POSITION_BALANCE_GAIN
    assert bottom["position_balance"] == pytest.approx(0.5 + (-0.5 / 20) / g)
    assert top["position_balance"] == pytest.approx(0.5 + (0.5 / 20) / g)
    assert bottom["position_invert"] == 1 and top["position_invert"] == 0


# --------------------------------------------------------------------------- the op


def test_edge_wear_on_one_part_sets_real_sliders(P):
    out = run(P, "edge_wear", parts=["hull"], amount=0.3, sharpness=0.8, breakup=0.6, scale=8, seed=7)
    assert [L["texture_set"] for L in out["layers"]] == ["Body"]  # Wings has no hull
    assert out["texture_sets_without_parts"] == ["Wings"]
    L = out["layers"][0]
    assert L["geometry_mask"] == {"meshes": ["Hull"]}
    eff = L["mask_effects"][0]
    v = params_of(P, eff["uid"])
    assert v["Wear_Level"] == 0.3 and v["Wear_Contrast"] == 0.8 and v["Grunge_Amount"] == 0.6
    assert v["grunge_scale"] == 8.0 and v["$randomseed"] == 7
    assert eff["knobs"]["amount"]["param"] == "Wear_Level"
    assert "unresolved" not in L
    assert any(p["param"] == "Edges_Smoothness" for p in eff["parameters"])
    layer = P.node(L["uid"])
    assert layer.get_name() == "Edge wear" and layer.get_parent().get_name() == "Wear"
    assert out["single_undo_step"]


def test_resend_replaces_instead_of_stacking(P):
    run(P, "dirt", amount=0.4)
    out = run(P, "dirt", amount=0.8)
    first = out["layers"][0]["replaced"]
    assert [(r["name"], r["type"]) for r in first] == [("Dirt", "FillLayer")] and first[0]["nodes"] > 1
    group = P.node(out["layers"][0]["uid"]).get_parent()
    assert [n.get_name() for n in group.sub_layers()] == ["Dirt"]
    assert params_of(P, out["layers"][0]["mask_effects"][0]["uid"])["dirt_level"] == 0.8


def test_dust_is_facing_times_breakup_and_exclude_parts(P):
    out = run(P, "dust", exclude_parts=["canopy"], breakup=0.7)
    body = out["layers"][0]
    assert body["geometry_mask"] == {"exclude_meshes": ["Canopy"]}
    kinds = [e["resource"] for e in body["mask_effects"]]
    assert kinds == ["mg_world_space_normals", "mg_dirt"]
    blend = [P.node(e["uid"]).get_blending_mode() for e in body["mask_effects"]]
    assert [str(b).split(".")[-1] for b in blend] == ["Normal", "Multiply"]
    assert params_of(P, body["mask_effects"][1]["uid"])["grunge_amount"] == 0.7


def test_grime_inverts_occlusion_and_rust_height(P):
    out = run(P, "grime", amount=0.6)
    v = params_of(P, out["layers"][0]["mask_effects"][0]["uid"])
    assert v["global_invert"] == 1 and v["global_balance"] == pytest.approx(0.4)
    out = run(P, "rust", drips=0.7, height={"from": "bottom", "amount": 0.25})
    effs = out["layers"][0]["mask_effects"]
    assert params_of(P, effs[0]["uid"])["Drips_Intensity"] == 0.7
    pos = params_of(P, effs[1]["uid"])
    assert pos["position_invert"] == 1 and pos["position_balance"] == pytest.approx(0.5 + (0.25 - 0.5) / wear.POSITION_BALANCE_GAIN)


def test_knob_a_preset_has_no_slider_for_is_refused():
    with pytest.raises(ValueError, match="width does not apply to rust .*drips"):
        wear.plan("rust", {"width": 3.0})  # dripping rust has no edge width


def test_knob_painter_lacks_is_reported_not_dropped(P):
    p = wear.plan("rust")
    p["mask"][0]["knobs"]["drips"]["names"] = ["Drip_Count_2099"]  # a renamed slider
    out = P.call("wear.add", **p)
    assert out["layers"][0]["unresolved"] == ["mg_dripping_rust.drips"]


def test_smart_mask_knobs_and_pbr_fill(P):
    out = run(P, "custom", smart_mask="Edges Scratched", amount=0.7, material="pbr:aluminium")
    eff = out["layers"][0]["mask_effects"][0]
    assert eff["kind"] == "smart_mask" and len(eff["uids"]) == 2
    assert eff["knobs"]["amount"]["param"] == "level"
    layer = P.node(out["layers"][0]["uid"])
    names = sorted(str(c).split(".")[-1] for c in layer.active_channels)
    assert names == ["BaseColor", "BaseMetalness", "SpecularRoughness"]


def test_unknown_part_everywhere_is_an_error(P):
    with pytest.raises(P.OpError, match="No texture set has a part"):
        run(P, "dirt", parts=["propeller"])


def test_wear_add_refuses_unknown_params(P):
    with pytest.raises(P.OpError):
        P.call("wear.add", name="x", mask=[{"kind": "generator", "resource": "mg_dirt"}], partz=["Hull"])
