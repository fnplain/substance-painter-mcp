"""Layer-stack diff, bake preflight, project audit (pure helpers) and the UV report."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
BRIDGE = Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"
spec = importlib.util.spec_from_file_location("_bridge_review", BRIDGE / "review.py")
RV = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RV)


def _tree():
    return {"Body": [
        {"uid": 1, "name": "Weathering", "type": "GroupLayer", "visible": True, "opacity": 1.0, "sub_layers": [
            {"uid": 2, "name": "Rust", "type": "FillLayer", "visible": True, "opacity": 1.0, "has_mask": True,
             "mask_effects": [{"uid": 3, "name": "Dirt", "type": "GeneratorEffect", "visible": True}]},
            {"uid": 4, "name": "Fill layer 2", "type": "FillLayer", "visible": False, "opacity": 1.0}]},
        {"uid": 5, "name": "Empty", "type": "GroupLayer", "visible": True, "opacity": 0, "sub_layers": []}]}


def test_diff_reports_added_removed_changed_and_moves():
    before = RV.flatten(_tree())
    t = _tree()
    t["Body"][0]["sub_layers"][0]["opacity"] = 0.5
    t["Body"][0]["sub_layers"][0]["mask_effects"].append({"uid": 9, "name": "Blur", "type": "FilterEffect"})
    del t["Body"][1]
    t["Body"][0]["sub_layers"].reverse()
    d = RV.diff(before, RV.flatten(t))
    assert [a["uid"] for a in d["added"]] == [9] and d["added"][0]["path"] == "Body/Weathering/Rust/Blur"
    assert [r["uid"] for r in d["removed"]] == [5]
    ch = {c["uid"]: c["changes"] for c in d["changed"]}
    assert ch[2] == {"opacity": [1.0, 0.5], "index": [0, 1]} and ch[4] == {"index": [1, 0]}
    assert d["summary"] == "1 added, 1 removed, 2 changed"
    assert RV.diff(before, before)["summary"] == "0 added, 0 removed, 0 changed"


def _common(**kw):
    base = {"HipolyMesh": "", "LowAsHigh": False, "CageMesh": "", "MaxHeight": 0.01, "MaxDepth": 0.01,
            "OutputSize": [11, 11]}
    base.update(kw)
    return [{"key": k, "name": k, "value": v} for k, v in base.items()]


def test_preflight_catches_silent_bake_failures():
    have = {"C:/m/high.fbx"}
    ok = RV.preflight("Body", _common(HipolyMesh="file:///C:/m/high.fbx"), ["Normal", "AO"], ["position"], have.__contains__)
    assert ok["ok"] and not ok["warnings"] and ok["already_baked"] == ["position"]
    plain = RV.preflight("Body", _common(HipolyMesh="C:/m/high.fbx"), ["Normal"], [], have.__contains__)
    assert not plain["ok"] and "not a file:/// URL" in plain["problems"][0]
    gone = RV.preflight("Body", _common(HipolyMesh="file:///C:/m/other%20high.fbx"), ["Normal"], [], have.__contains__)
    assert gone["problems"] == ["high-poly file not found: C:/m/other high.fbx"]
    none = RV.preflight("Body", _common(), [], [], have.__contains__)
    assert "no baker is enabled" in none["problems"][0]
    low = RV.preflight("Body", _common(), ["Normal", "Position"], [], have.__contains__)
    assert low["ok"] and "Normal" in low["warnings"][0] and "Position" not in low["warnings"][0]
    assert RV.preflight("Body", _common(LowAsHigh=True), ["AO"], [], have.__contains__)["warnings"] == []
    zero = RV.preflight("Body", _common(HipolyMesh="file:///C:/m/high.fbx", MaxDepth=0), ["AO"], [], have.__contains__)
    assert "MaxDepth is 0" in zero["warnings"][0]


def test_audit_counts_and_names_leftover_masks():
    res = ["resource://project0/claude_Lines_Body_1", "resource://project0/claude_Lines_Body_2",
           "resource://project0/logo"]
    a = RV.audit(_tree(), res, ["resource://project0/claude_Lines_Body_2"])
    assert a["layers"] == 4
    assert a["default_named_layers"] == {"count": 1, "examples": [
        {"uid": 4, "texture_set": "Body", "path": "Weathering > Fill layer 2"}]}
    empty = [{"uid": 5, "texture_set": "Body", "path": "Empty"}]
    assert a["hidden_layers"]["count"] == 1 and a["zero_opacity_layers"]["examples"] == empty
    assert a["empty_groups"]["examples"] == empty
    assert a["unused_project_resources"]["count"] == 2 and a["unused_mask_images_from_this_tool"] == 1
    assert "File > Clean" in a["cleanup"]


def test_audit_paths_survive_names_with_slashes():
    """Seen on Painter 12.2: paths joined with "/" made the layer "metal/rubber (stock and grip)"
    read like a layer "rubber (stock and grip)" in a group "metal". The structure decides
    parents, empty groups and duplicates; each example names its uid and a " > " path, as
    painter_find_layers does."""
    tree = {"Body": [
        {"uid": 1, "name": "metal", "type": "GroupLayer", "sub_layers": [
            {"uid": 2, "name": "rubber (stock and grip)", "type": "FillLayer", "visible": False}]},
        {"uid": 3, "name": "metal/rubber (stock and grip)", "type": "FillLayer", "visible": False},
        {"uid": 4, "name": "decals", "type": "GroupLayer", "sub_layers": [
            {"uid": 5, "name": "a/b", "type": "PaintLayer"}]},
        {"uid": 6, "name": "x", "type": "FillLayer"}, {"uid": 7, "name": "x", "type": "FillLayer"}]}
    a = RV.audit(tree, [], [])
    assert a["hidden_layers"]["examples"] == [
        {"uid": 2, "texture_set": "Body", "path": "metal > rubber (stock and grip)"},
        {"uid": 3, "texture_set": "Body", "path": "metal/rubber (stock and grip)"}]
    assert a["empty_groups"] == {"count": 0}                 # "decals" holds "a/b"
    assert a["duplicate_names_in_same_group"]["examples"] == [
        {"texture_set": "Body", "group": None, "name": "x", "uids": [6, 7]}]
    # snapshots and workflow lookups keep their "Body/Group/Layer" keys
    assert RV.flatten(tree)[3]["path"] == "Body/metal/rubber (stock and grip)"


def test_uv_report_flags_real_problems(tmp_path):
    pytest.importorskip("scipy")
    from substance_painter_mcp.surface.atlas import build_all
    from substance_painter_mcp.surface.mesh import load_obj
    from substance_painter_mcp.surface.verify import uv_report

    from test_surface_general import quads_obj

    def rep(text):
        p = tmp_path / "m.obj"
        p.write_text(text)
        m = load_obj(str(p))
        return uv_report(m, build_all(m, 128))["M"]

    good = rep(quads_obj())
    assert good["degenerate_uv_faces"] == 0 and good["overlap_share"] < 0.002 and good["density_spread"] < 1.5
    assert any("UV square is used" in n for n in good["notes"])        # two small islands: 32 %
    stacked = rep(quads_obj(stacked=True))
    assert stacked["overlap_share"] > 0.8 and any("stacked" in n for n in stacked["notes"])
    bad = quads_obj().replace("f 2/5/1 5/6/1 6/7/1", "f 2/5/1 5/5/1 6/5/1")
    assert rep(bad)["degenerate_uv_faces"] == 1
