"""Texturing tools beyond plain API wrappers: one call per intent, every option in one place.

Registered on the same FastMCP server as server.py (imported at its end).
"""
from __future__ import annotations

import json
import time
from typing import Any

from .bridge import BridgeError
from .server import _bridge, _call, _call_raw, _json_arg, _json_or_word, _surface, mcp


def _err(exc: Exception) -> str:
    return json.dumps({"error": str(exc)})


def _names(value: Any, name: str) -> Any:
    """Texture-set names: "*", a bare name, a JSON list or a list."""
    if isinstance(value, str) and not value.lstrip().startswith("["):
        return value.strip() if value.strip() in ("*", "all") else [value.strip()]
    return _json_arg(value, name)


def _put(params: dict[str, Any], key: str, value: Any, json_arg: bool = False) -> None:
    if value is None:
        return
    params[key] = _json_arg(value, key) if json_arg else value


# ---------------------------------------------------------------------------
# fills, effects, instances
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_set_fill(uid: int, channels_json: str | dict[str, Any] | None = None,
                     material: str | None = None, parameters_json: str | dict[str, Any] | None = None,
                     value_json: str | float | dict[str, Any] | None = None,
                     projection_json: str | dict[str, Any] | None = None,
                     symmetry_json: str | dict[str, Any] | bool | None = None,
                     active_channels_json: str | list[str] | None = None,
                     inputs_json: str | dict[str, Any] | None = None, preset: str | None = None) -> str:
    """Set up a FILL LAYER or FILL EFFECT in one call (one undo step).

    Args:
        uid: the fill layer / fill effect.
        channels_json: per-channel content, e.g.
            {"BaseColor": "#7a5c3e", "Roughness": 0.65, "Metallic": 0,
             "Height": {"resource": "Grunge Map 003", "parameters": {"Balance": 0.4}},
             "Roughness": {"file": "C:/tex/plate_r.png", "color_space": "Data"},
             "Opacity": {"anchor": "Paint mask"}}
            Colours are sRGB as a colour picker shows them ('#rrggbb' or [r, g, b] 0..1); a
            number is a grey value (roughness 0.65). A bitmap's color_space is "sRGB"
            (colour images) or "Data" (maps read as numbers). Channel names accept Roughness /
            SpecularRoughness, Metallic / BaseMetalness, Emissive / EmissionColor.
            By default the layer's active channels become exactly these channels, so a
            "roughness only" fill does not paint grey base colour over everything below.
        material: a substance material for the whole fill (shelf name or resource URL);
            tune it with parameters_json (keys, short names or UI labels) and preset.
            Or a measured PBR metal: "pbr:iron", "pbr:steel", "pbr:aluminium", "pbr:gold",
            "pbr:copper", "pbr:chrome", "pbr:nickel", "pbr:titanium", "pbr:brass",
            "pbr:silver", "pbr:zinc", ... (base colour from measured reflectance, metallic 1,
            roughness 0.3; anything in channels_json overrides it).
        value_json: for a fill EFFECT in a mask: its grey value (0..1) or
            {"resource": "<procedural>", "parameters": {...}} or {"anchor": "<name>"}.
        projection_json: "Triplanar", or {"mode": "Triplanar", "scale": 2, "rotation": 30,
            "hardness": 0.5, "offset": [0.1, 0], "filtering": "BilinearSharp",
            "wrap": "Repeat", "position_3d": [...], "rotation_3d": [...], "scale_3d": [...]}.
            Modes: Fill (UV tile), UV, Triplanar, Planar, Spherical, Cylindrical, Warp,
            UVSetToUVSet. Triplanar hides UV seams on procedural textures.
        symmetry_json: false, or {"mode": "Mirror", "axis": "X", "axis_position": [0,0,0]}
            / {"mode": "Radial", "axis": "Y", "count": 6} (3D projections only).
        active_channels_json: override the active channels: list, "all" or "keep".
        inputs_json: image inputs of the material: {"input name": {"resource": ...} or
            {"anchor": "<anchor name>"}}.
    """
    try:
        params: dict[str, Any] = {"uid": uid}
        _put(params, "channels", channels_json, True)
        _put(params, "material", material)
        _put(params, "parameters", parameters_json, True)
        if value_json is not None:
            params["value"] = value_json if isinstance(value_json, (int, float, dict)) else _json_arg(value_json, "value")
        if projection_json is not None:
            params["projection"] = _json_or_word(projection_json, "projection")
        if symmetry_json is not None:
            params["symmetry"] = symmetry_json if isinstance(symmetry_json, (bool, dict)) else \
                _json_arg(symmetry_json, "symmetry")
        if active_channels_json is not None:
            params["active_channels"] = _json_or_word(active_channels_json, "active_channels",
                                                      ("keep", "all", "*"))
        _put(params, "inputs", inputs_json, True)
        _put(params, "preset", preset)
    except ValueError as exc:
        return _err(exc)
    return _call("fill.set", params)


@mcp.tool()
def painter_scale_projections(uids_json: str | int | list[int], factor: float,
                              modes_json: str | list[str] | None = None, scale_3d: bool = False,
                              dry_run: bool = False) -> str:
    """Multiply the tiling scale of every fill layer / fill effect under some nodes, as ONE
    undo step: sub-layers, content and mask effects are searched too.

    Use it to fit a smart material made on a mesh of another size: Painter sizes triplanar
    and other 3D projections relative to the mesh's longest bounding-box side, so the
    factor is this mesh's longest side / the source mesh's (0.5 = half as many repeats).
    Fills set to a physical size (scale_mode not Factors) are skipped and listed.

    Args:
        uids_json: a node uid or a list of uids (e.g. the inserted smart material's group).
        factor: multiplies uv_transformation.scale.
        modes_json: projection modes to change, e.g. ["Triplanar", "Planar"]; default every
            3D projection (UV and Fill projections do not follow the mesh size).
        scale_3d: also multiply the 3D projection box scale (projection_3d.scale).
        dry_run: report before / after per node without changing anything.
    """
    try:
        uids = _json_arg(uids_json, "uids_json")
        params: dict[str, Any] = {"uids": uids if isinstance(uids, list) else [uids],
                                  "factor": factor, "scale_3d": scale_3d, "dry_run": dry_run}
        _put(params, "modes", _json_or_word(modes_json, "modes_json") if modes_json else None)
    except ValueError as exc:
        return _err(exc)
    return _call("projections.scale", params)


@mcp.tool()
def painter_add_effect(kind: str, uid: int | None = None, stack: str = "mask",
                       above: int | None = None, below: int | None = None,
                       resource: str | None = None, parameters_json: str | dict[str, Any] | None = None,
                       name: str | None = None, blending_mode: str | None = None,
                       opacity: float | None = None, channel: str | None = None,
                       fill_json: str | dict[str, Any] | None = None,
                       inputs_json: str | dict[str, Any] | None = None,
                       active_channels_json: str | list[str] | None = None,
                       mask_background: str = "black") -> str:
    """Add ANY effect to a layer's MASK (default) or CONTENT stack, configured in the same call.

    Where: uid (the layer) + stack "mask" | "content" (a mask is added if missing, with
    mask_background), or above / below an existing effect uid.

    kind and its options:
      generator   resource (e.g. "Metal Edge Wear", "mg_dirt", "Position", "Curvature"),
                  parameters_json (keys, short names or UI labels; combobox by label).
      filter      resource (e.g. "Blur", "Sharpen", "Warp"; to adjust content like curves:
                  "Contrast Luminosity", "Color Correct", "HSL Perceptive", "Gradient Curve",
                  "Histogram Scan", "Invert"), parameters_json.
      levels      parameters_json {"input_min", "input_max", "gamma", "output_min",
                  "output_max", "clamp"}; channel for content stacks. gamma is an exponent
                  (out = in ** gamma: above 1 darkens). Or a CURVE by points:
                  {"curve": [[0, 0], [0.5, 0.3], [1, 1]]} is fitted to levels settings and
                  "curve_fit" says how close (max_error); S-curves need two levels effects.
      compare_mask  parameters_json {"channel": "Height", "left_operand": "ThisLayer",
                  "right_operand": "LayersBelow", "operation": "GreaterThan",
                  "constant": 0.5, "tolerance": 0.1, "hardness": 0.8}.
      color_selection  CLEAN ID-MAP MASK: parameters_json {"colors": ["#ff0000", ...],
                  "tolerance": 0.05, "hardness": 1, "background": "Black"}. Uses the texture
                  set's baked ID map (painter_id_map_colors lists its colours).
      anchor      name: other layers can reference this point (fill channel {"anchor": name}).
      fill        fill_json: as painter_set_fill ({"value": 0.5} or
                  {"value": {"resource": "Grunge Map 003", "parameters": {...}},
                  "projection": "Triplanar"}).
      paint       an empty paint effect (for painter_paint_stroke / painter_paint_path).
      smart_mask  resource (shelf smart mask name).
    blending_mode / opacity: one value (mask stack) or per channel via painter_set_layer.
    """
    try:
        params: dict[str, Any] = {"kind": kind}
        if above is not None:
            params["above"] = above
        elif below is not None:
            params["below"] = below
        else:
            if uid is None:
                return _err(ValueError("give uid (a layer) or above / below (an effect)"))
            params["uid"] = uid
            params["stack"] = stack
            params["mask_background"] = mask_background
        _put(params, "resource", resource)
        _put(params, "parameters", parameters_json, True)
        _put(params, "name", name)
        _put(params, "blending_mode", blending_mode)
        _put(params, "opacity", opacity)
        _put(params, "channel", channel)
        _put(params, "fill", fill_json, True)
        _put(params, "inputs", inputs_json, True)
        if active_channels_json is not None:
            params["active_channels"] = _json_or_word(active_channels_json, "active_channels", ("all", "*"))
    except ValueError as exc:
        return _err(exc)
    return _call("effects.insert", params)


@mcp.tool()
def painter_find_layers(name: str | None = None, type: str | None = None,  # noqa: A002
                        blending_mode: str | None = None, visible: bool | None = None,
                        has_mask: bool | None = None, resource: str | None = None,
                        where: str | None = None, texture_set: str | None = None,
                        limit: int = 200) -> str:
    """Search layers and effects in EVERY texture set (or one). All filters optional:
    name (substring, or /regex/), type (fill, paint, group, instance, generator, filter,
    levels, compare_mask, color_selection, anchor), blending_mode, visible, has_mask,
    resource (part of a used resource's name, e.g. "rust"), where (layer | content | mask).
    Returns uid, path ("Group > Layer"), texture set."""
    params: dict[str, Any] = {"limit": limit}
    for k, v in (("name", name), ("type", type), ("blending_mode", blending_mode), ("visible", visible),
                 ("has_mask", has_mask), ("resource", resource), ("where", where),
                 ("texture_set", texture_set)):
        if v is not None:
            params[k] = v
    return _call("layers.find", params, timeout=120)


def mask_probe(call, uid: int, mask: dict[str, Any]) -> dict[str, Any]:
    """Render a layer's mask (export.layer into a temp folder, deleted afterwards) and say
    what it holds: coverage, and for a mask with no effects whether anything is painted.
    The values are decoded with the reference exports (the channel carrying the mask may
    encode it); without a working calibration nothing is claimed about paint."""
    import shutil
    import tempfile

    from . import layerimage
    from .tools_export import _drop_temp

    tmp = tempfile.mkdtemp(prefix="substance_painter_mcp_probe_")
    got: dict[str, Any] = {}
    try:
        got = call("export.layer", {"uid": uid, "part": "mask", "out_dir": tmp, "format": "png",
                                    "bit_depth": "16"})
        stats = layerimage.mask_report(got.get("files") or [], got.get("calibration"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _drop_temp(got.get("calibration"))
    out: dict[str, Any] = {"coverage": stats.get("coverage"), "probe": stats,
                           "probe_restored": (got.get("restore") or {}).get("restored")}
    # what the temporary edits leave behind: the modified flag, the redo entries
    side = [n for n in got.get("notes") or [] if not str(n).startswith("grey =")
            and not str(n).startswith("inside group")]
    if side:
        out["probe_notes"] = side
    if got.get("marked_modified"):
        out["probe_marked_modified"] = True
    out["probe_note"] = ("pixels cannot tell Polygon Fill from brush strokes; both are painted "
                         "texels stored on this mesh's UVs")
    if not stats.get("calibrated") or not stats.get("texels"):
        why = got.get("calibration_error") or stats.get("warning") or "no texels were read"
        out["painted"] = None
        out["probe_warning"] = (f"the mask's values could not be measured reliably ({why}); "
                                "nothing is claimed about paint")
        return out
    bg = str(mask.get("background") or "").lower()
    plain = 0.0 if bg == "black" else 1.0
    differs = max(abs(stats["min"] - plain), abs(stats["max"] - plain)) > stats["step"]
    key = "painted" if str(mask.get("paint_hint", "")).startswith("no effects") \
        else "differs_from_background"
    # nothing but the background and strokes: anything else than the background is paint
    out[key] = bool(differs)
    if differs and stats.get("uniform"):
        out["uniform"] = True
        out["uniform_note"] = (f"every texel of the mask is {stats['min']}, not the {bg or 'mask'} "
                               "background: the whole mask was filled (or the background changed)")
    return out


@mcp.tool()
def painter_inspect_layer(uid: int, deep: bool = False, probe_mask: bool = False) -> str:
    """Everything about one layer or effect: opacity and blending per channel, mask and
    geometry mask, fill sources (colours as #hex, resources, anchors) with projection and
    symmetry, generator / filter parameters, levels / compare / colour-selection settings,
    instances. deep: its effects and sub-layers too.

    mask.may_hold_paint is a guess (the API cannot read mask pixels). probe_mask=true renders
    the mask through a temporary probe (undone afterwards) and adds mask.coverage and, for a
    mask with no effects, mask.painted: true / false (null when the probe's channel could not
    be measured against a known black and white mask; mask.uniform when every texel holds the
    same non-background value). The probe is not a pure read: Painter
    marks the project modified (closing then asks for save or discard; mask.probe_notes says
    so) and the undone probe stays on Painter's redo side until the next edit."""
    got, err = _call_raw("layers.inspect", {"uid": uid, "deep": deep})
    if got is None:
        return err
    if probe_mask:
        if not got.get("mask"):
            got["probe_error"] = "the layer has no mask"
        else:
            try:
                got["mask"].update(mask_probe(lambda op, p: _bridge.call(op, p, timeout=1800),
                                                 uid, got["mask"]))
            except BridgeError as exc:
                got["probe_error"] = f"{exc.kind}: {exc}"
            except ImportError as exc:
                got["probe_error"] = f"probing needs numpy and Pillow (the 'surface' extra): {exc}"
    return json.dumps(got, indent=2, default=str)



# ---------------------------------------------------------------------------
# recipes
# ---------------------------------------------------------------------------


def _recipe_dir():
    import os
    from pathlib import Path

    d = Path(os.environ.get("PAINTER_MCP_RECIPES") or Path.home() / ".substance_painter_mcp" / "recipes")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _recipe_file(name: str):
    import re

    safe = re.sub(r"[^A-Za-z0-9 _.-]", "_", name).strip(" .")
    if not safe:
        raise ValueError("recipe name is empty")
    return _recipe_dir() / f"{safe}.json"


@mcp.tool()
def painter_stack_recipe(action: str = "capture", uids_json: str | list[int] | None = None,
                         texture_set: str | None = None, recipe_json: str | list[Any] | dict | None = None,
                         texture_sets_json: str | list[str] | None = None, above: int | None = None,
                         below: int | None = None, inside: int | None = None,
                         name: str | None = None, detail: str = "full") -> str:
    """A layer stack as an editable JSON RECIPE, and back.

    action "capture": layers (uids_json) or a whole texture set's stack as JSON: fills with
      colours / resources / parameters / projection, generators and filters with every
      parameter, levels, compare and colour-selection masks, anchors, masks, geometry
      masks, groups. Read it to understand a look; edit values; apply it elsewhere.
      detail: "full" (default); "compact" (same content, much smaller: numbers at Painter's
      float32 precision, parameters every use of a substance shares stored once under
      "shared", no indentation; apply the whole result, "shared" included); "summary"
      (to read a big smart material: per node uid, kind, name, sources as colours / numbers /
      resource names / anchors, projection mode, masks, parameter counts; warnings once each;
      no projection parameters or channel lists; about 100 bytes a node; cannot be applied).
    action "apply": re-create recipe_json (one undo step) on texture_sets_json (names or
      "*" = every texture set: the same look everywhere), or above / below / inside a node.
      recipe_json may also be the name of a saved recipe.
    action "save": capture (uids_json / texture_set) and store it under ``name`` in the
      recipe library (~/.substance_painter_mcp/recipes, or $PAINTER_MCP_RECIPES): a look
      library that outlives projects. "list": the saved recipes. "delete": remove ``name``.
      Recipes also work across projects. Paint strokes cannot be read by Painter's API, so
      paint layers and paint effects come back empty, and a mask painted on directly comes back
      as its plain background; each is named in warnings ("mask of 'X' has paint strokes...").
    """
    try:
        if action == "list":
            items = []
            for f in sorted(_recipe_dir().glob("*.json")):
                data = json.loads(f.read_text(encoding="utf-8"))
                items.append({"name": f.stem, "layers": [r.get("name") for r in data.get("recipe", [])],
                              "warnings": data.get("warnings") or []})
            return json.dumps({"folder": str(_recipe_dir()), "recipes": items}, indent=2)
        if action == "delete":
            f = _recipe_file(name or "")
            existed = f.exists()
            if existed:
                f.unlink()
            return json.dumps({"deleted": existed, "name": name})
        if action == "save":
            if not name:
                return _err(ValueError("save needs a name"))
            got, err = _call_raw("stack.capture", {"uids": [int(u) for u in (
                _json_arg(uids_json, "uids_json") or [])]} if uids_json else (
                {"texture_set": texture_set} if texture_set else {}), timeout=120)
            if got is None:
                return err
            f = _recipe_file(name)
            f.write_text(json.dumps(got, indent=1), encoding="utf-8")
            return json.dumps({"saved": str(f), "layers": [r.get("name") for r in got["recipe"]],
                               "warnings": got.get("warnings")}, indent=2)
        if action == "capture":
            params: dict[str, Any] = {}
            uids = _json_arg(uids_json, "uids_json")
            if uids:
                params["uids"] = uids if isinstance(uids, list) else [uids]
            elif texture_set:
                params["texture_set"] = texture_set
            if detail and detail != "full":
                params["detail"] = detail
                got, err = _call_raw("stack.capture", params, timeout=120)
                if got is None:
                    return err
                return json.dumps(got, separators=(",", ":"), default=str)
            return _call("stack.capture", params, timeout=120)
        if action == "apply":
            if isinstance(recipe_json, str) and not recipe_json.lstrip().startswith(("[", "{")):
                f = _recipe_file(recipe_json)
                if not f.exists():
                    return _err(ValueError(f"no saved recipe {recipe_json!r} (action list shows them)"))
                recipe_json = json.loads(f.read_text(encoding="utf-8"))
            params = {"recipe": _json_arg(recipe_json, "recipe_json")}
            sets = _names(texture_sets_json, "texture_sets_json")
            if sets:
                params["texture_sets"] = sets
            for k, v in (("above", above), ("below", below), ("inside", inside)):
                if v is not None:
                    params[k] = v
            return _call("stack.apply", params, timeout=600)
    except ValueError as exc:
        return _err(exc)
    return _err(ValueError("action: capture, apply, save, list, delete"))


# ---------------------------------------------------------------------------
# ID map
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_id_map_colors(texture_set: str | None = None, size: int = 1024,
                          min_fraction: float = 0.0005) -> str:
    """The distinct colours of the baked ID map of each texture set (largest area first), with
    the mesh parts each colour covers when the surface engine is loaded. Use the colours in
    painter_add_effect(kind="color_selection") for clean, editable per-ID masks."""
    try:
        import numpy as np
        from PIL import Image

        from .idmap import colors_by_part, id_colors
    except ImportError as exc:
        return _err(RuntimeError(f"needs numpy and pillow in the MCP server's Python: {exc}"))
    params: dict[str, Any] = {"maps": ["mesh:id"], "size": size}
    if texture_set:
        params["texture_sets"] = [texture_set]
    got, err = _call_raw("export.maps", params, timeout=600)
    if got is None:
        return err
    out: dict[str, Any] = {}
    S = None
    try:
        S = _surface()
        if S.mesh is None:
            S = None
    except Exception:  # noqa: BLE001
        S = None
    for e in got.get("maps") or []:
        for tile, path in (e.get("files") or {}).items():
            img = np.asarray(Image.open(path).convert("RGBA"))
            cols = id_colors(img, min_fraction=min_fraction)
            key = e["texture_set"] if not tile or str(tile) == "1001" else f"{e['texture_set']}.{tile}"
            if S is not None:
                at = S.atlases.get(key) or S.atlases.get(e["texture_set"])
                if at is not None:
                    colors_by_part(img, cols, at.vflat, at.res, at.PART, list(S.mesh.parts))
            out[key] = cols
    if not out:
        return json.dumps({"error": "no ID map exported: bake the ID map first (painter_bake with the ID baker)",
                           "skipped": got.get("skipped"), "failed": got.get("failed")}, indent=2)
    return json.dumps({"id_colors": out}, indent=2)


# ---------------------------------------------------------------------------
# display, project files, assets, texture sets
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_display(environment: str | None = None, color_lut: str | None = None,
                    tone_mapping: str | None = None, shader_parameters_json: str | dict | None = None,
                    shader: str | None = None, painting_symmetry: bool | None = None) -> str:
    """Viewport look and paint symmetry. With no arguments: the current state, including every
    shader instance and its parameters (names to use in shader_parameters_json).

    Args:
        environment: environment map (shelf name, e.g. "Studio White Soft", or URL).
        color_lut: colour LUT resource.
        tone_mapping: Linear or ACES (not in colour-managed projects).
        shader_parameters_json: {parameter: value} for the shader (``shader`` = id or label
            when several), e.g. emissive intensity, height force, AO intensity.
        painting_symmetry: turn the paint tools' mirror symmetry on / off (for
            painter_paint_stroke / painter_paint_path; axis, offset, radial: painter_symmetry).
    Exposure, environment rotation, shadows, post effects: painter_viewport_settings. Shader
    per texture set: painter_shader. View transform (colour-managed projects):
    painter_color_management.
    """
    params: dict[str, Any] = {}
    try:
        _put(params, "environment", environment)
        _put(params, "color_lut", color_lut)
        _put(params, "tone_mapping", tone_mapping)
        _put(params, "shader_parameters", shader_parameters_json, True)
        _put(params, "shader", shader)
        _put(params, "painting_symmetry", painting_symmetry)
    except ValueError as exc:
        return _err(exc)
    if not params:
        return _call("display.get", {"shaders": True})
    return _call("display.set", params)


@mcp.tool()
def painter_project_file(action: str, path: str | None = None, texture_set: str | None = None,
                         mesh: str = "base", preserve_strokes: bool = True, import_cameras: bool = False,
                         metadata_json: str | dict | None = None, wait: bool = True,
                         auto_unwrap_json: str | bool | dict | None = None,
                         usd_json: str | dict | None = None, close_current: str = "refuse") -> str:
    """Project file operations.

    action:
      save_copy      write a backup .spp to ``path`` (the open project stays where it is);
                     do this before risky work.
      save_template  ``path`` .spt from ``texture_set``'s stack (a reusable starting point).
      export_mesh    ``path`` .obj / .fbx / .gltf / .glb / .usd / .dae / .ply; mesh: base,
                     triangulated, tessellated, tessellated_recompute_normals
                     (painter_export_mesh also wires textures into glTF / GLB).
      reload_mesh    replace the mesh with ``path`` keeping layers (and strokes when
                     preserve_strokes); auto_unwrap_json (true or options, as in
                     painter_create_project) unwraps it; usd_json for USD files; waits for it
                     unless wait=false.
      metadata       notes stored inside the .spp: metadata_json {key: value} to set; returns
                     all keys (survives save / reopen, e.g. the texturing brief).
      close          close the project. With unsaved changes it refuses unless
                     close_current="save" (save to its .spp first) or "discard" (lose them).
    """
    if action == "close":
        if close_current not in ("refuse", "save", "discard"):
            return _err(f"close_current is refuse, save or discard, not {close_current!r}")
        # a plugin from before the close guard ignores save / discard and closes at once,
        # losing unsaved changes; its project.info has no never_saved
        info, err = _call_raw("project.info", {})
        if info is None:
            return err
        if info.get("open") and "never_saved" not in info:
            return json.dumps({
                "error": "The Painter plugin is older than this server: its project.close closes "
                         "at once, without checking for unsaved changes, saving or waiting for a "
                         "bake. Nothing was closed. Update the plugin (copy painter_plugin into "
                         "Painter's python/plugins folder and reload it), or close the project in "
                         "Painter yourself.", "kind": "plugin_outdated"}, indent=2)
        return _call("project.close", {"save": close_current == "save",
                                       "discard": close_current == "discard"})
    if action == "metadata":
        try:
            md = _json_arg(metadata_json, "metadata_json")
        except ValueError as exc:
            return _err(exc)
        return _call("project.metadata", {"set": md} if md else {})
    if action == "export_mesh":
        return _call("export.mesh", {"path": path, "mesh": mesh}, timeout=600)
    params: dict[str, Any] = {"action": action}
    if path:
        params["path"] = path
    if action == "save_template" and texture_set:
        params["texture_set"] = texture_set
    if action == "reload_mesh":
        params["preserve_strokes"] = preserve_strokes
        params["import_cameras"] = import_cameras
        try:
            if auto_unwrap_json not in (None, "", False, "false"):
                params["auto_unwrap"] = True if auto_unwrap_json in (True, "true") else (
                    auto_unwrap_json if isinstance(auto_unwrap_json, dict) else _json_arg(auto_unwrap_json,
                                                                                         "auto_unwrap_json"))
            if usd_json:
                params["usd"] = usd_json if isinstance(usd_json, dict) else _json_arg(usd_json, "usd_json")
        except ValueError as exc:
            return _err(exc)
    first = _call("project.file", params, timeout=600)
    if action != "reload_mesh" or not wait or '"error"' in first:
        return first
    deadline = time.time() + 900
    while time.time() < deadline:
        time.sleep(2.0)
        try:
            state = _bridge.call("project.file", {"action": "reload_status"})
        except BridgeError as exc:
            return _err(exc)
        if not state.get("running"):
            return json.dumps(state, indent=2, default=str)
    return json.dumps({"error": "mesh reload still running after 15 min; poll project.file reload_status"})


@mcp.tool()
def painter_assets(action: str, uid: int | None = None, name: str | None = None, path: str | None = None,
                   file_path: str | None = None, usage: str = "TEXTURE", shelf: str | None = None,
                   allow_parameters_mismatch: bool = False) -> str:
    """Shelves and reusable assets.

    action:
      shelves            list shelves (path, writable) and the project's outdated resources.
      update_outdated    replace outdated project resources with their newer shelf versions.
      save_smart_material  group ``uid`` -> shelf smart material, or a .spsm file at ``path``.
                         The mesh's size is recorded with it, so painter_insert_smart_material
                         can warn about (and match_scale) a mesh of another size.
      save_smart_mask    the mask of layer ``uid`` -> shelf smart mask, or .spmsk at ``path``.
      import_to_shelf    ``file_path`` into a writable shelf (``shelf``, default the user
                         shelf) with ``usage`` (TEXTURE, ALPHA, ENVIRONMENT, ...): kept for
                         every project. (painter_import_resource imports into one project.)
    """
    if action == "shelves":
        return _call("resource.shelves", {})
    if action == "update_outdated":
        return _call("resource.update_outdated", {"allow_parameters_mismatch": allow_parameters_mismatch})
    if action in ("save_smart_material", "save_smart_mask"):
        if uid is None:
            return _err(ValueError("uid is required"))
        params: dict[str, Any] = {"uid": uid, "kind": "material" if action.endswith("material") else "mask"}
        _put(params, "name", name)
        _put(params, "path", path)
        return _call("resource.save_smart", params)
    if action == "import_to_shelf":
        params = {"file_path": file_path, "usage": usage}
        _put(params, "name", name)
        _put(params, "shelf", shelf)
        return _call("resource.import_shelf", params)
    return _err(ValueError("action: shelves, update_outdated, save_smart_material, save_smart_mask, "
                           "import_to_shelf"))


@mcp.tool()
def painter_texture_set_tools(action: str, texture_set: str | None = None,
                              tiles_json: str | dict | None = None, reset_tiles_json: str | list | None = None,
                              map: str | None = None, file_path: str | None = None,  # noqa: A002
                              resource: str | None = None, clear: bool = False,
                              name: str | None = None, description: str | None = None,
                              names_json: str | dict | None = None, export_dir: str | None = None,
                              size: int | None = None, file_format: str | None = None,
                              bit_depth: str | None = None) -> str:
    """Texture-set operations beyond painter_texture_sets / painter_set_resolution.

    action:
      active           get, or set (texture_set), the texture set shown and painted.
      mesh_maps        every mesh map per set (texture_set, or all): baked or not, enabled
                       for baking, linked sets, output size; "needs_bake" lists maps enabled
                       but not baked. export_dir writes the baked maps (or map) there at
                       size (default the bake size), file_format (png; exr, tiff...) and
                       bit_depth (8, 16, 16f, 32f). Default: Position, WorldSpaceNormal and
                       Height at the format's deepest depth (16 in png, 32f in exr or tiff),
                       since 8 bit is too coarse to rebuild positions or normals; the rest at
                       its lowest (8, or 16f in exr). Written depths are checked.
      mesh_map         use an external image as a baked map (map: AO, Curvature, Normal, ID,
                       Position, Thickness, WorldSpaceNormal, Height, Opacity, BentNormals) from
                       file_path or resource; clear=true unsets it. Generators then use it.
      uv_tiles         UDIM tiles of texture_set: number, name, description, resolution,
                       meshes; names_json {"1002": "Wing left"} renames tiles.
      tile_resolution  UDIM: per-tile size, tiles_json {"1001": 4096, "1002": 1024}, or
                       reset_tiles_json ["1002"].
      rename           texture_set gets name and / or description.
    A fill's "UV set to UV set" projection (painter_set_fill projection mode UVSetToUVSet,
    source_uv_set 1..7) reads another UV set of the mesh.
    """
    params: dict[str, Any] = {}
    _put(params, "texture_set", texture_set)
    try:
        if action == "active":
            return _call("textureset.active", params)
        if action == "tile_resolution":
            _put(params, "tiles", tiles_json, True)
            _put(params, "reset", reset_tiles_json, True)
            return _call("textureset.tile_resolution", params)
        if action == "mesh_map":
            params["map"] = map
            _put(params, "file_path", file_path)
            _put(params, "resource", resource)
            if clear:
                params["clear"] = True
            return _call("textureset.mesh_map", params)
        if action == "mesh_maps":
            _put(params, "export_dir", export_dir)
            _put(params, "size", size)
            _put(params, "format", file_format)
            _put(params, "bit_depth", bit_depth)
            if map:
                params["maps"] = [map]
            return _call("bake.maps", params, timeout=900 if export_dir else None)
        if action == "uv_tiles":
            _put(params, "names", names_json, True)
            return _call("textureset.uv_tiles", params)
        if action == "rename":
            _put(params, "name", name)
            _put(params, "description", description)
            return _call("textureset.rename", params)
    except ValueError as exc:
        return _err(exc)
    return _err(ValueError("action: active, mesh_maps, mesh_map, uv_tiles, tile_resolution, rename"))


@mcp.tool()
def painter_bake_sets(texture_sets_json: str | list[str] = "*", maps_json: str | list[str] | None = None,
                      size: int | None = None, link_from: str | None = None,
                      link_maps_json: str | list[str] | None = None, unlink: bool = False,
                      bake: bool = True, keep_settings: bool = False, wait: bool = True,
                      max_wait_seconds: int = 3600) -> str:
    """Bake mesh maps on SEVERAL texture sets one after the other (default every set), or
    only some maps, at a size. Run painter_bake_preflight first.

    maps_json: bake only these, e.g. ["AO"], ["Curvature", "Thickness"] or "all" (AO,
        Curvature, Normal, WorldSpaceNormal, ID, Position, Thickness, Height, Opacity,
        BentNormals). Default: each set's enabled maps.
    size: output size for this bake, e.g. 4096.
    maps and size apply to this bake only: each set's enabled maps and size are put back
    when its bake ends, unless keep_settings=true.
    link_from: first link every listed set's baking settings to this set's (high poly, cage,
        distances, size); link_maps_json e.g. ["AO", "Curvature"] links those bakers'
        settings too. unlink=true removes the links (with link_maps_json, those bakers' too).
        bake=false: only link / unlink.
    Painter switches to its Baking mode to bake; it is put back in the mode it was in
    ("ui_mode") when the queue ends.
    Returns each set's status, time and whether its settings were put back. Cancel with
    painter_baking_status(cancel=true): the running set finishes, the rest are skipped. painter_texture_set_tools(action="mesh_maps") lists
    what is baked."""
    try:
        sets = _names(texture_sets_json, "texture_sets_json")
        maps = _names(maps_json, "maps_json") if maps_json not in (None, "") else None
        link_maps = _json_arg(link_maps_json, "link_maps_json")
    except ValueError as exc:
        return _err(exc)
    linked = None
    if unlink:
        linked, err = _call_raw("baking.link", {"unlink": True, "maps": link_maps or []})
        if linked is None:
            return err
    elif link_from:
        linked, err = _call_raw("baking.link", {"texture_sets": sets, "reference": link_from,
                                                "maps": link_maps or []})
        if linked is None:
            return err
    if not bake:
        return json.dumps({"linked": linked} if linked is not None else
                          {"error": "bake=false needs link_from or unlink"}, indent=2, default=str)
    params: dict[str, Any] = {"texture_sets": sets}
    if maps:
        params["maps"] = maps
    if size:
        params["size"] = size
    if keep_settings:
        params["keep_settings"] = True
    first, err = _call_raw("bake.run", params)
    if first is None:
        return err
    if not wait:
        return json.dumps({"linked": linked, **first} if linked is not None else first, indent=2, default=str)
    deadline = time.time() + max_wait_seconds
    state = first
    while time.time() < deadline and state.get("running"):
        time.sleep(3.0)
        try:
            state = _bridge.call("bake.run", {})
        except BridgeError as exc:
            return _err(exc)
    out = {"finished": not state.get("running"), **state}
    if linked is not None:
        out["linked"] = linked
    if state.get("running"):
        out["note"] = "still baking; poll painter_baking_status"
    return json.dumps(out, indent=2, default=str)


@mcp.tool()
def painter_wait_idle(quiet_seconds: float = 1.0, max_wait_seconds: float = 120.0) -> str:
    """Wait until Painter has FINISHED computing (not busy, no texture recompute for
    quiet_seconds). Use before a read-back, export or screenshot after big edits so nothing
    half-computed is captured."""
    t0 = time.time()
    state: dict[str, Any] = {}
    while time.time() - t0 < max_wait_seconds:
        try:
            state = _bridge.call("project.idle", {})
        except BridgeError as exc:
            return _err(exc)
        since = state.get("since_texture_update")
        if not state.get("busy") and (since is None or since >= quiet_seconds):
            return json.dumps({"idle": True, "waited": round(time.time() - t0, 1), **state}, indent=2)
        time.sleep(0.25)
    return json.dumps({"idle": False, "waited": round(time.time() - t0, 1), **state}, indent=2)


@mcp.tool()
def painter_validate(rules_json: str | dict | None = None) -> str:
    """Check the project against hand-off rules (all optional): {"name_pattern": "^[A-Z]",
    "forbidden_names": [regex...] (default Painter's "Fill layer 3"-style names),
    "max_resolution": 4096, "min_resolution": 1024, "max_texture_mb": 512,
    "required_channels": ["BaseColor", "Roughness", "Normal"], "max_layers": 60,
    "max_depth": 3}. Returns ok, every problem with its layer path, and the memory each
    texture set's working textures cost. painter_audit covers hygiene (hidden / empty /
    unused); this covers your team's rules."""
    try:
        rules = _json_arg(rules_json, "rules_json") or {}
    except ValueError as exc:
        return _err(exc)
    if not isinstance(rules, dict):
        return _err(ValueError("rules_json must be an object"))
    return _call("project.validate", rules, timeout=120)


# ---------------------------------------------------------------------------
# wear: edge wear, dirt, dust, rust ... as editable, controllable layers
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_add_wear(kind: str, parts: str | list[str] | None = None,
                     exclude_parts: str | list[str] | None = None, texture_sets: str | list[str] = "*",
                     amount: float | None = None, sharpness: float | None = None,
                     breakup: float | None = None, scale: float | None = None,
                     width: float | None = None, seed: int | None = None,
                     facing: str | list[float] | None = None, height_json: str | dict[str, Any] | None = None,
                     material: str | None = None, color: str | None = None,
                     roughness: float | None = None, metallic: float | None = None,
                     opacity: float | None = None, name: str | None = None, group: str | None = "Wear",
                     smart_mask: str | None = None, options_json: str | dict[str, Any] | None = None) -> str:
    """ADD WEAR as an editable layer (one per texture set, one undo step) whose mask is
    Painter's own generators, so every control stays a slider. Re-sending a name replaces the
    wear layer of that name in the same group (only a fill layer with a mask; a group or other
    layer sharing the name is kept and reported); "replaced" lists what was removed.

    kind: edge_wear (chipped paint, bare metal), edge_scuff (edges polished, roughness only),
      edge_primer (chipped to primer), dirt (crevices), grime (dark cavities), dust (up-facing),
      rust (spreads + drips), water_stains (streaks), sun_fade (bleached on top), custom, list.
    Where: parts / exclude_parts (mesh names, substring or /regex/); facing (up, down,
      front, back, left, right, [x,y,z]); height_json {"from": "bottom"|"top", "amount",
      "sharpness"}; smart_mask (a shelf smart mask, e.g. "Edges Scratched"), multiplied in.
    Knobs: amount 0..1 coverage, sharpness 0..1, breakup 0..1 (chipped / patchy), scale 1..16
      (breakup size), width 0..16 (edge presets), seed. A knob a preset has no slider for
      is refused, a slider Painter lacks is reported under "unresolved".
    Look: material ("pbr:copper" or a shelf material), color, roughness, metallic, opacity.
    options_json: {"drips": 0.5}, {"curvature": 0.8, "cavity_mask": 0.2}, {"parameters":
      {exact generator params}}, {"fill": {painter_set_fill spec}}, {"extra_mask": [effects]},
      {"facing_amount": 0.6}, {"replace": false}.
    Returns per texture set the layer uid, each knob with the Painter slider it set, and the
    generator's parameters for fine tuning with painter_set_parameters.
    """
    from . import wear

    try:
        if kind.strip().lower() == "list":
            return json.dumps({"presets": wear.describe_presets(),
                               "knobs": list(wear.KNOBS)}, indent=2)
        o: dict[str, Any] = dict(_json_arg(options_json, "options_json") or {}) if options_json else {}
        for key, value in (("parts", parts), ("exclude_parts", exclude_parts), ("amount", amount),
                           ("sharpness", sharpness), ("breakup", breakup), ("scale", scale),
                           ("width", width), ("seed", seed), ("facing", facing), ("material", material),
                           ("color", color), ("roughness", roughness), ("metallic", metallic),
                           ("opacity", opacity), ("name", name), ("smart_mask", smart_mask)):
            if value is not None:
                o[key] = value
        if isinstance(o.get("parts"), str) and o["parts"].lstrip().startswith("["):
            o["parts"] = _json_arg(o["parts"], "parts")
        if isinstance(o.get("exclude_parts"), str) and o["exclude_parts"].lstrip().startswith("["):
            o["exclude_parts"] = _json_arg(o["exclude_parts"], "exclude_parts")
        if isinstance(o.get("facing"), str) and o["facing"].lstrip().startswith("["):
            o["facing"] = _json_arg(o["facing"], "facing")
        if height_json is not None:
            o["height"] = height_json if isinstance(height_json, dict) or height_json in ("bottom", "top") \
                else _json_arg(height_json, "height_json")
        o["texture_sets"] = _names(texture_sets, "texture_sets")
        o["group"] = group
        if o.get("height"):
            scene, err = _call_raw("surface.scene", {}, timeout=60)
            if scene is None:
                return err
            o["scene"] = scene  # the height cut is placed in the scene's position-map units
        plan = wear.plan(kind, o)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)
    return _call("wear.add", plan)
