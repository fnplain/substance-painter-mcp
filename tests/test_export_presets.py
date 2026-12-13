"""Export presets without Painter: the .spexp codec, map descriptions, the PBR profiles, and
glTF packing. Everything here is pure data."""
from __future__ import annotations

import importlib.util
import json
import struct
import sys
from pathlib import Path

import pytest

_BRIDGE = Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_pure_{name}", _BRIDGE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                 # dataclasses look their module up
    spec.loader.exec_module(mod)
    return mod


SP = _load("spexp")
X = _load("exportcfg")
G = _load("gltfpack")


def _preset():
    k = SP.KNOWN_IDS["documentMap"]
    return SP.preset([
        SP.export_map("$textureSet_BaseColor", [SP.channel(c, k["basecolor"], 1) for c in "RGB"]
                      + [SP.channel("L", k["opacity"], 1)]),
        SP.export_map("$textureSet_Normal", [SP.channel(c, "Normal_DirectX", 2) for c in "RGB"], fileformat="tga"),
        SP.export_map("$textureSet_ORM", [SP.channel("L", 1, 3), SP.channel("L", k["roughness"], 1),
                                          SP.channel("L", k["metallic"], 1)], dithering=True),
    ])


# ---------------------------------------------------------------------------------------------
# .spexp codec
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("layout", [0, 1])
def test_spexp_round_trips_in_both_layouts(layout):
    data = SP.encode(_preset(), layout)
    assert data[:4] == SP.MAGIC and struct.unpack_from("<II", data, 4) == (layout, 4)
    doc = SP.decode(data)
    assert doc.layout == layout
    assert SP.encode(doc) == data                        # byte for byte
    other = SP.decode(SP.encode(doc, 1 - layout))        # and across layouts
    assert SP.describe(other) == SP.describe(doc)


def test_spexp_describes_maps_in_destination_order():
    maps = SP.describe(SP.decode(SP.encode(_preset())))
    assert [m["path"] for m in maps] == ["$textureSet_BaseColor", "$textureSet_Normal", "$textureSet_ORM"]
    base = maps[0]["channels"]
    assert [(c["dest"], c["component"], c["map_id"], c["map_id_type"]) for c in base] == [
        ("R", "R", 1, 1), ("G", "G", 1, 1), ("B", "B", 1, 1), ("A", "L", 8, 1)]
    assert maps[1]["fileformat"] == "tga" and maps[1]["channels"][0]["map_id"] == "Normal_DirectX"
    assert maps[2]["dithering"] is True and maps[2]["channels"][0]["map_id_type"] == 3


def test_spexp_layout0_bytes_are_painters():
    """A one-channel preset, checked against the layout Painter writes (hand-assembled)."""
    doc = SP.preset([SP.export_map("$textureSet_R", [SP.channel("L", 1 << 7, 1)])])
    data = SP.encode(doc, 0)

    def s(text):
        return struct.pack("<I", len(text)) + text.encode()

    qv = bytes.fromhex("00000005" "00" "0000000000000080")    # QVariant(ULongLong 128), big endian
    chan_body = (s("DataExportChannel") + struct.pack("<H", 3) + s("channelSrc") + b"\x09" + struct.pack("<q", 4)
                 + s("mapId") + b"\x10" + struct.pack("<I", len(qv)) + qv + s("mapIdType") + b"\x09"
                 + struct.pack("<q", 1))
    head = SP.MAGIC + struct.pack("<II", 0, 4) + b"\x12\x00"
    # the root object ends at the end of the file; offsets are absolute
    assert data.startswith(head) and struct.unpack_from("<I", data, len(head))[0] == len(data)
    assert chan_body in data
    assert data.endswith(s("uid") + b"\x0c" + struct.pack("<Q", 3))


def test_spexp_rejects_damaged_files():
    data = SP.encode(_preset())
    with pytest.raises(SP.SpexpError, match="magic"):
        SP.decode(b"nope" + data[4:])
    with pytest.raises(SP.SpexpError):
        SP.decode(data[:-3])
    bad = bytearray(data)
    struct.pack_into("<I", bad, 14, len(data) + 5)          # root end offset
    with pytest.raises(SP.SpexpError, match="should end"):
        SP.decode(bytes(bad))
    with pytest.raises(SP.SpexpError, match="layout 7"):
        SP.decode(SP.MAGIC + struct.pack("<II", 7, 4))


def test_spexp_reads_painter_122_rewrites_with_header_word_5():
    # Painter 12.2 re-serialises an imported preset as layout 1 with header word 5:
    # dd2f7c1b 01000000 05000000 12000000 03000000 <end> ffffffff 10000000 "DataExportPreset"
    doc = SP.preset([SP.export_map("$textureSet_Mix", [SP.channel("R", 1 << 17, 1, SP.QV_UINT),
                                                       SP.channel("G", 2, 3, SP.QV_UINT),
                                                       SP.channel("B", 2, 1, SP.QV_UINT)])])
    data = bytearray(SP.encode(doc, 1))
    struct.pack_into("<I", data, 8, 5)
    assert bytes(data[:20]).hex() == "dd2f7c1b" "01000000" "05000000" "12000000" "03000000"
    assert bytes(data[24:32]).hex() == "ffffffff" "10000000" and data[32:48] == b"DataExportPreset"
    got = SP.decode(bytes(data))
    assert (got.layout, got.word) == (1, 5)
    assert SP.encode(got) == bytes(data)                       # the word survives a round trip
    assert [c["map_id"] for c in SP.describe(got)[0]["channels"]] == [1 << 17, 2, 2]
    struct.pack_into("<I", data, 8, 6)
    with pytest.raises(SP.SpexpError, match="header word 6"):
        SP.decode(bytes(data))


def test_qvariant_numbers_and_strings():
    for v in (0, 1, 1 << 24, 1 << 40):
        assert SP.from_qvariant(SP.qvariant(v)) == v
    assert SP.from_qvariant(SP.qvariant(5, SP.QV_UINT)) == 5
    assert SP.qvariant(5, SP.QV_UINT) == bytes.fromhex("0000000300" "00000005")
    assert SP.from_qvariant(SP.qvariant("Normal_OpenGL")) == "Normal_OpenGL"
    assert SP.qvariant("AO")[:9] == bytes.fromhex("0000000a00" "00000004")


# ---------------------------------------------------------------------------------------------
# map descriptions and profiles
# ---------------------------------------------------------------------------------------------
INFO = {"Body": {"channels": ["basecolor", "roughness", "metallic", "height", "normal", "opacity"],
                 "mesh_maps": ["ambient_occlusion"], "tiles": False, "size": 2048},
        "Glass": {"channels": ["diffuse", "specular", "glossiness"], "mesh_maps": [], "tiles": True, "size": 1024}}


def test_short_map_form_becomes_painter_channels():
    f = X.file_from_spec({"file": "$textureSet_ORM", "channels": {"R": "mesh:ambient_occlusion", "G": "roughness",
                                                                   "B": "metallic"}, "format": "tga"})
    chans, used, omitted = f.resolve(INFO["Body"])
    assert chans == [
        {"destChannel": "R", "srcChannel": "L", "srcMapType": "meshMap", "srcMapName": "ambient_occlusion"},
        {"destChannel": "G", "srcChannel": "L", "srcMapType": "documentMap", "srcMapName": "roughness"},
        {"destChannel": "B", "srcChannel": "L", "srcMapType": "documentMap", "srcMapName": "metallic"}]
    assert f.params == {"fileFormat": "tga"} and not omitted
    rgba = X.file_from_spec({"file": "x", "channels": {"RGB": "BaseColor", "A": "opacity"}})
    assert [c["srcChannel"] for c in rgba.resolve(INFO["Body"])[0]] == ["R", "G", "B", "L"]
    comp = X.file_from_spec({"file": "y", "channels": {"L": "basecolor.g"}})
    assert comp.resolve(INFO["Body"])[0][0]["srcChannel"] == "G"
    white = X.file_from_spec({"file": "z", "channels": {"R": "white", "G": "default:black", "B": "roughness"}})
    assert [c["srcMapType"] for c in white.resolve(INFO["Body"])[0]] == ["defaultMap", "defaultMap", "documentMap"]


@pytest.mark.parametrize("spec, msg", [
    ({"file": "a", "channels": {"RGB": "basecolor", "R": "roughness"}}, "twice"),
    ({"file": "a", "channels": {"L": "roughness", "G": "metallic"}}, "grey"),
    ({"file": "a", "channels": {"A": "opacity"}}, "besides alpha"),
    ({"file": "a", "channels": {"Q": "opacity"}}, "R, G, B, A, L"),
    ({"file": "a", "channels": {"L": "cooked:ao"}}, "unknown map kind"),
    ({"file": "a", "channels": {"L": "default:grey"}}, "black or white"),
    ({"file": "a", "channels": {"L": "height"}, "format": "gif", "bit_depth": 16}, "cannot be written at 16"),
    ({"file": "a", "channels": {"L": "height"}, "format": "webm"}, "unknown texture format"),
    ({"channels": {"L": "height"}}, "no file name"),
])
def test_bad_map_descriptions_are_refused(spec, msg):
    with pytest.raises(ValueError, match=msg):
        X.file_from_spec(spec)


def test_friendly_form_round_trips():
    maps = [{"file": "$textureSet_BaseColor", "channels": {"RGB": "basecolor", "A": "opacity"}, "format": "png"},
            {"file": "$textureSet_Mask", "channels": {"R": "metallic", "G": "virtual:AO_Mixed", "B": "basecolor.r"}},
            {"file": "$textureSet_H", "channels": {"L": "height"}, "bit_depth": "16"}]
    files = X.maps_to_files(maps)
    painter = []
    for f in files:
        chans, _, _ = f.resolve(X.everything([f]))
        painter.append({"fileName": f.template, "channels": chans, "parameters": dict(f.params)})
    assert X.friendly(painter) == maps
    with pytest.raises(ValueError, match="same file name"):
        X.maps_to_files([maps[0], maps[0]])


def test_spec_gloss_profile_uses_either_workflow():
    cfg, expected, omitted = X.profile_config("specular_glossiness", INFO, "/out")
    by = {(e["texture_set"], e["file"]): e["channels"] for e in expected}
    # metal-rough set: converted maps; spec-gloss set: its own channels
    assert by[("Body", "Body_Diffuse")] == ["RGB=virtual:Diffuse"]
    assert by[("Body", "Body_Glossiness")] == ["L=virtual:Glossiness"]
    assert by[("Glass", "Glass_Diffuse")] == ["RGB=diffuse"]
    assert by[("Glass", "Glass_Glossiness")] == ["L=glossiness"]
    assert ("Glass", "Glass_Height") not in by and any("height" in o for o in omitted["Glass"])
    body = next(p for p in cfg["exportPresets"] if p["name"].endswith("_0"))
    height = next(m for m in body["maps"] if m["fileName"].endswith("_Height"))
    assert height["parameters"]["bitDepth"] == "16"
    glass = next(p for p in cfg["exportPresets"] if p["name"].endswith("_1"))
    assert all(m["fileName"].endswith(".$udim") for m in glass["maps"])


def test_metal_rough_profile_and_format_rules():
    cfg, expected, _ = X.profile_config("pbr_metal_rough", {"Body": INFO["Body"]}, "/out", fmt="jpg")
    files = {e["file"] for e in expected}
    assert {"Body_BaseColor", "Body_Metallic", "Body_Roughness", "Body_Normal", "Body_Height", "Body_Opacity"} <= files
    assert "Body_Emissive" not in files
    params = [m["parameters"] for m in cfg["exportPresets"][0]["maps"]]
    assert all(p["fileFormat"] == "jpeg" and p["bitDepth"] == "8" for p in params)   # jpeg has no 16-bit height
    cfg, _, _ = X.profile_config("pbr_metal_rough", {"Body": INFO["Body"]}, "/out", fmt="exr", bit_depth="32f",
                                 dilation=4, padding="none")
    assert cfg["exportParameters"][0]["parameters"] == {"fileFormat": "exr", "paddingAlgorithm": "passthrough",
                                                        "dilationDistance": 4, "dithering": False, "bitDepth": "32f"}
    with pytest.raises(ValueError, match="exr cannot be written at 8"):
        X.profile_config("pbr_metal_rough", INFO, "/out", fmt="exr", bit_depth=8)


def _one(cfg):
    return cfg["exportPresets"][0]["maps"], cfg["exportParameters"][0]["parameters"]


@pytest.mark.parametrize("where", ["top", "map"])
def test_png_bit_depth_reaches_the_file_whichever_way_it_is_asked(where):
    """Field report: maps_json [{"file": "h", "channels": {"RGB": "height"}, "format": "png"}]
    with bit_depth "16" (top level or in the map). Every place Painter could read the depth
    from must say 16: the map's own parameters and the global entry that overrides them."""
    spec = {"file": "h", "channels": {"RGB": "height"}, "format": "png"}
    if where == "map":
        spec["bit_depth"] = "16"
    cfg, _, _ = X.build_config(X.maps_to_files([spec]), {"Body": INFO["Body"]}, "/o", None, "png",
                               bit_depth="16" if where == "top" else None)
    maps, glob = _one(cfg)
    assert maps[0]["parameters"]["bitDepth"] == "16" and maps[0]["parameters"]["fileFormat"] == "png"
    assert glob["bitDepth"] == "16" and glob["fileFormat"] == "png"


def test_global_entry_never_overrides_a_maps_own_format_or_depth():
    """The global exportParameters entry wins over each map's own (live), so it may only
    carry a format / bit depth / dithering that every map shares."""
    maps = [{"file": "$textureSet_H", "channels": {"L": "height"}, "bit_depth": 16},
            {"file": "$textureSet_P", "channels": {"RGB": "basecolor"}, "format": "exr"},
            {"file": "$textureSet_C", "channels": {"RGB": "basecolor"}, "dithering": True}]
    cfg, _, _ = X.build_config(X.maps_to_files(maps), {"Body": INFO["Body"]}, "/o", None, "png")
    got, glob = _one(cfg)
    by = {m["fileName"]: m["parameters"] for m in got}
    assert by["$textureSet_H"]["bitDepth"] == "16" and by["$textureSet_H"]["fileFormat"] == "png"
    assert by["$textureSet_P"]["fileFormat"] == "exr" and by["$textureSet_P"]["bitDepth"] == "16f"
    assert by["$textureSet_C"]["dithering"] is True and by["$textureSet_C"]["bitDepth"] == "8"
    assert not {"fileFormat", "bitDepth", "dithering"} & set(glob)
    assert glob["paddingAlgorithm"] == "infinite"


def test_a_maps_own_bit_depth_beats_the_export_wide_one():
    maps = [{"file": "$textureSet_H", "channels": {"L": "height"}, "bit_depth": "16"},
            {"file": "$textureSet_P", "channels": {"RGB": "mesh:position"}, "format": "exr"}]
    info = {"Body": {**INFO["Body"], "mesh_maps": ["position"]}}
    cfg, _, _ = X.build_config(X.maps_to_files(maps[:1]), info, "/o", None, "png", bit_depth="8")
    assert _one(cfg)[0][0]["parameters"]["bitDepth"] == "16"
    # the export-wide depth is checked against each file's own format, not png
    cfg, _, _ = X.build_config(X.maps_to_files(maps[1:]), info, "/o", None, "png", bit_depth="32f")
    got = _one(cfg)[0][0]["parameters"]
    assert (got["fileFormat"], got["bitDepth"]) == ("exr", "32f")
    with pytest.raises(ValueError, match="P: exr cannot be written at 16 bit"):
        X.build_config(X.maps_to_files(maps[1:]), info, "/o", None, "png", bit_depth="16")
    with pytest.raises(ValueError, match="H: jpeg cannot be written at 16 bit"):
        X.build_config(X.maps_to_files(maps[:1]), info, "/o", None, "jpeg")


def test_readback_and_mesh_map_depths():
    info = {"Body": {**INFO["Body"], "mesh_maps": ["position", "world_space_normals", "curvature"]}}
    specs = ["basecolor", "height", "mesh:position", "mesh:world_space_normals", "mesh:curvature"]
    cfg, _, _ = X.readback_config(info, specs, 1024, "/o")
    maps, glob = _one(cfg)
    assert [m["parameters"]["bitDepth"] for m in maps] == ["8", "16", "16", "16", "8"]
    assert "bitDepth" not in glob and glob["fileFormat"] == "png"
    cfg, _, _ = X.readback_config(info, specs, 1024, "/o", fmt="exr")
    maps, glob = _one(cfg)
    assert [m["parameters"]["bitDepth"] for m in maps] == ["16f", "32f", "32f", "32f", "16f"]
    assert glob["fileFormat"] == "exr"
    cfg, _, _ = X.readback_config(info, specs, 1024, "/o", fmt="exr", bit_depth="32f")
    assert _one(cfg)[1]["bitDepth"] == "32f"
    with pytest.raises(ValueError, match="png cannot be written at 32f"):
        X.readback_config(info, specs, 1024, "/o", bit_depth="32f")


def test_image_headers_give_the_written_bit_depth(tmp_path):
    import fake_export as FE

    H = _load("imagehead")
    cases = {"g16.png": (FE.png_header(16, 0), "16", 1), "rgb16.png": (FE.png_header(16, 2), "16", 3),
             "rgba8.png": (FE.png_header(8, 6), "8", 4), "f.exr": (FE.exr_header(2), "32f", 3),
             "h.exr": (FE.exr_header(1, ("Y",)), "16f", 1)}
    for name, (data, depth, chans) in cases.items():
        (tmp_path / name).write_bytes(data)
        got = H.read(str(tmp_path / name))
        assert (got["bit_depth"], got["channels"]) == (depth, chans), name
    # a little-endian TIFF: 3 samples of 16 bit (BitsPerSample stored out of line), integer
    ifd = [(256, 3, 1, 4), (257, 3, 1, 4), (258, 3, 3, 8 + 2 + 4 * 12 + 4), (277, 3, 1, 3)]
    body = struct.pack("<H", len(ifd)) + b"".join(struct.pack("<HHII", t, typ, n, v) for t, typ, n, v in ifd)
    (tmp_path / "t.tif").write_bytes(b"II*\0" + struct.pack("<I", 8) + body + b"\0" * 4
                                     + struct.pack("<HHH", 16, 16, 16))
    assert H.read(str(tmp_path / "t.tif")) == {"format": "tiff", "bit_depth": "16", "channels": 3}
    (tmp_path / "x.tga").write_bytes(b"\0" * 40)
    assert H.read(str(tmp_path / "x.tga")) is None and H.read(str(tmp_path / "none.png")) is None
    rep = H.check([(str(tmp_path / "rgb16.png"), "16"), (str(tmp_path / "rgba8.png"), "16"),
                   (str(tmp_path / "x.tga"), "8"), (str(tmp_path / "f.exr"), None)])
    assert rep["checked"] == 2 and [m["written"] for m in rep["mismatches"]] == ["8"]
    assert "rgba8.png (8 bit, asked 16)" in rep["warnings"][0] and "Pillow" in rep["note"]


def test_dynamic_profiles_follow_the_texture_sets():
    _, expected, omitted = X.profile_config("document_channels", INFO, "/out")
    assert {e["file"] for e in expected if e["texture_set"] == "Glass"} == {
        "Glass_diffuse", "Glass_specular", "Glass_glossiness"}
    assert not omitted                                     # optional files are not "missing"
    _, expected, _ = X.profile_config("mesh_maps", INFO, "/out")
    assert [e["file"] for e in expected] == ["Body_ambient_occlusion"]


def test_udim_tiles_and_padding_names():
    assert X.udim_tiles([1001, 1012, [3, 0]]) == [[0, 0], [1, 1], [3, 0]]
    with pytest.raises(ValueError):
        X.udim_tiles(["tile7"])
    assert X.norm_padding("none") == "passthrough" and X.norm_padding("Dilation infinite") == "infinite"
    with pytest.raises(ValueError):
        X.norm_padding("blur")


# ---------------------------------------------------------------------------------------------
# glTF
# ---------------------------------------------------------------------------------------------
def test_materials_match_texture_sets_by_name():
    m, um, ul = G.match_materials(["Body", "glass_mat", "Wheel-L", "chrome"], ["body", "Wheel_L", "Glass", "Tyre"])
    assert m == {0: "body", 2: "Wheel_L"} and um == ["glass_mat", "chrome"] and ul == ["Glass", "Tyre"]
    m, um, ul = G.match_materials(["lambert1"], ["Hull"])
    assert m == {0: "Hull"} and not um and not ul


def test_wire_textures_and_pack_glb(tmp_path):
    (tmp_path / "m.bin").write_bytes(b"\x01\x02\x03")
    for f in ("Body_baseColor.png", "Body_occlusionRoughnessMetallic.png", "Body_normal.png"):
        (tmp_path / f).write_bytes(b"\x89PNG" + f.encode())
    gltf = {"asset": {"version": "2.0"}, "buffers": [{"uri": "m.bin", "byteLength": 3}],
            "bufferViews": [{"buffer": 0, "byteLength": 3}],
            "materials": [{"name": "Body"}, {"name": "Unused"}]}
    report = G.wire_textures(gltf, {"Body": {"baseColor": "Body_baseColor.png", "alpha": True,
                                             "orm": "Body_occlusionRoughnessMetallic.png", "ao": True,
                                             "roughness": True, "normal": "Body_normal.png"}})
    assert report["wired"] == {"Body": ["baseColor", "metallicRoughness", "occlusion", "normal"]}
    assert report["unmatched_materials"] == ["Unused"]
    body = gltf["materials"][0]
    assert body["alphaMode"] == "BLEND" and body["occlusionTexture"]["index"] == \
        body["pbrMetallicRoughness"]["metallicRoughnessTexture"]["index"]
    assert len(gltf["images"]) == 3 and G.referenced_files(gltf)[0] == "m.bin"

    data = G.pack_glb(gltf, str(tmp_path))
    assert len(data) % 4 == 0
    doc, blob = G.read_glb(data)
    assert doc["buffers"] == [{"byteLength": len(blob)}]
    assert all("uri" not in im and im["mimeType"] == "image/png" for im in doc["images"])
    v = doc["bufferViews"][doc["images"][0]["bufferView"]]
    assert blob[v["byteOffset"]:v["byteOffset"] + v["byteLength"]] == b"\x89PNGBody_baseColor.png"
    assert blob[:3] == b"\x01\x02\x03"
    assert "uri" in gltf["buffers"][0]                    # the caller's document is untouched


def test_pack_glb_refuses_non_web_images(tmp_path):
    (tmp_path / "a.tga").write_bytes(b"x")
    with pytest.raises(ValueError, match="PNG or JPEG"):
        G.pack_glb({"asset": {"version": "2.0"}, "images": [{"uri": "a.tga"}]}, str(tmp_path))


def test_glb_handles_data_uris_and_several_buffers(tmp_path):
    import base64

    gltf = {"asset": {"version": "2.0"},
            "buffers": [{"uri": "data:application/octet-stream;base64," + base64.b64encode(b"abcde").decode(),
                         "byteLength": 5}, {"uri": "two.bin", "byteLength": 2}],
            "bufferViews": [{"buffer": 0, "byteLength": 5}, {"buffer": 1, "byteLength": 2}]}
    (tmp_path / "two.bin").write_bytes(b"XY")
    doc, blob = G.read_glb(G.pack_glb(gltf, str(tmp_path)))
    assert [v["buffer"] for v in doc["bufferViews"]] == [0, 0]
    second = doc["bufferViews"][1]
    assert second["byteOffset"] % 4 == 0 and blob[second["byteOffset"]:second["byteOffset"] + 2] == b"XY"
    assert json.loads(json.dumps(doc))["asset"]["version"] == "2.0"


def test_docs_match_the_readback_depths_and_the_sandbox():
    """painter_texture_set_tools says what readback_config does (exr: the other maps at 16f,
    tiff: deep maps at 32f), and no doc says the exec sandbox cannot edit projections."""
    from substance_painter_mcp import tools_pro

    info = {"Body": {**INFO["Body"], "mesh_maps": ["curvature"]}}
    specs = ["basecolor", "height", "mesh:curvature"]
    depths = {fmt: [m["parameters"]["bitDepth"] for m in _one(X.readback_config(info, specs, 512, "/o", fmt=fmt)[0])[0]]
              for fmt in ("png", "exr", "tiff")}
    assert depths == {"png": ["8", "16", "8"], "exr": ["16f", "32f", "16f"], "tiff": ["8", "32f", "8"]}
    doc = " ".join(tools_pro.painter_texture_set_tools.__doc__.split())
    assert "16 in png, 32f in exr or tiff" in doc and "(8, or 16f in exr)" in doc
    root = Path(__file__).resolve().parents[1]
    for path in (root / "docs" / "api-findings.md", _BRIDGE / "smartmat.py"):
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert "sandbox cannot edit" not in text, path
        assert "sandbox can edit" in text, path
