"""Painter's export module, export presets and project settings for the fake Painter in
fake_painter.py: enough to run exportops and projectsettings offline. ``install()`` after
``fake_painter.install()``.

The fake reads .spexp files with the bridge's own codec, but names their ids with its own
table (TRUTH_*), which is deliberately larger than what the bridge knows without measuring:
the calibration test has to discover it.
"""
from __future__ import annotations

import dataclasses
import enum
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import fake_painter as F

# How Painter 12.2 reads .spexp ids (measured live with the opt-in calibration). The export
# tests run as a later version ("12.3.0", see test_export_ops), for which the bridge has no
# measured table, so calibration has something to find.
ORDER = ["baseColor", "height", "specular", "opacity", "emissive", "displacement", "glossiness",
         "roughness", "anisotropyLevel", "anisotropyAngle", "transmissive", "reflection", "ior",
         "metallic", "user0", "user1", "user2", "user3", "user4", "user5", "user6", "user7",
         "normal", "ambientOcclusion", "diffuse", "specularLevel", "blendingMask", "scattering",
         "sheenOpacity", "sheenRoughness", "sheenColor", "UNKNOWN"]
TRUTH_DOC = {1 << i: n for i, n in enumerate(ORDER)}
TRUTH_MESH = {0: "id", 1: "ambient_occlusion", 2: "curvature", 3: "world_space_normals",
              4: "position", 5: "thickness", 6: "normal_base", 7: "height", 8: "bent_normals",
              9: "opacity"}
STARTER = {"PBR Metallic Roughness": [
    {"fileName": "$mesh_$textureSet_BaseColor", "channels": [
        {"destChannel": c, "srcChannel": c, "srcMapType": "documentMap", "srcMapName": "basecolor"} for c in "RGB"],
     "parameters": {"fileFormat": "png", "bitDepth": "8"}},
    {"fileName": "$mesh_$textureSet_Roughness", "channels": [
        {"destChannel": "L", "srcChannel": "L", "srcMapType": "documentMap", "srcMapName": "roughness"}],
     "parameters": {"fileFormat": "png", "bitDepth": "8"}},
    {"fileName": "$mesh_$textureSet_Emissive(_$colorSpace)(.$udim)", "channels": [
        {"destChannel": c, "srcChannel": c, "srcMapType": "documentMap", "srcMapName": "emissive"} for c in "RGB"],
     "parameters": {"fileFormat": "png", "bitDepth": "8"}}]}


def _spexp():
    return sys.modules["substance_painter_mcp_bridge.spexp"]


def read_spexp(data: bytes) -> list[dict[str, Any]]:
    """The fake Painter's reading of a .spexp: unknown ids are refused, like a bad file."""
    sp = _spexp()
    doc = sp.decode(data)
    out = []
    for m in sp.describe(doc):
        chans = []
        for c in m["channels"]:
            t, mid = c["map_id_type"], c["map_id"]
            if t == 1 and mid in TRUTH_DOC:
                kind, name = "documentMap", TRUTH_DOC[mid]
            elif t == 2 and isinstance(mid, str):
                kind, name = "virtualMap", mid
            elif t == 3 and isinstance(mid, int) and 0 <= mid < 16:
                kind, name = "meshMap", TRUTH_MESH.get(mid, "")    # Painter: empty name
            elif t not in (1, 2, 3):
                raise AssertionError(f"wrote mapIdType {t}, which Painter never writes")
            else:
                raise ValueError(f"Unknown map id {mid!r} of type {t}")
            chans.append({"destChannel": c["dest"], "srcChannel": c["component"], "srcMapType": kind,
                          "srcMapName": name})
        if m["bitdepth"] != 0:
            raise AssertionError(f"wrote bitdepth {m['bitdepth']}, which Painter never writes")
        params = {"fileFormat": m["fileformat"], "dithering": m["dithering"]}
        out.append({"fileName": m["path"], "channels": chans, "parameters": params})
    return out


def _map_for(maps, ts_name, path):
    stem = os.path.splitext(os.path.basename(path))[0]
    for m in maps:
        base = m["fileName"].replace("$textureSet", ts_name).replace("$mesh", "fakemesh")
        base = base.replace("$colorSpace", "sRGB").replace("(", "").replace(")", "")
        base = base.replace(".$udim", "").replace("$udim", "")
        if stem == base or stem.rsplit(".", 1)[0] == base:
            return m
    return None


def png_header(depth: int, colour_type: int, w: int = 4, h: int = 4) -> bytes:
    """A PNG signature and IHDR chunk (enough for a header check), then a fake body."""
    import struct
    import zlib

    body = b"IHDR" + struct.pack(">IIBBBBB", w, h, depth, colour_type, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + body
            + struct.pack(">I", zlib.crc32(body)) + b"fake")


def exr_header(pixel_type: int, names=("B", "G", "R")) -> bytes:
    import struct

    chl = b"".join(n.encode() + b"\0" + struct.pack("<iB3xii", pixel_type, 0, 1, 1) for n in names) + b"\0"
    return (b"\x76\x2f\x31\x01" + struct.pack("<i", 2) + b"channels\0chlist\0"
            + struct.pack("<i", len(chl)) + chl + b"\0fake")


def image_bytes(fmt: str, depth: Any, dests: set) -> bytes:
    """What the fake Painter writes: a real header with the asked depth, a fake body."""
    depth = str(depth or "8")
    if fmt == "png":
        ctype = (4 if "A" in dests else 0) if "L" in dests or not dests else (6 if "A" in dests else 2)
        return png_header(16 if depth == "16" else 8, ctype)
    if fmt == "exr":
        return exr_header(2 if depth == "32f" else 1)
    return b"fake " + fmt.encode()


def install() -> dict[str, Any]:
    S = F.STATE
    mods = sys.modules
    ex = mods["substance_painter.export"]
    pj = mods["substance_painter.project"]
    rs = mods["substance_painter.resource"]
    S.update({"presets": {}, "exports": [], "triangulated": False, "tessellation": False, "created": None,
              "open": True, "default_export": None, "gltf_materials": None,
              # what written files hold: "render"(ts, map, parameters, path) -> bytes, or a
              # header with "written_depth" (a Painter that ignores the asked depth), else
              # the asked one
              "render": None, "written_depth": None, "mask_value": 255})
    pj.is_open = lambda: S["open"]
    S["dirty"] = False
    S["session_imports"] = []
    pj.needs_saving = lambda: S["dirty"]

    # ---- presets on shelves, in the session, built in
    ex.ExportStatus = enum.Enum("ExportStatus", "Success Cancelled Warning Error")

    class ResourceExportPreset:
        def __init__(self, resource_id):
            self.resource_id = resource_id

        def list_output_maps(self):
            url = self.resource_id.url()
            if self.resource_id.name in STARTER and self.resource_id.context == "starter_assets":
                return [dict(m) for m in STARTER[self.resource_id.name]]
            if url not in S["presets"]:
                raise ValueError(f"no export preset {url}")
            return read_spexp(S["presets"][url])

    class PredefinedExportPreset:
        def __init__(self, name, url):
            self.name, self.url = name, url

        def list_output_maps(self, stack):
            out = []
            for ct in stack.all_channels():
                n = mods["substance_painter_mcp_bridge.exportcfg"].doc_map_name(ct.name)
                out.append({"fileName": f"$textureSet_{n}", "channels": [
                    {"destChannel": "L", "srcChannel": "L", "srcMapType": "documentMap", "srcMapName": n}],
                    "parameters": {"fileFormat": "png"}})
            return out

    ex.ResourceExportPreset, ex.PredefinedExportPreset = ResourceExportPreset, PredefinedExportPreset
    ex.list_predefined_export_presets = lambda: [
        PredefinedExportPreset("Document channels", "export-preset-generator://doc-channels")]

    def resource_presets():
        out = [ResourceExportPreset(rs.ResourceID("starter_assets", n)) for n in STARTER]
        out += [ResourceExportPreset(r.identifier()) for r in S["shelf"] if r.usage == rs.Usage.EXPORT]
        return out

    ex.list_resource_export_presets = resource_presets

    def session_import(path, usage, name=None, group=None):
        S["session_imports"].append(Path(path).name)
        rid = rs.ResourceID("session", name or Path(path).stem)
        if usage == rs.Usage.EXPORT:
            S["presets"][rid.url()] = Path(path).read_bytes()
        return rs.Resource(rid, usage)

    rs.import_session_resource = session_import
    shelf_cls = rs.Shelf

    def shelf_import(self, path, usage, name=None, group=None, uuid=None):
        rid = rs.ResourceID(self.name(), name or Path(path).stem)
        res = rs.Resource(rid, usage)
        if usage == rs.Usage.EXPORT:
            S["presets"][rid.url()] = Path(path).read_bytes()
            S["shelf"][:] = [r for r in S["shelf"] if r.identifier() != rid]
            if S.get("shelf_root"):     # Painter re-serialises it into the shelf folder
                folder = Path(self.path()) / "export-presets"
                (folder / ".alg_meta").mkdir(parents=True, exist_ok=True)
                sp = _spexp()                                # as 12.2 does: header word 5,
                doc = sp.decode(Path(path).read_bytes())    # document ids as a plain enum
                doc.layout, doc.word = 1, 5
                for m in doc.root.get("maps"):
                    for i, c in enumerate(m.get("channels")):
                        if c.get("mapIdType") == 1:
                            bit = sp.from_qvariant(c.get("mapId")).bit_length() - 1
                            enum_id = 64 + bit - 14 if 14 <= bit <= 21 else bit   # user0 = 64
                            m.get("channels")[i] = sp.channel(sp.COMPONENT_NAME[c.get("channelSrc")],
                                                              enum_id, 1, sp.QV_UINT)
                (folder / f"{rid.name}.spexp").write_bytes(sp.encode(doc))
                (folder / ".alg_meta" / f"{rid.name}.spexp").write_text("{}")
        S["shelf"].append(res)
        return res

    shelf_cls.import_resource = shelf_import
    fake_path = shelf_cls.path
    shelf_cls.path = lambda self: (os.path.join(S["shelf_root"], self.name()) if S.get("shelf_root")
                                   else fake_path(self))

    def refresh_all():
        S["refreshed"] = S.get("refreshed", 0) + 1
        root = S.get("shelf_root")
        if root:
            S["shelf"][:] = [r for r in S["shelf"] if r.usage != rs.Usage.EXPORT or os.path.isfile(
                os.path.join(root, r.identifier().context, "export-presets",
                             r.identifier().name + ".spexp"))]

    rs.Shelves.refresh_all = refresh_all

    # ---- texture export
    def preset_maps(config, entry):
        name = entry.get("exportPreset") or config.get("defaultExportPreset")
        for p in config.get("exportPresets") or []:
            if p["name"] == name:
                return p["maps"], True
        for p in resource_presets():
            if p.resource_id.url() == name:
                return p.list_output_maps(), False
        for p in ex.list_predefined_export_presets():
            if p.url == name:
                ts = F.STATE["sets"][0].stack
                return p.list_output_maps(ts), False
        raise ValueError(f"Unknown export preset {name}")

    def listing(config, writing=False):
        """Like Painter: the prediction lists a shelf preset's maps even when the set lacks
        their channels; the export then skips them."""
        out = {}
        glob = {}
        for rule in config.get("exportParameters") or []:
            glob.update(rule.get("parameters") or {})
        for entry in config["exportList"]:
            ts_name = entry["rootPath"]
            tset = next(t for t in S["sets"] if t.name() == ts_name)
            have = {mods["substance_painter_mcp_bridge.exportcfg"].doc_map_name(c.name)
                    for c in tset.stack.all_channels()}
            maps, inline = preset_maps(config, entry)
            only = (entry.get("filter") or {}).get("outputMaps")
            tiles = (entry.get("filter") or {}).get("uvTiles")
            files = []
            for m in maps:
                if only and m["fileName"] not in only:
                    continue
                dmn = mods["substance_painter_mcp_bridge.exportcfg"].doc_map_name
                lacks = [c["srcMapName"] for c in m["channels"] if c["srcMapType"] == "documentMap"
                         and dmn(c["srcMapName"]) not in have]
                if lacks:
                    if inline:
                        raise ValueError(f"Missing channel {lacks[0]} in texture set {ts_name}")
                    if writing:
                        continue
                fmt = glob.get("fileFormat") or (m.get("parameters") or {}).get("fileFormat") or "png"
                base = m["fileName"].replace("$textureSet", ts_name).replace("$mesh", "fakemesh")
                if not tset.tiles:                       # optional parts, like Painter's ( )
                    base = base.replace("(.$udim)", "")
                base = base.replace("$colorSpace", "sRGB").replace("(", "").replace(")", "")
                if "$udim" in base:
                    for t in tset.tiles:
                        if tiles and [t.u, t.v] not in tiles:
                            continue
                        files.append(os.path.join(config["exportPath"],
                                                  base.replace("$udim", str(1001 + t.u + 10 * t.v)) + "." + fmt))
                else:
                    files.append(os.path.join(config["exportPath"], f"{base}.{fmt}"))
            out[(ts_name, "")] = files
        return out

    ex.list_project_textures = listing

    def export_textures(config):
        files = listing(config, writing=True)
        S["exports"].append(json.loads(json.dumps(config)))
        glob = {}
        for rule in config.get("exportParameters") or []:
            if not rule.get("filter"):
                glob.update(rule.get("parameters") or {})
        for (ts_name, _), paths in files.items():
            entry = next(e for e in config["exportList"] if e["rootPath"] == ts_name)
            maps, _inline = preset_maps(config, entry)
            for p in paths:
                Path(p).parent.mkdir(parents=True, exist_ok=True)
                m = _map_for(maps, ts_name, p)
                params = {**((m or {}).get("parameters") or {}), **glob}   # global wins, as live
                dests = {c["destChannel"] for c in (m or {}).get("channels") or []}
                render = S.get("render")
                data = render(ts_name, m, params, p) if render else None
                Path(p).write_bytes(data if data is not None else image_bytes(
                    os.path.splitext(p)[1][1:], S.get("written_depth") or params.get("bitDepth"), dests))
        return types.SimpleNamespace(status=ex.ExportStatus.Success, message="", textures=files)

    ex.export_project_textures = export_textures
    ex.get_default_export_path = lambda: S["default_export"]
    ex.scene_is_triangulated = lambda: S["triangulated"]
    ex.scene_has_tessellation = lambda: S["tessellation"]

    def export_mesh(path, option):
        p = Path(path)
        S["mesh_option"] = option.name
        if p.suffix == ".gltf":
            names = S["gltf_materials"] or [t.name() for t in S["sets"]]
            (p.parent / (p.stem + ".bin")).write_bytes(b"\x01\x02\x03\x04\x05")
            p.write_text(json.dumps({"asset": {"version": "2.0"}, "buffers": [{"uri": p.stem + ".bin", "byteLength": 5}],
                                     "bufferViews": [{"buffer": 0, "byteLength": 5}],
                                     "materials": [{"name": n, "pbrMetallicRoughness": {"baseColorFactor": [0.5, 0.5, 0.5, 1]}}
                                                   for n in names]}))
        elif p.suffix == ".obj":
            p.write_text("o mesh\nv 0 0 0\n")
            p.with_suffix(".mtl").write_text("newmtl Body\n")
        else:
            p.write_bytes(b"mesh")
        return types.SimpleNamespace(status=ex.ExportStatus.Success, message="")

    ex.export_mesh = export_mesh

    # ---- project settings
    def enum_(name, members):
        return enum.Enum(name, members)

    pj.NormalMapFormat = enum_("NormalMapFormat", "OpenGL DirectX")
    pj.TangentSpace = enum_("TangentSpace", "PerVertex PerFragment")
    pj.ProjectWorkflow = enum_("ProjectWorkflow", "Default TextureSetPerUVTile UVTile")
    pj.AutoUnwrapUVIslandOrientation = enum_("AutoUnwrapUVIslandOrientation", "RotateFreely AlignWith3DMesh KeepOriginal")

    @dataclasses.dataclass
    class AutoUnwrapUVTilesSettingsUVTilesCount:
        uv_tile_count_max: int = 4

    @dataclasses.dataclass
    class AutoUnwrapUVTilesSettingsTexelDensity:
        texel_density: float = 1.0
        reference_resolution: int = 1024

    @dataclasses.dataclass
    class AutoUnwrapSettings:
        recompute_seams: bool = True
        recompute_uv_islands: bool = True
        recompute_packing: bool = True
        margin_size: float = 2.0
        island_orientation: Any = pj.AutoUnwrapUVIslandOrientation.RotateFreely
        uv_tiles_settings: Any = None
        avoid_elongated_uv_islands: bool = False
        create_fewer_seams: bool = True

    @dataclasses.dataclass
    class UsdSettings:
        scope_name: str = "/"
        variants: Any = None
        subdivision_level: int = 1
        frame: int = 0

    @dataclasses.dataclass
    class GltfSettings:
        invert_normal_maps: Any = None

    @dataclasses.dataclass
    class Settings:
        default_save_path: Any = None
        normal_map_format: Any = None
        tangent_space_mode: Any = None
        project_workflow: Any = None
        export_path: Any = None
        default_texture_resolution: Any = None
        import_cameras: Any = None
        mesh_unit_scale: Any = None
        mesh_settings: Any = None
        auto_unwrap_settings: Any = None

    @dataclasses.dataclass
    class MeshReloadingSettings:
        import_cameras: bool = True
        preserve_strokes: bool = True
        mesh_settings: Any = None
        auto_unwrap_settings: Any = None

    for c in (AutoUnwrapUVTilesSettingsUVTilesCount, AutoUnwrapUVTilesSettingsTexelDensity, AutoUnwrapSettings,
              UsdSettings, GltfSettings, Settings, MeshReloadingSettings):
        setattr(pj, c.__name__, c)

    def create(mesh_file_path, mesh_map_file_paths=None, template_file_path=None, settings=None):
        S["created"] = {"mesh": mesh_file_path, "maps": mesh_map_file_paths, "template": template_file_path,
                        "settings": settings}
        S["open"] = True

    pj.create = create

    def reload_mesh(path, settings, cb):
        S["reloaded"] = {"path": path, "settings": settings}
        cb("SUCCESS")

    pj.reload_mesh = reload_mesh
    pj.file_path = lambda: None
    pj.last_imported_mesh_path = lambda: S["created"]["mesh"] if S["created"] else None
    return S
