"""Export configurations built in memory (no Painter imports: unit-tested offline).

Two uses:
  * read-back: export chosen document channels, baked mesh maps and converted maps of the
    open project at a small size, so the MCP server can look at what Painter really shows;
  * engine profiles: packed texture sets for a game engine, built only from channels the
    texture set has, with the expected file list so the caller can verify nothing is missing.

``exportParameters`` replaces a preset's defaults, so every config carries a padding algorithm.
"""
from __future__ import annotations

import math
import re
from typing import Any

#: baked mesh map (export ``srcMapName``) -> ``textureset.MeshMapUsage`` member
MESH_MAPS = {"ambient_occlusion": "AO", "curvature": "Curvature", "id": "ID", "normal_base": "Normal",
             "world_space_normals": "WorldSpaceNormal", "position": "Position", "thickness": "Thickness",
             "height": "Height", "bent_normals": "BentNormals", "opacity": "Opacity"}
_COLOUR = {"basecolor", "diffuse", "specular", "emissive", "normal", "transmissive", "scattering"}
_PRESET = "mcp_inline"


def doc_map_name(channel_type_name: str) -> str:
    """``layerstack.ChannelType`` member name -> export ``srcMapName``."""
    n = str(channel_type_name).split(".")[-1].lower()
    # Painter 11+ reports the OpenPBR member names (confirmed live on 12.x: all_channels()
    # gives SpecularRoughness / BaseMetalness / EmissionColor); the export still resolves the
    # classic names, so map back to them.
    return {"ao": "ambientOcclusion", "ambientocclusion": "ambientOcclusion",
            "specularroughness": "roughness", "basemetalness": "metallic",
            "emissioncolor": "emissive"}.get(n, n)


def _src(kind: str, name: str, grey: bool, dest: str | None = None) -> list[dict]:
    typ = {"doc": "documentMap", "mesh": "meshMap", "virtual": "virtualMap"}[kind]
    if dest:      # one source channel into one destination channel
        return [{"destChannel": dest, "srcChannel": "L" if grey else dest, "srcMapType": typ, "srcMapName": name}]
    if grey:
        return [{"destChannel": "L", "srcChannel": "L", "srcMapType": typ, "srcMapName": name}]
    return [{"destChannel": c, "srcChannel": c, "srcMapType": typ, "srcMapName": name} for c in "RGB"]


def parse_spec(spec: str) -> tuple[str, str]:
    """"basecolor" | "mesh:curvature" | "virtual:Normal_OpenGL" -> (kind, name)."""
    if ":" in spec:
        kind, name = spec.split(":", 1)
        if kind not in ("mesh", "virtual", "doc"):
            raise ValueError(f"unknown map kind '{kind}' in '{spec}' (use doc:, mesh: or virtual:)")
        return kind, name
    return "doc", doc_map_name(spec)


def _tag(kind: str, name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", f"{kind}-{name}")


def _params(size: int, bits: int = 8, fmt: str = "png", padding: str = "infinite") -> dict:
    return {"fileFormat": fmt, "bitDepth": str(bits), "dithering": False,
            "sizeLog2": int(round(math.log2(max(int(size), 16)))), "paddingAlgorithm": padding,
            "dilationDistance": 16}


def _available(kind: str, name: str, info: dict) -> bool:
    if kind == "doc":
        return name in info.get("channels", [])
    if kind == "mesh":
        return name in info.get("mesh_maps", [])
    return True


def readback_config(ts_info: dict[str, dict], maps: list[str], size: int, out_dir: str) -> tuple[dict, list, dict]:
    """Config exporting ``maps`` for each texture set in ``ts_info``
    ({name: {"channels": [srcMapName], "mesh_maps": [srcMapName], "tiles": bool}}).

    Returns (config, expected, skipped): ``expected`` = [{"texture_set", "map", "tag"}],
    ``skipped`` = {texture set: [maps it does not have]}.
    """
    presets, export_list, expected, skipped = [], [], [], {}
    for i, (ts, info) in enumerate(ts_info.items()):
        out_maps = []
        for spec in maps:
            kind, name = parse_spec(spec)
            if not _available(kind, name, info):
                skipped.setdefault(ts, []).append(spec)
                continue
            grey = kind == "doc" and name not in _COLOUR
            tag = _tag(kind, name)
            out_maps.append({"fileName": f"$textureSet__{tag}" + (".$udim" if info.get("tiles") else ""),
                             "channels": _src(kind, name, grey),
                             "parameters": _params(size, 16 if name in ("height", "displacement") else 8)})
            expected.append({"texture_set": ts, "map": spec, "tag": tag})
        if out_maps:
            presets.append({"name": f"{_PRESET}_{i}", "maps": out_maps})
            export_list.append({"rootPath": ts, "exportPreset": f"{_PRESET}_{i}"})
    cfg = {"exportPath": out_dir, "exportShaderParams": False,
           "defaultExportPreset": presets[0]["name"] if presets else _PRESET,
           "exportPresets": presets, "exportList": export_list,
           # no bitDepth here: the global entry overrides each map's own (confirmed live: height
           # asked for at 16 bit came out 8 bit while this carried "8")
           "exportParameters": [{"parameters": {k: v for k, v in _params(size).items() if k != "bitDepth"}}]}
    return cfg, expected, skipped


def match_files(paths: list[str], expected: list[dict]) -> list[dict]:
    """Attach exported file paths to the expected maps (by texture set + tag in the file name)."""
    out = []
    for e in expected:
        stem = f"{e['texture_set']}__{e['tag']}"
        files = {}
        for p in paths:
            base = re.split(r"[\\/]", str(p))[-1]
            m = re.fullmatch(re.escape(stem) + r"(?:\.(\d{4}))?\.[A-Za-z0-9]+", base)
            if m:
                files[m.group(1) or ""] = str(p)
        out.append({**e, "files": files})
    return out


# ---------------------------------------------------------------------------------------------
# engine profiles: (file suffix, [(dest channels, kind, name, grey, required)])
# ---------------------------------------------------------------------------------------------
_ORM = [("R", "virtual", "AO_Mixed", True), ("G", "doc", "roughness", True), ("B", "doc", "metallic", True)]
PROFILES: dict[str, list[tuple[str, list[tuple]]]] = {
    "unreal": [("BaseColor", [("RGB", "doc", "basecolor", False)]),
               ("Normal", [("RGB", "virtual", "Normal_DirectX", False)]),
               ("OcclusionRoughnessMetallic", _ORM),
               ("Emissive", [("RGB", "doc", "emissive", False)])],
    "unity_urp": [("BaseMap", [("RGB", "doc", "basecolor", False), ("A", "doc", "opacity", True)]),
                  ("Normal", [("RGB", "virtual", "Normal_OpenGL", False)]),
                  ("MetallicSmoothness", [("R", "doc", "metallic", True), ("G", "doc", "metallic", True),
                                          ("B", "doc", "metallic", True), ("A", "virtual", "Glossiness", True)]),
                  ("Occlusion", [("L", "virtual", "AO_Mixed", True)]),
                  ("Emission", [("RGB", "doc", "emissive", False)])],
    "unity_hdrp": [("BaseMap", [("RGB", "doc", "basecolor", False), ("A", "doc", "opacity", True)]),
                   ("Normal", [("RGB", "virtual", "Normal_OpenGL", False)]),
                   ("MaskMap", [("R", "doc", "metallic", True), ("G", "virtual", "AO_Mixed", True),
                                ("A", "virtual", "Glossiness", True)]),
                   ("Emission", [("RGB", "doc", "emissive", False)])],
    "godot": [("albedo", [("RGB", "doc", "basecolor", False)]),
              ("normal", [("RGB", "virtual", "Normal_OpenGL", False)]),
              ("orm", _ORM),
              ("emission", [("RGB", "doc", "emissive", False)])],
    "gltf": [("baseColor", [("RGB", "doc", "basecolor", False), ("A", "doc", "opacity", True)]),
             ("normal", [("RGB", "virtual", "Normal_OpenGL", False)]),
             ("occlusionRoughnessMetallic", _ORM),
             ("emissive", [("RGB", "doc", "emissive", False)])],
}


def profile_config(profile: str, ts_info: dict[str, dict], out_dir: str, size: int | None = None,
                   fmt: str = "png", padding: str = "infinite") -> tuple[dict, list, dict]:
    """Packed export for ``profile``. Channels a texture set lacks are left out of the packed
    file and listed in ``omitted``; a file with no available source at all is not written.

    Returns (config, expected [{"texture_set", "file" (stem), "channels"}], omitted)."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile '{profile}' (have: {', '.join(sorted(PROFILES))})")
    presets, export_list, expected, omitted = [], [], [], {}
    for i, (ts, info) in enumerate(ts_info.items()):
        maps = []
        for suffix, sources in PROFILES[profile]:
            chans, used = [], []
            for dest, kind, name, grey in sources:
                if not _available(kind, name, info):
                    omitted.setdefault(ts, []).append(f"{suffix}.{dest} ({name})")
                    continue
                if len(dest) == 1:
                    chans += _src(kind, name, grey, dest) if dest != "L" else _src(kind, name, True)
                else:
                    chans += _src(kind, name, grey)
                used.append(f"{dest}={name}")
            if not any(c["destChannel"] in "RGBL" for c in chans):
                continue                      # nothing but (maybe) alpha: skip the file
            p = _params(size or int(info.get("size") or 2048), fmt=fmt, padding=padding)
            if size is None and not info.get("size"):
                p.pop("sizeLog2")
            maps.append({"fileName": f"$textureSet_{suffix}" + (".$udim" if info.get("tiles") else ""),
                         "channels": chans, "parameters": p})
            expected.append({"texture_set": ts, "file": f"{ts}_{suffix}", "channels": used})
        if maps:
            presets.append({"name": f"{_PRESET}_{profile}_{i}", "maps": maps})
            export_list.append({"rootPath": ts, "exportPreset": f"{_PRESET}_{profile}_{i}"})
    base = _params(size or 2048, fmt=fmt, padding=padding)
    if size is None:
        base.pop("sizeLog2")
    cfg = {"exportPath": out_dir, "exportShaderParams": False,
           "defaultExportPreset": presets[0]["name"] if presets else _PRESET,
           "exportPresets": presets, "exportList": export_list,
           "exportParameters": [{"parameters": {k: v for k, v in base.items() if k != "bitDepth"}}]}
    return cfg, expected, omitted


def verify_files(paths: list[str], expected: list[dict]) -> list[dict]:
    """Expected packed files with the paths that were written (empty list = missing)."""
    out = []
    for e in expected:
        hits = [str(p) for p in paths
                if re.fullmatch(re.escape(e["file"]) + r"(?:\.\d{4})?\.[A-Za-z0-9]+", re.split(r"[\\/]", str(p))[-1])]
        out.append({**e, "files": hits})
    return out


# ---------------------------------------------------------------------------------------------
def substitute(value: Any, results: list) -> Any:
    """Batch references: a string "$<i>.<path>" is replaced by a field of an earlier result
    ("$0.uid", "$2.layers.0.uid"); "$<i>" alone by the whole result."""
    if isinstance(value, dict):
        return {k: substitute(v, results) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, results) for v in value]
    if isinstance(value, str):
        m = re.fullmatch(r"\$(\d+)((?:\.[A-Za-z0-9_]+)*)", value)
        if m:
            i = int(m.group(1))
            if i >= len(results):
                raise ValueError(f"'{value}' refers to call {i}, which has not run yet")
            cur = results[i]
            for part in [p for p in m.group(2).split(".") if p]:
                try:
                    cur = cur[int(part)] if isinstance(cur, list) else cur[part]
                except (KeyError, IndexError, ValueError, TypeError):
                    raise ValueError(f"'{value}': no '{part}' in the result of call {i}") from None
            return cur
    return value
