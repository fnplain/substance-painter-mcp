"""Export ops (exportops) and project settings against the fake Painter: exporting every
texture set with profiles, Painter presets and inline maps; saving presets as .spexp with
calibration; mesh export with glTF / GLB packing; project create and mesh reload settings."""
from __future__ import annotations

import json
import os
from pathlib import Path

import fake_export as FE
import fake_painter as F
import pytest


@pytest.fixture()
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("PAINTER_MCP_DATA", str(tmp_path / "data"))
    F.install()
    S = FE.install()
    S["default_export"] = str(tmp_path / "default_export")
    from substance_painter_mcp_bridge import registry

    class Api:
        state = S
        OpError = registry.OpError
        tmp = tmp_path

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

    return Api


# ---------------------------------------------------------------------------------------------
# texture export
# ---------------------------------------------------------------------------------------------
def test_export_every_texture_set_with_a_profile(P):
    out = P.call("export.run", preset="metal_rough", out_dir=str(P.tmp / "out"))
    assert out["preset"] == {"kind": "profile", "name": "pbr_metal_rough"}
    assert sorted(out["texture_sets"]) == ["Body", "Wings"]
    names = sorted(os.path.basename(p) for files in out["files"].values() for p in files)
    # Wings has UDIM tiles 1001 and 1002; no set has emissive or opacity channels
    assert "Body_BaseColor.png" in names and "Wings_BaseColor.1002.png" in names
    assert not any("Emissive" in n or "Opacity" in n for n in names)
    assert out["missing_files"] == [] and out["empty_files"] == [] and out["written"] == len(names)
    assert any("emissive" in o for o in out["omitted_channels"]["Body"])
    cfg = P.state["exports"][-1]
    assert cfg["exportParameters"][0]["parameters"]["paddingAlgorithm"] == "infinite"


def test_export_options_reach_painter(P):
    P.call("export.run", preset="pbr_spec_gloss", texture_sets=["Wings"], uv_tiles=[1002], size=512,
           format="tga", padding="none", dilation=8, out_dir=str(P.tmp / "o"))
    cfg = P.state["exports"][-1]
    assert [e["rootPath"] for e in cfg["exportList"]] == ["Wings"]
    assert cfg["exportList"][0]["filter"] == {"uvTiles": [[1, 0]]}
    glob = cfg["exportParameters"][0]["parameters"]
    assert glob == {"fileFormat": "tga", "dithering": False, "sizeLog2": 9, "paddingAlgorithm": "passthrough",
                    "dilationDistance": 8}
    with pytest.raises(P.OpError, match="power of two"):
        P.call("export.run", preset="unreal", size=1000)
    with pytest.raises(P.OpError, match="exr cannot be written at 8"):
        P.call("export.run", preset="unreal", format="exr", bit_depth=8)
    with pytest.raises(P.OpError, match="Unknown parameter"):
        P.call("export.run", preset="unreal", fromat="png")


def test_dry_run_lists_files_without_writing(P):
    out = P.call("export.run", preset="gltf", dry_run=True)
    assert out["dry_run"] and not P.state["exports"]
    files = [p for v in out["files"].values() for p in v]
    assert files and all(p.startswith(P.state["default_export"]) for p in files)
    assert not any(os.path.exists(p) for p in files)
    assert out["config"]["exportList"][0]["rootPath"] == "Body"


def test_painter_presets_by_name_and_url(P):
    out = P.call("export.run", preset="pbr metallic roughness", out_dir=str(P.tmp / "p"))
    assert out["preset"]["url"] == "resource://starter_assets/PBR Metallic Roughness"
    names = sorted(os.path.basename(p) for p in out["files"]["Body"])
    # Painter's own preset skips the emissive map the texture set cannot fill
    assert names == ["fakemesh_Body_BaseColor.png", "fakemesh_Body_Roughness.png"]
    out = P.call("export.run", preset="export-preset-generator://doc-channels", only_maps=["$textureSet_height"],
                 out_dir=str(P.tmp / "q"))
    assert [os.path.basename(p) for p in out["files"]["Body"]] == ["Body_height.png"]
    with pytest.raises(P.OpError, match="No export preset or profile called 'cryengine'"):
        P.call("export.run", preset="cryengine")


def test_inline_maps_and_their_errors(P):
    out = P.call("export.run", out_dir=str(P.tmp / "c"), maps=[
        {"file": "$textureSet_Mask", "channels": {"R": "metallic", "G": "roughness", "B": "white"}},
        {"file": "$textureSet_E", "channels": {"RGB": "emissive"}}])
    assert out["preset"] == {"kind": "custom", "maps": 2}
    assert [os.path.basename(p) for p in out["files"]["Body"]] == ["Body_Mask.png"]
    assert out["omitted_channels"]["Body"] == ["E.RGB (emissive)"]
    with pytest.raises(P.OpError, match="destination channel is given twice"):
        P.call("export.run", maps=[{"file": "a", "channels": {"RGB": "basecolor", "G": "roughness"}}])
    with pytest.raises(P.OpError, match="Give a preset"):
        P.call("export.run")


def test_list_and_show_presets(P):
    out = P.call("export.presets")
    assert "pbr_spec_gloss" in out["profiles"] and out["profiles"]["mesh_maps"] == "built per texture set"
    assert {p["name"] for p in out["painter_presets"]} >= {"Document channels", "PBR Metallic Roughness"}
    shown = P.call("export.presets", preset="PBR Metallic Roughness")
    assert shown["maps"][0] == {"file": "$mesh_$textureSet_BaseColor", "channels": {"RGB": "basecolor"},
                                "format": "png", "bit_depth": "8"}
    prof = P.call("export.presets", preset="unreal")
    orm = next(m for m in prof["maps"] if m["file"].endswith("OcclusionRoughnessMetallic"))
    assert orm["channels"] == {"R": "virtual:AO_Mixed", "G": "roughness", "B": "metallic"}


# ---------------------------------------------------------------------------------------------
# .spexp presets
# ---------------------------------------------------------------------------------------------
ORM = [{"file": "$textureSet_BaseColor", "channels": {"RGB": "basecolor", "A": "opacity"}},
       {"file": "$textureSet_ORM", "channels": {"R": "mesh:ambient_occlusion", "G": "roughness", "B": "metallic"}},
       {"file": "$textureSet_Normal", "channels": {"RGB": "virtual:Normal_DirectX"}, "format": "tga"}]


def test_save_preset_with_known_ids_needs_no_calibration(P):
    out = P.call("export.preset_save", name="Game ORM", maps=ORM, path=str(P.tmp / "share"))
    assert out["verified"] is True, out.get("differences")
    assert "calibrated" not in out                        # every id was already known
    assert out["resource"] == {"name": "Game ORM", "url": "resource://user/Game ORM", "shelf": "user"}
    assert Path(out["file"]).name == "Game ORM.spexp" or out["file"].endswith("share.spexp")
    # it is now a Painter preset like any other: export with it by name
    import sys

    ts = sys.modules["substance_painter.textureset"]
    stack = F.STATE["sets"][0].stack
    stack.channels[ts.ChannelType.Opacity] = ts.Channel(ts.ChannelType.Opacity, ts.ChannelFormat.L8)
    exp = P.call("export.run", preset="Game ORM", out_dir=str(P.tmp / "x"))
    assert exp["preset"]["kind"] == "shelf"
    assert sorted(os.path.basename(p) for p in exp["files"]["Body"]) == [
        "Body_BaseColor.png", "Body_Normal.tga", "Body_ORM.png"]
    with pytest.raises(P.OpError, match="already has an export preset"):
        P.call("export.preset_save", name="Game ORM", maps=ORM)
    again = P.call("export.preset_save", name="Game ORM", maps=ORM[:1], overwrite=True)
    assert again["replaced"] == ["resource://user/Game ORM"] and again["verified"]


def test_save_preset_calibrates_unknown_ids_then_caches(P):
    maps = [{"file": "$textureSet_HN", "channels": {"RGB": "virtual:Normal_OpenGL", "A": "height"}},
            {"file": "$textureSet_Curv", "channels": {"L": "mesh:curvature"}, "bit_depth": "16"},
            {"file": "$textureSet_Pad", "channels": {"R": "black", "G": "user3", "B": "ior"}}]
    out = P.call("export.preset_save", name="Probe me", maps=maps)
    assert out["verified"] is True, out.get("differences")
    cal = out["calibrated"]
    assert cal["documentMap"]["height"] == 1 << 1 and cal["documentMap"]["ior"] == 1 << 27
    assert cal["meshMap"]["curvature"] == 3 and cal["defaultMap"]["black"] == [FE.DEFAULT_TYPE, "black"]
    cache = json.loads((P.tmp / "data" / "spexp_ids.json").read_text())
    assert cache["12.2.0"]["bit_depths"] == {"8": 8, "16": 16, "32f": 32}
    # the second save reuses the measurement
    out = P.call("export.preset_save", name="Probe again", maps=maps)
    assert "calibrated" not in out and out["verified"]
    got = P.call("export.spexp_calibrate")
    assert got["cached"] and got["documentMap"]["user3"] == 1 << 17


def test_calibration_isolates_entries_painter_rejects(P):
    out = P.call("export.spexp_calibrate", force=True)
    # bits past the fake's 28 channels are refused one by one, the rest read in halves
    assert out["layout"] == 0 and len(out["documentMap"]) == len(FE.ORDER)
    assert out["structure_ok"] and out["structure_la"] == [("L", "L"), ("A", "L")]
    assert out["known_ids_disagree"] == {}
    assert out["tried"][0]["rejected"] > 0


def test_saving_refuses_what_a_preset_cannot_hold(P):
    with pytest.raises(P.OpError, match="fills R, G and B"):
        P.call("export.preset_save", name="x", maps=[{"file": "a", "channels": {"R": "roughness", "G": "metallic"}}])
    with pytest.raises(P.OpError, match="alternatives"):
        P.call("export.preset_save", name="x", maps=[{"file": "a", "channels": {"L": "glossiness|virtual:Glossiness"}}])
    with pytest.raises(P.OpError, match="not known"):
        P.call("export.preset_save", name="x", calibrate=False,
               maps=[{"file": "a", "channels": {"L": "mesh:thickness"}}])
    with pytest.raises(P.OpError, match="Nothing written"):
        P.call("export.preset_save", name="x", maps=ORM, to_shelf=False)


def test_read_a_spexp_file(P):
    saved = P.call("export.preset_save", name="Readable", maps=ORM, path=str(P.tmp / "r.spexp"), to_shelf=False)
    out = P.call("export.preset_read", path=saved["file"], painter=True)
    assert out["layout"] == 0
    base = out["maps"][0]["channels"]
    assert [(c["dest"], c["source"]) for c in base] == [("R", "basecolor"), ("G", "basecolor"), ("B", "basecolor"),
                                                         ("A", "opacity")]
    assert out["painter_maps"] == [{**m, "format": m.get("format", "png"), "dithering": False} for m in ORM]


# ---------------------------------------------------------------------------------------------
# mesh export
# ---------------------------------------------------------------------------------------------
def test_mesh_export_formats_and_options(P):
    out = P.call("export.mesh", path=str(P.tmp / "m" / "ship.obj"))
    assert [Path(f["path"]).name for f in out["files"]] == ["ship.obj", "ship.mtl"]
    P.state["triangulated"] = True
    out = P.call("export.mesh", path=str(P.tmp / "ship.fbx"), mesh="triangulated")
    assert out["mesh"] == "base" and "only triangles" in out["notes"][0]
    with pytest.raises(P.OpError, match="nothing to tessellate"):
        P.call("export.mesh", path=str(P.tmp / "ship.usd"), mesh="tessellated")
    P.state["tessellation"] = True
    assert P.call("export.mesh", path=str(P.tmp / "ship.usd"), mesh="tessellated")["format"] == "usd"
    assert P.state["mesh_option"] == "TessellationNormalsBaseMesh"
    with pytest.raises(P.OpError, match="not .stl"):
        P.call("export.mesh", path=str(P.tmp / "ship.stl"))
    with pytest.raises(P.OpError, match="glTF / GLB"):
        P.call("export.mesh", path=str(P.tmp / "ship.fbx"), textures=True)


def test_gltf_with_textures(P):
    out = P.call("export.mesh", path=str(P.tmp / "g" / "ship.gltf"), textures=True, texture_size=256)
    assert out["textures"]["wired"]["Body"] == ["baseColor", "metallicRoughness", "occlusion", "normal"]
    gltf = json.loads((P.tmp / "g" / "ship.gltf").read_text())
    uris = {im["uri"] for im in gltf["images"]}
    assert "Body_baseColor.png" in uris and "Body_occlusionRoughnessMetallic.png" in uris
    assert "missing_files" not in out
    assert {Path(f["path"]).name for f in out["files"]} >= {"ship.gltf", "ship.bin", "Body_normal.png"}
    # the UDIM set's tiles cannot be one glTF texture: not exported, not wired, and said so
    assert out["textures"]["unmatched_materials"] == ["Wings"] and out["textures"]["written"] == 3
    assert any("Wings use UV tiles" in n for n in out["notes"])
    assert not any("Wings" in f for f in os.listdir(P.tmp / "g"))
    with pytest.raises(P.OpError, match="Every chosen texture set uses UV tiles"):
        P.call("export.mesh", path=str(P.tmp / "w.gltf"), textures=True, texture_sets=["Wings"])


def test_glb_is_one_file_with_everything(P):
    from substance_painter_mcp_bridge import gltfpack

    P.state["gltf_materials"] = ["Body"]
    out = P.call("export.mesh", path=str(P.tmp / "ship.glb"), textures=True, texture_sets=["Body"])
    assert [Path(f["path"]).name for f in out["files"]] == ["ship.glb"]
    doc, blob = gltfpack.read_glb((P.tmp / "ship.glb").read_bytes())
    assert len(doc["images"]) == 3 and all("bufferView" in im for im in doc["images"])
    assert blob[:5] == b"\x01\x02\x03\x04\x05"
    # the glTF, its buffer and the textures went into a temporary folder that is gone again
    assert [f for f in os.listdir(P.tmp) if f.startswith(("ship", "Body"))] == ["ship.glb"]


# ---------------------------------------------------------------------------------------------
# project create / reload
# ---------------------------------------------------------------------------------------------
def test_create_project_with_every_setting(P, tmp_path):
    mesh = tmp_path / "car.usd"
    mesh.write_text("usd")
    P.state["open"] = False
    out = P.call("project.create", mesh_file_path=str(mesh), normal_map_format="directx",
                 tangent_space_mode="per_fragment", project_workflow="udim", default_texture_resolution=4096,
                 mesh_unit_scale=1, export_path=str(tmp_path / "exp"),
                 auto_unwrap={"margin_size": 5, "island_orientation": "align", "uv_tiles": {"count": 8}},
                 usd={"scope_name": "/car/geo", "subdivision_level": 2})
    s = P.state["created"]["settings"]
    assert s.normal_map_format.name == "DirectX" and s.tangent_space_mode.name == "PerFragment"
    assert s.project_workflow.name == "UVTile" and s.default_texture_resolution == 4096
    assert s.auto_unwrap_settings.margin_size == 5.0
    assert s.auto_unwrap_settings.island_orientation.name == "AlignWith3DMesh"
    assert s.auto_unwrap_settings.uv_tiles_settings.uv_tile_count_max == 8
    assert s.mesh_settings.scope_name == "/car/geo" and s.mesh_settings.subdivision_level == 2
    assert out["settings"]["project_workflow"] == "UVTile" and out["settings"]["mesh_settings"] == "usd"
    assert any("unit" in n for n in out["notes"])


@pytest.mark.parametrize("extra, msg", [
    ({"normal_map_format": "metal"}, "OpenGL"),
    ({"default_texture_resolution": 3000}, "power of two"),
    ({"auto_unwrap": {"margin_size": 50}}, "0 to 20"),
    ({"auto_unwrap": {"margins": 2}}, "unknown option"),
    ({"auto_unwrap": {"uv_tiles": {"count": 2}}}, "UDIM project"),
    ({"gltf": {"invert_normal_maps": True}}, "apply to .gltf"),
    ({"usd": {"scope_name": "car"}}, "absolute prim path"),
])
def test_create_project_refuses_bad_settings(P, tmp_path, extra, msg):
    mesh = tmp_path / ("car.usd" if "usd" in extra else "car.fbx")
    mesh.write_text("x")
    P.state["open"] = False
    with pytest.raises(P.OpError, match=msg):
        P.call("project.create", mesh_file_path=str(mesh), **extra)
    assert P.state["created"] is None


def test_reload_mesh_with_auto_unwrap(P, tmp_path):
    out = P.call("project.file", action="reload_mesh", path=str(tmp_path / "v2.fbx"),
                 auto_unwrap={"recompute_seams": False}, preserve_strokes=False)
    s = P.state["reloaded"]["settings"]
    assert s.preserve_strokes is False and s.auto_unwrap_settings.recompute_seams is False
    assert out["settings"]["auto_unwrap"] == {"recompute_seams": False}
    with pytest.raises(P.OpError, match="usd options apply"):
        P.call("project.file", action="reload_mesh", path=str(tmp_path / "v2.fbx"), usd={"frame": 3})


# ---------------------------------------------------------------------------------------------
# background jobs run the new export ops
# ---------------------------------------------------------------------------------------------
def test_export_and_mesh_export_run_as_background_jobs(P):
    from substance_painter_mcp_bridge import eventops

    queue: list = []
    eventops._schedule = queue.append
    job = P.call("jobs.start", kind="export",
                 params={"preset": "metal_rough", "out_dir": str(P.tmp / "bg")})
    mesh = P.call("jobs.start", kind="export_mesh", params={"path": str(P.tmp / "bg" / "m.gltf")})
    assert job["op"] == "export.run" and mesh["op"] == "export.mesh"
    while queue:
        queue.pop(0)()
    done = P.call("jobs.status", id=job["id"])
    assert done["state"] == "done", done
    assert done["result"]["files"]
    assert P.call("jobs.status", id=mesh["id"])["state"] == "done"
