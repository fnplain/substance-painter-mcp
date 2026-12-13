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


VERSION = "12.3.0"


@pytest.fixture()
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("PAINTER_MCP_DATA", str(tmp_path / "data"))
    F.install()
    S = FE.install()
    # a Painter version without a measured .spexp id table (12.2 has one; see the 12.2 test)
    import sys

    monkeypatch.setattr(sys.modules["substance_painter.application"], "version", lambda: VERSION)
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
    assert glob == {"fileFormat": "tga", "bitDepth": "8", "dithering": False, "sizeLog2": 9,
                    "paddingAlgorithm": "passthrough", "dilationDistance": 8}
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
    # Painter's own preset skips the emissive map the texture set cannot fill: reported as
    # skipped with the reason, not as missing
    assert names == ["fakemesh_Body_BaseColor.png", "fakemesh_Body_Roughness.png"]
    assert out["missing_files"] == []
    # Painter's template has optional parts: "$mesh_$textureSet_Emissive(_$colorSpace)(.$udim)"
    assert [(os.path.basename(s["file"]), s["reason"]) for s in out["skipped_files"]] == [
        ("fakemesh_Body_Emissive_sRGB.png", "Body has no emissive"),
        ("fakemesh_Wings_Emissive_sRGB.1001.png", "Wings has no emissive"),     # UDIM set
        ("fakemesh_Wings_Emissive_sRGB.1002.png", "Wings has no emissive")]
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


def test_written_bit_depth_is_checked_against_what_was_asked(P):
    """The field report's export, then the same with a Painter that writes 8 bit whatever it
    is asked: the result must say so, never report a silent success."""
    maps = [{"file": "h", "channels": {"RGB": "height"}, "format": "png"}]
    out = P.call("export.run", maps=maps, bit_depth="16", texture_sets=["Body"], out_dir=str(P.tmp / "a"))
    assert out["bit_depth_check"] == {"checked": 1, "mismatches": []} and "warnings" not in out
    assert "Pillow" in out["bit_depth_note"]          # why a viewer may still say "RGB"
    P.state["written_depth"] = "8"
    out = P.call("export.run", maps=[{**maps[0], "bit_depth": "16"}], texture_sets=["Body"],
                 out_dir=str(P.tmp / "b"))
    assert out["bit_depth_check"]["mismatches"] == [
        {"file": str(P.tmp / "b" / "h.png"), "asked": "16", "written": "8"}]
    assert "h.png (8 bit, asked 16)" in out["warnings"][0]
    # Painter presets: the depth comes from the preset's own map, file names matched by template
    out = P.call("export.run", preset="PBR Metallic Roughness", texture_sets=["Body"],
                 out_dir=str(P.tmp / "c"))
    assert out["bit_depth_check"]["checked"] == len(out["files"]["Body"])
    P.state["written_depth"] = None
    out = P.call("export.run", preset="pbr_metal_rough", out_dir=str(P.tmp / "d"))
    assert out["bit_depth_check"]["checked"] == out["written"] and not out["bit_depth_check"]["mismatches"]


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


def _journal(P):
    path = P.tmp / "data" / "spexp_journal.json"
    return json.loads(path.read_text())[VERSION] if path.exists() else {}


def _write_journal(P, **entry):
    path = P.tmp / "data" / "spexp_journal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({VERSION: entry}))


def test_saved_files_hold_only_what_painter_writes(P):
    out = P.call("export.preset_save", name="Plain", maps=ORM, path=str(P.tmp / "p.spexp"),
                 to_shelf=False)
    import sys

    sp = sys.modules["substance_painter_mcp_bridge.spexp"]
    doc = sp.decode(Path(out["file"]).read_bytes())
    assert doc.layout == 1                                   # what Painter 10.1+ writes
    for m in doc.root.get("maps"):
        assert m.get("bitdepth") == 0
        for c in m.get("channels"):
            qtype = int.from_bytes(c.get("mapId")[:4], "big")
            assert (c.get("mapIdType"), qtype) in {(1, 3), (2, 10), (3, 3)}
    assert "pending" not in _journal(P)
    # Painter read it before it was written anywhere
    assert any(n.startswith("mcp_save_Plain") for n in P.state["session_imports"])


def test_save_never_calibrates_and_says_what_it_cannot_hold(P):
    maps = [{"file": "$textureSet_HN", "channels": {"RGB": "virtual:Normal_OpenGL", "A": "height"}},
            {"file": "$textureSet_Curv", "channels": {"L": "mesh:curvature"}},
            {"file": "$textureSet_Pad", "channels": {"R": "roughness", "G": "user3", "B": "ior"}}]
    with pytest.raises(P.OpError, match="cannot hold height, ior, mesh:curvature, user3") as e:
        P.call("export.preset_save", name="Probe me", maps=maps)
    assert "calibrate" in str(e.value) and "roughness" in str(e.value)
    assert P.state["session_imports"] == []                 # nothing was fed to Painter
    assert not (P.tmp / "data" / "spexp_ids.json").exists()
    with pytest.raises(P.OpError, match="black and white cannot"):
        P.call("export.preset_save", name="Pad", maps=[
            {"file": "$textureSet_Pad", "channels": {"R": "black", "G": "roughness", "B": "metallic"}}])
    deep = [{"file": "$textureSet_Rough", "channels": {"L": "roughness"}, "bit_depth": "16"}]
    out = P.call("export.preset_save", name="Deep", maps=deep)
    assert out["verified"] and "bit_depth when exporting" in out["notes"][0]


def test_calibration_is_opt_in_stepwise_and_unlocks_more_sources(P):
    P.state["dirty"] = True
    with pytest.raises(P.OpError, match="Save the project first"):
        P.call("export.spexp_calibrate")
    P.state["dirty"] = False
    first = P.call("export.spexp_calibrate", max_probes=0)
    assert first["next"] == "baseline" and not first["complete"] and P.state["session_imports"] == []
    steps = 0
    while True:
        out = P.call("export.spexp_calibrate", max_probes=5)
        steps += 1
        assert len(out["ran"]) <= 5
        if out["complete"]:
            break
    assert steps > 3
    assert out["documentMap"]["height"] == 1 << 1 and out["documentMap"]["ior"] == 1 << 12
    assert out["documentMap"]["sheencolor"] == 1 << 30 and "unknown" not in out["documentMap"]
    assert out["meshMap"]["curvature"] == 2 and out["meshMap"]["id"] == 0
    assert len(out["meshMap"]) == 9 and out["rejected"] == []    # ids 10-15 read back empty
    assert "mesh:curvature" in out["saveable"]
    # what this measures on the fake (built from Painter 12.2's answers) is the shipped table
    import sys

    measured = sys.modules["substance_painter_mcp_bridge.spexp"].MEASURED_IDS["12.2"]
    assert out["documentMap"] == measured["documentMap"]
    assert out["meshMap"] == {**measured["meshMap"]}
    # one map per import, never a value Painter does not write (the fake asserts that)
    assert len(P.state["session_imports"]) == 1 + 21 + 15
    saved = P.call("export.preset_save", name="Now possible", maps=[
        {"file": "$textureSet_Mix", "channels": {"R": "user3", "G": "ior", "B": "mesh:curvature"}}])
    assert saved["verified"]


def test_a_probe_painter_died_on_is_never_fed_again(P):
    _write_journal(P, pending="doc_5", probes={"baseline": {"srcMapType": "documentMap",
                                                            "srcMapName": "basecolor"}})
    out = P.call("export.spexp_calibrate", max_probes=50)
    assert out["painter_stopped_on"] == "doc_5" and out["crashed"] == ["doc_5"]
    while not out["complete"]:
        out = P.call("export.spexp_calibrate", max_probes=50)
    assert not any(n.startswith("mcp_doc_5_") for n in P.state["session_imports"])
    assert "displacement" not in out["documentMap"]           # bit 5, never read
    again = P.call("export.spexp_calibrate", force=True, max_probes=0)
    assert again["crashed"] == ["doc_5"] and "painter_stopped_on" not in again


def test_a_save_painter_died_on_turns_saving_off(P):
    _write_journal(P, pending="save:Studio")
    with pytest.raises(P.OpError, match="saving is off"):
        P.call("export.preset_save", name="Other", maps=ORM)
    assert P.call("export.preset_save", name="Other", maps=ORM, force=True)["verified"]


def test_baseline_painter_cannot_read_turns_saving_off(P, monkeypatch):
    def refuse(data):
        raise ValueError("Don't know how to read this version")

    monkeypatch.setattr(FE, "read_spexp", refuse)
    with pytest.raises(P.OpError, match="written exactly like its own"):
        P.call("export.spexp_calibrate", max_probes=3)
    with pytest.raises(P.OpError, match="saving is off"):
        P.call("export.preset_save", name="x", maps=ORM)


def test_a_preset_painter_reads_differently_is_not_saved(P, monkeypatch):
    monkeypatch.setitem(FE.TRUTH_DOC, 1 << 7, "glossiness")   # this Painter numbers differently
    with pytest.raises(P.OpError, match="reads the preset differently"):
        P.call("export.preset_save", name="Wrong", maps=ORM, path=str(P.tmp / "w.spexp"))
    assert not (P.tmp / "w.spexp").exists()
    assert not any(r.identifier().name == "Wrong" for r in P.state["shelf"])


def test_calibrate_tool_names_the_probe_painter_stopped_on():
    from substance_painter_mcp.bridge import NotConnectedError
    from substance_painter_mcp.tools_export import calibrate_steps

    calls = []

    def call(op, params):
        calls.append(params)
        if len(calls) == 3:
            raise NotConnectedError("Painter is not reachable", kind="not_connected")
        return {"complete": False, "next": f"doc_{len(calls)}", "left": 9, "crashed": [],
                "rejected": []}

    out = calibrate_steps(call)
    assert out["painter_may_have_stopped_on"] == "doc_2" and out["kind"] == "not_connected"
    assert calls[0]["max_probes"] == 0 and calls[1]["max_probes"] == 1


def test_saving_refuses_what_a_preset_cannot_hold(P):
    with pytest.raises(P.OpError, match="fills R, G and B"):
        P.call("export.preset_save", name="x", maps=[{"file": "a", "channels": {"R": "roughness", "G": "metallic"}}])
    with pytest.raises(P.OpError, match="alternatives"):
        P.call("export.preset_save", name="x", maps=[{"file": "a", "channels": {"L": "glossiness|virtual:Glossiness"}}])
    with pytest.raises(P.OpError, match="cannot hold mesh:thickness"):
        P.call("export.preset_save", name="x", maps=[{"file": "a", "channels": {"L": "mesh:thickness"}}])
    with pytest.raises(P.OpError, match="Nothing written"):
        P.call("export.preset_save", name="x", maps=ORM, to_shelf=False)


def test_read_a_spexp_file(P):
    saved = P.call("export.preset_save", name="Readable", maps=ORM, path=str(P.tmp / "r.spexp"), to_shelf=False)
    out = P.call("export.preset_read", path=saved["file"], painter=True)
    assert out["layout"] == 1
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
    usd = P.call("export.mesh", path=str(P.tmp / "ship.usd"), mesh="tessellated")
    assert usd["format"] == "usd"
    # the .fbx written just before has the same stem but is not part of the USD export
    assert [Path(f["path"]).name for f in usd["files"]] == ["ship.usd"]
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


def test_output_map_templates_match_painters_file_names(P):
    from substance_painter_mcp_bridge.exportops import _template_match as match

    assert match("$mesh_$textureSet_Emissive", "Body", "tornado_Body_Emissive")
    assert not match("$mesh_$textureSet_Emissive", "Body", "tornado_Wings_Emissive")
    assert not match("$mesh_$textureSet_Emissive", "Body", "tornado_Body_Emissive_sRGB")
    assert match("$mesh_$textureSet_Emissive", "Body", "tornado_Body_Emissive_sRGB", suffix=True)
    assert match("$textureSet_BaseColor.$udim", "Body", "Body_BaseColor.1001")
    opt = "$mesh_$textureSet_Emissive(_$colorSpace)(.$udim)"
    assert match(opt, "Body", "tornado_Body_Emissive_sRGB")
    assert match(opt, "Body", "tornado_Body_Emissive")
    assert match(opt, "Body", "tornado_Body_Emissive_sRGB.1002")
    assert not match(opt, "Body", "tornado_Body_EmissiveX")
    # texture set names can hold parentheses themselves
    assert match(opt, "Part A (Fus)", "Tornado F3_Part A (Fus)_Emissive_sRGB")
    assert not match(opt, "Part A (Fus)", "Tornado F3_Part A Fus_Emissive_sRGB")
    assert not match("$textureSet_Base", "Body", "Body_BaseColor")


def test_remove_takes_only_presets_saved_here_off_the_shelf(P):
    P.state["shelf_root"] = str(P.tmp / "shelves")
    P.call("export.preset_save", name="Temp ORM", maps=ORM)
    folder = P.tmp / "shelves" / "user" / "export-presets"
    preset_file, meta = folder / "Temp ORM.spexp", folder / ".alg_meta" / "Temp ORM.spexp"
    assert preset_file.exists() and meta.exists()
    with pytest.raises(P.OpError, match="was saved by this server"):
        P.call("export.preset_remove", name="PBR Metallic Roughness")
    out = P.call("export.preset_remove", name="Temp ORM")
    assert not preset_file.exists() and not meta.exists()
    moved = Path(out["moved_to"])
    assert (moved / "Temp ORM.spexp").exists() and (moved / ".alg_meta" / "Temp ORM.spexp").exists()
    assert moved.is_relative_to(P.tmp / "data")
    assert P.state["refreshed"] == 1
    assert "Temp ORM" not in {p["name"] for p in P.call("export.presets")["painter_presets"]}
    with pytest.raises(P.OpError, match="No preset called"):
        P.call("export.preset_remove", name="Temp ORM")


def test_a_preset_changed_since_saving_is_left_alone_and_remembered(P):
    import sys

    sp = sys.modules["substance_painter_mcp_bridge.spexp"]
    P.state["shelf_root"] = str(P.tmp / "shelves")
    P.call("export.preset_save", name="Edited", maps=ORM)
    f = P.tmp / "shelves" / "user" / "export-presets" / "Edited.spexp"
    other = sp.preset([sp.export_map("$textureSet_Other", [sp.channel("L", 1 << 7, 1, sp.QV_UINT)])])
    original = f.read_bytes()
    f.write_bytes(sp.encode(other, 1))                  # edited in Painter
    out = P.call("export.preset_remove", name="Edited")
    assert out["moved"] == [] and "changed since it was saved" in str(out["not_removed"])
    assert f.exists()
    f.write_bytes(original)                             # still on record: a retry works
    assert P.call("export.preset_remove", name="Edited")["moved"]


def test_records_from_before_maps_were_kept_still_remove(P):
    P.state["shelf_root"] = str(P.tmp / "shelves")
    P.call("export.preset_save", name="Old", maps=ORM)
    rec_file = P.tmp / "data" / "saved_presets.json"
    recs = json.loads(rec_file.read_text())
    for r in recs.values():
        r.pop("maps"), r.pop("file")
        r["sha1"] = "0" * 40
    rec_file.write_text(json.dumps(recs))
    assert len(P.call("export.preset_remove", name="Old")["moved"]) == 2


def test_painter_122_ids_need_no_calibration(P, monkeypatch):
    import sys

    monkeypatch.setattr(sys.modules["substance_painter.application"], "version", lambda: "12.2.1")
    maps = [{"file": "$textureSet_Mix", "channels": {"R": "user3", "G": "ior", "B": "mesh:curvature"}},
            {"file": "$textureSet_H", "channels": {"L": "height"}}]
    out = P.call("export.preset_save", name="Wide", maps=maps)
    assert out["verified"] and P.state["session_imports"] == [n for n in P.state["session_imports"]
                                                              if n.startswith("mcp_save_")]


def test_force_removes_a_preset_by_name_without_a_record(P):
    P.state["shelf_root"] = str(P.tmp / "shelves")
    P.call("export.preset_save", name="Lost", maps=ORM)
    (P.tmp / "data" / "saved_presets.json").write_text("{}")      # the record is gone
    with pytest.raises(P.OpError, match="force=true"):
        P.call("export.preset_remove", name="Lost")
    out = P.call("export.preset_remove", name="Lost", force=True)
    assert [Path(m).name for m in out["moved"]] == ["Lost.spexp", "Lost.spexp"]   # file + meta
    assert not (P.tmp / "shelves" / "user" / "export-presets" / "Lost.spexp").exists()
    again = P.call("export.preset_remove", name="Lost", force=True)
    assert again["moved"] == [] and "No preset file" in again["note"]


def test_reading_a_word_5_file_does_not_guess_channel_names(P):
    P.state["shelf_root"] = str(P.tmp / "shelves")
    P.call("export.preset_save", name="Rewritten", maps=ORM)
    out = P.call("export.preset_read", path=str(P.tmp / "shelves" / "user" / "export-presets"
                                                / "Rewritten.spexp"))
    assert out["word"] == 5 and "another scheme" in out["note"]
    orm = next(m for m in out["maps"] if m["path"] == "$textureSet_ORM")
    assert [c["source"] for c in orm["channels"]] == ["ambient_occlusion", None, None]


# ---------------------------------------------------------------------------------------------
# baked mesh maps written to a folder (painter_texture_set_tools action="mesh_maps")
# ---------------------------------------------------------------------------------------------
def test_mesh_maps_export_keeps_positions_and_normals_precise(P):
    import fake_painter as F
    import substance_painter.resource as rs
    import substance_painter.textureset as ts

    body = next(t for t in F.STATE["sets"] if t.name() == "Body")
    for usage in ("Position", "WorldSpaceNormal", "AO"):
        body.set_mesh_map_resource(getattr(ts.MeshMapUsage, usage), rs.ResourceID("project0", usage))

    def depths(cfg):
        return {m["fileName"]: m["parameters"]["bitDepth"] for m in cfg["exportPresets"][0]["maps"]}

    out = P.call("bake.maps", texture_set="Body", export_dir=str(P.tmp / "m"))["export"]
    cfg = P.state["exports"][-1]
    assert depths(cfg) == {"$textureSet__mesh-ambient-occlusion": "8", "$textureSet__mesh-position": "16",
                           "$textureSet__mesh-world-space-normals": "16"}
    assert out["bit_depth_check"] == {"checked": 3, "mismatches": []} and "warnings" not in out
    out = P.call("bake.maps", texture_set="Body", export_dir=str(P.tmp / "e"), format="exr")["export"]
    cfg = P.state["exports"][-1]
    assert set(depths(cfg).values()) == {"16f", "32f"} and depths(cfg)["$textureSet__mesh-position"] == "32f"
    assert cfg["exportParameters"][0]["parameters"]["fileFormat"] == "exr"
    assert all(p.endswith(".exr") for e in out["maps"] for p in e["files"].values())
    out = P.call("bake.maps", texture_set="Body", export_dir=str(P.tmp / "c"), bit_depth="8",
                 maps=["Position"])["export"]
    assert "mesh:position written at 8 bit" in out["warnings"][0]
    with pytest.raises(P.OpError, match="png cannot be written at 32f"):
        P.call("bake.maps", texture_set="Body", export_dir=str(P.tmp / "x"), bit_depth="32f")
