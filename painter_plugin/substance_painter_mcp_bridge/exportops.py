"""Export: textures for every texture set with any preset, export presets saved as real
Painter .spexp files, and meshes (OBJ, FBX, glTF and GLB with textures wired in, USD, DAE,
PLY).

* ``export.run``: one export of all (or some) texture sets with a built-in profile
  (engines, PBR metal-rough, PBR spec-gloss, every channel, every mesh map), any Painter
  preset (by name or URL) or maps described inline; checked against the file list Painter
  predicts (``list_project_textures``), so a missing or empty file is reported.
* ``export.presets``: list Painter's presets and the built-in profiles, or show one preset's
  output maps.
* ``export.preset_save``: write a preset as a .spexp onto a shelf (it then appears in
  Painter's Export window and in every project) and read it back with Painter's own reader.
* ``export.spexp_calibrate``: measure how this Painter numbers map sources in .spexp files.
* ``export.preset_read``: read a .spexp file.
* ``export.mesh``: export the mesh, with a check of what was written.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import substance_painter.application as application
import substance_painter.export as export
import substance_painter.resource as resource
import substance_painter.textureset as textureset

from . import exportcfg, gltfpack, marshal, spexp
from .ops import _require_project, _texture_set_info, _try
from .registry import OpError, op, require


def _bad(exc: Exception) -> OpError:
    return OpError(str(exc), kind="bad_params")


def _fold(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


# ---------------------------------------------------------------------------------------------
# Painter's own presets
# ---------------------------------------------------------------------------------------------
def _painter_presets() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in _try(export.list_predefined_export_presets) or []:
        out.append({"name": str(getattr(p, "name", "")), "url": str(getattr(p, "url", "")),
                    "kind": "predefined", "_obj": p})
    for p in _try(export.list_resource_export_presets) or []:
        rid = getattr(p, "resource_id", None)
        if rid is None:
            continue
        out.append({"name": str(getattr(rid, "name", "")), "url": str(_try(rid.url) or ""), "kind": "shelf",
                    "shelf": str(getattr(rid, "context", "")), "_obj": p})
    return out


def _public(p: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in p.items() if not k.startswith("_")}


def _rank(p: dict[str, Any]) -> int:
    """Prefer the person's own shelves, then Painter's starter shelf, then built-in presets."""
    if p["kind"] == "predefined":
        return 2
    return 1 if p.get("shelf") in ("starter_assets", "allegorithmic") else 0


def _find_preset(spec: str, presets: list[dict[str, Any]]) -> dict[str, Any]:
    s = str(spec).strip()
    tests = (lambda p: p["url"] == s, lambda p: p["name"] == s, lambda p: p["name"].lower() == s.lower(),
             lambda p: _fold(p["name"]) == _fold(s), lambda p: _fold(s) in _fold(p["name"]))
    for test in tests:
        hits = [p for p in presets if test(p)]
        if not hits:
            continue
        best = min(_rank(p) for p in hits)
        hits = [p for p in hits if _rank(p) == best]
        if len(hits) == 1:
            return hits[0]
        raise OpError(f"{len(hits)} export presets match {s!r}: "
                      + "; ".join(f"{h['name']} ({h['url']})" for h in hits[:10]) + ". Pass the URL.",
                      kind="ambiguous_preset")
    profiles = sorted(exportcfg.PROFILES) + list(exportcfg.DYNAMIC_PROFILES)
    names = sorted({p["name"] for p in presets})
    raise OpError(f"No export preset or profile called {s!r}. Profiles: {', '.join(profiles)}. "
                  f"Painter presets: {', '.join(names[:60]) or 'none listed'}.", kind="unknown_preset")


def _painter_named(spec: str) -> bool:
    """True when ``spec`` is exactly a Painter preset's name or URL and not a profile's own
    name: "PBR Metallic Roughness" is Painter's preset, "pbr_metal_rough" the profile."""
    key = spec.strip().lower()
    if key in exportcfg.PROFILES or key in exportcfg.DYNAMIC_PROFILES:
        return False
    return any(p["url"] == spec.strip() or p["name"].lower() == key for p in _painter_presets())


def _maps_of(got: Any) -> list[dict[str, Any]]:
    """list_output_maps() returns a list of map dicts (documented as dict in places)."""
    if isinstance(got, dict):
        got = got.get("maps") or list(got.values())
    return [marshal.value(m) if not isinstance(m, dict) else m for m in (got or [])]


def _output_maps(p: dict[str, Any]) -> list[dict[str, Any]]:
    obj = p["_obj"]
    if p["kind"] == "predefined":
        return _maps_of(obj.list_output_maps(textureset.get_active_stack()))
    return _maps_of(obj.list_output_maps())


# ---------------------------------------------------------------------------------------------
# texture export
# ---------------------------------------------------------------------------------------------
def _listed(config: dict[str, Any]) -> dict[str, list[str]] | None:
    """Files Painter says the config will write, per texture set (None: not available)."""
    try:
        got = export.list_project_textures(config)
    except Exception:  # noqa: BLE001 - older Painter, or a config it only rejects at export
        return None
    out: dict[str, list[str]] = {}
    for key, files in (got or {}).items():
        if isinstance(key, (tuple, list)):
            ts, stack = str(key[0]), (str(key[1]) if len(key) > 1 and key[1] else "")
        else:
            ts, stack = str(key), ""
        out.setdefault(f"{ts}/{stack}" if stack else ts, []).extend(str(f) for f in files or [])
    return out


def _sets_param(value: Any) -> list[str] | None:
    if value in (None, "", "*", "all", []):
        return None
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def _size(value: Any) -> int | None:
    if value in (None, "", 0):
        return None
    n = int(value)
    if n < 128 or n > 16384 or n & (n - 1):
        raise OpError(f"size {value}: a power of two from 128 to 16384 (omit it to keep each texture "
                      "set's own size)", kind="bad_params")
    return n


def build_export(params: dict[str, Any], preset: Any = None, maps: Any = None,
                 out_dir: str | None = None) -> dict[str, Any]:
    """Resolve a preset / profile / inline maps into a config. Returns {"config", "preset",
    "expected" (profile stems), "omitted"}."""
    sets = _sets_param(params.get("texture_sets"))
    info = _texture_set_info(sets)
    try:
        fmt = exportcfg.norm_format(params.get("format"))
        bits = exportcfg.norm_bit_depth(params.get("bit_depth"), fmt)
        padding = exportcfg.norm_padding(params.get("padding"))
        tiles = exportcfg.udim_tiles(params.get("uv_tiles"))
    except ValueError as exc:
        raise _bad(exc) from exc
    size = _size(params.get("size"))
    dilation = params.get("dilation")
    if dilation is not None and not 0 <= int(dilation) <= 256:
        raise OpError("dilation is 0 to 256 pixels", kind="bad_params")
    dithering = params.get("dithering")
    out_dir = out_dir or params.get("out_dir") or _try(export.get_default_export_path) \
        or os.path.join(tempfile.gettempdir(), "substance_painter_mcp_export")
    out_dir = os.path.abspath(str(out_dir))
    expected: list = []
    omitted: dict = {}
    if maps:
        try:
            files = exportcfg.maps_to_files(maps)
            config, expected, omitted = exportcfg.build_config(
                files, info, out_dir, size, fmt or "png", padding, bits, dilation, dithering,
                "mcp_custom", tiles)
        except ValueError as exc:
            raise _bad(exc) from exc
        chosen = {"kind": "custom", "maps": len(files)}
    elif preset and exportcfg.profile_name(str(preset)) and not _painter_named(str(preset)):
        try:
            config, expected, omitted = exportcfg.profile_config(
                str(preset), info, out_dir, size, fmt or "png", padding, bit_depth=bits, dilation=dilation,
                dithering=dithering, uv_tiles=tiles)
        except ValueError as exc:
            raise _bad(exc) from exc
        chosen = {"kind": "profile", "name": exportcfg.profile_name(str(preset))}
    elif preset:
        p = _find_preset(str(preset), _painter_presets())
        base: dict[str, Any] = {"paddingAlgorithm": padding}
        if fmt:
            base["fileFormat"] = fmt
        if bits:
            base["bitDepth"] = bits
        if size:
            base["sizeLog2"] = size.bit_length() - 1
        if dilation is not None:
            base["dilationDistance"] = int(dilation)
        elif padding in ("transparent", "color", "diffusion"):
            base["dilationDistance"] = 16
        if dithering is not None:
            base["dithering"] = bool(dithering)
        export_list = []
        for ts, ts_info in info.items():
            entry: dict[str, Any] = {"rootPath": ts}
            if tiles and ts_info.get("tiles"):
                entry["filter"] = {"uvTiles": tiles}
            export_list.append(entry)
        config = {"exportPath": out_dir, "exportShaderParams": False, "defaultExportPreset": p["url"],
                  "exportList": export_list, "exportParameters": [{"parameters": base}]}
        chosen = _public(p)
    else:
        raise OpError("Give a preset (a profile such as pbr_metal_rough, or a Painter preset name / URL) "
                      "or maps.", kind="bad_params")
    if params.get("shader_params"):
        config["exportShaderParams"] = True
    only = params.get("only_maps")
    if only:
        for entry in config["exportList"]:
            entry.setdefault("filter", {})["outputMaps"] = [str(o) for o in only]
    return {"config": config, "preset": chosen, "expected": expected, "omitted": omitted, "out_dir": out_dir,
            "texture_sets": list(info)}


def run_export(built: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    t0 = time.time()
    config = built["config"]
    out: dict[str, Any] = {"preset": built["preset"], "out_dir": built["out_dir"],
                           "texture_sets": built["texture_sets"]}
    if built["omitted"]:
        out["omitted_channels"] = built["omitted"]
    if not config["exportList"]:
        out.update({"status": "nothing to export", "files": {}})
        return out
    listed = _listed(config)
    if dry_run:
        predicted = {e["texture_set"]: [e["file"]] for e in built["expected"]}
        out.update({"dry_run": True, "config": config,
                    "files": listed if listed is not None else predicted})
        if listed is None:
            out["note"] = "Painter did not list the files; these are the expected names without extension"
        return out
    Path(built["out_dir"]).mkdir(parents=True, exist_ok=True)
    try:
        result = export.export_project_textures(config)
    except Exception as exc:  # noqa: BLE001 - Painter raises instead of returning an error status
        raise OpError(f"Painter refused the export: {exc}", kind="export_failed") from exc
    status = str(marshal.value(_try(lambda: result.status)))
    written: dict[str, list[str]] = {}
    for key, files in (_try(lambda: result.textures) or {}).items():
        ts = str(key[0]) if isinstance(key, (tuple, list)) else str(key)
        written.setdefault(ts, []).extend(str(f) for f in files or [])
    expected_paths = [p for files in (listed or {}).values() for p in files]
    if listed is None:                       # fall back to the profile's own file stems
        all_paths = [p for files in written.values() for p in files]
        check = exportcfg.verify_files(all_paths, built["expected"])
        missing = [c["file"] for c in check if not c["files"]]
    else:
        missing = [p for p in expected_paths if not os.path.isfile(p)]
    present = [p for files in written.values() for p in files if os.path.isfile(p)]
    empty = [p for p in present if os.path.getsize(p) == 0]
    out.update({"status": status, "message": str(_try(lambda: result.message) or ""),
                "files": written, "written": len(present), "missing_files": missing, "empty_files": empty,
                "bytes": sum(os.path.getsize(p) for p in present), "seconds": round(time.time() - t0, 2)})
    if "cancel" in status.lower():
        out["note"] = "the export was cancelled in Painter; the files listed were written before that"
    return out


@op("export.run")
def export_run(params: dict[str, Any]) -> dict[str, Any]:
    """Export textures of every texture set (or ``texture_sets``) with ``preset`` (a profile:
    unreal, unity_urp, unity_hdrp, godot, gltf, pbr_metal_rough, pbr_spec_gloss,
    document_channels, mesh_maps; or a Painter preset name / URL) or inline ``maps``.
    Options: out_dir, size, format, bit_depth, padding, dilation, dithering, uv_tiles,
    only_maps, shader_params, dry_run (list the files without writing)."""
    _require_project()
    built = build_export({"texture_sets": params.get("texture_sets"), "format": params.get("format"),
                          "bit_depth": params.get("bit_depth"), "padding": params.get("padding"),
                          "uv_tiles": params.get("uv_tiles"), "size": params.get("size"),
                          "dilation": params.get("dilation"), "dithering": params.get("dithering"),
                          "out_dir": params.get("out_dir"), "shader_params": params.get("shader_params"),
                          "only_maps": params.get("only_maps")},
                         params.get("preset"), params.get("maps"))
    return run_export(built, bool(params.get("dry_run")))


@op("export.presets")
def export_presets(params: dict[str, Any]) -> dict[str, Any]:
    """Without ``preset``: Painter's presets (built-in and on shelves) and the profiles here.
    With ``preset`` (name or URL, or a profile name): its output maps, in the short form that
    ``maps`` takes, so a preset can be copied, edited and saved under a new name."""
    preset = params.get("preset")
    if not preset:
        presets = _painter_presets()
        return {"profiles": {name: [f.label for f in exportcfg.profile_files(name)]
                             for name in exportcfg.PROFILES}
                | {name: "built per texture set" for name in exportcfg.DYNAMIC_PROFILES},
                "painter_presets": [_public(p) for p in presets], "total": len(presets)}
    if exportcfg.profile_name(str(preset)) and not _painter_named(str(preset)):
        info = _try(lambda: _texture_set_info(None)) or {}
        name = exportcfg.profile_name(str(preset))
        files = exportcfg.profile_files(name, info)
        maps = []
        for f in files:
            chans, _, _ = f.resolve(exportcfg.everything([f]))
            maps.append({"fileName": f.template, "channels": chans, "parameters": dict(f.params)})
        return {"preset": {"kind": "profile", "name": name}, "maps": exportcfg.friendly(maps)}
    p = _find_preset(str(preset), _painter_presets())
    if p["kind"] == "predefined":
        _require_project()               # its maps depend on the active texture set's channels
    raw = _output_maps(p)
    return {"preset": _public(p), "maps": exportcfg.friendly(raw), "painter_maps": raw}


# ---------------------------------------------------------------------------------------------
# .spexp: ids, calibration, saving
# ---------------------------------------------------------------------------------------------
def _cache_file() -> str:
    base = (os.environ.get("PAINTER_MCP_DATA")
            or os.path.join(os.path.expanduser("~"), ".substance_painter_mcp"))
    return os.path.join(base, "spexp_ids.json")


def _version() -> str:
    return str(_try(application.version) or "unknown")


def _load_cache() -> dict[str, Any]:
    try:
        with open(_cache_file(), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def id_table() -> dict[str, Any]:
    """Ids to write: the known ones, overridden by this Painter version's calibration."""
    table: dict[str, Any] = {"layout": 0, "number_type": spexp.QV_ULONGLONG, "calibrated": False,
                             "documentMap": dict(spexp.KNOWN_IDS["documentMap"]),
                             "meshMap": dict(spexp.KNOWN_IDS["meshMap"]), "defaultMap": {}, "bit_depths": {}}
    cal = _load_cache().get(_version())
    if cal:
        for key in ("documentMap", "meshMap", "defaultMap", "bit_depths"):
            table[key].update(cal.get(key) or {})
        for key in ("layout", "number_type", "mesh_ids_are_names"):
            if key in cal:
                table[key] = cal[key]
        table["calibrated"] = True
    return table


class NeedsCalibration(Exception):
    def __init__(self, what: list[str]):
        super().__init__(", ".join(what))
        self.what = what


def _encode_files(files: list[exportcfg.FileSpec], table: dict[str, Any]) -> spexp.Obj:
    missing: list[str] = []
    maps = []
    nt = int(table.get("number_type", spexp.QV_ULONGLONG))
    for f in files:
        entries: dict[str, tuple] = {}
        for dest, alts, comp in f.channels:
            if len(alts) != 1:
                names = " | ".join(exportcfg.source_name(k, n) for k, n in alts)
                raise ValueError(f"{f.label}.{dest}: a saved preset holds one source per channel, "
                                 f"not alternatives ({names})")
            kind, name = alts[0]
            grey = exportcfg.is_grey(kind, name)
            for d in (list(dest) if dest in ("RGB", "RGBA") else [dest]):
                entries[d] = (kind, name, comp or ("L" if grey or d in ("L", "A") else d))
        if "L" in entries:
            order = ["L"] + (["A"] if "A" in entries else [])
        else:
            gap = [c for c in "RGB" if c not in entries]
            if gap:
                raise ValueError(f"{f.label}: a saved preset fills R, G and B (missing "
                                 f"{', '.join(gap)}); use black or white for a channel you do "
                                 "not need")
            order = ["R", "G", "B"] + (["A"] if "A" in entries else [])
        chans = []
        for d in order:
            kind, name, comp = entries[d]
            if kind == "virtual":
                chans.append(spexp.channel(comp, name, spexp.MAP_ID_TYPE["virtualMap"]))
            elif kind == "doc":
                mid = table["documentMap"].get(name)
                if mid is None:
                    missing.append(name)
                    continue
                chans.append(spexp.channel(comp, int(mid), spexp.MAP_ID_TYPE["documentMap"], nt))
            elif kind == "mesh":
                mid = table["meshMap"].get(name)
                if mid is None:
                    missing.append(f"mesh:{name}")
                    continue
                chans.append(spexp.channel(comp, mid if isinstance(mid, str) else int(mid),
                                           spexp.MAP_ID_TYPE["meshMap"], nt))
            else:
                hit = table["defaultMap"].get(name)
                if hit is None:
                    missing.append(f"default:{name}")
                    continue
                chans.append(spexp.channel(comp, hit[1], int(hit[0]), nt))
        bits = f.params.get("bitDepth")
        depth = 0
        if bits:
            if str(bits) not in table["bit_depths"]:
                missing.append(f"bit depth {bits}")
            else:
                depth = int(table["bit_depths"][str(bits)])
        maps.append(spexp.export_map(f.template, chans, f.params.get("fileFormat") or "png", depth,
                                     bool(f.params.get("dithering", False))))
    if missing:
        raise NeedsCalibration(sorted(set(missing)))
    return spexp.preset(maps)


def _tmpdir() -> str:
    d = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_spexp")
    os.makedirs(d, exist_ok=True)
    return d


def _read_preset_file(path: str) -> list[dict[str, Any]]:
    """Import a .spexp as a session resource (gone when Painter closes) and read it back."""
    res = resource.import_session_resource(path, resource.Usage.EXPORT)
    return _maps_of(export.ResourceExportPreset(res.identifier()).list_output_maps())


def _probe(probes: list[tuple[str, spexp.Obj]], layout: int, budget: list[int],
           failures: list[str]) -> dict[str, dict[str, Any]]:
    """Painter's reading of each probe map (keyed by its file name); a probe Painter rejects
    is isolated by halving the batch."""
    if budget[0] <= 0:
        failures += [k for k, _ in probes]
        return {}
    budget[0] -= 1
    path = os.path.join(_tmpdir(), f"mcp_probe_{uuid.uuid4().hex[:10]}.spexp")
    with open(path, "wb") as fh:
        fh.write(spexp.encode(spexp.preset([m for _, m in probes]), layout))
    try:
        got = _read_preset_file(path)
        return {str(m.get("fileName")): m for m in got}
    except Exception:  # noqa: BLE001 - one unreadable entry can spoil the batch
        if len(probes) == 1:
            failures.append(probes[0][0])
            return {}
        mid = len(probes) // 2
        a = _probe(probes[:mid], layout, budget, failures)
        return {**a, **_probe(probes[mid:], layout, budget, failures)}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _first(m: dict[str, Any] | None) -> dict[str, Any] | None:
    chans = (m or {}).get("channels") or []
    return chans[0] if chans else None


def calibrate(layout: int | None = None, budget: int = 300) -> dict[str, Any]:
    """Write probe presets, read them back with Painter's own reader, and record which id
    means which map in this Painter version."""
    t0 = time.time()
    known = spexp.KNOWN_IDS["documentMap"]
    probes: list[tuple[str, spexp.Obj]] = []

    def add(key: str, chans: list[spexp.Obj], **kw) -> None:
        probes.append((key, spexp.export_map(key, chans, **kw)))

    for bit in range(64):
        add(f"mcpprobe_doc_{bit}", [spexp.channel("L", 1 << bit, 1)])
    for i in range(32):
        add(f"mcpprobe_mesh_{i}", [spexp.channel("L", i, 3)])
    for name in exportcfg.MESH_MAPS:
        add(f"mcpprobe_meshname_{name}", [spexp.channel("L", name, 3)])
    for t in (0, 3, 4, 5, 6):
        for v in ("black", "white"):
            add(f"mcpprobe_default_{t}_{v}", [spexp.channel("L", v, t)])
    add("mcpprobe_rgba", [spexp.channel("R", known["basecolor"], 1),
                          spexp.channel("G", known["basecolor"], 1),
                          spexp.channel("B", known["basecolor"], 1),
                          spexp.channel("L", known["opacity"], 1)])
    add("mcpprobe_la", [spexp.channel("L", known["roughness"], 1), spexp.channel("L", known["opacity"], 1)])
    for depth in (8, 16, 32):
        add(f"mcpprobe_depth_{depth}", [spexp.channel("L", known["roughness"], 1)], bitdepth=depth)
    add("mcpprobe_format_exr", [spexp.channel("L", known["roughness"], 1)], fileformat="exr", bitdepth=32)

    tried: list[dict[str, Any]] = []
    got: dict[str, dict[str, Any]] = {}
    used_layout = None
    for lay in ([layout] if layout is not None else [0, 1]):
        failures: list[str] = []
        left = [budget]
        got = _probe(probes, lay, left, failures)
        tried.append({"layout": lay, "read": len(got), "rejected": len(failures),
                      "imports": budget - left[0]})
        if got:
            used_layout = lay
            break
    if used_layout is None:
        raise OpError("Painter read none of the probe presets in either .spexp layout, so presets cannot be "
                      f"saved as files on this version ({_version()}). Export with inline maps instead.",
                      kind="unsupported")

    doc, mesh, default, depths = {}, {}, {}, {}
    for bit in range(64):
        ch = _first(got.get(f"mcpprobe_doc_{bit}"))
        if ch and ch.get("srcMapType") == "documentMap" and ch.get("srcMapName"):
            doc[exportcfg.doc_map_name(ch["srcMapName"])] = 1 << bit
    for i in range(32):
        ch = _first(got.get(f"mcpprobe_mesh_{i}"))
        if ch and ch.get("srcMapType") == "meshMap" and ch.get("srcMapName"):
            mesh.setdefault(str(ch["srcMapName"]), i)
    names_ok = []
    for name in exportcfg.MESH_MAPS:
        ch = _first(got.get(f"mcpprobe_meshname_{name}"))
        if ch and ch.get("srcMapType") == "meshMap" and ch.get("srcMapName") == name:
            names_ok.append(name)
    for t in (0, 3, 4, 5, 6):
        for v in ("black", "white"):
            ch = _first(got.get(f"mcpprobe_default_{t}_{v}"))
            if ch and ch.get("srcMapType") == "defaultMap" and str(ch.get("srcMapName", "")).lower() == v:
                default.setdefault(v, [t, v])
    for depth in (8, 16, 32):
        m = got.get(f"mcpprobe_depth_{depth}") or {}
        b = (m.get("parameters") or {}).get("bitDepth")
        if b not in (None, ""):
            depths.setdefault(str(b), depth)
    rgba = got.get("mcpprobe_rgba") or {}
    structure = [(c.get("destChannel"), c.get("srcChannel")) for c in rgba.get("channels") or []]
    la = [(c.get("destChannel"), c.get("srcChannel"))
          for c in (got.get("mcpprobe_la") or {}).get("channels") or []]
    disagree = {n: [v, doc[n]] for n, v in known.items() if n in doc and doc[n] != v}
    result = {"painter": _version(), "layout": used_layout, "number_type": spexp.QV_ULONGLONG,
              "documentMap": doc, "meshMap": mesh, "mesh_ids_are_names": names_ok,
              "defaultMap": default, "bit_depths": depths,
              "structure_rgba": structure, "structure_la": la,
              "structure_ok": structure == [("R", "R"), ("G", "G"), ("B", "B"), ("A", "L")],
              "known_ids_disagree": disagree, "tried": tried, "seconds": round(time.time() - t0, 1)}
    if names_ok and not mesh:
        result["meshMap"] = {n: n for n in names_ok}
    cache = _load_cache()
    keep = ("layout", "number_type", "documentMap", "meshMap", "defaultMap", "bit_depths")
    cache[_version()] = {k: result[k] for k in keep}
    os.makedirs(os.path.dirname(_cache_file()), exist_ok=True)
    with open(_cache_file(), "w", encoding="utf-8") as fh:
        json.dump(cache, fh, indent=1)
    result["saved_to"] = _cache_file()
    return result


@op("export.spexp_calibrate")
def export_spexp_calibrate(params: dict[str, Any]) -> dict[str, Any]:
    """Measure how this Painter numbers map sources in .spexp files (probe presets imported
    for this session only, read back with Painter's own reader). Cached per Painter version;
    ``force`` measures again. Needed only for sources not seen in Painter-written presets."""
    if not params.get("force"):
        cached = _load_cache().get(_version())
        if cached:
            return {"cached": True, "painter": _version(), **cached}
    layout = params.get("layout")
    return calibrate(None if layout is None else int(layout))


def _compare(want: list[dict[str, Any]], got: list[dict[str, Any]]) -> list[str]:
    def norm(maps):
        out = {}
        for m in maps:
            chans = []
            for c in m.get("channels") or []:
                kind = c.get("srcMapType")
                name = str(c.get("srcMapName") or "")
                if kind == "documentMap":
                    name = exportcfg.doc_map_name(name)
                chans.append((c.get("destChannel"), kind, name, c.get("srcChannel")))
            fmt = str((m.get("parameters") or {}).get("fileFormat") or "")
            out[str(m.get("fileName"))] = (sorted(chans), fmt)
        return out
    w, g = norm(want), norm(got)
    diffs = []
    for name, (chans, fmt) in w.items():
        if name not in g:
            diffs.append(f"{name}: not in the saved preset")
            continue
        if chans != g[name][0]:
            diffs.append(f"{name}: wrote {chans}, Painter reads {g[name][0]}")
        if fmt and g[name][1] and fmt != g[name][1]:
            diffs.append(f"{name}: format {fmt}, Painter reads {g[name][1]}")
    diffs += [f"{name}: extra map in the saved preset" for name in g if name not in w]
    return diffs


def _safe_name(name: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip(" .")
    if not safe:
        raise OpError("The preset needs a name.", kind="bad_params")
    return safe


@op("export.preset_save")
def export_preset_save(params: dict[str, Any]) -> dict[str, Any]:
    """Save ``maps`` as a Painter export preset called ``name``: a .spexp imported onto a shelf
    (``shelf``, default the user's; ``to_shelf`` false skips it) and/or written to ``path``.
    The shelf copy is read back with Painter's own reader and compared with what was asked
    (``verified``). Sources never seen in Painter-written presets are measured first
    (export.spexp_calibrate) unless ``calibrate`` is false. ``overwrite`` replaces a preset of
    the same name on that shelf."""
    name = str(require(params, "name"))
    safe = _safe_name(name)
    try:
        files = exportcfg.maps_to_files(require(params, "maps"))
    except ValueError as exc:
        raise _bad(exc) from exc
    table = id_table()
    calibration = None
    try:
        doc = _encode_files(files, table)
    except ValueError as exc:
        raise _bad(exc) from exc
    except NeedsCalibration as need:
        if params.get("calibrate") is False or table.get("calibrated"):
            raise OpError(f"This Painter's .spexp ids for {', '.join(need.what)} are not known"
                          + (" (calibration did not find them)" if table.get("calibrated") else
                             "; run export.spexp_calibrate or leave calibrate on")
                          + ". Export with inline maps (painter_export maps) instead, or leave "
                          "these sources out.", kind="unknown_ids") from None
        calibration = calibrate()
        table = id_table()
        try:
            doc = _encode_files(files, table)
        except NeedsCalibration as still:
            raise OpError(f"Painter did not recognise {', '.join(still.what)} in any probe, so "
                          "these cannot be saved in a .spexp on this version. Export with "
                          "inline maps instead.",
                          kind="unknown_ids") from None
    layout = int(params.get("layout", table.get("layout", 0)))
    data = spexp.encode(doc, layout)
    out: dict[str, Any] = {"name": name, "maps": len(files), "layout": layout, "bytes": len(data)}
    if calibration:
        out["calibrated"] = {k: calibration[k] for k in ("documentMap", "meshMap", "defaultMap", "layout")}
    if params.get("path"):
        target = os.path.abspath(str(params["path"]))
        if not target.lower().endswith(".spexp"):
            target = os.path.join(target, safe + ".spexp") if os.path.isdir(target) else target + ".spexp"
        if os.path.exists(target) and not params.get("overwrite"):
            raise OpError(f"{target} exists; pass overwrite=true to replace it.", kind="exists")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)
        out["file"] = target
    if params.get("to_shelf", True):
        shelf_name = params.get("shelf")
        shelves = list(resource.Shelves.all())
        shelf = resource.Shelves.user_shelf() if not shelf_name else next(
            (s for s in shelves if s.name() == shelf_name), None)
        if shelf is None or not shelf.can_import_resources():
            raise OpError(f"Shelf {shelf_name!r} is missing or read-only. Writable: "
                          f"{[s.name() for s in shelves if _try(s.can_import_resources)]}", kind="bad_params")
        clash = [p for p in _painter_presets() if p["kind"] == "shelf" and p["name"] == name
                 and p.get("shelf") == shelf.name()]
        if clash and not params.get("overwrite"):
            raise OpError(f"Shelf {shelf.name()!r} already has an export preset called {name!r}; pass "
                          "overwrite=true or choose another name.", kind="exists")
        tmp = os.path.join(tempfile.mkdtemp(prefix="mcp_spexp_"), safe + ".spexp")
        with open(tmp, "wb") as fh:
            fh.write(data)
        res = shelf.import_resource(tmp, resource.Usage.EXPORT, name)
        rid = res.identifier()
        out["resource"] = {"name": str(rid.name), "url": str(_try(rid.url) or ""), "shelf": shelf.name()}
        if clash:
            out["replaced"] = [c["url"] for c in clash]
        if params.get("verify", True):
            want = []
            for f in files:
                chans, _, _ = f.resolve(exportcfg.everything([f]))
                want.append({"fileName": f.template, "channels": chans,
                             "parameters": {"fileFormat": f.params.get("fileFormat") or "png"}})
            try:
                got = _maps_of(export.ResourceExportPreset(rid).list_output_maps())
                diffs = _compare(want, got)
                out["verified"] = not diffs
                if diffs:
                    out["differences"] = diffs
            except Exception as exc:  # noqa: BLE001
                out["verified"] = False
                out["differences"] = [f"Painter could not read the saved preset back: {exc}"]
        shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)
    if "file" not in out and "resource" not in out:
        raise OpError("Nothing written: give a path, or leave to_shelf on.", kind="bad_params")
    return out


@op("export.preset_read")
def export_preset_read(params: dict[str, Any]) -> dict[str, Any]:
    """Read a .spexp file (``path``): its maps with raw ids, named where the ids are known.
    ``painter`` true also asks Painter to read it (session import) for the definitive names."""
    path = os.path.abspath(str(require(params, "path")))
    try:
        with open(path, "rb") as fh:
            doc = spexp.decode(fh.read())
    except (OSError, spexp.SpexpError) as exc:
        raise OpError(f"Cannot read {path}: {exc}", kind="bad_params") from exc
    table = id_table()
    back = {kind: {v if not isinstance(v, list) else tuple(v): k for k, v in table[kind].items()}
            for kind in ("documentMap", "meshMap")}
    type_kind = {v: k for k, v in spexp.MAP_ID_TYPE.items()}
    maps = spexp.describe(doc)
    for m in maps:
        for c in m["channels"]:
            kind = type_kind.get(c["map_id_type"])
            c["source"] = c["map_id"] if kind == "virtualMap" else back.get(kind, {}).get(c["map_id"])
            c["kind"] = kind
    out: dict[str, Any] = {"path": path, "layout": doc.layout, "maps": maps}
    if params.get("painter"):
        out["painter_maps"] = exportcfg.friendly(_read_preset_file(path))
    return out


# ---------------------------------------------------------------------------------------------
# mesh export
# ---------------------------------------------------------------------------------------------
MESH_EXT = (".obj", ".fbx", ".gltf", ".glb", ".usd", ".dae", ".ply")
_MESH_OPTION = {"base": "BaseMesh", "triangulated": "TriangulatedMesh",
                "tessellated": "TessellationNormalsBaseMesh",
                "tessellatedrecomputenormals": "TessellationRecomputeNormals"}


def _companions(main: str, since: float) -> list[str]:
    """Files written next to ``main`` with the same stem since ``since`` (.mtl, .bin, ...)."""
    folder, stem = os.path.dirname(main), os.path.splitext(os.path.basename(main))[0]
    out = []
    try:
        for f in sorted(os.listdir(folder)):
            p = os.path.join(folder, f)
            if (p != main and os.path.isfile(p) and os.path.splitext(f)[0] == stem
                    and os.path.getmtime(p) >= since):
                out.append(p)
    except OSError:
        pass
    return out


@op("export.mesh")
def export_mesh_op(params: dict[str, Any]) -> dict[str, Any]:
    """Export the project's mesh to ``path``; the extension picks the format: .obj, .fbx,
    .gltf, .glb (packed here from Painter's glTF), .usd, .dae, .ply. ``mesh``: base,
    triangulated, tessellated, tessellated_recompute_normals. ``textures`` (glTF / GLB):
    also export the texture sets with the glTF profile and wire them into the materials
    (texture_size, texture_format png or jpeg, padding, texture_sets)."""
    _require_project()
    path = os.path.abspath(str(require(params, "path")))
    ext = os.path.splitext(path)[1].lower()
    if ext not in MESH_EXT:
        raise OpError(f"Painter exports meshes as .obj, .fbx, .gltf, .usd, .dae or .ply (and .glb here), not "
                      f"{ext or 'a path without extension'}.", kind="bad_params")
    key = re.sub(r"[^a-z]", "", str(params.get("mesh") or "base").lower())
    if key not in _MESH_OPTION:
        raise OpError("mesh: base, triangulated, tessellated or tessellated_recompute_normals.",
                      kind="bad_params")
    notes: list[str] = []
    if key == "triangulated" and _try(export.scene_is_triangulated) is True:
        notes.append("the mesh has only triangles already: exported as it is")
        key = "base"
    if key.startswith("tessellated") and _try(export.scene_has_tessellation) is False:
        raise OpError("The shader applies no tessellation or displacement, so there is nothing "
                      "to tessellate. Use mesh=base, or turn on displacement in the shader "
                      "settings first.", kind="unavailable")
    textures = bool(params.get("textures"))
    if textures and ext not in (".gltf", ".glb"):
        raise OpError("textures=true wires textures into glTF / GLB materials. For other formats export the "
                      "textures with export.run (painter_export) next to the mesh.", kind="bad_params")
    try:
        tex_fmt = exportcfg.norm_format(params.get("texture_format") or "png") if textures else None
    except ValueError as exc:
        raise _bad(exc) from exc
    if tex_fmt and tex_fmt not in ("png", "jpeg"):
        raise OpError("glTF textures are png or jpeg.", kind="bad_params")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="mcp_glb_") if ext == ".glb" else None
    work = os.path.join(tmp, os.path.splitext(os.path.basename(path))[0] + ".gltf") if tmp else path
    since = time.time() - 2
    option = getattr(export.MeshExportOption, _MESH_OPTION[key])
    try:
        result = export.export_mesh(work, option)
    except Exception as exc:  # noqa: BLE001
        raise OpError(f"Painter refused the mesh export: {exc}", kind="export_failed") from exc
    status = str(marshal.value(_try(lambda: result.status)))
    message = str(_try(lambda: result.message) or "")
    if not os.path.isfile(work) or any(w in status.lower() for w in ("error", "cancel")):
        raise OpError(f"Painter did not write {work}: {status} {message}".strip(), kind="export_failed")
    out: dict[str, Any] = {"path": path, "format": ext[1:], "mesh": key, "status": status, "message": message}
    try:
        if ext in (".gltf", ".glb"):
            with open(work, encoding="utf-8") as fh:
                gltf = json.load(fh)
            if textures:
                info = _texture_set_info(_sets_param(params.get("texture_sets")))
                tiled = [ts for ts, i in info.items() if i.get("tiles")]
                flat = [ts for ts in info if ts not in tiled]
                if tiled:
                    notes.append(f"{', '.join(tiled)} use UV tiles (UDIM); a glTF material holds "
                                 "one texture per slot, so their maps were not exported or wired "
                                 "(export them with painter_export)")
                if not flat:
                    raise OpError("Every chosen texture set uses UV tiles, which glTF cannot hold "
                                  "as one texture. Export the mesh without textures and the tiles "
                                  "with painter_export.",
                                  kind="unsupported")
                built = build_export({"texture_sets": flat, "size": params.get("texture_size"),
                                      "format": tex_fmt, "padding": params.get("padding")}, "gltf",
                                      out_dir=os.path.dirname(work))
                done = run_export(built)
                sets: dict[str, dict[str, Any]] = {}
                for e in built["expected"]:
                    suffix = e["file"][len(e["texture_set"]) + 1:]
                    slot = next((k for k, v in gltfpack.SLOTS.items() if v == suffix), None)
                    hit = next((p for p in done.get("files", {}).get(e["texture_set"], [])
                                if os.path.splitext(os.path.basename(p))[0] == e["file"]), None)
                    if slot and hit and os.path.isfile(hit):
                        info = sets.setdefault(e["texture_set"], {})
                        info[slot] = os.path.relpath(hit, os.path.dirname(work)).replace(os.sep, "/")
                        if slot == "baseColor":
                            info["alpha"] = any(c.startswith("A=") for c in e["channels"])
                        if slot == "orm":
                            info["ao"] = any(c.startswith("R=") for c in e["channels"])
                            info["roughness"] = any(c.startswith("G=") for c in e["channels"])
                report = gltfpack.wire_textures(gltf, sets)
                with open(work, "w", encoding="utf-8") as fh:
                    json.dump(gltf, fh, indent=1)
                out["textures"] = {**report, "missing_files": done.get("missing_files"),
                                   "omitted_channels": done.get("omitted_channels"),
                                   "written": done.get("written")}
                if report["unmatched_materials"]:
                    notes.append("some materials have no texture set of the same name; they keep Painter's "
                                 "plain material values")
            refs = gltfpack.referenced_files(gltf)
            gone = [r for r in refs if not os.path.isfile(os.path.join(os.path.dirname(work), r))]
            if gone:
                out["missing_files"] = gone
            if ext == ".glb":
                data = gltfpack.pack_glb(gltf, os.path.dirname(work))
                with open(path, "wb") as fh:
                    fh.write(data)
                notes.append("packed into one .glb from Painter's glTF export")
                out["files"] = [{"path": path, "bytes": len(data)}]
            else:
                kept = [os.path.join(os.path.dirname(path), r) for r in refs if r not in gone]
                out["files"] = [{"path": p, "bytes": os.path.getsize(p)} for p in [path] + kept]
        else:
            out["files"] = [{"path": p, "bytes": os.path.getsize(p)}
                            for p in [path] + _companions(path, since)]
            if ext == ".usd":
                notes.append("materials and textures are not wired into USD here; export textures with "
                             "painter_export next to it")
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if notes:
        out["notes"] = notes
    return out
