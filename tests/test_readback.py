"""Read-back of Painter's maps, export configurations, batching references, undo scope.

Everything here runs without Painter: the export configs are pure data, and the read-back
is fed PNGs written by the test instead of ones exported by Painter."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
pytest.importorskip("scipy")
PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from substance_painter_mcp.surface.service import Session  # noqa: E402

from test_surface_general import quads_obj  # noqa: E402

_BRIDGE = Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_bridge_{name}", _BRIDGE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


X = _load("exportcfg")
INFO = {"Body": {"channels": ["basecolor", "roughness", "metallic", "height", "normal"],
                 "mesh_maps": ["ambient_occlusion", "curvature"], "tiles": False, "size": 2048},
        "Glass": {"channels": ["basecolor", "roughness", "opacity"], "mesh_maps": [], "tiles": True, "size": 1024}}


def test_readback_config_only_asks_for_maps_that_exist():
    cfg, expected, skipped = X.readback_config(INFO, ["basecolor", "metallic", "mesh:curvature", "virtual:Normal_OpenGL"],
                                               1024, "/out")
    assert skipped == {"Glass": ["metallic", "mesh:curvature"]}
    assert {(e["texture_set"], e["map"]) for e in expected} == {
        ("Body", "basecolor"), ("Body", "metallic"), ("Body", "mesh:curvature"), ("Body", "virtual:Normal_OpenGL"),
        ("Glass", "basecolor"), ("Glass", "virtual:Normal_OpenGL")}
    by = {e["rootPath"]: e["exportPreset"] for e in cfg["exportList"]}
    presets = {p["name"]: p for p in cfg["exportPresets"]}
    body = presets[by["Body"]]["maps"]
    assert all(m["parameters"]["paddingAlgorithm"] and m["parameters"]["sizeLog2"] == 10 for m in body)
    grey = next(m for m in body if "doc-metallic" in m["fileName"])
    assert [c["destChannel"] for c in grey["channels"]] == ["L"]
    mesh = next(m for m in body if "mesh-curvature" in m["fileName"])
    assert {c["srcMapType"] for c in mesh["channels"]} == {"meshMap"} and len(mesh["channels"]) == 3
    assert all(".$udim" in m["fileName"] for m in presets[by["Glass"]]["maps"])
    assert cfg["exportParameters"][0]["parameters"]["paddingAlgorithm"] == "infinite"


def test_match_files_handles_udims_and_windows_paths():
    _, expected, _ = X.readback_config(INFO, ["basecolor"], 512, "/out")
    files = X.match_files(["C:\\out\\Body__doc-basecolor.png", "/out/Glass__doc-basecolor.1001.png",
                           "/out/Glass__doc-basecolor.1002.png", "/out/Body__doc-basecolor_old.png"], expected)
    got = {e["texture_set"]: e["files"] for e in files}
    assert got["Body"] == {"": "C:\\out\\Body__doc-basecolor.png"}
    assert sorted(got["Glass"]) == ["1001", "1002"]


@pytest.mark.parametrize("profile", sorted(X.PROFILES))
def test_profiles_pack_only_available_channels(profile):
    cfg, expected, omitted = X.profile_config(profile, INFO, "/out")
    names = {e["file"] for e in expected}
    # no texture set has an emissive channel: the file is not written, and that is reported
    assert not any(n.lower().endswith(("emissive", "emission")) for n in names)
    assert any("emissive" in o for o in omitted["Body"])
    if any(src[2] == "metallic" for f in X.PROFILES[profile] for src in f[1]):
        assert any("metallic" in o for o in omitted["Glass"])
    for p in cfg["exportPresets"]:
        for m in p["maps"]:
            dests = [c["destChannel"] for c in m["channels"]]
            assert len(dests) == len(set(dests)), m["fileName"]
            assert "sizeLog2" not in m["parameters"] or m["parameters"]["sizeLog2"] in (10, 11)
    hits = X.verify_files([f"/out/{e['file']}.png" for e in expected[1:]], expected)
    assert [h["file"] for h in hits if not h["files"]] == [expected[0]["file"]]


def test_unknown_profile_and_map_kind_are_refused():
    with pytest.raises(ValueError, match="unknown profile"):
        X.profile_config("cryengine", INFO, "/out")
    with pytest.raises(ValueError, match="unknown map kind"):
        X.readback_config(INFO, ["baked:ao"], 512, "/out")


def test_batch_references():
    res = [{"uid": 7, "layers": [{"uid": 9}]}, "plain"]
    assert X.substitute({"uid": "$0.uid", "x": ["$0.layers.0.uid", "$1", "$notref", "cost $5"]}, res) == {
        "uid": 7, "x": [9, "plain", "$notref", "cost $5"]}
    with pytest.raises(ValueError, match="not run yet"):
        X.substitute("$3.uid", res)
    with pytest.raises(ValueError, match="no 'nope'"):
        X.substitute("$0.nope", res)
    # nested paths: list indexes and keys mix; out of range, or a key into a scalar, fails
    res = [{"inserted": [{"uid": 3, "tags": ["a", "b"]}], "0": "key"}]
    assert X.substitute(["$0.inserted.0.uid", "$0.inserted.0.tags.1", "$0.0"], res) == [
        3, "b", "key"]
    for bad, part in (("$0.inserted.1.uid", "1"), ("$0.inserted.0.uid.x", "x"),
                      ("$0.inserted.x", "x")):
        with pytest.raises(ValueError, match=f"no '{part}'"):
            X.substitute(bad, res)
    # not references: kept as text
    assert X.substitute(["$0.inserted.-1.uid", "$0.in-serted", " $0.uid"], res) == [
        "$0.inserted.-1.uid", "$0.in-serted", " $0.uid"]


def test_scope_is_reentrant_and_optional(monkeypatch):
    import types

    opened = []

    class Scoped:
        def __init__(self, name):
            opened.append(name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    pkg = types.ModuleType("substance_painter")
    ls = types.ModuleType("substance_painter.layerstack")
    ls.ScopedModification = Scoped
    pkg.layerstack = ls
    monkeypatch.setitem(sys.modules, "substance_painter", pkg)
    monkeypatch.setitem(sys.modules, "substance_painter.layerstack", ls)
    S = _load("scope")
    with S.modification("outer") as a:
        with S.modification("inner") as b:
            pass
    assert (a, b, opened) == (True, False, ["outer"])
    with S.modification("off", enabled=False) as c:
        pass
    assert c is False and opened == ["outer"]
    del ls.ScopedModification            # older Painter: plain block
    with S.modification("old") as d:
        pass
    assert d is False


def _session(tmp_path):
    p = tmp_path / "m.obj"
    p.write_text(quads_obj())
    s = Session()
    s.load(str(p), {"M": 256})
    return s


def _png(tmp_path, name, arr):
    path = str(tmp_path / name)
    Image.fromarray(arr).save(path)
    return path


def test_readback_compare_finds_what_painter_shows_differently(tmp_path):
    s = _session(tmp_path)
    doc = {"layers": [{"name": "base", "fill": {"basecolor": "#808080"}, "mask": "all"},
                      {"name": "red", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Left"]}}]}
    s.compile(doc, str(tmp_path / "out"))
    want = (np.clip(s.preview["M"][..., :3], 0, 1) * 255 + 0.5).astype(np.uint8)
    # read back at half the resolution, as a real read-back would be
    same = np.asarray(Image.fromarray(want).resize((128, 128), Image.BILINEAR))
    r = s.readback([{"texture_set": "M", "map": "basecolor", "files": {"": _png(tmp_path, "a.png", same)}}])
    assert r["compare"]["M"]["share_off"] < 0.03 and "where" not in r["compare"]["M"]
    # Painter did not refresh the red layer: the left quad is still grey there
    stale = np.full((128, 128, 3), 128, np.uint8)
    r = s.readback([{"texture_set": "M", "map": "basecolor", "files": {"": _png(tmp_path, "b.png", stale)}}])
    c = r["compare"]["M"]
    assert 0.4 < c["share_off"] < 0.6 and c["where"]["parts"] == ["Left"] and c["where"]["center"][0] < 0
    assert [b["layer"] for b in c["layers_not_showing_as_planned"]] == ["red"]
    for mode in ("painter", "difference"):
        v = s.view("top", mode, px=200, labels=False, grid=False)
        assert os.path.getsize(v["image"]) > 0


def test_baked_maps_feed_the_engine(tmp_path):
    s = _session(tmp_path)
    ao = np.zeros((64, 64), np.uint8)
    ao[:, 32:] = 255                                  # right half of UV space open, left half occluded
    with pytest.raises(Exception, match="has not been read back"):
        s.compile({"layers": [{"name": "c", "fill": {"basecolor": "#ffffff"},
                               "mask": {"baked": "ambient_occlusion"}}]}, str(tmp_path / "o0"))
    doc = {"layers": [{"name": "c", "fill": {"basecolor": "#ffffff"}, "mask": {"cavity": {}}}]}
    before = s.compile(doc, str(tmp_path / "o1"))["layers"][0]["coverage"].get("M", 0.0)
    r = s.readback([{"texture_set": "M", "map": "mesh:ambient_occlusion", "files": {"": _png(tmp_path, "ao.png", ao)}}])
    assert "engine" in r
    at = s.atlases["M"]
    v = at.cache[("baked", "ambient_occlusion")]
    assert v.shape == (at.N,) and 0.4 < v.mean() < 0.6
    after = s.compile(doc, str(tmp_path / "o2"))
    assert not after["layers"][0].get("cached")       # the bake invalidated the cached mask
    assert abs(after["layers"][0]["coverage"]["M"] - before) > 0.2
    direct = s.compile({"layers": [{"name": "d", "fill": {"basecolor": "#ffffff"},
                                    "mask": {"baked": "ambient_occlusion"}}]}, str(tmp_path / "o3"))
    assert 0.3 < direct["layers"][0]["coverage"]["M"] < 0.7


def test_position_map_confirms_or_refutes_the_atlas(tmp_path):
    s = _session(tmp_path)
    at = s.atlases["M"]
    lo, hi = s.mesh.V.min(0), s.mesh.V.max(0)

    def bake(flip_v=False):
        # Painter-style position map: world position normalised by the bounding box, axes permuted
        pos = at.image(np.zeros(at.N)).reshape(at.res, at.res)
        img = np.zeros((at.res, at.res, 3), np.float32)
        norm = (at.P - lo) / np.maximum(hi - lo, 1e-9)
        for c, axis in enumerate((2, 0, 1)):
            pos = at.image(norm[:, axis])
            img[..., c] = pos
        if flip_v:
            img = img[::-1]
        return _png(tmp_path, f"pos{int(flip_v)}.png", (img * 255 + 0.5).astype(np.uint8))

    good = s.readback([{"texture_set": "M", "map": "mesh:position", "files": {"": bake()}}])
    c = good["atlas_vs_painter_position"]["M"]
    assert c["agrees"] and c["median_error"] < 0.005
    bad = s.readback([{"texture_set": "M", "map": "mesh:position", "files": {"": bake(True)}}])
    c = bad["atlas_vs_painter_position"]["M"]
    assert not c["agrees"] and "reload" in c["meaning"]


def test_openpbr_channel_names_map_to_export_names():
    # Painter 12 lists SpecularRoughness / BaseMetalness; the export wants roughness / metallic
    assert X.doc_map_name("ChannelType.SpecularRoughness") == "roughness"
    assert X.doc_map_name("BaseMetalness") == "metallic"
    assert X.doc_map_name("EmissionColor") == "emissive"
    assert X.doc_map_name("BaseColor") == "basecolor"


def test_preview_blends_colour_in_linear_light_like_painter(tmp_path):
    from substance_painter_mcp.surface import compose as C

    s = _session(tmp_path)
    doc = {"layers": [{"name": "black", "fill": {"basecolor": "#000000", "roughness": 0.0}, "mask": "all"},
                      {"name": "half", "fill": {"basecolor": "#ffffff", "roughness": 1.0},
                       "mask": {"scale": ["all", 0.5]}}]}
    res = s.compile(doc, str(tmp_path / "o"))
    at = s.atlases["M"]
    v = s.preview["M"].reshape(-1, 4)[at.vflat][at.INS]
    assert np.allclose(v[:, :3], C.linear_to_srgb(0.5), atol=0.01)      # 0.735, not 0.5
    rough = C.flatten(res, s.atlases, channel="roughness")["M"].reshape(-1, 3)[at.vflat][at.INS]
    assert np.allclose(rough, 0.5, atol=0.01)                            # data channels as is


def test_faceted_baked_normals_make_facing_a_bitmap(tmp_path):
    from substance_painter_mcp.surface.service import compile_native

    S = Session()
    p = tmp_path / "q.obj"
    p.write_text(quads_obj())
    S.load(str(p))
    key, at = next(iter(S.atlases.items()))
    scene = {"center": [0, 0, 0], "radius": 100.0, "meshes": {key: list(S.mesh.parts)}}
    doc = {"layers": [{"name": "Top", "fill": {"basecolor": "#808080"},
                       "mask": {"facing": {"dir": [0, 1, 0], "lo": 0, "hi": 1}}}]}
    kinds = lambda p: [e["kind"] for e in p["layers"][0]["effects"]]  # noqa: E731
    assert kinds(compile_native(S, doc, scene, str(tmp_path / "a"))) == ["generator"]
    S.baked_health["world_space_normals"] = {key: {"agrees": False, "p90_deg": 20.0}}
    plan = compile_native(S, doc, scene, str(tmp_path / "b"))
    assert kinds(plan) == ["bitmap"] and plan["notes"][0]["facing"] == "painted as a bitmap"
    assert kinds(compile_native(S, dict(doc, native_terms=["facing"]), scene, str(tmp_path / "c"))) == ["generator"]


def test_soft_masks_can_be_16_bit_and_read_back_either_way(tmp_path):
    from substance_painter_mcp.surface import fields as F

    s = _session(tmp_path)
    doc = {"mask_bits": "auto", "layers": [
        {"name": "fade", "fill": {"basecolor": "#000000"}, "mask": {"gradient": {"start": [-10, 0, 0], "end": [10, 0, 0]}}},
        {"name": "hard", "fill": {"basecolor": "#ffffff"}, "mask": {"parts": ["Left"]}}]}
    res = s.compile(doc, str(tmp_path / "o"))
    fade, hard = (Image.open(L["masks"]["M"]) for L in res["layers"])
    assert fade.mode == "I;16" and hard.mode == "L"
    at = s.atlases["M"]
    g = F.read_mask(res["layers"][0]["masks"]["M"]).reshape(-1)[at.vflat][at.INS]
    q = np.round(g * 65535).astype(int)
    assert (q % 257 != 0).mean() > 0.9                         # values 8 bit cannot hold
    assert 0.45 < g.mean() < 0.55
    assert s.preview["M"].shape[-1] == 4                       # preview still builds from 16-bit masks
    assert F.mask_bits(np.array([0.0, 1.0] * 50), 8) == 8 and F.mask_bits(np.array([0.5] * 10), 16) == 16


def test_resend_skips_unchanged_masks(tmp_path):
    s = _session(tmp_path)
    doc = {"layers": [{"name": "a", "fill": {"basecolor": "#808080"}, "mask": {"parts": ["Left"]}},
                      {"name": "b", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Right"]}}]}
    res = s.plan_apply(s.compile(doc, str(tmp_path / "o1")))
    assert not any("unchanged" in L for L in res["layers"])          # nothing installed yet
    s.remember({"layers": [{"name": L["name"], "texture_sets": {"M": 10 + i}}
                           for i, L in enumerate(res["layers"])]}, res)
    doc["layers"][1]["fill"]["basecolor"] = "#00ff00"                   # colour only
    doc["layers"][0]["mask"] = {"parts": ["Right"]}                    # mask changed
    res = s.plan_apply(s.compile(doc, str(tmp_path / "o2")))
    a, b = res["layers"]
    assert "unchanged" not in a
    assert b["unchanged"] == ["M"] and b["fill_changed"] is True


def test_fill_only_resend_says_the_fill_was_updated(tmp_path):
    """A re-send that changed only the fill reported "cached": true (and the plugin "kept"),
    which read as "nothing changed" although Painter's fill was updated."""
    from substance_painter_mcp.surface.service import layer_report

    s = _session(tmp_path)
    doc = {"layers": [{"name": "a", "fill": {"basecolor": "#808080"}, "mask": {"parts": ["Left"]}},
                      {"name": "b", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Right"]}},
                      # not a's mask: identical masks in one document may share one compile
                      {"name": "c", "fill": {"basecolor": "#0000ff"}, "mask": {"not_parts": ["Right"]}}]}
    res = s.plan_apply(s.compile(doc, str(tmp_path / "o1")))
    assert [layer_report(L, True)["painter"] for L in res["layers"]] == ["installed"] * 3
    assert {layer_report(L, True)["mask"] for L in res["layers"]} == {"compiled"}
    s.remember({"layers": [{"name": L["name"], "texture_sets": {"M": 10 + i}}
                           for i, L in enumerate(res["layers"])]}, res)
    doc["layers"][1]["fill"]["basecolor"] = "#00ff00"                   # b: colour only
    doc["layers"][2]["mask"] = {"not_parts": ["Left"]}                 # c: mask only
    res = s.plan_apply(s.compile(doc, str(tmp_path / "o2")))
    a, b, c = (layer_report(L, True) for L in res["layers"])
    assert a["mask"].startswith("reused") and a["painter"].startswith("unchanged")
    assert b["mask"].startswith("reused") and b["painter"] == "fill updated, mask image unchanged (not re-imported)"
    assert c["mask"] == "compiled" and c["painter"] == "mask image replaced"
    assert "painter" not in layer_report(res["layers"][0], False)
    assert "cached" not in a


def test_painter_report_says_when_the_plugin_relinked_or_remade_the_layer(tmp_path):
    """The "painter" report came from the session's records alone: a layer deleted or moved in
    Painter's UI was re-made or relinked by the plugin, yet reported "unchanged"."""
    from substance_painter_mcp.surface.service import layer_report

    s = _session(tmp_path)
    doc = {"layers": [{"name": "a", "fill": {"basecolor": "#808080"}, "mask": {"parts": ["Left"]}},
                      {"name": "b", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Right"]}},
                      {"name": "c", "fill": {"basecolor": "#0000ff"}, "mask": {"not_parts": ["Right"]}},
                      {"name": "d", "fill": {"basecolor": "#00ff00"}, "mask": "all"}]}
    res = s.plan_apply(s.compile(doc, str(tmp_path / "o1")))
    s.remember({"layers": [{"name": L["name"], "texture_sets": {"M": 10 + i}}
                           for i, L in enumerate(res["layers"])]}, res)
    doc["layers"][1]["fill"]["basecolor"] = "#00ff00"                   # b: colour only
    res = s.plan_apply(s.compile(doc, str(tmp_path / "o2")))
    assert [L.get("unchanged") for L in res["layers"]] == [["M"]] * 4
    painter = [  # what surface.apply answers when a was deleted, b and c moved, d left alone
        {"name": "a", "texture_sets": {"M": 30},
         "recreated": {"M": "layer 10 no longer exists: a new layer was made"}},
        {"name": "b", "texture_sets": {"M": 31}, "relinked": {"M": {"from": 11, "to": 31}},
         "fill_updated": ["M"], "mask_image_kept": ["M"]},
        {"name": "c", "texture_sets": {"M": 32}, "relinked": {"M": {"from": 12, "to": 32}},
         "mask_image_kept": ["M"]},
        {"name": "d", "texture_sets": {"M": 13}, "mask_image_kept": ["M"]}]
    a, b, c, d = (layer_report(L, True, e)["painter"] for L, e in zip(res["layers"], painter, strict=True))
    assert a == "installed anew (layer 10 no longer exists: a new layer was made)"
    assert b == ("fill updated, mask image unchanged (not re-imported); relinked: layer 11 is now "
                 "layer 31 (moved or re-made in Painter)")
    assert c.startswith("unchanged") and c.endswith("relinked: layer 12 is now layer 32 (moved or re-made in Painter)")
    assert d.startswith("unchanged") and "relinked" not in d
    # a layer planned unchanged that the plugin did not keep (no uid to follow) was made anew
    assert layer_report(res["layers"][3], True, {"name": "d", "texture_sets": {"M": 40}})["painter"] == \
        "installed anew (the layer was no longer in Painter)"
    # another layer's answer is never used
    assert layer_report(res["layers"][3], True, painter[0])["painter"].startswith("unchanged")


def test_layers_carry_a_mask_effect_name_that_says_what_they_hold(tmp_path):
    from substance_painter_mcp.surface.compose import describe_mask

    s = _session(tmp_path)
    doc = {"layers": [{"name": "a", "mask": {"parts": ["Left"]}},
                      {"name": "b", "mask": {"union": [{"disc": {"center": [5, 0, 5], "radius": 1}},
                                                       {"text": {"text": "XZ123", "center": [5, 0, 5],
                                                                 "right": [1, 0, 0], "up": [0, 0, -1], "height": 2}}]}}]}
    a, b = s.compile(doc, str(tmp_path / "o"))["layers"]
    assert a["effect_name"] == "parts [Left] (bitmap)"
    assert b["effect_name"] == "union of disc at [5.0, 0.0, 5.0], text 'XZ123' (bitmap)"
    assert describe_mask({"invert": {"decal": {"image": "/x/logo.png"}}}) == "invert of decal logo.png"
    assert describe_mask({"levels": [{"noise": {"scale": 3}}, 0.4, 0.6]}) == "levels of noise"


def test_clay_views_point_to_the_baked_detail_they_cannot_show(tmp_path):
    """Text placed from clay views crossed pockets that exist only in the baked normal map:
    clay / parts views now say so, and where the detail can be seen, when there is a bake."""
    p = tmp_path / "m.obj"
    p.write_text(quads_obj())
    s = Session()
    s.load(str(p), {"M": 128})
    assert "baked_detail" not in s.view("top", "clay", px=200)          # nothing baked: no hint
    s.load(str(p), {"M": 128}, baked_mesh_maps={"M": ["curvature", "normal_base"]})
    hint = s.view("top", "clay", px=200)["baked_detail"]
    assert "low-poly" in hint and 'maps_json=["mesh:curvature"]' in hint and "M has baked maps" in hint
    assert "baked_detail" in s.view("top", "parts", px=200)
    s.load(str(p), {"M": 128}, baked_mesh_maps={"M": ["normal_base"]})
    assert "bake curvature" in s.view("top", "clay", px=200)["baked_detail"]
    s.painter["mesh:curvature"] = {"M": np.zeros((8, 8), np.float32)}  # read back already
    hint = s.view("top", "clay", px=200)["baked_detail"]
    assert 'channel="mesh:curvature"' in hint and "readback" not in hint
    s.painter["basecolor"] = {"M": np.zeros((8, 8, 3), np.float32)}
    assert "baked_detail" not in s.view("top", "painter", px=200)

@pytest.mark.parametrize("factor", [2, 0.5])
def test_readback_at_another_size_than_the_atlas(tmp_path, factor):
    """painter_surface_readback(size=2048) on a 1024 atlas failed with "index 1066 is out of
    bounds for axis 0 with size 1024" (the baked occlusion's seam check)."""
    s = _session(tmp_path)
    at = s.atlases["M"]
    size = int(at.res * factor)
    s.compile({"layers": [{"name": "base", "fill": {"basecolor": "#808080"}, "mask": "all"},
                          {"name": "red", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Left"]}}]},
              str(tmp_path / "out"))
    colour = (np.clip(s.preview["M"][..., :3], 0, 1) * 255 + 0.5).astype(np.uint8)
    lo, hi = s.mesh.V.min(0), s.mesh.V.max(0)
    pos = np.stack([at.image(((at.P - lo) / np.maximum(hi - lo, 1e-9))[:, a]) for a in range(3)], -1)
    ao = at.image(np.full(at.N, 0.8, np.float32))
    maps = {"basecolor": colour, "mesh:ambient_occlusion": (ao * 255 + 0.5).astype(np.uint8),
            "mesh:curvature": np.full(ao.shape, 128, np.uint8), "mesh:position": (pos * 255 + 0.5).astype(np.uint8)}
    files = []
    for spec, arr in maps.items():
        img = Image.fromarray(arr).resize((size, size), Image.BILINEAR)
        files.append({"texture_set": "M", "map": spec,
                      "files": {"": _png(tmp_path, spec.replace(":", "_") + ".png", np.asarray(img))}})
    r = s.readback(files)
    assert sorted(r["maps"]) == sorted(maps)
    assert r["baked_occlusion_seams"]["M"]["agrees"]
    assert r["atlas_vs_painter_position"]["M"]["agrees"]
    assert r["compare"]["M"]["share_off"] < 0.03
    v = s.view("top", "painter", px=200, labels=False, grid=False)
    assert os.path.getsize(v["image"]) > 0


def test_readback_size_must_be_a_power_of_two():
    from substance_painter_mcp import server

    fn = getattr(server.painter_surface_readback, "fn", server.painter_surface_readback)
    for bad in (2000, 0, 16384, True):
        assert "power of two" in json.loads(fn(size=bad)[0])["error"]
    assert "power of two" not in json.loads(fn(size=2048)[0])["error"]   # refused later: no mesh loaded


def test_compare_leaves_out_layers_deleted_since_painted(tmp_path):
    """Live: helper and test layers deleted in Painter after painting showed as "not showing as
    planned" (share 1.0), noise that hid the real differences."""
    s = _session(tmp_path)
    s.compile({"layers": [{"name": "base", "fill": {"basecolor": "#808080"}, "mask": "all"},
                          {"name": "TEST text", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Left"]}}]},
              str(tmp_path / "out"))
    grey = _png(tmp_path, "grey.png", np.full((128, 128, 3), 128, np.uint8))   # what Painter shows now
    maps = [{"texture_set": "M", "map": "basecolor", "files": {"": grey}}]
    c = s.readback(maps)["compare"]["M"]
    assert [b["layer"] for b in c["layers_not_showing_as_planned"]] == ["TEST text"]
    c = s.readback(maps, gone={"TEST text": ["M"]})["compare"]["M"]
    assert c["deleted_since_painted"] == ["TEST text"] and "layers_not_showing_as_planned" not in c
    assert c["share_off"] < 0.03 and "where" not in c
    # a layer deleted in another texture set only does not change this one
    c = s.readback(maps, gone={"TEST text": ["Other"]})["compare"]["M"]
    assert "deleted_since_painted" not in c and c["layers_not_showing_as_planned"]


def test_readback_tool_asks_painter_which_painted_layers_are_gone(tmp_path, monkeypatch):
    from substance_painter_mcp import server

    s = _session(tmp_path)
    res = s.compile({"layers": [{"name": "base", "fill": {"basecolor": "#808080"}, "mask": "all"},
                                {"name": "TEST text", "fill": {"basecolor": "#ff0000"}, "mask": {"parts": ["Left"]}},
                                {"name": "never installed", "fill": {"basecolor": "#00ff00"},
                                 "mask": {"parts": ["Right"]}}]}, str(tmp_path / "out"))
    s.remember({"layers": [{"name": "base", "texture_sets": {"M": 10}},
                           {"name": "TEST text", "texture_sets": {"M": 11}}]}, res)
    grey = _png(tmp_path, "grey.png", np.full((128, 128, 3), 128, np.uint8))
    asked = []

    def raw(op, params, timeout=None):
        if op == "export.maps":
            return {"maps": [{"texture_set": "M", "map": "basecolor", "files": {"": grey}}]}, ""
        assert op == "surface.find"
        asked.append(params)
        return {"layers": [{"name": "base", "found": {"M": 20}, "missing": [], "ambiguous": []},
                           {"name": "TEST text", "found": {}, "missing": ["M"], "ambiguous": []}]}, ""

    monkeypatch.setattr(server, "_call_raw", raw)
    monkeypatch.setattr(server, "_surface", lambda: s)
    fn = getattr(server.painter_surface_readback, "fn", server.painter_surface_readback)
    out = json.loads(fn(maps_json=["basecolor"], view=None)[0])
    # only layers that were installed are asked about, with the uids the engine holds
    assert asked == [{"layers": [{"name": "base", "texture_sets": ["M"], "layer_uids": {"M": 10}},
                                 {"name": "TEST text", "texture_sets": ["M"], "layer_uids": {"M": 11}}]}]
    c = out["compare"]["M"]
    assert c["deleted_since_painted"] == ["TEST text"]
    assert [b["layer"] for b in c.get("layers_not_showing_as_planned", [])] == ["never installed"]
    assert s.layer_uids["base"] == {"M": 20}                   # a moved layer is followed
