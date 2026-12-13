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


#: maps whose values are measurements, not colours: 8 bit is too coarse for them (a baked
#: position map holds the bounding box in 0..1, so 8 bit is 1/255 of the object's size)
DEEP_MAPS = {"height", "displacement", "position", "world_space_normals"}


def readback_config(ts_info: dict[str, dict], maps: list[str], size: int, out_dir: str,
                    fmt: str | None = None,
                    bit_depth: str | None = None) -> tuple[dict, list, dict]:
    """Config exporting ``maps`` for each texture set in ``ts_info``
    ({name: {"channels": [srcMapName], "mesh_maps": [srcMapName], "tiles": bool}}).

    ``fmt`` (default png) and ``bit_depth`` apply to every map; without ``bit_depth``,
    DEEP_MAPS get the format's deepest integer or float depth (16 for png, 32f for exr) and
    the rest its first (8 for png).

    Returns (config, expected, skipped): ``expected`` = [{"texture_set", "map", "tag"}],
    ``skipped`` = {texture set: [maps it does not have]}.
    """
    fmt = norm_format(fmt) or "png"
    bit_depth = norm_bit_depth(bit_depth, fmt)
    depths = FORMATS[fmt]
    presets, export_list, expected, skipped = [], [], [], {}
    all_maps: list[dict] = []
    for i, (ts, info) in enumerate(ts_info.items()):
        out_maps = []
        for spec in maps:
            kind, name = parse_spec(spec)
            if not _available(kind, name, info):
                skipped.setdefault(ts, []).append(spec)
                continue
            grey = kind == "doc" and name not in _COLOUR
            tag = _tag(kind, name)
            bits = bit_depth or (depths[-1] if name in DEEP_MAPS else depths[0])
            out_maps.append({"fileName": f"$textureSet__{tag}" + (".$udim" if info.get("tiles") else ""),
                             "channels": _src(kind, name, grey),
                             "parameters": {**_params(size, fmt=fmt), "bitDepth": bits}})
            expected.append({"texture_set": ts, "map": spec, "tag": tag})
        if out_maps:
            presets.append({"name": f"{_PRESET}_{i}", "maps": out_maps})
            all_maps += out_maps
            export_list.append({"rootPath": ts, "exportPreset": f"{_PRESET}_{i}"})
    cfg = {"exportPath": out_dir, "exportShaderParams": False,
           "defaultExportPreset": presets[0]["name"] if presets else _PRESET,
           "exportPresets": presets, "exportList": export_list,
           # bitDepth only when every map has the same: the global entry overrides each map's
           # own (confirmed live: height asked for at 16 bit came out 8 bit while this carried "8")
           "exportParameters": [{"parameters": _shared(all_maps, _params(size, fmt=fmt))}]}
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
# export files: one output file = a template name and, per destination channel, a source
# ---------------------------------------------------------------------------------------------
#: texture formats Painter writes, and the bit depths each accepts (Painter's export docs)
FORMATS: dict[str, tuple[str, ...]] = {
    **{f: ("8",) for f in ("bmp", "gif", "ico", "jpeg", "tga", "wbmp", "webp", "xpm")},
    **{f: ("8", "16") for f in ("j2k", "jp2", "jng", "pbm", "pgm", "png", "ppm", "psd")},
    "tiff": ("8", "16", "32f"), "jxr": ("8", "16", "32f"),
    "exr": ("16f", "32f"), "hdr": ("32f",), "pfm": ("32f",),
}
_FORMAT_ALIAS = {"jpg": "jpeg", "targa": "tga", "tif": "tiff", "jpeg-xr": "jxr", "jpegxr": "jxr"}
PADDING = ("infinite", "passthrough", "transparent", "color", "diffusion")
_PADDING_ALIAS = {"none": "passthrough", "no": "passthrough", "dilation": "infinite",
                  "dilation_infinite": "infinite", "default_color": "color", "background": "color"}

_GREY_MESH = {"ambient_occlusion", "curvature", "thickness", "height", "opacity"}
_COLOUR_VIRTUAL = {"Normal_OpenGL", "Normal_DirectX", "Diffuse", "Specular", "Unity4Diff", "f0",
                   "View_2D", "reflection"}
#: converted maps that need one of these document channels (anything else: always available)
_VIRTUAL_NEEDS = {"Glossiness": ("roughness", "glossiness"), "Glossiness2": ("roughness", "glossiness"),
                  "Unity4Gloss": ("roughness", "glossiness"), "Diffuse": ("basecolor", "diffuse"),
                  "Unity4Diff": ("basecolor", "diffuse"), "Specular": ("basecolor", "specular"),
                  "f0": ("basecolor", "specular"), "1/ior": ("ior",)}
_KIND_TYPE = {"doc": "documentMap", "mesh": "meshMap", "virtual": "virtualMap", "default": "defaultMap"}
_TYPE_KIND = {v: k for k, v in _KIND_TYPE.items()}


def norm_format(fmt: str | None) -> str | None:
    if fmt is None or fmt == "":
        return None
    f = str(fmt).lower().lstrip(".")
    f = _FORMAT_ALIAS.get(f, f)
    if f not in FORMATS:
        raise ValueError(f"unknown texture format '{fmt}' (use one of: {', '.join(sorted(FORMATS))})")
    return f


def norm_bit_depth(bits: Any, fmt: str | None = None) -> str | None:
    if bits is None or bits == "":
        return None
    b = str(bits).lower().replace("bit", "").replace(" ", "").replace("float", "f")
    b = {"32": "32f", "half": "16f"}.get(b, b)
    if b not in ("8", "16", "16f", "32f"):
        raise ValueError(f"bit depth '{bits}': use 8, 16, 16f or 32f")
    if fmt and b not in FORMATS[fmt]:
        raise ValueError(f"{fmt} cannot be written at {b} bit (it takes {', '.join(FORMATS[fmt])})")
    return b


def norm_padding(padding: str | None) -> str:
    p = str(padding or "infinite").lower().replace(" ", "_").replace("-", "_")
    p = _PADDING_ALIAS.get(p, p)
    if p not in PADDING:
        raise ValueError(f"padding '{padding}': use {', '.join(PADDING)} (or none)")
    return p


def is_grey(kind: str, name: str) -> bool:
    if kind == "doc":
        return name not in _COLOUR
    if kind == "mesh":
        return name in _GREY_MESH
    if kind == "virtual":
        return name not in _COLOUR_VIRTUAL
    return True


def parse_source(spec: str) -> tuple[str, str, str | None]:
    """"roughness" | "basecolor.g" | "mesh:ambient_occlusion" | "virtual:Normal_OpenGL" |
    "default:white" -> (kind, export name, component or None)."""
    s = str(spec).strip()
    comp = None
    if len(s) > 2 and s[-2] == "." and s[-1].upper() in "RGBAL":
        s, comp = s[:-2], s[-1].upper()
    if ":" in s:
        kind, name = s.split(":", 1)
        kind = {"document": "doc", "channel": "doc", "baked": "mesh", "converted": "virtual",
                "constant": "default"}.get(kind.lower(), kind.lower())
        if kind not in _KIND_TYPE:
            raise ValueError(f"unknown map kind '{kind}' in '{spec}' "
                             "(use doc:, mesh:, virtual: or default:)")
        if kind == "doc":
            name = doc_map_name(name)
        if kind == "default" and name.lower() not in ("black", "white"):
            raise ValueError(f"default maps are black or white, not '{name}'")
        return kind, (name.lower() if kind == "default" else name), comp
    if s.lower() in ("black", "white"):
        return "default", s.lower(), comp
    return "doc", doc_map_name(s), comp


def source_name(kind: str, name: str) -> str:
    return name if kind == "doc" else f"{kind}:{name}"


def available(kind: str, name: str, info: dict) -> bool:
    if kind == "doc":
        return name in info.get("channels", [])
    if kind == "mesh":
        return name in info.get("mesh_maps", [])
    if kind == "virtual":
        needs = _VIRTUAL_NEEDS.get(name)
        return needs is None or any(n in info.get("channels", []) for n in needs)
    return True


_available = available            # older name, kept for callers


class FileSpec:
    """One output file. ``channels``: [(dest, [(kind, name), ...] alternatives, component)];
    the first available alternative is used. ``optional``: skip silently when nothing is
    available (instead of reporting it as omitted)."""

    def __init__(self, template: str, channels: list, params: dict | None = None,
                 label: str | None = None, optional: bool = False, explicit: bool = False):
        self.template, self.channels = template, channels
        self.params, self.optional = dict(params or {}), optional
        self.label = label or template
        # explicit: ``params`` were asked for by the caller (a map's own format / bit depth),
        # so they win over the export-wide ones; a profile's (16-bit height) give way
        self.explicit = explicit

    def resolve(self, info: dict) -> tuple[list[dict], list[str], list[str]]:
        """-> (Painter channel entries, used "dest=source", omitted descriptions)."""
        chans, used, omitted = [], [], []
        for dest, alternatives, comp in self.channels:
            pick = next(((k, n) for k, n in alternatives if available(k, n, info)), None)
            if pick is None:
                names = " or ".join(source_name(k, n) for k, n in alternatives)
                omitted.append(f"{self.label}.{dest} ({names})")
                continue
            kind, name = pick
            grey = is_grey(kind, name)
            dests = list(dest) if dest in ("RGB", "RGBA") else [dest]
            for d in dests:
                # a grey source, or a colour one going into L or alpha, is read as grey
                src = comp or ("L" if grey or d in ("L", "A") else d)
                chans.append({"destChannel": d, "srcChannel": src, "srcMapType": _KIND_TYPE[kind],
                              "srcMapName": name})
            used.append(f"{dest}={source_name(kind, name)}" + (f".{comp}" if comp else ""))
        return chans, used, omitted


def _check_dests(dests: list[str], label: str) -> None:
    flat = [c for d in dests for c in (list(d) if d in ("RGB", "RGBA") else [d])]
    if len(flat) != len(set(flat)):
        raise ValueError(f"{label}: a destination channel is given twice ({', '.join(dests)})")
    bad = [d for d in flat if d not in ("R", "G", "B", "A", "L")]
    if bad:
        raise ValueError(f"{label}: destination channels are R, G, B, A, L, RGB or RGBA, not {bad}")
    if "L" in flat and set(flat) & {"R", "G", "B"}:
        raise ValueError(f"{label}: a file is grey (L, optional A) or colour (R, G, B, "
                         "optional A), not both")
    if not set(flat) & {"R", "G", "B", "L"}:
        raise ValueError(f"{label}: a file needs at least one of R, G, B or L besides alpha")


def file_from_spec(spec: dict, default_template: str | None = None) -> FileSpec:
    """A friendly map description -> FileSpec.

    {"file": "$textureSet_ORM", "channels": {"R": "mesh:ambient_occlusion", "G": "roughness",
     "B": "metallic"}, "format": "png", "bit_depth": "8"}. A source may be a list of
    alternatives ("diffuse|virtual:Diffuse" or ["diffuse", "virtual:Diffuse"]); ".r" etc. picks
    one component of a colour source. Painter's own map dicts (fileName / channels with
    destChannel, srcMapType, srcMapName) are accepted as well."""
    if not isinstance(spec, dict):
        raise ValueError(f"a map is an object, not {spec!r}")
    template = spec.get("file") or spec.get("fileName") or spec.get("name") or default_template
    if not template:
        raise ValueError(f"map {spec!r} has no file name ('file')")
    chans = spec.get("channels")
    entries = []
    if isinstance(chans, list):              # Painter's own layout
        for c in chans:
            kind = _TYPE_KIND.get(c.get("srcMapType", "documentMap"))
            if kind is None:
                raise ValueError(f"{template}: srcMapType '{c.get('srcMapType')}' is not one of "
                                 f"{sorted(_TYPE_KIND)}")
            name = doc_map_name(c["srcMapName"]) if kind == "doc" else c["srcMapName"]
            entries.append((c["destChannel"], [(kind, name)], c.get("srcChannel")))
    elif isinstance(chans, dict) and chans:
        for dest, src in chans.items():
            alts = src if isinstance(src, list) else str(src).split("|")
            parsed = [parse_source(a) for a in alts]
            comps = {c for _, _, c in parsed}
            if len(comps) > 1:
                raise ValueError(f"{template}.{dest}: alternatives must pick the same component")
            entries.append((str(dest).upper(), [(k, n) for k, n, _ in parsed], comps.pop()))
    else:
        raise ValueError(f"{template}: 'channels' is missing (e.g. {{\"RGB\": \"basecolor\"}})")
    _check_dests([e[0] for e in entries], template)
    params: dict[str, Any] = {}
    fmt = norm_format(spec.get("format") or spec.get("fileFormat")
                      or (spec.get("parameters") or {}).get("fileFormat"))
    if fmt:
        params["fileFormat"] = fmt
    bits = norm_bit_depth(spec.get("bit_depth") or spec.get("bitDepth")
                          or (spec.get("parameters") or {}).get("bitDepth"), fmt)
    if bits:
        params["bitDepth"] = bits
    dith = spec.get("dithering", (spec.get("parameters") or {}).get("dithering"))
    if dith is not None:
        params["dithering"] = bool(dith)
    label = spec.get("label") or template.replace("$textureSet_", "")
    return FileSpec(template, entries, params, label=label, explicit=True)


def everything(files: list[FileSpec]) -> dict:
    """A texture-set description in which every source the files name is available."""
    docs, mesh = set(), set()
    for f in files:
        for _, alts, _ in f.channels:
            for k, n in alts:
                if k == "doc":
                    docs.add(n)
                elif k == "mesh":
                    mesh.add(n)
                elif k == "virtual":
                    docs.update(_VIRTUAL_NEEDS.get(n, ()))
    return {"channels": sorted(docs), "mesh_maps": sorted(mesh)}


def friendly(maps: list[dict]) -> list[dict]:
    """Painter's map dicts (fileName / channels / parameters) -> the short form taken by
    file_from_spec: {"file", "channels": {"RGB": "basecolor", "A": "opacity"}, "format", ...}."""
    out = []
    for m in maps or []:
        by_dest: dict[str, str] = {}
        for c in m.get("channels") or []:
            kind = _TYPE_KIND.get(c.get("srcMapType"), "doc")
            name = str(c.get("srcMapName") or "")
            name = doc_map_name(name) if kind == "doc" else name
            dest = str(c.get("destChannel"))
            default = "L" if is_grey(kind, name) or dest in ("L", "A") else dest
            comp = str(c.get("srcChannel") or default)
            by_dest[dest] = source_name(kind, name) + ("" if comp == default else f".{comp.lower()}")
        chans: dict[str, str] = {}
        rgb = [by_dest.get(d) for d in "RGB"]
        if rgb[0] and rgb[0] == rgb[1] == rgb[2] and "." not in rgb[0]:
            chans["RGB"] = rgb[0]
        else:
            chans.update({d: by_dest[d] for d in "RGB" if d in by_dest})
        for d in ("L", "A"):
            if d in by_dest:
                chans[d] = by_dest[d]
        entry: dict[str, Any] = {"file": m.get("fileName"), "channels": chans}
        p = m.get("parameters") or {}
        for src, dst in (("fileFormat", "format"), ("bitDepth", "bit_depth"), ("dithering", "dithering")):
            if p.get(src) not in (None, ""):
                entry[dst] = p[src]
        out.append(entry)
    return out


def maps_to_files(maps: list[dict]) -> list[FileSpec]:
    if not isinstance(maps, list) or not maps:
        raise ValueError("maps must be a non-empty list")
    files = [file_from_spec(m) for m in maps]
    names = [f.template for f in files]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ValueError(f"two maps write the same file name: {dup}")
    return files


# ---------------------------------------------------------------------------------------------
# profiles: (file suffix, [(dest, kind, name, grey)], per-file parameters) -- a name may be
# "a|b" (first available); the last element is optional
# ---------------------------------------------------------------------------------------------
_ORM = [("R", "virtual", "AO_Mixed", True), ("G", "doc", "roughness", True), ("B", "doc", "metallic", True)]
_H16 = {"bitDepth": "16"}
PROFILES: dict[str, list[tuple]] = {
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
    # one map per file, the classic PBR layouts (what Painter's own "PBR Metallic Roughness" /
    # "PBR Specular Glossiness" presets write), made only from channels the texture set has
    "pbr_metal_rough": [("BaseColor", [("RGB", "doc", "basecolor", False)]),
                        ("Metallic", [("L", "doc", "metallic", True)]),
                        ("Roughness", [("L", "doc", "roughness", True)]),
                        ("Normal", [("RGB", "virtual", "Normal_OpenGL", False)]),
                        ("Height", [("L", "doc", "height", True)], _H16),
                        ("AO", [("L", "virtual", "AO_Mixed", True)]),
                        ("Emissive", [("RGB", "doc", "emissive", False)]),
                        ("Opacity", [("L", "doc", "opacity", True)])],
    # spec-gloss from either workflow: a spec-gloss texture set's own diffuse / specular /
    # glossiness channels, or Painter's conversion of base colour, metallic and roughness
    "pbr_spec_gloss": [("Diffuse", [("RGB", "doc", "diffuse|virtual:Diffuse", False)]),
                       ("Specular", [("RGB", "doc", "specular|virtual:Specular", False)]),
                       ("Glossiness", [("L", "doc", "glossiness|virtual:Glossiness", True)]),
                       ("Normal", [("RGB", "virtual", "Normal_OpenGL", False)]),
                       ("Height", [("L", "doc", "height", True)], _H16),
                       ("AO", [("L", "virtual", "AO_Mixed", True)]),
                       ("Emissive", [("RGB", "doc", "emissive", False)]),
                       ("Opacity", [("L", "doc", "opacity", True)])],
}
PROFILE_ALIASES = {"metal_rough": "pbr_metal_rough", "metalrough": "pbr_metal_rough",
                   "metallic_roughness": "pbr_metal_rough", "pbr_metallic_roughness": "pbr_metal_rough",
                   "spec_gloss": "pbr_spec_gloss", "specgloss": "pbr_spec_gloss",
                   "specular_glossiness": "pbr_spec_gloss", "pbr_specular_glossiness": "pbr_spec_gloss",
                   "unity": "unity_urp", "urp": "unity_urp", "hdrp": "unity_hdrp", "ue": "unreal",
                   "ue5": "unreal", "unreal_engine": "unreal", "glb": "gltf"}
#: built from what each texture set has, not from a fixed list
DYNAMIC_PROFILES = ("document_channels", "mesh_maps")


def profile_name(profile: str) -> str | None:
    p = str(profile).strip().lower().replace(" ", "_").replace("-", "_")
    p = PROFILE_ALIASES.get(p, p)
    return p if p in PROFILES or p in DYNAMIC_PROFILES else None


def _alternatives(kind: str, name: str) -> list[tuple[str, str]]:
    out = []
    for i, part in enumerate(name.split("|")):
        if i and ":" in part:
            k, n = part.split(":", 1)
            out.append((k, n))
        else:
            out.append((kind, part))
    return out


def profile_files(profile: str, ts_info: dict[str, dict] | None = None) -> list[FileSpec]:
    p = profile_name(profile)
    if p is None:
        have = sorted(PROFILES) + list(DYNAMIC_PROFILES)
        raise ValueError(f"unknown profile '{profile}' (have: {', '.join(have)})")
    if p == "document_channels":
        names: list[str] = []
        for info in (ts_info or {}).values():
            names += [c for c in info.get("channels", []) if c not in names]
        return [FileSpec(f"$textureSet_{n}", [("RGB" if n in _COLOUR else "L", [("doc", n)], None)],
                         _H16 if n in ("height", "displacement") else {}, label=n, optional=True)
                for n in names]
    if p == "mesh_maps":
        names = []
        for info in (ts_info or {}).values():
            names += [m for m in info.get("mesh_maps", []) if m not in names]
        return [FileSpec(f"$textureSet_{n}", [("L" if n in _GREY_MESH else "RGB", [("mesh", n)], None)],
                         _H16 if n in ("height", "position") else {}, label=n, optional=True)
                for n in names]
    files = []
    for entry in PROFILES[p]:
        suffix, sources = entry[0], entry[1]
        params = entry[2] if len(entry) > 2 else {}
        files.append(FileSpec(f"$textureSet_{suffix}",
                              [(dest, _alternatives(kind, name), None)
                               for dest, kind, name, *_ in sources],
                              params, label=suffix))
    return files


def file_params(f: FileSpec, fmt: str | None, bit_depth: str | None) -> dict[str, str]:
    """The format and bit depth one file is written with. A map's own explicit choice wins,
    then the export-wide ``bit_depth``, then a profile's default (dropped when the format
    cannot hold it), then the format's first depth. Raises when an explicit depth does not
    fit the file's format."""
    own_fmt = f.params.get("fileFormat")
    the_fmt = own_fmt or fmt or "png"
    own = f.params.get("bitDepth")
    if own and own not in FORMATS[the_fmt]:
        if f.explicit:
            raise ValueError(f"{f.label}: {the_fmt} cannot be written at {own} bit "
                             f"(it takes {', '.join(FORMATS[the_fmt])})")
        own = None
    if f.explicit and own:
        bits = own
    elif bit_depth:
        if bit_depth not in FORMATS[the_fmt]:
            raise ValueError(f"{f.label}: {the_fmt} cannot be written at {bit_depth} bit (it "
                             f"takes {', '.join(FORMATS[the_fmt])}); give that map its own "
                             "bit_depth or format")
        bits = bit_depth
    else:
        bits = own or FORMATS[the_fmt][0]
    out = {"bitDepth": bits}
    if own_fmt or fmt:
        out["fileFormat"] = the_fmt
    return out


def _shared(maps: list[dict], base: dict) -> dict:
    """The global ``exportParameters`` entry: ``base``, with format, bit depth and dithering
    only when every map has the same. Painter lets this entry override each map's own
    parameters (confirmed live: a global bitDepth "8" turned a 16-bit height into 8 bit), so
    a value that differs between maps must stay out of it, or one map's choice is lost."""
    out = dict(base)
    for key in ("fileFormat", "bitDepth", "dithering"):
        values = {m["parameters"].get(key) for m in maps}
        if len(values) == 1 and None not in values:
            out[key] = values.pop()
        else:
            out.pop(key, None)
    return out


def build_config(files: list[FileSpec], ts_info: dict[str, dict], out_dir: str, size: int | None = None,
                 fmt: str | None = "png", padding: str = "infinite", bit_depth: str | None = None,
                 dilation: int | None = None, dithering: bool | None = None, name: str = _PRESET,
                 uv_tiles: list | None = None) -> tuple[dict, list, dict]:
    """Export config writing ``files`` for each texture set in ``ts_info``. A source a texture
    set lacks is left out of its file (listed in ``omitted``); a file left with nothing but
    alpha is not written. Format and bit depth per file: see file_params.

    Returns (config, expected [{"texture_set", "file" (stem), "channels"}], omitted)."""
    fmt = norm_format(fmt) if fmt else None
    bit_depth = norm_bit_depth(bit_depth)
    padding = norm_padding(padding)
    presets, export_list, expected, omitted = [], [], [], {}
    all_maps: list[dict] = []
    for i, (ts, info) in enumerate(ts_info.items()):
        maps = []
        for f in files:
            chans, used, missing = f.resolve(info)
            if missing and not f.optional:
                omitted.setdefault(ts, []).extend(missing)
            if not any(c["destChannel"] in "RGBL" for c in chans):
                continue                      # nothing but (maybe) alpha: skip the file
            p = _params(size or int(info.get("size") or 2048), padding=padding)
            if size is None and not info.get("size"):
                p.pop("sizeLog2")
            p.pop("bitDepth")
            p.pop("fileFormat")
            p.update(file_params(f, fmt, bit_depth))
            if "dithering" in f.params:
                p["dithering"] = f.params["dithering"]
            if dilation is not None:
                p["dilationDistance"] = int(dilation)
            if dithering is not None:
                p["dithering"] = bool(dithering)
            tiles = info.get("tiles") and "$udim" not in f.template and "$uvTile" not in f.template
            maps.append({"fileName": f.template + (".$udim" if tiles else ""), "channels": chans,
                         "parameters": p})
            expected.append({"texture_set": ts, "file": f.template.replace("$textureSet", ts),
                             "channels": used})
        if maps:
            presets.append({"name": f"{name}_{i}", "maps": maps})
            all_maps += maps
            entry: dict[str, Any] = {"rootPath": ts, "exportPreset": f"{name}_{i}"}
            if uv_tiles and info.get("tiles"):
                entry["filter"] = {"uvTiles": uv_tiles}
            export_list.append(entry)
    base = _params(size or 2048, padding=padding)
    if size is None:
        base.pop("sizeLog2")
    if dilation is not None:
        base["dilationDistance"] = int(dilation)
    if dithering is not None:
        base["dithering"] = bool(dithering)
    if fmt is None:
        base.pop("fileFormat")
    cfg = {"exportPath": out_dir, "exportShaderParams": False,
           "defaultExportPreset": presets[0]["name"] if presets else name,
           "exportPresets": presets, "exportList": export_list,
           "exportParameters": [{"parameters": _shared(all_maps, base)}]}
    return cfg, expected, omitted


def profile_config(profile: str, ts_info: dict[str, dict], out_dir: str, size: int | None = None,
                   fmt: str = "png", padding: str = "infinite", **kw) -> tuple[dict, list, dict]:
    """Packed export for ``profile``. Channels a texture set lacks are left out of the packed
    file and listed in ``omitted``; a file with no available source at all is not written.

    Returns (config, expected [{"texture_set", "file" (stem), "channels"}], omitted)."""
    p = profile_name(profile)
    files = profile_files(profile, ts_info)
    return build_config(files, ts_info, out_dir, size, fmt, padding, name=f"{_PRESET}_{p}", **kw)


def udim_tiles(tiles: list | None) -> list[list[int]] | None:
    """UV tiles as [[u, v], ...] from UDIM numbers (1001, 1012) or [u, v] pairs."""
    if not tiles:
        return None
    out = []
    for t in tiles:
        if isinstance(t, (list, tuple)) and len(t) == 2:
            out.append([int(t[0]), int(t[1])])
        elif str(t).isdigit() and 1001 <= int(t) <= 9999:
            n = int(t) - 1001
            out.append([n % 10, n // 10])
        else:
            raise ValueError(f"UV tile {t!r}: give a UDIM number (1001) or [u, v]")
    return out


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
    ("$0.uid", "$2.layers.0.uid"); "$<i>" alone by the whole result.

    Only a whole string is a reference, and path parts are letters, digits and "_": a part
    indexes a list as a number (no negative indexes), anything else is a key. A call that
    has not run, or a missing key or index, raises ValueError. The value keeps its type."""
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
