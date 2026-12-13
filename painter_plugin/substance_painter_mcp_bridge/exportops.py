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
  Painter's Export window and in every project), after Painter has read it correctly in
  this session.
* ``export.spexp_calibrate``: opt-in, step by step: measure the .spexp ids of sources that
  Painter-written presets never showed.
* ``export.preset_read``: read a .spexp file.
* ``export.preset_remove``: take a preset this server saved off its shelf.
* ``export.mesh``: export the mesh, with a check of what was written.
* ``export.layer``: one layer's mask, or its own content over black and white, as images,
  through temporary edits that are undone afterwards.
"""
from __future__ import annotations

import contextlib
import hashlib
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
import substance_painter.layerstack as layerstack
import substance_painter.resource as resource
import substance_painter.textureset as textureset

from . import exportcfg, gltfpack, imagehead, marshal, review, scope, spexp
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
        if rid is None or str(getattr(rid, "name", "")).startswith("mcp_"):
            continue                    # no id, or a session-only test read made here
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
    preset_maps: list = []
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
        preset_maps = _try(lambda: _output_maps(p)) or []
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
            "texture_sets": list(info), "info": info, "preset_maps": preset_maps}


def _template_match(template: str, ts: str, stem: str, suffix: bool = False) -> bool:
    """Whether a file stem is what Painter makes of an output-map template for set ``ts``
    (``suffix``: allow something Painter appended, such as a colour space)."""
    parts = []
    for tok in re.split(r"(\$[A-Za-z]+|\(|\))", template):
        if tok == "(":                  # Painter's ( ) mark optional parts:
            parts.append("(?:")         # "$textureSet_Emissive(_$colorSpace)(.$udim)"
        elif tok == ")":
            parts.append(")?")
        elif tok == "$textureSet":
            parts.append(re.escape(ts))
        elif tok == "$udim":
            parts.append(r"\d{4}")
        elif tok.startswith("$"):
            parts.append(".+?")
        else:
            parts.append(re.escape(tok))
    rx = "".join(parts)
    return re.fullmatch(rx + (r"(?:[_.-].+)?" if suffix else ""), stem) is not None


def explain_missing(missing: list[str], listed: dict[str, list[str]],
                    built: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """Split files Painter predicted but did not write: a Painter preset's map whose every
    source is a channel or baked map the texture set lacks is skipped by Painter, not lost."""
    if not missing or not built.get("preset_maps"):
        return missing, []
    owner = {p: key.split("/")[0] for key, files in listed.items() for p in files}
    still, skipped = [], []
    for path in missing:
        ts = owner.get(path, "")
        have = built["info"].get(ts) or {}
        stem = os.path.splitext(os.path.basename(path))[0]
        reason = None
        maps = built["preset_maps"]
        hits = ([m for m in maps if _template_match(str(m.get("fileName") or ""), ts, stem)]
                or [m for m in maps if _template_match(str(m.get("fileName") or ""), ts, stem, True)])
        for m in sorted(hits, key=lambda m: -len(str(m.get("fileName") or "")))[:1]:
            lacks = []
            real = 0
            for c in m.get("channels") or []:
                kind, name = c.get("srcMapType"), str(c.get("srcMapName") or "")
                if kind == "documentMap":
                    real += 1
                    name = exportcfg.doc_map_name(name)
                    if name not in have.get("channels", []):
                        lacks.append(name)
                elif kind == "meshMap":
                    real += 1
                    if name not in have.get("mesh_maps", []):
                        lacks.append(f"mesh:{name}")
            if real and len(lacks) == real:
                reason = f"{ts} has no {', '.join(sorted(set(lacks)))}"
        if reason:
            skipped.append({"file": path, "reason": reason})
        else:
            still.append(path)
    return still, skipped


def asked_depths(config: dict[str, Any], written: dict[str, list[str]],
                 preset_maps: list[dict[str, Any]] | None = None) -> list[tuple[str, str | None]]:
    """(path, bit depth the config asked for, or None) for each written file: the global
    ``exportParameters`` entry's, else the depth of the preset map the file name comes from."""
    glob: dict[str, Any] = {}
    for rule in config.get("exportParameters") or []:
        if not rule.get("filter"):
            glob.update(rule.get("parameters") or {})
    inline = {p["name"]: p["maps"] for p in config.get("exportPresets") or []}
    preset_of = {str(e.get("rootPath", "")).split("/")[0]: e.get("exportPreset")
                 for e in config.get("exportList") or []}
    out: list[tuple[str, str | None]] = []
    for ts, paths in written.items():
        name = preset_of.get(ts) or config.get("defaultExportPreset")
        maps = inline.get(name) or preset_maps or []
        for path in paths:
            asked = glob.get("bitDepth")
            if asked is None:
                stem = os.path.splitext(os.path.basename(path))[0]
                hits = ([m for m in maps if _template_match(str(m.get("fileName") or ""), ts, stem)]
                        or [m for m in maps
                            if _template_match(str(m.get("fileName") or ""), ts, stem, True)])
                if hits:
                    best = max(hits, key=lambda m: len(str(m.get("fileName") or "")))
                    asked = (best.get("parameters") or {}).get("bitDepth")
            out.append((path, str(asked) if asked else None))
    return out


def depth_report(config: dict[str, Any], written: dict[str, list[str]],
                 preset_maps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Read each written file's header and compare its bit depth with what was asked
    (imagehead.check): {"checked", "mismatches", "warnings"?, "note"?}."""
    files = [(p, a) for p, a in asked_depths(config, written, preset_maps) if os.path.isfile(p)]
    return imagehead.check(files)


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
        missing, skipped = explain_missing(missing, listed, built)
        if skipped:
            out["skipped_files"] = skipped
    present = [p for files in written.values() for p in files if os.path.isfile(p)]
    empty = [p for p in present if os.path.getsize(p) == 0]
    out.update({"status": status, "message": str(_try(lambda: result.message) or ""),
                "files": written, "written": len(present), "missing_files": missing, "empty_files": empty,
                "bytes": sum(os.path.getsize(p) for p in present), "seconds": round(time.time() - t0, 2)})
    depths = depth_report(config, written, built.get("preset_maps"))
    out["bit_depth_check"] = {k: depths[k] for k in ("checked", "mismatches") if k in depths}
    if depths.get("warnings"):
        out.setdefault("warnings", []).extend(depths["warnings"])
    if depths.get("note"):
        out["bit_depth_note"] = depths["note"]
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
#
# Everything written here mirrors what Painter itself writes in the presets this was decoded
# from: layout 1 (Painter 10.1 and later), mapIdType 1 (document channel), 2 (converted map) or
# 3 (mesh map), ids as QVariant UInt, bitdepth 0 (the format's default). A value Painter never
# writes can crash its reader instead of raising, so nothing else is written, and every read
# of a file built here is journalled on disk first: if Painter dies while reading it, the next
# call names that file and never feeds it to Painter again.
# ---------------------------------------------------------------------------------------------
def _data_dir() -> str:
    return (os.environ.get("PAINTER_MCP_DATA")
            or os.path.join(os.path.expanduser("~"), ".substance_painter_mcp"))


def _cache_file() -> str:
    return os.path.join(_data_dir(), "spexp_ids.json")


def _journal_file() -> str:
    return os.path.join(_data_dir(), "spexp_journal.json")


def _version() -> str:
    return str(_try(application.version) or "unknown")


def _default_layout() -> int:
    """Layout 1 is what Painter writes since 10.1; older versions only read layout 0."""
    nums = [int(n) for n in re.findall(r"\d+", _version())[:2]]
    return 0 if nums and tuple(nums + [0])[:2] < (10, 1) else 1


def _read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            got = json.load(fh)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _load_cache() -> dict[str, Any]:
    return _read_json(_cache_file())


def _journal() -> dict[str, Any]:
    """This Painter version's journal; a read left pending (Painter died in it) becomes
    ``crashed``."""
    data = _read_json(_journal_file())
    j = data.setdefault(_version(), {})
    j.setdefault("probes", {})
    j.setdefault("crashed", [])
    if j.get("pending"):
        j["crashed"].append(j["pending"])
        j["last_crash"] = j.pop("pending")
        _write_json(_journal_file(), data)
        j["_just_crashed"] = j["last_crash"]
    return j


def _journal_save(j: dict[str, Any]) -> None:
    data = _read_json(_journal_file())
    data[_version()] = {k: v for k, v in j.items() if not k.startswith("_")}
    _write_json(_journal_file(), data)


def id_table() -> dict[str, Any]:
    """Ids to write: the ones Painter-written presets use, plus this version's calibration."""
    table: dict[str, Any] = {"layout": _default_layout(), "calibrated": False,
                             "documentMap": dict(spexp.KNOWN_IDS["documentMap"]),
                             "meshMap": dict(spexp.KNOWN_IDS["meshMap"])}
    measured = spexp.MEASURED_IDS.get(".".join(re.findall(r"\d+", _version())[:2]))
    if measured:
        for key in ("documentMap", "meshMap"):
            table[key].update(measured[key])
        table["measured"] = True
    cal = _load_cache().get(_version())
    if cal:
        for key in ("documentMap", "meshMap"):
            table[key].update({k: int(v) for k, v in (cal.get(key) or {}).items()
                               if isinstance(v, int)})
        table["calibrated"] = True
    return table


def saveable_sources(table: dict[str, Any]) -> list[str]:
    return (sorted(table["documentMap"]) + [f"mesh:{n}" for n in sorted(table["meshMap"])]
            + ["virtual:<converted map>"])


class NeedsCalibration(Exception):
    def __init__(self, what: list[str]):
        super().__init__(", ".join(what))
        self.what = what


def _encode_files(files: list[exportcfg.FileSpec],
                  table: dict[str, Any]) -> tuple[spexp.Obj, list[str]]:
    """The preset as Painter would write it, and notes on what it leaves to Painter."""
    missing: list[str] = []
    notes: list[str] = []
    maps = []
    for f in files:
        entries: dict[str, tuple] = {}
        for dest, alts, comp in f.channels:
            if len(alts) != 1:
                names = " | ".join(exportcfg.source_name(k, n) for k, n in alts)
                raise ValueError(f"{f.label}.{dest}: a saved preset holds one source per channel, "
                                 f"not alternatives ({names})")
            kind, name = alts[0]
            if kind == "default":
                raise ValueError(f"{f.label}.{dest}: black and white cannot go into a saved preset "
                                 "(Painter-written presets never hold them); use a real source, "
                                 "or painter_export maps")
            grey = exportcfg.is_grey(kind, name)
            for d in (list(dest) if dest in ("RGB", "RGBA") else [dest]):
                entries[d] = (kind, name, comp or ("L" if grey or d in ("L", "A") else d))
        if "L" in entries:
            order = ["L"] + (["A"] if "A" in entries else [])
        else:
            gap = [c for c in "RGB" if c not in entries]
            if gap:
                raise ValueError(f"{f.label}: a saved preset fills R, G and B (missing "
                                 f"{', '.join(gap)})")
            order = ["R", "G", "B"] + (["A"] if "A" in entries else [])
        chans = []
        for d in order:
            kind, name, comp = entries[d]
            if kind == "virtual":
                chans.append(spexp.channel(comp, name, spexp.MAP_ID_TYPE["virtualMap"]))
            elif kind == "doc" and name in table["documentMap"]:
                chans.append(spexp.channel(comp, int(table["documentMap"][name]),
                                           spexp.MAP_ID_TYPE["documentMap"], spexp.QV_UINT))
            elif kind == "mesh" and name in table["meshMap"]:
                chans.append(spexp.channel(comp, int(table["meshMap"][name]),
                                           spexp.MAP_ID_TYPE["meshMap"], spexp.QV_UINT))
            else:
                missing.append(exportcfg.source_name(kind, name))
        if f.params.get("bitDepth") and f.params.get("bitDepth") != "8":
            notes.append(f"{f.label}: saved at the format's default bit depth (Painter-written "
                         f"presets store none); pass bit_depth when exporting for "
                         f"{f.params['bitDepth']}-bit")
        maps.append(spexp.export_map(f.template, chans, f.params.get("fileFormat") or "png", 0,
                                     bool(f.params.get("dithering", False))))
    if missing:
        raise NeedsCalibration(sorted(set(missing)))
    return spexp.preset(maps), notes


def _tmpdir() -> str:
    d = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_spexp")
    os.makedirs(d, exist_ok=True)
    return d


def _read_preset_file(path: str) -> list[dict[str, Any]]:
    """Import a .spexp as a session resource (gone when Painter closes) and read it back."""
    res = resource.import_session_resource(path, resource.Usage.EXPORT)
    return _maps_of(export.ResourceExportPreset(res.identifier()).list_output_maps())


def _guarded_read(j: dict[str, Any], key: str, data: bytes) -> list[dict[str, Any]]:
    """Painter's reading of ``data``, with ``key`` journalled as pending while it reads."""
    path = os.path.join(_tmpdir(), f"mcp_{re.sub(r'[^A-Za-z0-9_]', '_', key)[:40]}_"
                                   f"{uuid.uuid4().hex[:8]}.spexp")
    with open(path, "wb") as fh:
        fh.write(data)
    j["pending"] = key
    _journal_save(j)
    try:
        return _read_preset_file(path)
    finally:
        j.pop("pending", None)
        _journal_save(j)
        try:
            os.remove(path)
        except OSError:
            pass


def _first(m: dict[str, Any] | None) -> dict[str, Any] | None:
    chans = (m or {}).get("channels") or []
    return chans[0] if chans else None


#: highest document-channel bit and mesh-map index probed (Painter-written presets use bits
#: up to 24 and mesh map 1; beyond these Painter has no channels to name)
DOC_BITS, MESH_IDS = 32, 16


def _probe_list(table: dict[str, Any]) -> list[tuple[str, spexp.Obj]]:
    """One map per probe, safest first: a copy of what Painter writes, then unknown ids."""
    known = spexp.KNOWN_IDS["documentMap"]
    probes = [("baseline", spexp.export_map("mcpprobe_baseline", [
        spexp.channel(c, known["basecolor"], 1, spexp.QV_UINT) for c in "RGB"]))]
    have_doc = set(table["documentMap"].values())
    have_mesh = set(table["meshMap"].values())
    for bit in range(DOC_BITS):
        if 1 << bit not in have_doc:
            probes.append((f"doc_{bit}", spexp.export_map(
                f"mcpprobe_doc_{bit}", [spexp.channel("L", 1 << bit, 1, spexp.QV_UINT)])))
    for i in range(MESH_IDS):
        if i not in have_mesh:
            probes.append((f"mesh_{i}", spexp.export_map(
                f"mcpprobe_mesh_{i}", [spexp.channel("L", i, 3, spexp.QV_UINT)])))
    return probes


def _finish_calibration(j: dict[str, Any], layout: int) -> dict[str, Any]:
    doc: dict[str, int] = {}
    mesh: dict[str, int] = {}
    for key, got in j["probes"].items():
        if not isinstance(got, dict):
            continue
        name = str(got.get("srcMapName") or "")
        if not name or name.lower() in ("unknown", "none", "undefined"):
            continue                    # Painter names an id it has no channel for this way
        if key.startswith("doc_") and got.get("srcMapType") == "documentMap":
            doc.setdefault(exportcfg.doc_map_name(name), 1 << int(key[4:]))
        elif key.startswith("mesh_") and got.get("srcMapType") == "meshMap":
            mesh.setdefault(name, int(key[5:]))
    cache = _load_cache()
    cache[_version()] = {"layout": layout, "documentMap": doc, "meshMap": mesh}
    _write_json(_cache_file(), cache)
    return {"documentMap": doc, "meshMap": mesh, "saved_to": _cache_file()}


@op("export.spexp_calibrate")
def export_spexp_calibrate(params: dict[str, Any]) -> dict[str, Any]:
    """Opt-in: find the .spexp ids of sources that Painter-written presets never showed, so
    presets using them can be saved. Each probe is a one-map preset imported for this session
    only and read back with Painter's own reader, journalled on disk first; a probe Painter
    died on is skipped from then on. Runs at most ``max_probes`` (default 6; 0 only reports,
    with ``next`` naming the probe to run next) per call: call again until ``complete``.
    ``force`` starts over (crashed probes stay skipped). Refuses while the project has unsaved
    changes unless ``allow_unsaved``."""
    j = _journal()
    if params.get("force"):
        j["probes"] = {k: v for k, v in j["probes"].items() if v == "crashed"}
        cache = _load_cache()
        if cache.pop(_version(), None) is not None:
            _write_json(_cache_file(), cache)
    for key in j["crashed"]:
        j["probes"][key] = "crashed"
    table = id_table()
    probes = _probe_list({**table, "documentMap": dict(spexp.KNOWN_IDS["documentMap"]),
                          "meshMap": dict(spexp.KNOWN_IDS["meshMap"])})
    left = [(k, m) for k, m in probes if k not in j["probes"]]
    out: dict[str, Any] = {"painter": _version(), "layout": table["layout"]}
    if j.get("_just_crashed"):
        out["painter_stopped_on"] = j["_just_crashed"]
    if j["probes"].get("baseline") in ("crashed", "rejected"):
        _journal_save(j)
        raise OpError("Painter could not read a preset written exactly like its own "
                      f"(baseline probe {j['probes']['baseline']}), so saving presets is off on "
                      f"this version ({_version()}). Export with inline maps instead.",
                      kind="unsupported")
    if left and not params.get("allow_unsaved"):
        from substance_painter import project

        if _try(project.is_open) and _try(project.needs_saving):
            raise OpError("Save the project first: calibration feeds Painter test presets, and if "
                          "one crashes Painter, unsaved work is lost. Or pass allow_unsaved.",
                          kind="unsaved_project")
    batch = max(0, min(50, int(params.get("max_probes", 6))))
    ran = []
    for key, m in left[:batch]:
        try:
            got = _guarded_read(j, key, spexp.encode(spexp.preset([m]), table["layout"]))
            ch = _first(got[0] if got else None)
            j["probes"][key] = ({"srcMapType": ch.get("srcMapType"),
                                 "srcMapName": str(ch.get("srcMapName") or "")}
                                if ch and ch.get("srcMapName") else "empty")
        except Exception as exc:  # noqa: BLE001 - a refused probe is a result
            j["probes"][key] = "rejected"
            j.setdefault("errors", {})[key] = str(exc)[:200]
        ran.append(key)
        _journal_save(j)
        if key == "baseline" and j["probes"][key] in ("rejected", "empty"):
            raise OpError("Painter could not read a preset written exactly like its own, so "
                          f"saving presets is off on this version ({_version()}).",
                          kind="unsupported")
    remaining = [k for k, _ in left[batch:]]
    out.update({"ran": ran, "left": len(remaining), "complete": not remaining,
                "crashed": sorted(j["crashed"]),
                "rejected": sorted(k for k, v in j["probes"].items() if v == "rejected")})
    if remaining:
        out["next"] = remaining[0]
    else:
        out.update(_finish_calibration(j, table["layout"]))
        out["saveable"] = saveable_sources(id_table())
    return out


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
    Painter first reads the file in this session only and it is compared with what was asked;
    only a file Painter read correctly goes onto the shelf or to ``path``. ``overwrite``
    replaces a preset of the same name."""
    name = str(require(params, "name"))
    safe = _safe_name(name)
    try:
        files = exportcfg.maps_to_files(require(params, "maps"))
    except ValueError as exc:
        raise _bad(exc) from exc
    j = _journal()
    if j["probes"].get("baseline") in ("crashed", "rejected", "empty") or any(
            k == "baseline" or k.startswith("save:") for k in j["crashed"]):
        if not params.get("force"):
            raise OpError(f"Painter {_version()} failed to read a preset written here before "
                          f"({j.get('last_crash') or 'baseline'}), so saving is off on this "
                          "version. Export with inline maps (painter_export maps) instead.",
                          kind="unsupported")
    table = id_table()
    try:
        doc, notes = _encode_files(files, table)
    except ValueError as exc:
        raise _bad(exc) from exc
    except NeedsCalibration as need:
        raise OpError(f"A saved preset cannot hold {', '.join(need.what)} yet: no Painter-written "
                      "preset showed how Painter numbers "
                      + ("it" if len(need.what) == 1 else "them")
                      + ". It can hold " + ", ".join(saveable_sources(table))
                      + ". Export with inline maps (painter_export maps) for the rest"
                      + ("" if table["calibrated"] else
                         ", or run the opt-in calibration (painter_export_presets "
                         "action=calibrate) once")
                      + ".", kind="unknown_ids") from None
    layout = int(params.get("layout", table["layout"]))
    data = spexp.encode(doc, layout)
    out: dict[str, Any] = {"name": name, "maps": len(files), "layout": layout, "bytes": len(data)}
    if notes:
        out["notes"] = notes
    want = []
    for f in files:
        chans, _, _ = f.resolve(exportcfg.everything([f]))
        want.append({"fileName": f.template, "channels": chans,
                     "parameters": {"fileFormat": f.params.get("fileFormat") or "png"}})
    try:
        got = _guarded_read(j, f"save:{safe}", data)
    except Exception as exc:  # noqa: BLE001
        raise OpError(f"Painter could not read the preset, so nothing was saved: {exc}",
                      kind="unreadable") from exc
    diffs = _compare(want, got)
    if diffs:
        raise OpError("Painter reads the preset differently from what was asked, so nothing was "
                      "saved: " + "; ".join(diffs), kind="mismatch")
    out["verified"] = True
    if params.get("path"):
        target = os.path.abspath(str(params["path"]))
        if not target.lower().endswith(".spexp"):
            target = (os.path.join(target, safe + ".spexp") if os.path.isdir(target)
                      else target + ".spexp")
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
            writable = [s.name() for s in shelves if _try(s.can_import_resources)]
            raise OpError(f"Shelf {shelf_name!r} is missing or read-only. Writable: {writable}",
                          kind="bad_params")
        clash = [p for p in _painter_presets() if p["kind"] == "shelf" and p["name"] == name
                 and p.get("shelf") == shelf.name()]
        if clash and not params.get("overwrite"):
            raise OpError(f"Shelf {shelf.name()!r} already has an export preset called {name!r}; "
                          "pass overwrite=true or choose another name.", kind="exists")
        tmp = os.path.join(tempfile.mkdtemp(prefix="mcp_spexp_"), safe + ".spexp")
        with open(tmp, "wb") as fh:
            fh.write(data)
        res = shelf.import_resource(tmp, resource.Usage.EXPORT, name)
        rid = res.identifier()
        out["resource"] = {"name": str(rid.name), "url": str(_try(rid.url) or ""),
                           "shelf": shelf.name()}
        saved = _read_json(_saved_file())
        saved[out["resource"]["url"] or f"{shelf.name()}/{name}"] = {
            "name": name, "shelf": shelf.name(), "file": safe + ".spexp",
            "maps": _fingerprint(doc)}
        _write_json(_saved_file(), saved)
        if clash:
            out["replaced"] = [c["url"] for c in clash]
        shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)
    if "file" not in out and "resource" not in out:
        raise OpError("Nothing written: give a path, or leave to_shelf on.", kind="bad_params")
    return out


def _saved_file() -> str:
    return os.path.join(_data_dir(), "saved_presets.json")


def _fingerprint(doc: Any, doc_ids: bool = True) -> list:
    """What a preset holds, ignoring how Painter re-serialises it (uids, layout, number types).
    ``doc_ids`` false leaves out document-channel ids: Painter 12.2's word-5 rewrite numbers
    them with another scheme (a plain enum, not the bit flags written here)."""
    out = []
    for m in spexp.describe(doc if isinstance(doc, spexp.Spexp) else spexp.Spexp(doc)):
        out.append([m["path"], m["fileformat"],
                    [[c["dest"], c["component"], c["map_id_type"],
                      c["map_id"] if doc_ids or c["map_id_type"] != 1 else None]
                     for c in m["channels"]]])
    return out


def _same_preset(on_shelf: spexp.Spexp, recorded: list) -> bool:
    if on_shelf.word == 4:
        return _fingerprint(on_shelf) == recorded
    loose = [[p, f, [[d, c, t, i if t != 1 else None] for d, c, t, i in chans]]
             for p, f, chans in recorded]
    return _fingerprint(on_shelf, doc_ids=False) == loose


@op("export.preset_remove")
def export_preset_remove(params: dict[str, Any]) -> dict[str, Any]:
    """Take a preset saved with export.preset_save (``name``, optionally ``shelf``) off its
    shelf. Only presets this server saved are touched: the shelf file must still hold the maps
    that were saved (Painter re-serialises it on import, so the maps are compared, not the
    bytes). ``force`` also takes a preset this server has no record of, by its exact name on
    a writable shelf. The file and its metadata are moved to the server's data folder
    (``removed_presets``), not deleted, and the shelves are asked to refresh."""
    name = str(require(params, "name"))
    want_shelf = params.get("shelf")
    saved = _read_json(_saved_file())
    shelves = {s.name(): s for s in resource.Shelves.all()}
    hits = {k: v for k, v in saved.items() if v.get("name") == name
            and (not want_shelf or v.get("shelf") == want_shelf)}
    if not hits and params.get("force"):
        hits = {f"unrecorded:{n}/{name}": {"name": name, "shelf": n, "unrecorded": True}
                for n, sh in shelves.items() if (not want_shelf or n == want_shelf)
                and _try(sh.can_import_resources)}
    if not hits:
        raise OpError(f"No preset called {name!r} was saved by this server. Pass force=true to "
                      "take one off a writable shelf by its exact name anyway, or remove it in "
                      "Painter's shelf (right-click > Delete).", kind="not_found")
    dest = os.path.join(_data_dir(), "removed_presets", time.strftime("%Y%m%d-%H%M%S"))
    moved: list[str] = []
    problems: dict[str, str] = {}
    for key, rec in hits.items():
        shelf = shelves.get(rec.get("shelf"))
        root = str(_try(shelf.path) or "") if shelf is not None else ""
        fname = rec.get("file") or _safe_name(name) + ".spexp"
        candidates = []
        if root and os.path.isdir(root):
            for folder, dirs, names in os.walk(root):
                dirs[:] = [d for d in dirs if d != ".alg_meta"]
                if fname in names:
                    candidates.append(os.path.join(folder, fname))
        found, changed = [], []
        for p in candidates:
            try:
                with open(p, "rb") as fh:
                    held = spexp.decode(fh.read())
                # records from before maps were kept, and force, go by name: any valid preset
                same = _same_preset(held, rec["maps"]) if "maps" in rec else True
            except (OSError, spexp.SpexpError):
                same = False
            (found if same else changed).append(p)
        if not found:
            if changed:
                why = ("changed since it was saved (edited in Painter?)" if "maps" in rec
                       else "not a preset file this server can read")
                problems[key] = f"{why}, left alone: {', '.join(changed)}"
            elif not rec.get("unrecorded"):
                problems[key] = "no file of that name on the shelf"
            continue
        try:
            for p in found:
                folder = os.path.dirname(p)
                for q, sub in ((p, ""), (os.path.join(folder, ".alg_meta", fname), ".alg_meta"),
                               (p + ".alg_meta", "")):
                    if os.path.isfile(q):
                        target_dir = os.path.join(dest, sub) if sub else dest
                        os.makedirs(target_dir, exist_ok=True)
                        shutil.move(q, os.path.join(target_dir, os.path.basename(q)))
                        moved.append(q)
        except OSError as exc:
            problems[key] = f"could not move it: {exc}"
            continue
        saved.pop(key, None)                    # forget it only once it is off the shelf
    _write_json(_saved_file(), saved)
    refresh = getattr(resource.Shelves, "refresh_all", None)
    if moved and refresh is not None:
        _try(refresh)
    out: dict[str, Any] = {"name": name, "moved": moved}
    if moved:
        out["moved_to"] = dest
        out["note"] = ("Painter's shelf refresh runs in the background; it may keep listing the "
                       "preset until that finishes or Painter restarts.")
    if problems:
        out["not_removed"] = problems
    elif not moved:
        out["note"] = f"No preset file called {name!r} on a writable shelf."
    return out


@op("export.preset_read")
def export_preset_read(params: dict[str, Any]) -> dict[str, Any]:
    """Read a .spexp file (``path``): its maps with raw ids, named where the ids are known.
    ``painter`` true also asks Painter to read it (session import) for the definitive names;
    a file is never given to Painter after Painter failed on it once."""
    path = os.path.abspath(str(require(params, "path")))
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        doc = spexp.decode(raw)
    except (OSError, spexp.SpexpError) as exc:
        raise OpError(f"Cannot read {path}: {exc}", kind="bad_params") from exc
    table = id_table()
    back = {kind: {v: k for k, v in table[kind].items()} for kind in ("documentMap", "meshMap")}
    type_kind = {v: k for k, v in spexp.MAP_ID_TYPE.items()}
    maps = spexp.describe(doc)
    for m in maps:
        for c in m["channels"]:
            kind = type_kind.get(c["map_id_type"])
            if kind == "documentMap" and doc.word != 4:
                c["source"] = None           # word 5 numbers channels differently: not named here
            else:
                c["source"] = (c["map_id"] if kind == "virtualMap"
                               else back.get(kind, {}).get(c["map_id"]))
            c["kind"] = kind
    out: dict[str, Any] = {"path": path, "layout": doc.layout, "word": doc.word, "maps": maps}
    if doc.word != 4:
        out["note"] = ("Painter 12.2 numbers document channels in this file version with another "
                       "scheme, so they are not named here; painter=true gives Painter's names.")
    if params.get("painter"):
        key = "read:" + hashlib.sha1(raw).hexdigest()[:16]
        j = _journal()
        if key in j["crashed"]:
            raise OpError("Painter stopped while reading this file before; it is not given to "
                          "Painter again.", kind="unreadable")
        out["painter_maps"] = exportcfg.friendly(_guarded_read(j, key, raw))
    return out


# ---------------------------------------------------------------------------------------------
# mesh export
# ---------------------------------------------------------------------------------------------
MESH_EXT = (".obj", ".fbx", ".gltf", ".glb", ".usd", ".dae", ".ply")
_MESH_OPTION = {"base": "BaseMesh", "triangulated": "TriangulatedMesh",
                "tessellated": "TessellationNormalsBaseMesh",
                "tessellatedrecomputenormals": "TessellationRecomputeNormals"}


#: files a mesh format writes beside the main one (glTF's .bin and images come from the file)
COMPANIONS = {".obj": (".mtl",), ".fbx": (), ".usd": (), ".dae": (), ".ply": ()}


def _companions(main: str, since: float) -> list[str]:
    """Files the export wrote next to ``main``: same stem, a companion extension of its format
    (an earlier export of the same mesh in another format is not one), written since ``since``."""
    folder, stem = os.path.dirname(main), os.path.splitext(os.path.basename(main))[0]
    allowed = COMPANIONS.get(os.path.splitext(main)[1].lower(), ())
    out = []
    try:
        for f in sorted(os.listdir(folder)):
            p = os.path.join(folder, f)
            root, ext = os.path.splitext(f)
            if (p != main and os.path.isfile(p) and root == stem and ext.lower() in allowed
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


# ---------------------------------------------------------------------------------------------
# one layer's mask or content as images
# ---------------------------------------------------------------------------------------------
#: the history entries of export.layer's temporary edits (all undone afterwards)
TEMP_LABEL = "Claude: export layer (temporary)"


class _Temporary:
    """Temporary layer-stack edits taken back exactly afterwards: the edits are made in
    ``scope.modification(TEMP_LABEL)`` blocks, then undone back to the history index read
    first (only entries with that label). If undo is not reachable or does not restore the
    stacks, the recorded reverts run and the created nodes are deleted directly. ``finish``
    says how and whether the stacks match the start (compared node by node)."""

    def __init__(self, stack: Any):
        from . import ops

        self.ops = ops
        self.created: list[Any] = []
        self.reverts: list[Any] = []
        self.hist = _try(ops._undo_stack)
        self.start = _try(self.hist.index) if self.hist is not None else None
        self.before = review.flatten(ops._all_trees())
        self.stack = stack
        self.selected = _try(lambda: list(layerstack.get_selected_nodes(stack)))

    def finish(self) -> dict[str, Any]:
        out: dict[str, Any] = {"via": "undo"}
        if self.hist is not None and self.start is not None and _try(self.hist.index) is not None \
                and self.hist.index() > self.start:
            if not _try(lambda: self.ops._undo_to(self.start, self.hist, {TEMP_LABEL})):
                out["via"] = "cleanup"
        else:
            out["via"] = "cleanup"
        if review.flatten(self.ops._all_trees()) != self.before or out["via"] == "cleanup":
            out["via"] = "cleanup"
            errors = []
            with scope.modification(TEMP_LABEL + ": clean up"):
                for fn in reversed(self.reverts):
                    try:
                        fn()
                    except Exception as exc:  # noqa: BLE001 - keep going, report
                        errors.append(str(exc))
                for node in reversed(self.created):
                    uid = _try(node.uid)
                    if uid is None or _try(lambda u=uid: layerstack.get_node_by_uid(u)) is None:
                        continue                         # already gone
                    try:
                        layerstack.delete_node(node)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(str(exc))
            if errors:
                out["errors"] = errors[:5]
        if self.selected is not None:
            _try(lambda: layerstack.set_selected_nodes(self.selected))
        after = review.flatten(self.ops._all_trees())
        out["restored"] = after == self.before
        if not out["restored"]:
            out["left_over"] = review.diff(self.before, after)
        return out


@contextlib.contextmanager
def _temporary(stack: Any, out: dict[str, Any]):
    """A _Temporary whose edits are taken back however the block ends; the report goes into
    ``out["restore"]``, or into the error when the block failed and the stacks differ."""
    tmp = _Temporary(stack)
    try:
        yield tmp
    except BaseException as exc:
        rep = tmp.finish()
        if not rep["restored"]:
            left = (rep.get("left_over") or {}).get("summary")
            raise OpError(f"{exc}. The temporary edits were not all taken back ({left}); check "
                          "the layer stack", kind=getattr(exc, "kind", "export_failed")) from exc
        raise
    out["restore"] = tmp.finish()


def _probe_channel(stack: Any) -> Any:
    """The stack's grey channel with the most precision (float first; on a tie, not height):
    it carries a mask's values into the export without any colour encoding. Height is signed
    and written with 0 at mid-grey, and new fills blend it with LinearDodge, so another channel
    of the same precision is preferred; the encoding is measured either way (references)."""
    best = None
    for ct, ch in (_try(stack.all_channels) or {}).items():
        if _try(ch.is_color) is not False:
            continue
        fmt = str(marshal.value(_try(ch.format)) or "")
        rank = (int(_try(ch.bit_depth) or 8), fmt.upper().endswith("F"),
                exportcfg.doc_map_name(getattr(ct, "name", str(ct))) != "height")
        if best is None or rank > best[0]:
            best = (rank, ct)
    return best[1] if best else None


def _path_to_root(node: Any) -> list[Any]:
    path = [node]
    while True:
        parent = _try(path[-1].get_parent)
        if parent is None:
            return path
        path.append(parent)


def _isolate(node: Any, keep: set[int], tmp: _Temporary) -> list[str]:
    """Hide every layer that is not ``node``, one of its parents or in ``keep``, and show
    ``node`` and its parents; each change is recorded to be reverted. Returns notes."""
    notes = []
    path = _path_to_root(node)
    on_path = {n.uid() for n in path} | keep
    containers = [layerstack.get_root_layer_nodes(node.get_stack())]
    containers += [_try(p.sub_layers) or [] for p in path[1:]]
    for siblings in containers:
        for n in siblings:
            want = n.uid() in on_path
            if bool(_try(n.is_visible)) != want:
                n.set_visible(want)
                tmp.reverts.append(lambda n=n, v=not want: n.set_visible(v))
    groups = [str(_try(p.get_name)) for p in path[1:]]
    if groups:
        notes.append(f"inside group(s) {', '.join(repr(g) for g in groups)}: their masks, "
                     "opacity and effects apply too")
    return notes


def _layer_export(ts: str, files: list[exportcfg.FileSpec], out_dir: str,
                  size: int | None, fmt: str, bits: str | None) -> dict[str, Any]:
    info = _texture_set_info([ts])
    try:
        config, expected, omitted = exportcfg.build_config(
            files, info, out_dir, size, fmt, "transparent", bits, dilation=0, name="mcp_layer")
    except ValueError as exc:
        raise _bad(exc) from exc
    built = {"config": config, "preset": {"kind": "layer"}, "expected": expected,
             "omitted": omitted, "out_dir": out_dir, "texture_sets": [ts], "info": info,
             "preset_maps": []}
    got = run_export(built)
    if got.get("missing_files") or "success" not in str(got.get("status", "")).lower():
        raise OpError(f"Painter did not write every file: status {got.get('status')}, "
                      f"message {got.get('message')!r}, missing {got.get('missing_files')}",
                      kind="export_failed")
    return got


#: size of the uniform reference exports (any size reads the same uniform value)
REF_SIZE = 256


def _mask_references(anchor: Any, probe: str, base: str, ts: str, cal_dir: str,
                     tmp: _Temporary) -> dict[str, list[str]]:
    """Export the probe path fed a known mask: a fill effect right under the anchor, uniform
    black (0), then white (1). Returns {"black": [files], "white": [files]} (16-bit PNG,
    grey + UV-island alpha), from which the server reads how the channel encodes a mask."""
    from . import stackops

    refs: dict[str, list[str]] = {}
    with scope.modification(TEMP_LABEL):
        ref = layerstack.insert_fill(layerstack.InsertPosition.below_node(anchor))
        tmp.created.append(ref)
        ref.set_name("mcp_probe_reference")
        _try(lambda: ref.set_blending_mode(layerstack.BlendingMode.Normal))
        _try(lambda: ref.set_opacity(1.0))
    for shade, value in (("black", 0.0), ("white", 1.0)):
        with scope.modification(TEMP_LABEL):
            ref.set_source(None, stackops.make_color(value, srgb=False))
        files = [exportcfg.FileSpec(f"{base}_ref_{shade}", [("L", [("doc", probe)], None),
                                                             ("A", [("default", "white")], None)],
                                    {"fileFormat": "png", "bitDepth": "16"}, explicit=True)]
        got = _layer_export(ts, files, cal_dir, REF_SIZE, "png", "16")
        refs[shade] = got["files"].get(ts) or []
    return refs


def _layer_stem(text: Any) -> str:
    """A layer name made safe for a file name (and free of Painter's $ tokens)."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "layer")).strip("_")[:60] or "layer"


@op("export.layer")
def export_layer(params: dict[str, Any]) -> dict[str, Any]:
    """Export one layer's mask, or its own content with alpha, as images.

    ``part`` "mask": an anchor point goes on top of the layer's mask stack and a fill at the top
    of the stack takes it as its source in a grey linear channel (the most precise one the set
    has), so the mask is written with no colour (sRGB) encoding: one grey + alpha file per
    texture set (UDIM: per tile), ``format`` / ``bit_depth`` (default png 16). A channel may
    encode what it carries (Height writes 0 as 0.5), so the same path is also exported fed a
    uniform black and a uniform white mask (``calibration``: 16-bit PNGs in a temp folder the
    server reads, decodes the mask with and deletes). ``part``
    "content": every other layer is hidden and a fill under the layer (under its top-level
    group, so parent masks and opacity hide the layer, not the fill) is set to black, then
    white, for ``channels`` (default the layer's active channels); both renders are written as
    8-bit PNG (the server mattes them), plus small renders of the fill alone (``ref_black`` /
    ``ref_white``) that show how each channel writes 0 and 1. Alpha in every file marks the UV islands (transparent
    padding, no dilation). Every temporary edit is undone afterwards, and ``restored`` says
    whether the stacks match the start; the undone edits stay on Painter's redo side until the
    next edit (history.redo stops before them, Painter's own Redo does not), and a note says
    so. Refuses inside a batch, and while undone steps could be redone (``discard_redo``: true
    allows it)."""
    from . import ops, stackops

    _require_project()
    if scope.in_batch():
        raise OpError("export.layer cannot run inside a batch: its temporary edits must be "
                      "undone on their own", kind="bad_params")
    node = ops._node(require(params, "uid"))
    if not isinstance(node, layerstack.LayerNode):
        raise OpError(f"Node {node.uid()} is an effect; give a layer's uid", kind="bad_node_type")
    part = str(params.get("part") or "mask").lower()
    if part not in ("mask", "content"):
        raise OpError("part: mask or content", kind="bad_params")
    try:
        fmt = exportcfg.norm_format(params.get("format")) or "png"
        bits = exportcfg.norm_bit_depth(params.get("bit_depth"), fmt) or (
            "16" if "16" in exportcfg.FORMATS[fmt] else exportcfg.FORMATS[fmt][-1])
    except ValueError as exc:
        raise _bad(exc) from exc
    size = _size(params.get("size"))
    hist = _try(ops._undo_stack)
    redo = (_try(lambda: [str(hist.text(i)) for i in range(hist.index(), hist.count())]) or []
            if hist is not None and _try(hist.canRedo) else [])
    # the entries an earlier export.layer undid are its own, not the person's
    if [t for t in redo if not t.startswith(TEMP_LABEL)] and not params.get("discard_redo"):
        raise OpError("Painter's history has undone steps that can still be redone; the temporary "
                      "edits would discard them. Redo them or make any edit first, or pass "
                      "discard_redo: true. Nothing was changed.", kind="redo_pending")
    stack = node.get_stack()
    ts = str(stackops._ts_name(node) or "")
    was_saved = _try(ops.project.needs_saving) is False
    out_dir = os.path.abspath(str(params.get("out_dir") or os.path.join(
        tempfile.gettempdir(), "substance_painter_mcp_layers")))
    os.makedirs(out_dir, exist_ok=True)
    base = f"{_layer_stem(_try(node.get_name))}_{node.uid()}"
    out: dict[str, Any] = {"uid": node.uid(), "name": _try(node.get_name), "texture_set": ts,
                           "part": part, "out_dir": out_dir}
    notes: list[str] = []
    if part == "mask":
        if not _try(node.has_mask):
            raise OpError(f"Layer {node.uid()} has no mask", kind="no_mask")
        probe_ct = _probe_channel(stack)
        if probe_ct is None:
            raise OpError("The texture set has no grey channel to carry the mask without colour "
                          "encoding: add one (e.g. painter_set_channel User0 L16F) and try again",
                          kind="no_channel")
        probe = exportcfg.doc_map_name(getattr(probe_ct, "name", str(probe_ct)))
        mask = {"background": stackops._cname(_try(node.get_mask_background)),
                "enabled": _try(node.is_mask_enabled), **(stackops.mask_paint(node) or {})}
        files = [exportcfg.FileSpec(f"{base}_mask", [("L", [("doc", probe)], None),
                                                      ("A", [("default", "white")], None)],
                                    {"fileFormat": fmt, "bitDepth": bits}, explicit=True)]
        cal_dir = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_layers",
                               f"{base}_ref_{uuid.uuid4().hex[:8]}")
        refs: dict[str, list[str]] = {}
        with _temporary(stack, out) as tmp:
            with scope.modification(TEMP_LABEL):
                anchor = layerstack.insert_anchor_point_effect(
                    layerstack.InsertPosition.inside_node(node, layerstack.NodeStack.Mask),
                    f"mcp_probe_{node.uid()}")
                tmp.created.append(anchor)
                top = layerstack.InsertPosition.from_textureset_stack(stack)
                fill = layerstack.insert_fill(top)
                tmp.created.append(fill)
                fill.set_name("mcp_probe")
                fill.active_channels = {probe_ct}
                fill.set_source(probe_ct, anchor)
                _try(lambda: fill.set_blending_mode(layerstack.BlendingMode.Normal, probe_ct))
                _try(lambda: fill.set_opacity(1.0, probe_ct))
            got = _layer_export(ts, files, out_dir, size, fmt, bits)
            # The channel may encode what it carries (Height is signed: a mask of 0 is written
            # as 0.5). Measure it: the same anchor, fill and channel fed a uniform black, then
            # white mask (a fill effect right under the anchor), exported small.
            try:
                refs = _mask_references(anchor, probe, base, ts, cal_dir, tmp)
            except Exception as exc:  # noqa: BLE001 - the mask itself was written: report
                out["calibration_error"] = str(exc) or type(exc).__name__
        out.update({"files": got["files"].get(ts) or [], "format": fmt, "bit_depth": bits,
                    "carried_by": probe, "mask": mask})
        if refs:
            out["calibration"] = {**refs, "dir": cal_dir}
        if got.get("warnings"):
            out["warnings"] = got["warnings"]
        notes.append("grey = the mask (the result of its whole effect stack), alpha = UV islands")
    else:
        names = params.get("channels")
        if names:
            cts = [stackops.channel_type(str(c), stack) for c in names]
        else:
            act = _try(lambda: node.active_channels)
            cts = (sorted(act, key=lambda c: str(stackops._cname(c))) if act
                   else list(_try(stack.all_channels) or {}))
        cts = [c for c in cts if exportcfg.doc_map_name(stackops._cname(c)) != "normal"] or cts
        chans = []
        for ct in cts:
            name = exportcfg.doc_map_name(stackops._cname(ct))
            colour = bool(stackops._is_color_channel(stack, ct))
            mode = stackops._cname(_try(lambda ct=ct: node.get_blending_mode(ct)))
            if mode not in (None, "Normal"):
                notes.append(f"{stackops._cname(ct)} blends as {mode}: the matte assumes Normal")
            chans.append({"channel": str(stackops._cname(ct)), "map": name, "colour": colour,
                          "encoding": "srgb" if colour else "linear"})
        if any(c["map"] == "normal" for c in chans):
            notes.append("a normal map has no meaningful alpha matte")
        render_dir = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_layers",
                                  f"{base}_{uuid.uuid4().hex[:8]}")
        renders: dict[str, Any] = {}
        # The matte goes under the layer's top-level ancestor, outside every group: inside a
        # group, the group's mask and opacity would hide the matte too, and where they hide,
        # both renders show the same empty stack, which mattes as an opaque layer of its
        # colour. Out there, what the renders differ by is exactly what the layer adds.
        outer = _path_to_root(node)[-1]

        def render(shade: str, kind: str, size_: int | None) -> None:
            files = [exportcfg.FileSpec(
                f"{base}_{c['map']}_{kind}_{shade}",
                [("RGB" if c["colour"] else "L", [("doc", c["map"])], None),
                 ("A", [("default", "white")], None)],
                {"fileFormat": "png", "bitDepth": "8"}, explicit=True) for c in chans]
            got = _layer_export(ts, files, render_dir, size_, "png", "8")
            renders[f"{kind}_{shade}"] = got["files"].get(ts) or []

        def matte_to(value: float) -> None:
            with scope.modification(TEMP_LABEL):
                for ct in cts:
                    bg.set_source(ct, stackops.make_color(value, srgb=False))

        with _temporary(stack, out) as tmp:
            with scope.modification(TEMP_LABEL):
                bg = layerstack.insert_fill(layerstack.InsertPosition.below_node(outer))
                tmp.created.append(bg)
                bg.set_name("mcp_matte")
                bg.active_channels = set(cts)
                for ct in cts:
                    bg.set_source(ct, stackops.make_color(0.0, srgb=False))
                    _try(lambda ct=ct: bg.set_blending_mode(layerstack.BlendingMode.Normal, ct))
                    _try(lambda ct=ct: bg.set_opacity(1.0, ct))
                notes += _isolate(node, {bg.uid()}, tmp)
            render("black", "on", size)
            matte_to(1.0)
            render("white", "on", size)
            # references: the matte alone (the layer's branch hidden), white then black, so
            # the server reads how each channel writes 0 and 1 (Height is signed: 0 is 0.5)
            try:
                with scope.modification(TEMP_LABEL):
                    outer.set_visible(False)
                    tmp.reverts.append(lambda: outer.set_visible(True))
                render("white", "ref", REF_SIZE)
                matte_to(0.0)
                render("black", "ref", REF_SIZE)
            except Exception as exc:  # noqa: BLE001 - the renders are there: report
                out["calibration_error"] = str(exc) or type(exc).__name__
        for c in chans:
            for kind, shade, key in (("on", "black", "black"), ("on", "white", "white"),
                                     ("ref", "black", "ref_black"), ("ref", "white", "ref_white")):
                stem = f"{base}_{c['map']}_{kind}_{shade}"
                found = sorted(p for p in renders.get(f"{kind}_{shade}", [])
                               if os.path.basename(p).startswith(stem))
                if found or kind == "on":
                    c[key] = found
        out.update({"channels": chans, "render_dir": render_dir, "file_stem": base})
    if not out["restore"]["restored"]:
        out.setdefault("warnings", []).append(
            "the layer stacks do not match the start after undoing the temporary edits: "
            f"{out['restore'].get('left_over', {}).get('summary')}; check the stack")
    if was_saved and _try(ops.project.needs_saving) is not False:
        # Painter's flag is not cleared by an undo, and its API cannot clear it
        out["marked_modified"] = True
        notes.append("Painter now marks the project as having unsaved changes, although the "
                     "stacks are as they were: closing it (or opening another project) will ask "
                     "for close_current / save or discard; saving writes the same content")
    left = (_try(lambda: [str(hist.text(i)) for i in range(hist.index(), hist.count())]) or []
            if hist is not None and _try(hist.canRedo) else [])
    if any(t.startswith(TEMP_LABEL) for t in left):
        # Painter's API has no way to drop undone entries short of a new edit
        notes.append("the temporary edits were undone and stay in Painter's redo history: Redo "
                     "in Painter (Ctrl+Y / Edit > Redo) would bring the probe fills back. "
                     "painter_undo(redo=true) stops before them, and any new edit clears them")
    if notes:
        out["notes"] = notes
    return out
