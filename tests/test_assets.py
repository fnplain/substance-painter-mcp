"""Asset search, download, staging and apply, offline.

The API answers below are trimmed copies of real responses from api.polyhaven.com and
ambientcg.com/api/v3 (captured 2026-12-11), so the parsing is checked against the real shapes.
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from substance_painter_mcp.assets import fetch, local, net, sources
from substance_painter_mcp.assets.maps import role_of, score

PH_FILES = {
    "blend": {"2k": {"blend": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/blend/2k/rusty_painted_metal/rusty_painted_metal_2k.blend",
                               "md5": "7b71791230e807724546bd4798b1664f", "size": 214502}}},
    "AO": {"1k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/1k/rusty_painted_metal/rusty_painted_metal_ao_1k.jpg", "md5": "a", "size": 10}},
           "2k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_ao_2k.jpg", "md5": "b", "size": 20}}},
    "arm": {"2k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_arm_2k.jpg", "md5": "c", "size": 20}}},
    "Diffuse": {"2k": {"exr": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/exr/2k/rusty_painted_metal/rusty_painted_metal_diff_2k.exr", "md5": "d0", "size": 99},
                       "jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_diff_2k.jpg", "md5": "d", "size": 20},
                       "png": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/png/2k/rusty_painted_metal/rusty_painted_metal_diff_2k.png", "md5": "d2", "size": 50}},
                "4k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/4k/rusty_painted_metal/rusty_painted_metal_diff_4k.jpg", "md5": "e", "size": 80}}},
    "Displacement": {"2k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_disp_2k.jpg", "md5": "f", "size": 20},
                            "png": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/png/2k/rusty_painted_metal/rusty_painted_metal_disp_2k.png", "md5": "g", "size": 20}}},
    "nor_dx": {"2k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_nor_dx_2k.jpg", "md5": "h", "size": 20}}},
    "nor_gl": {"2k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_nor_gl_2k.jpg", "md5": "i", "size": 20}}},
    "Rough": {"2k": {"jpg": {"url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_painted_metal/rusty_painted_metal_rough_2k.jpg", "md5": "j", "size": 20}}},
    "gltf": {"2k": {"gltf": {"url": "https://dl.polyhaven.org/x.gltf", "md5": "k", "size": 1}}},
    "mtlx": {"2k": {"mtlx": {"url": "https://dl.polyhaven.org/x.mtlx", "md5": "l", "size": 1}}},
}

PH_CATALOGUE = {
    "rusty_painted_metal": {"name": "Rusty Painted Metal", "type": 1, "tags": ["rust", "paint", "metal", "worn"],
                            "categories": ["metal"], "category": "Metal/Painted",
                            "max_resolution": [8192, 8192],
                            "thumbnail_url": "https://cdn.polyhaven.com/asset_img/thumbs/rusty_painted_metal.png?width=256"},
    "painted_metal_shutter": {"name": "Painted Metal Shutter", "type": 1, "tags": ["shutter", "paint"],
                              "category": "Metal/Painted", "max_resolution": [4096, 4096]},
    "forest_floor": {"name": "Forest Floor", "type": 1, "tags": ["leaves", "ground"], "category": "Ground"},
}

PH_SEARCH = {"query": "painted metal", "type": "textures", "total": 253, "considered": 875,
             "results": [{"slug": "painted_metal_shutter", "score": 0.5819},
                         {"slug": "rusty_painted_metal", "score": 0.5814},
                         {"slug": "rusty_metal_grid", "score": 0.5777}]}

ACG_METAL027 = {
    "id": "Metal027",
    "downloads": [
        {"attributes": "1K-JPG", "extension": "zip", "url": "https://ambientcg.com/get?file=Metal027_1K-JPG.zip", "size": 6311401},
        {"attributes": "2K-JPG", "extension": "zip", "url": "https://ambientcg.com/get?file=Metal027_2K-JPG.zip", "size": 24858268},
        {"attributes": "4K-JPG", "extension": "zip", "url": "https://ambientcg.com/get?file=Metal027_4K-JPG.zip", "size": 100427445},
        {"attributes": "2K-PNG", "extension": "zip", "url": "https://ambientcg.com/get?file=Metal027_2K-PNG.zip", "size": 62105487},
    ],
    "tags": ["27", "black", "covered", "metal", "painted", "powder", "steel"],
    "thumbnails": {"256-JPG-242424": "https://acg-media.struffelproductions.com/file/ambientCG-Web/media/thumbnail/256-JPG-242424/Metal027.jpg"},
    "maps": ["color", "displacement", "normal", "roughness", "metalness"],
}
ACG_SUBSTANCE = {
    "id": "MetalSubstance009",
    "downloads": [{"attributes": "COMPILED", "extension": "sbsar",
                   "url": "https://ambientcg.com/get?file=MetalSubstance009_COMPILED.sbsar", "size": 4017770}],
    "tags": ["copper", "metal", "oxidized", "rust", "substance"],
    "thumbnails": {"256-PNG": "https://acg-media.struffelproductions.com/file/ambientCG-Web/media/thumbnail/256-PNG/MetalSubstance009.png"},
    "maps": [],
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SP_MCP_ASSET_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SP_MCP_PAINTER_LIBRARY", str(tmp_path / "painter_assets"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("SP_MCP_LIBRARY_DIRS", raising=False)
    (tmp_path / "home").mkdir()
    local._INDEX.update(at=0.0, items=[])
    yield tmp_path


# ---------------------------------------------------------------------------
# names and matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name,asset,role", [
    ("rusty_painted_metal_nor_gl_2k.jpg", "rusty_painted_metal", "normal_gl"),
    ("rusty_painted_metal_nor_dx_2k.jpg", "", "normal_dx"),
    ("rusty_painted_metal_diff_2k.jpg", "", "basecolor"),
    ("rusty_painted_metal_ao_2k.jpg", "", "ao"),
    ("rusty_painted_metal_arm_2k.jpg", "", "arm"),
    ("Metal027_2K-JPG_Color.jpg", "Metal027", "basecolor"),
    ("Metal027_2K-JPG_NormalGL.jpg", "", "normal_gl"),
    ("Metal027_2K-JPG_NormalDX.jpg", "", "normal_dx"),
    ("Metal027_2K-JPG_Roughness.jpg", "", "roughness"),
    ("Metal027_2K-JPG_Metalness.jpg", "", "metallic"),
    ("Metal027_2K-JPG_Displacement.jpg", "", "height"),
    ("Metal027_2K-JPG_AmbientOcclusion.jpg", "", "ao"),
    ("WoodFloorRoughness.png", "", "roughness"),
    ("Diffuse", "", "basecolor"), ("nor_gl", "", "normal_gl"), ("Rough", "", "roughness"),
    ("Displacement", "", "height"), ("AO", "", "ao"), ("arm", "", "arm"),
    ("blend", "", None), ("gltf", "", None), ("mtlx", "", None),
    ("Metal027.png", "", None),  # the zip's preview image, not a metalness map
    ("Metal027_PREVIEW.jpg", "", None),
    ("brick_bump_2k.jpg", "", None),
])
def test_role_of(name, asset, role):
    assert role_of(name, asset) == role


def test_score_prefers_names_over_tags():
    assert score("worn painted metal", "Worn Painted Metal Panels") == 1.0
    assert score("rusty metal", "Corrugated Sheet", ["rusted", "metal"]) == pytest.approx(0.6)
    assert score("rusty metal", "Forest Floor", ["leaves"]) == 0.0
    assert score("", "anything") == 0.0


# ---------------------------------------------------------------------------
# Poly Haven
# ---------------------------------------------------------------------------


def test_ph_choose_files_resolution_and_formats():
    got = sources.ph_choose_files(PH_FILES, "material", "2k", "auto", "rusty_painted_metal")
    assert set(got) == {"basecolor", "roughness", "normal_gl", "normal_dx", "height", "ao", "arm"}
    assert got["basecolor"]["url"].endswith("_diff_2k.jpg")
    assert got["height"]["url"].endswith("_disp_2k.png")  # 16-bit height preferred
    assert got["ao"]["resolution"] == "2k"
    # asking for 8k takes the biggest at or below it; asking for 512 takes the smallest
    assert sources.ph_choose_files(PH_FILES, "material", "8k")["basecolor"]["resolution"] == "4k"
    assert sources.ph_choose_files(PH_FILES, "material", "0k")["ao"]["resolution"] == "1k"
    assert sources.ph_choose_files(PH_FILES, "material", "2k", "png")["basecolor"]["url"].endswith(".png")


def test_ph_hdri_choice():
    files = {"hdri": {"1k": {"hdr": {"url": "https://dl.polyhaven.org/a_1k.hdr", "size": 1}},
                      "4k": {"exr": {"url": "https://dl.polyhaven.org/a_4k.exr", "size": 2}}}}
    assert sources.ph_choose_files(files, "hdri", "4k")["hdri"]["url"].endswith("a_4k.exr")


def _fake_json(routes):
    def get_json(url, params=None, timeout=25, cache_seconds=0):
        for key, value in routes.items():
            if url.endswith(key) or key in url:
                return value(params) if callable(value) else value
        raise net.NetError(f"no route for {url}")
    return get_json


def test_polyhaven_search_ranks_and_credits(monkeypatch):
    monkeypatch.setattr(net, "get_json", _fake_json({"/assets": PH_CATALOGUE, "/search": PH_SEARCH}))
    got = sources.polyhaven_search("rusty painted metal", "material", 5)
    assert [c["id"] for c in got] == ["polyhaven:rusty_painted_metal", "polyhaven:painted_metal_shutter"]
    assert got[0]["license"] == "CC0" and "Poly Haven" in got[0]["credit"]
    assert got[0]["max_resolution"] == "8k"


def test_polyhaven_search_falls_back_to_keywords(monkeypatch):
    def search(_):
        raise net.NetError("503")
    monkeypatch.setattr(net, "get_json", _fake_json({"/assets": PH_CATALOGUE, "/search": search}))
    got = sources.polyhaven_search("rusty metal", "material", 5)
    assert got[0]["id"] == "polyhaven:rusty_painted_metal"
    assert all(c["id"] != "polyhaven:forest_floor" for c in got)


# ---------------------------------------------------------------------------
# ambientCG
# ---------------------------------------------------------------------------


def test_ambientcg_relaxes_long_queries(monkeypatch):
    asked = []

    def assets(params):
        asked.append(params["q"])
        return {"assets": [ACG_METAL027]} if params["q"] == "paint metal" else {"assets": []}
    monkeypatch.setattr(net, "get_json", _fake_json({"/api/v3/assets": assets}))
    got = sources.ambientcg_search("worn painted metal", "material", 5)
    assert asked[:2] == ["wear paint metal", "paint metal"]
    assert got[0]["id"] == "ambientcg:Metal027"
    assert got[0]["thumbnail"].endswith("256-JPG-242424/Metal027.jpg")


def test_acg_download_choice():
    assert sources.acg_choose_download(ACG_METAL027, "2k")["attributes"] == "2K-JPG"
    assert sources.acg_choose_download(ACG_METAL027, "8k")["attributes"] == "4K-JPG"
    assert sources.acg_choose_download(ACG_METAL027, "2k", "png")["attributes"] == "2K-PNG"
    assert sources.acg_choose_download(ACG_SUBSTANCE, "2k")["extension"] == "sbsar"
    with pytest.raises(net.NetError):
        sources.acg_choose_download(ACG_METAL027, "2k", "exr")


def test_adobe_link_is_a_search_url_only():
    link = sources.adobe_link("worn painted metal")
    assert link["search_url"] == ("https://substance3d.adobe.com/assets/allassets?assetType=SubstanceMaterial"
                                  "&q=worn%20painted%20metal&sort=-searchScore")
    assert "6.6" in link["why_no_direct_download"]


# ---------------------------------------------------------------------------
# downloads
# ---------------------------------------------------------------------------


def test_download_refuses_unknown_hosts_and_big_files(tmp_path):
    with pytest.raises(net.NetError, match="not a known asset host"):
        net.download("https://evil.example.com/x.jpg", tmp_path / "x.jpg")
    with pytest.raises(net.NetError, match="not a known asset host"):
        net.download("http://dl.polyhaven.org/x.jpg", tmp_path / "x.jpg")  # not https
    with pytest.raises(net.NetError, match="above the"):
        net.download("https://dl.polyhaven.org/x.jpg", tmp_path / "x.jpg", size=10**10)
    assert net._host_ok("https://acg-media.struffelproductions.com/a.jpg", net.DOWNLOAD_HOSTS)
    assert not net._host_ok("https://polyhaven.org.evil.com/a.jpg", net.DOWNLOAD_HOSTS)


def test_fetch_polyhaven_writes_manifest_and_reuses(monkeypatch, isolated):
    monkeypatch.setattr(net, "get_json", _fake_json({"/files/": PH_FILES, "/assets": PH_CATALOGUE}))
    fetched = []

    def download(url, dest, size=None, md5=None, max_bytes=0, timeout=0):
        fetched.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")
        return dest
    monkeypatch.setattr(net, "download", download)
    man = fetch.fetch("polyhaven:rusty_painted_metal", "2k")
    assert man["kind"] == "material" and man["license"] == "CC0"
    assert man["normal_format"] == "OpenGL"
    assert {"basecolor", "roughness", "normal_gl", "height"} <= set(man["maps"])
    assert Path(man["manifest_path"]).is_file()
    n = len(fetched)
    again = fetch.fetch("polyhaven:rusty_painted_metal", "2k")
    assert again["reused"] and len(fetched) == n
    # the download now shows up as a local asset
    hits = local.search("rusty painted metal", "material")
    assert hits and hits[0]["id"] == "polyhaven:rusty_painted_metal" and hits[0]["where"] == "downloaded"


def test_fetch_polyhaven_respects_size_limit(monkeypatch):
    big = json.loads(json.dumps(PH_FILES))
    big["Diffuse"]["2k"]["jpg"]["size"] = 900 * 1024 * 1024
    monkeypatch.setattr(net, "get_json", _fake_json({"/files/": big, "/assets": PH_CATALOGUE}))
    with pytest.raises(net.NetError, match="max_mb"):
        fetch.fetch("polyhaven:rusty_painted_metal", "2k", max_mb=100)


def _zip_bytes(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            z.writestr(n, b"img")
    return buf.getvalue()


def test_fetch_ambientcg_zip_extracts_maps_safely(monkeypatch, isolated):
    monkeypatch.setattr(net, "get_json", _fake_json({"/api/v3/assets": {"assets": [ACG_METAL027]}}))
    payload = _zip_bytes(["Metal027_2K-JPG_Color.jpg", "Metal027_2K-JPG_NormalGL.jpg",
                          "Metal027_2K-JPG_NormalDX.jpg", "Metal027_2K-JPG_Roughness.jpg",
                          "Metal027_2K-JPG_Metalness.jpg", "Metal027_2K-JPG_Displacement.jpg",
                          "Metal027.png", "Metal027_2K-JPG.mtlx", "../escape_Color.jpg"])

    def download(url, dest, size=None, md5=None, max_bytes=0, timeout=0):
        assert url.endswith("Metal027_2K-JPG.zip")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest
    monkeypatch.setattr(net, "download", download)
    man = fetch.fetch("ambientcg:Metal027", "2k")
    assert man["kind"] == "material" and man["resolution"] == "2k"
    assert set(man["maps"]) == {"basecolor", "normal_gl", "normal_dx", "roughness", "metallic", "height"}
    folder = Path(man["manifest_path"]).parent
    assert not (folder.parent / "escape_Color.jpg").exists()
    assert not list(folder.glob("*.zip"))


def test_fetch_ambientcg_substance(monkeypatch):
    monkeypatch.setattr(net, "get_json", _fake_json({"/api/v3/assets": {"assets": [ACG_SUBSTANCE]}}))

    def download(url, dest, size=None, md5=None, max_bytes=0, timeout=0):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"sbsar")
        return dest
    monkeypatch.setattr(net, "download", download)
    man = fetch.fetch("ambientcg:MetalSubstance009")
    assert man["kind"] == "substance" and man["sbsar"].endswith("MetalSubstance009_COMPILED.sbsar")


def test_fetch_refuses_adobe():
    with pytest.raises(ValueError, match="only polyhaven and ambientcg"):
        fetch.fetch("adobe:abc")


# ---------------------------------------------------------------------------
# local library
# ---------------------------------------------------------------------------


def test_local_index_and_staging(isolated):
    lib = isolated / "painter_assets"
    (lib / "materials").mkdir(parents=True)
    (lib / "materials" / "Worn_Painted_Metal_Panels.sbsar").write_bytes(b"s")
    (lib / "smart-materials").mkdir()
    (lib / "smart-materials" / "Steel Painted Worn.spsm").write_bytes(b"s")
    (lib / "generators").mkdir()
    (lib / "generators" / "metal_edge_wear.sbsar").write_bytes(b"s")
    dl = isolated / "home" / "Downloads"
    dl.mkdir()
    (dl / "chipped_painted_metal.sbsar").write_bytes(b"s")
    (dl / "holiday.jpg").write_bytes(b"s")  # not an asset, never indexed

    hits = local.search("worn painted metal", "material", refresh=True)
    names = [h["name"] for h in hits]
    assert names[0] in ("Worn Painted Metal Panels", "Steel Painted Worn")
    assert "chipped painted metal" in names
    assert all(h["kind"] != "generator" for h in hits)
    assert local.search("painted metal", "smart_material")[0]["kind"] == "smart_material"
    assert not any("holiday" in str(i.get("path")) for i in local.index())

    src = isolated / "x_diff_2k.jpg"
    src.write_bytes(b"img")
    man = {"id": "polyhaven:x", "maps": {"basecolor": str(src)}, "sbsar": str(dl / "chipped_painted_metal.sbsar")}
    staged = fetch.stage_to_painter_library(man)
    assert (lib / "materials" / "chipped_painted_metal.sbsar").is_file()
    assert (lib / "textures" / "polyhaven_x" / "x_diff_2k.jpg").is_file()
    assert len(staged["copied"]) == 2


def test_shelf_subfolder_keeps_existing_case(isolated):
    lib = isolated / "lib"
    (lib / "Materials").mkdir(parents=True)
    assert local.shelf_subfolder(lib, "substance").name == "Materials"
    assert local.shelf_subfolder(lib, "hdri").name == "environments"


# ---------------------------------------------------------------------------
# the MCP tools, with Painter replaced by the in-memory fake
# ---------------------------------------------------------------------------


@pytest.fixture()
def painter(monkeypatch):
    import fake_painter as F

    F.install()
    from substance_painter_mcp_bridge import registry

    from substance_painter_mcp import tools_assets

    calls = []

    def call_raw(op, params, timeout=None):
        calls.append((op, params))
        if op == "resource.import":  # the fake has no file importer; answer like Painter does
            name = Path(params["file_path"]).stem
            return {"name": name, "url": f"resource://project0/{name}"}, ""
        if op == "project.info":  # the fake project has no file path; the sets are what matter
            sets = [{"name": t.name(), "resolution": 2048} for t in F.STATE["sets"]]
            return {"open": True, "texture_sets": sets}, ""
        if op == "textureset.list":  # like the live jet: no Height / AO channel
            chans = [{"channel": c} for c in ("BaseColor", "Metallic", "Roughness", "Normal")]
            return {"texture_sets": [{"name": t.name(), "stacks": [{"channels": chans}]}
                                     for t in F.STATE["sets"]]}, ""
        if op == "surface.scene":  # an 18.62 m model in centimetres
            return {"dimensions": [1862.0, 1200.0, 400.0]}, ""
        if op == "project.idle":
            return {"busy": False, "since_texture_update": 5.0}, ""
        try:
            if op == "bridge.batch":  # the fake has no undo history; run the calls in order
                from substance_painter_mcp_bridge import exportcfg

                results = []
                for c in params["calls"]:
                    results.append(registry.dispatch(c["op"], exportcfg.substitute(
                        json.loads(json.dumps(c["params"])), results)))
                got = {"results": results}
                return got, json.dumps(got, default=str)
            got = registry.dispatch(op, json.loads(json.dumps(params)))
        except registry.OpError as exc:
            return None, json.dumps({"error": str(exc)})
        return got, json.dumps(got, default=str)

    monkeypatch.setattr(tools_assets, "_call_raw", call_raw)
    monkeypatch.setattr(tools_assets, "_call", lambda op, params=None, timeout=None: call_raw(op, params or {})[1])
    return tools_assets, calls, F


def test_asset_apply_bitmaps_builds_one_fill_per_texture_set(painter, isolated):
    tools, calls, F = painter
    maps = {}
    for role in ("basecolor", "roughness", "normal_gl", "normal_dx", "height"):
        p = isolated / f"m_{role}.jpg"
        p.write_bytes(b"x")
        maps[role] = str(p)
    folder = isolated / "cache" / "polyhaven" / "m" / "2k"
    folder.mkdir(parents=True)
    (folder / "asset.json").write_text(json.dumps({"id": "polyhaven:m", "kind": "material", "name": "M",
                                                   "license": "CC0", "maps": maps}))
    out = tools.asset_apply("polyhaven:m", scale=2)
    assert "error" not in out, out
    got = json.loads(out)
    assert len(got["applied"]) == len(F.STATE["sets"])
    imported = [Path(p["file_path"]).stem for op, p in calls if op == "resource.import"]
    assert imported == ["m_basecolor", "m_roughness", "m_normal_gl"]  # GL normal, no height by default
    batch = next(p for op, p in calls if op == "bridge.batch")
    fill = batch["calls"][1]["params"]
    assert fill["channels"]["Metallic"] == 0
    assert fill["channels"]["Normal"] == {"url": "resource://project0/m_normal_gl"}
    assert fill["projection"] == {"mode": "Triplanar", "scale": 2}


def test_asset_apply_without_painter_says_what_is_ready(monkeypatch, isolated):
    from substance_painter_mcp import tools_assets

    p = isolated / "Rust.sbsar"
    p.write_bytes(b"s")
    monkeypatch.setattr(tools_assets, "_call_raw", lambda op, params, timeout=None: (None, '{"error": "x"}'))
    got = json.loads(tools_assets.asset_apply(str(p)))
    assert "not reachable" in got["error"] and got["files"].endswith("Rust.sbsar")


def test_asset_search_local_only_offline(isolated):
    from substance_painter_mcp import tools_assets

    lib = isolated / "painter_assets" / "materials"
    lib.mkdir(parents=True)
    (lib / "Rusted_Painted_Metal.sbsar").write_bytes(b"s")
    res = tools_assets.asset_search("rusty painted metal", sources_csv="local,adobe", preview=False)
    out = json.loads(res[0])
    assert out["candidates"][0]["name"] == "Rusted Painted Metal"
    assert out["adobe_substance_3d_assets"]["search_url"].startswith("https://substance3d.adobe.com/")
    assert "painter_shelf" in out  # Painter is not running here; files were still searched


def test_assets_panel_probe_reads_widgets_without_touching_them():
    import fake_painter as F

    F.install()
    import sys

    from substance_painter_mcp_bridge import registry

    class W:
        def __init__(self, cls, name="", title="", text="", kids=()):
            self._cls, self._name, self._title, self._text, self._kids = cls, name, title, text, list(kids)
            self.clicked = False

        def metaObject(self):
            cls = self._cls
            return type("M", (), {"className": lambda _s: cls})()

        def objectName(self):
            return self._name

        def windowTitle(self):
            return self._title

        def text(self):
            return self._text

        def children(self):
            return self._kids

        def isWidgetType(self):
            return True

        def isVisible(self):
            return True

        def isAncestorOf(self, other):
            return any(k is other or k.isAncestorOf(other) for k in self._kids)

        def click(self):
            self.clicked = True

    class Dock(W):
        pass

    button = W("QPushButton", "download", text="Download")
    search = W("QLineEdit", "search", text="")
    dock = Dock("QDockWidget", "s3dAssets", title="Substance 3D Assets", kids=[search, button])
    other = Dock("QDockWidget", "layers", title="Layers")
    qtw = sys.modules["PySide6"].QtWidgets
    qtw.QDockWidget = Dock
    qtw.QApplication.allWidgets.return_value = [dock, other, search, button]
    got = registry.dispatch("ui.assets_panel_probe", {})
    assert got["found"] and len(got["panels"]) == 1
    panel = got["panels"][0]
    assert panel["windowTitle"] == "Substance 3D Assets"
    assert [c["name"] for c in panel["children"]] == ["search", "download"]
    assert {d["title"] for d in got["docks"]} == {"Substance 3D Assets", "Layers"}
    assert not button.clicked


def _sbsar_layer(isolated):
    p = isolated / "Metal Edge Wear.sbsar"  # a substance the fake Painter knows
    p.write_bytes(b"x")
    return str(p)


def test_asset_apply_scales_to_the_model_and_says_how(painter, isolated):
    tools, calls, F = painter
    got = json.loads(tools.asset_apply(_sbsar_layer(isolated), tile_m=1.2))
    basis = got["scale_basis"]
    assert basis["scale"] == 15.5 and basis["model_size_m"] == 18.62 and basis["tile_m"] == 1.2
    assert got["projection"]["scale"] == 15.5
    unknown = json.loads(tools.asset_apply(_sbsar_layer(isolated)))["scale_basis"]
    assert unknown["tile_m"] == 2.0 and "assumed" in unknown["assumes"]
    given = json.loads(tools.asset_apply(_sbsar_layer(isolated), scale=3))["scale_basis"]
    assert given == {"scale": 3.0, "from": "given"}


def test_asset_apply_reports_unused_outputs_and_waits(painter, isolated):
    tools, calls, F = painter
    got = json.loads(tools.asset_apply(_sbsar_layer(isolated), scale=1))
    assert any("no such channel" in n and "Height" in n and "AO" in n for n in got["notes"])
    assert got["computed"]["idle"] is True
    assert "project.idle" in [op for op, _ in calls]


def test_asset_apply_bottom_goes_under_existing_layers(painter, isolated):
    tools, calls, F = painter
    first = json.loads(tools.asset_apply(_sbsar_layer(isolated), scale=1, layer_name="first"))
    calls.clear()
    second = json.loads(tools.asset_apply(_sbsar_layer(isolated), scale=1, layer_name="under",
                                          position="bottom"))
    batch = next(p for op, p in calls if op == "bridge.batch")
    ins = batch["calls"][0]["params"]
    assert ins["at"] == "below" and ins["uid"] == first["applied"][0]["uid"]
    assert second["applied"][0]["position"].startswith("below layer")
    assert any("cover it where they are opaque" in n for n in second["notes"])
    assert "error" in json.loads(tools.asset_apply(_sbsar_layer(isolated), position="middle"))
    assert "needs texture_set" in json.loads(tools.asset_apply(_sbsar_layer(isolated), position="above:1"))["error"] \
        or len(F.STATE["sets"]) == 1


def test_store_physical_size_becomes_tile_m():
    from substance_painter_mcp import tools_assets as t

    assert t._tile_m("1.2 m x 1.2 m x 4.51 cm") == 1.2
    assert t._tile_m("50 cm x 2 m") == 2.0
    assert t._tile_m("") is None
