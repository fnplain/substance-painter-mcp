"""Settings for creating a project and reloading its mesh (no Painter imports: the ``project``
module is passed in, so this is unit-tested offline).

Everything Painter 12's ``project.Settings`` and ``project.MeshReloadingSettings`` take:
normal map format, tangent space, workflow (UDIM), texture size, unit scale, default save and
export folders, cameras, USD and glTF import options, and auto-unwrap with its packing and
UV-tile options. Values are checked here so a typo is refused with the valid choices instead
of being silently replaced by Painter's default.
"""
from __future__ import annotations

import os
from typing import Any

_USD = (".usd", ".usda", ".usdc", ".usdz")
_GLTF = (".gltf", ".glb")
MESH_FORMATS = (".fbx", ".obj", ".dae", ".ply", ".abc", ".gltf", ".glb") + _USD

_WORKFLOW = {"default": "Default", "none": "Default", "uvtile": "UVTile", "uvtiles": "UVTile",
             "udim": "UVTile", "udims": "UVTile", "texturesetperuvtile": "TextureSetPerUVTile",
             "legacy": "TextureSetPerUVTile", "legacyudim": "TextureSetPerUVTile"}
_NORMAL = {"opengl": "OpenGL", "gl": "OpenGL", "directx": "DirectX", "dx": "DirectX"}
_TANGENT = {"pervertex": "PerVertex", "vertex": "PerVertex", "perfragment": "PerFragment",
            "fragment": "PerFragment", "perpixel": "PerFragment", "pixel": "PerFragment"}
_ORIENT = {"rotatefreely": "RotateFreely", "free": "RotateFreely", "alignwith3dmesh": "AlignWith3DMesh",
           "align": "AlignWith3DMesh", "alignwithmesh": "AlignWith3DMesh", "keeporiginal": "KeepOriginal",
           "keep": "KeepOriginal"}
UNWRAP_KEYS = ("recompute_seams", "recompute_uv_islands", "recompute_packing", "margin_size",
               "island_orientation", "avoid_elongated_uv_islands", "create_fewer_seams", "uv_tiles")
USD_KEYS = ("scope_name", "variants", "subdivision_level", "frame")
GLTF_KEYS = ("invert_normal_maps",)


class SettingsError(ValueError):
    """A setting is unknown, out of range, or not available in this Painter."""


def _key(value: Any) -> str:
    return str(value).lower().replace("_", "").replace("-", "").replace(" ", "")


def _member(module: Any, enum_name: str, aliases: dict[str, str], value: Any, label: str) -> Any:
    enum = getattr(module, enum_name, None)
    if enum is None:
        raise SettingsError(f"{label}: this Painter has no project.{enum_name} (needs a newer Painter)")
    name = aliases.get(_key(value))
    member = getattr(enum, name, None) if name else None
    if member is None:
        choices = sorted(set(aliases.values()))
        raise SettingsError(f"{label} {value!r}: use one of {', '.join(choices)}")
    return member


def _cls(module: Any, name: str, label: str) -> Any:
    cls = getattr(module, name, None)
    if cls is None:
        raise SettingsError(f"{label} needs project.{name}, which this Painter does not have "
                            "(auto-unwrap and USD / glTF import options arrived in Painter 10 and later)")
    return cls


def _only(d: dict, keys: tuple[str, ...], label: str) -> None:
    extra = sorted(set(d) - set(keys))
    if extra:
        raise SettingsError(f"{label}: unknown option(s) {extra}; it takes {', '.join(keys)}")


def unwrap(project: Any, spec: Any, workflow: str | None = None) -> tuple[Any, list[str]]:
    """``spec``: True (Painter's defaults) or {recompute_seams, recompute_uv_islands,
    recompute_packing, margin_size (0-20), island_orientation (RotateFreely | AlignWith3DMesh |
    KeepOriginal), avoid_elongated_uv_islands, create_fewer_seams, uv_tiles ({"count": n} or
    {"texel_density": d, "reference_resolution": r}, UDIM projects only)}. Returns
    (AutoUnwrapSettings, notes)."""
    cls = _cls(project, "AutoUnwrapSettings", "auto_unwrap")
    notes: list[str] = []
    if spec is True or spec == {}:
        return cls(), notes
    if not isinstance(spec, dict):
        raise SettingsError("auto_unwrap is true or an object of options")
    _only(spec, UNWRAP_KEYS, "auto_unwrap")
    kw: dict[str, Any] = {}
    for k in ("recompute_seams", "recompute_uv_islands", "recompute_packing", "avoid_elongated_uv_islands",
              "create_fewer_seams"):
        if k in spec:
            kw[k] = bool(spec[k])
    if "margin_size" in spec:
        m = float(spec["margin_size"])
        if not 0 <= m <= 20:
            raise SettingsError(f"auto_unwrap margin_size {m}: Painter takes 0 to 20 (typical 0, 2, 5, 10)")
        kw["margin_size"] = m
    if "island_orientation" in spec:
        kw["island_orientation"] = _member(project, "AutoUnwrapUVIslandOrientation", _ORIENT,
                                           spec["island_orientation"], "auto_unwrap island_orientation")
        keep = _ORIENT.get(_key(spec["island_orientation"])) == "KeepOriginal"
        if keep and kw.get("recompute_uv_islands", True):
            notes.append("island_orientation KeepOriginal cannot apply while UV islands are recomputed: "
                         "Painter rotates them freely unless recompute_uv_islands is false")
    tiles = spec.get("uv_tiles")
    if tiles is not None:
        if workflow not in (None, "UVTile"):
            raise SettingsError("auto_unwrap uv_tiles only applies to a UDIM project (workflow UVTile)")
        if workflow is None:
            notes.append("uv_tiles is used only by UDIM projects (workflow UVTile)")
        if not isinstance(tiles, dict):
            raise SettingsError('auto_unwrap uv_tiles is {"count": n} or {"texel_density": d, '
                                '"reference_resolution": r}')
        if "count" in tiles:
            _only(tiles, ("count",), "auto_unwrap uv_tiles")
            n = int(tiles["count"])
            if not 1 <= n <= 1024:
                raise SettingsError(f"auto_unwrap uv_tiles count {n}: Painter takes 1 to 1024")
            count = _cls(project, "AutoUnwrapUVTilesSettingsUVTilesCount", "uv_tiles count")
            kw["uv_tiles_settings"] = count(uv_tile_count_max=n)
            notes.append("uv_tiles count must be at least the number of texture sets")
        else:
            _only(tiles, ("texel_density", "reference_resolution"), "auto_unwrap uv_tiles")
            d = float(tiles.get("texel_density", 1.0))
            r = int(tiles.get("reference_resolution", 1024))
            if not 0.01 <= d <= 1_000_000:
                raise SettingsError(f"auto_unwrap texel_density {d}: Painter takes 0.01 to 1000000")
            if not 128 <= r <= 4096:
                raise SettingsError(f"auto_unwrap reference_resolution {r}: Painter takes 128 to 4096")
            kw["uv_tiles_settings"] = _cls(project, "AutoUnwrapUVTilesSettingsTexelDensity",
                                           "uv_tiles texel_density")(texel_density=d, reference_resolution=r)
    return cls(**kw), notes


def mesh_settings(project: Any, mesh_path: str, usd: Any = None, gltf: Any = None) -> Any:
    """UsdSettings / GltfSettings for the mesh file, checked against its extension."""
    ext = os.path.splitext(str(mesh_path))[1].lower()
    if usd and gltf:
        raise SettingsError("give usd or gltf options, not both")
    if usd:
        if ext not in _USD:
            raise SettingsError("usd options apply to .usd / .usda / .usdc / .usdz meshes, not "
                                f"{ext or 'this file'}")
        if not isinstance(usd, dict):
            raise SettingsError("usd is an object: scope_name, variants, subdivision_level, frame")
        _only(usd, USD_KEYS, "usd")
        kw: dict[str, Any] = {}
        if "scope_name" in usd:
            s = str(usd["scope_name"])
            if not s.startswith("/"):
                raise SettingsError(f"usd scope_name {s!r} must be an absolute prim path such as /root/geo")
            kw["scope_name"] = s
        if "variants" in usd:
            v = usd["variants"]
            items = v if isinstance(v, list) else None
            fields = {"primPath", "setName", "selectionName"}
            if items is None or not all(isinstance(i, dict) and fields <= set(i) for i in items):
                raise SettingsError('usd variants is a list of {"primPath", "setName", "selectionName"}')
            kw["variants"] = items
        if "subdivision_level" in usd:
            kw["subdivision_level"] = int(usd["subdivision_level"])
        if "frame" in usd:
            kw["frame"] = int(usd["frame"])
        return _cls(project, "UsdSettings", "usd options")(**kw)
    if gltf:
        if ext not in _GLTF:
            raise SettingsError(f"gltf options apply to .gltf / .glb meshes, not {ext or 'this file'}")
        if not isinstance(gltf, dict):
            raise SettingsError("gltf is an object: invert_normal_maps")
        _only(gltf, GLTF_KEYS, "gltf")
        cls = _cls(project, "GltfSettings", "gltf options")
        return cls(invert_normal_maps=bool(gltf.get("invert_normal_maps")))
    return None


def _power_of_two(size: Any, label: str) -> int:
    n = int(size)
    if n < 128 or n > 8192 or n & (n - 1):
        raise SettingsError(f"{label} {size}: a power of two from 128 to 8192")
    return n


def create_settings(project: Any, mesh_file_path: str, normal_map_format: Any = None,
                    tangent_space_mode: Any = None, project_workflow: Any = None,
                    default_texture_resolution: Any = None, import_cameras: Any = None,
                    mesh_unit_scale: Any = None, default_save_path: Any = None, export_path: Any = None,
                    auto_unwrap: Any = None, usd: Any = None,
                    gltf: Any = None) -> tuple[Any, dict, list[str]]:
    """Build ``project.Settings``. Returns (settings, what was set, notes)."""
    ext = os.path.splitext(str(mesh_file_path))[1].lower()
    if ext and ext not in MESH_FORMATS:
        raise SettingsError(f"Painter opens {', '.join(MESH_FORMATS)} meshes, not {ext}")
    s = project.Settings()
    applied: dict[str, Any] = {}
    notes: list[str] = []
    if normal_map_format is not None:
        s.normal_map_format = _member(project, "NormalMapFormat", _NORMAL, normal_map_format,
                                      "normal_map_format")
        applied["normal_map_format"] = _NORMAL[_key(normal_map_format)]
    if tangent_space_mode is not None:
        s.tangent_space_mode = _member(project, "TangentSpace", _TANGENT, tangent_space_mode,
                                       "tangent_space_mode")
        applied["tangent_space_mode"] = _TANGENT[_key(tangent_space_mode)]
    workflow = None
    if project_workflow is not None:
        s.project_workflow = _member(project, "ProjectWorkflow", _WORKFLOW, project_workflow,
                                     "project_workflow")
        workflow = _WORKFLOW[_key(project_workflow)]
        applied["project_workflow"] = workflow
    if default_texture_resolution is not None:
        s.default_texture_resolution = _power_of_two(default_texture_resolution, "default_texture_resolution")
        applied["default_texture_resolution"] = s.default_texture_resolution
    if import_cameras is not None:
        s.import_cameras = bool(import_cameras)
        applied["import_cameras"] = s.import_cameras
    if mesh_unit_scale is not None:
        scale = float(mesh_unit_scale)
        if scale < 0:
            raise SettingsError("mesh_unit_scale is a positive factor (0 uses the file's own unit)")
        s.mesh_unit_scale = scale
        applied["mesh_unit_scale"] = scale
        if ext != ".obj":
            notes.append("mesh_unit_scale matters mostly for .obj files, which carry no unit")
    for key, value in (("default_save_path", default_save_path), ("export_path", export_path)):
        if value:
            setattr(s, key, os.path.abspath(str(value)))
            applied[key] = getattr(s, key)
    ms = mesh_settings(project, mesh_file_path, usd, gltf)
    if ms is not None:
        s.mesh_settings = ms
        applied["mesh_settings"] = "usd" if usd else "gltf"
    if auto_unwrap:
        s.auto_unwrap_settings, more = unwrap(project, auto_unwrap, workflow or "Default")
        notes += more
        applied["auto_unwrap"] = auto_unwrap if isinstance(auto_unwrap, dict) else True
    return s, applied, notes


def reload_settings(project: Any, mesh_file_path: str, preserve_strokes: Any = True,
                    import_cameras: Any = False, auto_unwrap: Any = None,
                    usd: Any = None) -> tuple[Any, dict, list[str]]:
    """Build ``project.MeshReloadingSettings`` (reload takes USD options, not glTF ones)."""
    ext = os.path.splitext(str(mesh_file_path))[1].lower()
    if ext and ext not in MESH_FORMATS:
        raise SettingsError(f"Painter opens {', '.join(MESH_FORMATS)} meshes, not {ext}")
    kw: dict[str, Any] = {"import_cameras": bool(import_cameras), "preserve_strokes": bool(preserve_strokes)}
    applied = dict(kw)
    notes: list[str] = []
    ms = mesh_settings(project, mesh_file_path, usd, None)
    if ms is not None:
        kw["mesh_settings"] = ms
        applied["mesh_settings"] = "usd"
    if auto_unwrap:
        kw["auto_unwrap_settings"], notes = unwrap(project, auto_unwrap, None)
        applied["auto_unwrap"] = auto_unwrap if isinstance(auto_unwrap, dict) else True
    return project.MeshReloadingSettings(**kw), applied, notes
