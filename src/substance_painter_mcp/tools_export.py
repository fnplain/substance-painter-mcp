"""Export tools: textures for every texture set with any preset, export presets saved into
Painter, mesh export (glTF / GLB with textures wired in), and one layer's mask or content.

Registered on the same FastMCP server as server.py (imported at its end).
"""
from __future__ import annotations

import json
import os
from typing import Any

from .bridge import BridgeError
from .server import _bridge, _call, _json_arg, mcp


def _err(exc: Exception) -> str:
    return json.dumps({"error": str(exc)})


def _list(value: Any, name: str) -> Any:
    """A JSON list, a bare name, or "*" / "all"."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and not value.lstrip().startswith("["):
        v = value.strip()
        return None if v in ("*", "all") else [v]
    return _json_arg(value, name)


@mcp.tool()
def painter_export(preset: str | None = "pbr_metal_rough", out_dir: str | None = None,
                   texture_sets: str | list[str] | None = "*", maps_json: str | list | None = None,
                   size: int | None = None, file_format: str | None = None, bit_depth: str | None = None,
                   padding: str = "infinite", dilation: int | None = None, dithering: bool | None = None,
                   uv_tiles_json: str | list | None = None, only_maps_json: str | list | None = None,
                   shader_params: bool = False, dry_run: bool = False) -> str:
    """Export textures for EVERY texture set (or some) in one call, and CHECK the files.

    preset, one of:
      * a profile built from the channels each set has: pbr_metal_rough (BaseColor, Metallic,
        Roughness, Normal, Height 16-bit, AO, Emissive, Opacity), pbr_spec_gloss (Diffuse,
        Specular, Glossiness, ... from a spec-gloss set or converted from metal-rough),
        unreal, unity_urp, unity_hdrp, godot, gltf, document_channels (every channel),
        mesh_maps (every baked map);
      * any Painter preset by name or URL ("PBR Metallic Roughness", a preset saved with
        painter_export_presets); painter_export_presets lists them.
    maps_json instead of a preset: the files to write, e.g.
      [{"file": "$textureSet_ORM", "channels": {"R": "mesh:ambient_occlusion", "G": "roughness",
        "B": "metallic"}},
       {"file": "$textureSet_BaseColor", "channels": {"RGB": "basecolor", "A": "opacity"}, "format": "png"}]
      Sources: a channel (basecolor, roughness, metallic, height, normal, opacity, emissive,
      ambientOcclusion, diffuse, specular, glossiness, user0..), "mesh:<baked map>",
      "virtual:<converted map>" (Normal_OpenGL, Normal_DirectX, AO_Mixed, Glossiness, Diffuse,
      Specular, f0), "black" / "white"; ".r" etc. takes one component; "a|b" = first available.
      A map's own "format" / "bit_depth" win over the options below.

    Options: out_dir (default: the project's export folder), size (power of two; default
    each set's own), file_format (png, tga, jpeg, exr, tiff, psd, ...), bit_depth (8, 16,
    16f, 32f; checked against the format), padding (infinite, passthrough/none,
    transparent, color, diffusion), dilation (px), dithering, uv_tiles_json (UDIMs:
    [1001, 1002] or [[0,0]]), only_maps_json (file-name templates of the preset to keep),
    shader_params (also write the shader parameters JSON), dry_run (list the files Painter
    would write, write nothing).

    Returns the files per texture set, missing_files (expected but not written), empty_files,
    omitted_channels (sources a set lacks, left out of its files) and bit_depth_check: each
    written PNG / TIFF / EXR header is read back, and a file at another depth than asked is
    listed in warnings. (Pillow opens 16-bit colour PNGs as 8-bit "RGB": trust the check.)
    """
    try:
        params: dict[str, Any] = {"padding": padding, "dry_run": dry_run}
        maps = _json_arg(maps_json, "maps_json")
        if maps:
            params["maps"] = maps
        elif preset:
            params["preset"] = preset
        sets = _list(texture_sets, "texture_sets")
        if sets:
            params["texture_sets"] = sets
        for key, value in (("out_dir", out_dir), ("size", size), ("format", file_format),
                           ("bit_depth", bit_depth), ("dilation", dilation), ("dithering", dithering)):
            if value is not None and value != "":
                params[key] = value
        tiles = _json_arg(uv_tiles_json, "uv_tiles_json")
        if tiles:
            params["uv_tiles"] = tiles
        only = _list(only_maps_json, "only_maps_json")
        if only:
            params["only_maps"] = only
        if shader_params:
            params["shader_params"] = True
    except ValueError as exc:
        return _err(exc)
    return _call("export.run", params, timeout=3600)


def calibrate_steps(call, force: bool = False, allow_unsaved: bool = False,
                    max_calls: int = 100) -> dict[str, Any]:
    """Run export.spexp_calibrate one probe per call until it is complete. If Painter stops
    answering, say which probe it was reading (the bridge journals it and skips it next time)."""
    last: dict[str, Any] = {}
    ran: list[str] = []
    params: dict[str, Any] = {"force": force, "allow_unsaved": allow_unsaved, "max_probes": 0}
    for _ in range(max_calls):
        try:
            last = call("export.spexp_calibrate", params)
        except Exception as exc:  # noqa: BLE001 - Painter may be gone: report, don't raise
            kind = getattr(exc, "kind", None) or "connection_lost"
            out: dict[str, Any] = {"error": str(exc) or type(exc).__name__, "kind": kind}
            if last.get("next") and kind in ("not_connected", "connection_lost", "timeout"):
                out["painter_may_have_stopped_on"] = last["next"]
                out["note"] = ("If Painter crashed, restart it; that probe is recorded and "
                               "skipped from then on. Calibrate again to go on.")
            if last:
                out["progress"] = {"ran": ran, **{k: last.get(k) for k in ("left", "crashed",
                                                                           "rejected")}}
            return out
        ran += last.get("ran") or []
        if last.get("complete"):
            return {**last, "ran": ran, "bridge_calls": len(ran) + 1}
        params = {"allow_unsaved": allow_unsaved, "max_probes": 1}
    return {**last, "ran": ran, "note": "Not finished yet; call calibrate again to go on."}


@mcp.tool()
def painter_export_presets(action: str = "list", name: str | None = None, maps_json: str | list | None = None,
                           path: str | None = None, shelf: str | None = None, to_shelf: bool = True,
                           overwrite: bool = False, force: bool = False,
                           allow_unsaved: bool = False) -> str:
    """Export presets: list, look inside, and SAVE NEW ONES INTO PAINTER.

    action:
      list       Painter's presets (built in and on shelves) and this server's profiles.
      show       ``name``: a preset's or profile's output maps, in the form maps_json takes,
                 so it can be copied, edited and saved under a new name.
      save       ``name`` + ``maps_json`` (same form as painter_export's): writes a real
                 Painter .spexp onto the user's shelf (or ``shelf``), so it appears in
                 Painter's Export window and every project. Painter reads it in this session
                 first, and only a file Painter read exactly as asked is saved. ``path`` also
                 writes the .spexp file there (to share it); to_shelf=false writes only the
                 file. ``overwrite`` replaces a preset of the same name. A saved preset has
                 one source per channel and fills R, G and B; bit depth stays the format's
                 default (pass bit_depth when exporting). On Painter 12.2 it can hold
                 every channel, baked map and virtual: map. On other versions: base colour,
                 metallic, roughness, opacity, emissive, diffuse, specular, glossiness,
                 user0, user1, ambientOcclusion, mesh:ambient_occlusion and virtual: maps,
                 the rest after calibrate. Black / white can't be saved; use painter_export
                 maps_json for those.
      read       ``path``: what a .spexp file contains.
      remove     ``name`` (``shelf``): take a preset saved here off its shelf (``force``: any
                 preset of that exact name on a writable shelf). The file is moved to the
                 server's data folder, not deleted.
      calibrate  OPT-IN. Finds the .spexp ids of the other channels and mesh maps by
                 feeding Painter one-map test presets (session only) and reading them back.
                 A malformed preset could crash Painter, so it refuses while the project has
                 unsaved changes (``allow_unsaved`` overrides). Each probe is journalled, and
                 one Painter stopped on is skipped from then on. ``force`` starts over.
    Export with a saved preset: painter_export(preset="<name>").
    """
    try:
        if action == "list":
            return _call("export.presets", {})
        if action == "show":
            if not name:
                return _err(ValueError("show needs a name"))
            return _call("export.presets", {"preset": name})
        if action == "save":
            maps = _json_arg(maps_json, "maps_json")
            if not name or not maps:
                return _err(ValueError("save needs a name and maps_json"))
            params: dict[str, Any] = {"name": name, "maps": maps, "to_shelf": to_shelf,
                                      "overwrite": overwrite}
            if path:
                params["path"] = path
            if shelf:
                params["shelf"] = shelf
            return _call("export.preset_save", params, timeout=600)
        if action == "remove":
            if not name:
                return _err(ValueError("remove needs the preset's name"))
            params = {"name": name}
            if shelf:
                params["shelf"] = shelf
            if force:
                params["force"] = True
            return _call("export.preset_remove", params)
        if action == "read":
            if not path:
                return _err(ValueError("read needs a path to a .spexp file"))
            return _call("export.preset_read", {"path": path, "painter": True})
        if action == "calibrate":
            result = calibrate_steps(lambda o, p: _bridge.call(o, p, timeout=300), force,
                                     allow_unsaved)
            return json.dumps(result, indent=2, default=str)
    except ValueError as exc:
        return _err(exc)
    return _err(ValueError("action: list, show, save, read, remove, calibrate"))


@mcp.tool()
def painter_export_mesh(path: str, mesh: str = "base", textures: bool = False,
                        texture_size: int | None = None, texture_format: str = "png",
                        texture_sets: str | list[str] | None = "*") -> str:
    """Export the project's mesh. The extension picks the format: .fbx, .obj, .gltf, .glb,
    .usd, .dae, .ply.

    mesh: base, triangulated, tessellated (with the shader's displacement), or
    tessellated_recompute_normals. textures (glTF / GLB only): also export each texture set
    with the glTF layout (base colour, occlusion-roughness-metallic, normal, emissive) and
    wire them into the matching materials, so the file opens textured anywhere; .glb packs
    mesh and textures into one file. UDIM texture sets cannot be wired (reported). Returns
    every file written with its size.
    """
    params: dict[str, Any] = {"path": path, "mesh": mesh}
    if textures:
        params["textures"] = True
        params["texture_format"] = texture_format
        if texture_size:
            params["texture_size"] = texture_size
        try:
            sets = _list(texture_sets, "texture_sets")
        except ValueError as exc:
            return _err(exc)
        if sets:
            params["texture_sets"] = sets
    return _call("export.mesh", params, timeout=3600)


_RENDERS = "substance_painter_mcp_layers"


def _numpy_note(exc: Exception) -> str:
    return (f"statistics and matting need numpy and Pillow (the 'surface' extra): {exc}")


def _drop_temp(cal: dict[str, Any] | None) -> None:
    """Delete the bridge's reference exports (only ever its own temp folder for them)."""
    import shutil

    d = (cal or {}).get("dir")
    if d and os.path.basename(os.path.dirname(d)) == _RENDERS:
        shutil.rmtree(d, ignore_errors=True)


def decode_mask_files(got: dict[str, Any], cal: dict[str, Any] | None, layerimage) -> None:
    """Statistics of an exported mask, decoded with the reference exports, and the mask files
    rewritten with the decoded values when the channel encoded them (PNG; other formats are
    described in ``file_encoding``)."""
    files = got.get("files") or []
    readable = str(got.get("format")) not in ("exr", "hdr", "pfm")
    try:
        measured = layerimage.calibrate(cal.get("black") or [], cal.get("white") or []) if cal else None
    except Exception as exc:  # noqa: BLE001 - unreadable references: say so, decode nothing
        measured = {"ok": False, "problem": f"could not read the reference exports: {exc}"}
    if got.get("calibration_error"):
        got.setdefault("warnings", []).append(
            f"the reference exports failed ({got['calibration_error']}): the mask values could "
            "not be checked against the channel's encoding")
    if not readable:
        got["stats_note"] = f"no statistics for {got['format']} files (Pillow cannot read them)"
    else:
        try:
            got["stats"] = layerimage.mask_report(files, cal)
        except Exception as exc:  # noqa: BLE001 - the files are still there
            got["stats_error"] = f"could not read the mask file: {exc}"
    if not measured or not measured.get("ok") or measured.get("identity"):
        return
    enc = {"black": measured["black"], "white": measured["white"]}
    done = []
    if readable:
        try:
            done = layerimage.decode_files(files, measured)
        except Exception as exc:  # noqa: BLE001
            got["decode_error"] = f"could not rewrite the mask files: {exc}"
    if done and len(done) == len(files):
        got["decoded"] = {**enc, "note": f"{got.get('carried_by')} wrote the mask as "
                          "black + mask x (white - black); the files were rewritten with the mask "
                          "values (0 = black, 1 = white)"}
    else:
        got["file_encoding"] = {**enc, "note": "the files hold black + mask x (white - black) as "
                                "written by the channel: mask = (value - black) / (white - black)"}


def export_layer(call, uid: int, part: str = "mask", channels: list[str] | None = None,
                 out_dir: str | None = None, size: int | None = None,
                 file_format: str | None = None, bit_depth: str | None = None,
                 discard_redo: bool = False) -> dict[str, Any]:
    """Run export.layer through ``call(op, params)`` and add what the server computes: mask
    statistics, or the matted content files (the renders are deleted afterwards)."""
    import shutil

    params: dict[str, Any] = {"uid": uid, "part": part}
    for key, value in (("channels", channels), ("out_dir", out_dir), ("size", size),
                       ("format", file_format), ("bit_depth", bit_depth)):
        if value not in (None, "", []):
            params[key] = value
    if discard_redo:
        params["discard_redo"] = True
    got = call("export.layer", params)
    try:
        from . import layerimage
    except ImportError as exc:
        got["note"] = _numpy_note(exc)
        return got
    if got.get("part") == "mask":
        cal = got.pop("calibration", None)
        try:
            decode_mask_files(got, cal, layerimage)
        finally:
            _drop_temp(cal)
        return got
    render_dir = got.pop("render_dir", None)
    try:
        report = layerimage.content_report(got.get("channels") or [], got["out_dir"],
                                           got.get("file_stem") or f"layer_{uid}")
    finally:
        # only the bridge's own temp folder for these renders is ever removed
        if render_dir and os.path.basename(os.path.dirname(render_dir)) == _RENDERS:
            shutil.rmtree(render_dir, ignore_errors=True)
    got["files"] = report["files"]
    got["stats"] = report["channels"]
    if got.get("calibration_error"):
        got.setdefault("warnings", []).append(
            f"the reference renders failed ({got.pop('calibration_error')}): each channel's "
            "written values were taken as 0..1")
    got["channels"] = [{k: c[k] for k in ("channel", "encoding") if k in c}
                       for c in got.get("channels") or []]
    got.pop("file_stem", None)
    return got


@mcp.tool()
def painter_export_layer(uid: int, part: str = "mask", channels_json: str | list[str] | None = None,
                         out_dir: str | None = None, size: int | None = None,
                         file_format: str | None = None, bit_depth: str | None = None,
                         discard_redo: bool = False) -> str:
    """Export ONE layer's mask, or ONE layer's own content with alpha, as image files.

    part "mask": the mask as Painter computes it (background, effects and painted strokes):
      grey = mask value, alpha = UV islands; one file per texture set / UDIM tile.
      file_format / bit_depth: default png 16. stats: coverage (mean value over the UV
      islands), painted_fraction (share above 0.5), min, max, uniform. The channel carrying
      the mask may encode it (Height writes 0 as 0.5): a uniform black and white mask are
      exported the same way to measure that, stats are decoded (stats.encoding) and PNG files
      rewritten with the mask values (decoded).
    part "content": the layer's channels (channels_json, default its active channels) as
      8-bit PNGs with straight alpha (RGBA for colour channels, sRGB; grey + alpha
      otherwise), rendered over black and over white with every other layer hidden and
      matted in linear space. stats per channel: coverage (mean alpha: what the layer
      changes in the result, so an empty layer reads 0), alpha min / max, calibrated (each
      channel's written levels for 0 and 1 were measured from renders of the matte alone, so
      a signed channel such as Height mattes right). Parent groups' masks and opacity scale
      the layer's alpha (noted).

    The probes (an anchor point, fill layers, hidden layers) are temporary: they are undone
    afterwards and restore.restored confirms the stacks match the start. Painter still
    marks the project modified (marked_modified: closing it then asks for save or discard),
    and the undone probes stay on Painter's redo side until the next edit: painter_undo
    redo stops before them, Painter's own Redo (Ctrl+Y) would bring them back. Refuses
    inside a batch, and while undone steps could be redone (discard_redo).
    size: power of two (default the texture set's). out_dir: default a temp folder.
    """
    try:
        chans = _list(channels_json, "channels_json")
    except ValueError as exc:
        return _err(exc)
    try:
        result = export_layer(lambda op, p: _bridge.call(op, p, timeout=1800), uid, part, chans,
                              out_dir, size, file_format, bit_depth, discard_redo)
    except BridgeError as exc:
        return json.dumps({"error": str(exc), "kind": exc.kind}, indent=2)
    return json.dumps(result, indent=2, default=str)
