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
