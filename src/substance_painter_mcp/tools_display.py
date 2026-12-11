"""Shader instances per texture set, colour management, Display Settings, symmetry and the
selection: MCP Pro's "Color, Shader & Display" and "Symmetry & Selection" areas, one tool per
intent.

Registered on the same server as server.py (imported at its end).
"""
from __future__ import annotations

import json
from typing import Any

from .server import _call, _json_arg, mcp


def _err(exc: Exception) -> str:
    return json.dumps({"error": str(exc)})


def _put(params: dict[str, Any], key: str, value: Any, json_arg: bool = False) -> None:
    if value is None:
        return
    params[key] = _json_arg(value, key) if json_arg else value


@mcp.tool()
def painter_shader(action: str = "list", texture_set: str | list[str] | None = None,
                   shader: str | None = None, instance: str | int | None = None, name: str | None = None,
                   values_json: str | dict[str, Any] | None = None, reset: bool | list[str] | None = None,
                   path: str | None = None, include_parameters: bool = False) -> str:
    """Viewport shaders per texture set (Painter's shader instances).

    action:
      list        instances, which texture sets use each, and the shaders on the shelf
                  (include_parameters: every parameter with label, range and default).
      switch      use ``shader`` (shelf name such as "pbr-metal-rough-with-alpha-blending",
                  "pbr-coated", "open-pbr", or a URL) for ``texture_set`` (name, list or "*").
                  A texture set that shares its instance with others gets its own instance
                  (``name``), so the others keep their shader. Or pass ``instance`` to switch
                  every texture set of that instance.
      parameters  the parameters of ``texture_set``'s (or ``instance``'s) shader: values_json
                  {identifier or label: value} to set, reset true / [names] for defaults.
      save / load every instance, its parameters and the assignments to / from ``path``
                  (.json, the format of Painter's Export / Import shaders parameters).
    """
    params: dict[str, Any] = {}
    a = (action or "list").strip().lower()
    try:
        if a == "list":
            if include_parameters:
                params["parameters"] = True
            return _call("shader.list", params)
        if a == "switch":
            if not shader:
                return _err(ValueError("switch needs shader (a shelf name or URL; action list shows them)"))
            params["shader"] = shader
            _put(params, "texture_set", texture_set)
            _put(params, "instance", instance)
            _put(params, "name", name)
            return _call("shader.switch", params)
        if a in ("parameters", "params", "set", "reset"):
            _put(params, "texture_set", texture_set)
            _put(params, "instance", instance)
            _put(params, "values", values_json, True)
            _put(params, "reset", reset)
            return _call("shader.parameters", params)
        if a in ("save", "load"):
            if not path:
                return _err(ValueError(f"{a} needs path (.json)"))
            return _call("shader.file", {"action": a, "path": path})
    except ValueError as exc:
        return _err(exc)
    return _err(ValueError("action: list, switch, parameters, save or load"))


@mcp.tool()
def painter_color_management(profile: str | None = None, viewport: str = "both", picking: str | None = None,
                             convert_json: str | list[Any] | None = None, source: str = "sRGB",
                             target: str = "working") -> str:
    """Colour management. With no arguments: colour-managed or legacy, the working space, each
    viewport's view transform and its options, the colour-picking space, and the colour
    spaces of the project's configuration (legacy projects: tone mapping and LUT).

    Args:
        profile: what the viewport shows. Colour-managed projects: a view transform such as
            "ACES" (Default - ACES sRGB), "sRGB", "Display P3", "Rec709", "Raw" (or
            "linear": no view transform), "False Color", or an exact option. Legacy projects:
            tone mapping "ACES" or "Linear".
        viewport: "3d", "2d" or "both" (default).
        picking: the colour picker's colour space (colour-managed projects).
        convert_json: colours to convert: '#rrggbb', [r, g, b] or a list of them, from
            ``source`` to ``target`` (sRGB, working, raw, or a configuration colour space
            such as "ACES - ACEScg"). E.g. an ACEScg value to the sRGB hex a fill takes.
    """
    try:
        if convert_json is not None:
            colors = _json_arg(convert_json, "convert_json") if isinstance(convert_json, str) and \
                convert_json.strip()[:1] in "[{" else convert_json
            return _call("color.convert", {"colors": colors, "source": source, "target": target})
        if profile is None and picking is None:
            return _call("color.get")
        params: dict[str, Any] = {}
        _put(params, "profile", profile)
        _put(params, "picking", picking)
        if profile is not None:
            params["viewport"] = viewport
        return _call("color.set", params)
    except ValueError as exc:
        return _err(exc)


@mcp.tool()
def painter_viewport_settings(settings_json: str | dict[str, Any] | None = None, renderer: str | None = None,
                              iray_settings_json: str | dict[str, Any] | None = None,
                              include_iray: bool = False) -> str:
    """Painter's Display Settings window by label, for what has no API: environment exposure,
    rotation, blur, opacity and alignment, shadows, view mode, camera field of view, post
    effects (activate, then each effect's switch and sliders: bloom, vignette, tone mapping
    mode such as AgX or ACES, colour correction, sharpen, film grain, ...), render settings
    (anisotropic filtering, TAA accumulations, SSS samples), wireframe and grid. With no
    arguments: every control with its value (and options for menus).

    Args:
        settings_json: {label: value}, e.g. {"Environment Exposure (EV)": 1.5,
            "Environment Rotation": 90, "Shadows": true, "Activate Post Effects": true,
            "Vignette": true, "Vignette / Amount": 0.6, "Tone mapping / Mode": "AgX"}.
            Labels as listed; "Group / Label" when a label repeats; a unique part of a label
            works ("exposure"). Effect switches are set first; every value is read back.
        renderer: "iray" (path traced) or "realtime".
        iray_settings_json: {label: value} for the Renderer Settings window (Min / Max
            Samples, Max Time, ...).
        include_iray: with no other argument, also list the Renderer Settings.
    """
    params: dict[str, Any] = {}
    try:
        _put(params, "settings", settings_json, True)
        _put(params, "renderer", renderer)
        _put(params, "iray_settings", iray_settings_json, True)
        if not params and include_iray:
            params["iray"] = True
    except ValueError as exc:
        return _err(exc)
    return _call("viewport.settings", params)


@mcp.tool()
def painter_symmetry(enabled: bool | None = None, mode: str | None = None, axis: str | None = None,
                     offset: float | str | dict[str, float] | None = None, count: int | None = None,
                     angle_span: float | None = None, flip_u: bool | None = None, flip_v: bool | None = None,
                     display_json: str | dict[str, Any] | None = None, layer_uid: int | None = None) -> str:
    """Symmetry for painting (painter_paint_stroke / painter_paint_path) or for a fill layer's
    projection. With no settings: the current state.

    Args:
        enabled: turn symmetry on / off.
        mode: "mirror" or "radial".
        axis: "X", "Y" or "Z" (the mirror axis, or the radial axis).
        offset: where the mirror plane sits along the axis (a number), or {"X": .., "Y": ..,
            "Z": ..}.
        count, angle_span: radial copies and the angle they spread over (degrees).
        flip_u, flip_v: flip the mirrored copy's UVs (paint) / the fill's UVs (fill).
        display_json: paint only, e.g. {"Show plane": true, "Show axis": true}.
        layer_uid: a paint layer: select it and the Paint tool first (Painter shows paint
            symmetry only then). A fill layer / fill effect: set that fill's projection
            symmetry (needs a 3D projection, e.g. triplanar).
    """
    params: dict[str, Any] = {}
    try:
        _put(params, "enabled", enabled)
        _put(params, "mode", mode)
        _put(params, "axis", axis)
        if isinstance(offset, str):
            offset = _json_arg(offset, "offset") if offset.strip()[:1] in "[{" else float(offset)
        _put(params, "offset", offset)
        _put(params, "count", count)
        _put(params, "angle_span", angle_span)
        _put(params, "flip_u", flip_u)
        _put(params, "flip_v", flip_v)
        _put(params, "display", display_json, True)
    except ValueError as exc:
        return _err(exc)
    if layer_uid is not None:
        params["layer_uid"] = layer_uid
    if set(params) <= {"layer_uid"}:
        return _call("symmetry.get", params)
    return _call("symmetry.set", params)


@mcp.tool()
def painter_selection(uids_json: str | int | list[int] | None = None, part: str | None = None,
                      texture_set: str | None = None, tool: str | None = None) -> str:
    """What the person has selected in Painter, or select something. With no arguments: the
    active texture set, the selected layers / effects (uid, name, type, whether its content,
    mask, geometry mask or properties are selected, the groups it is in), the active painting
    tool and whether painting symmetry is on. Use it for "this layer" or "the selected one".

    Args:
        uids_json: layers / effects to select (uid or list, one texture set; switches to it).
        part: content, mask, geometry_mask or properties (layers).
        texture_set: make this texture set active.
        tool: paint, eraser, projection, polygon_fill, smudge, clone, path, ...
    """
    params: dict[str, Any] = {}
    try:
        if uids_json is not None:
            params["uids"] = _json_arg(uids_json, "uids_json") if isinstance(uids_json, str) else uids_json
        _put(params, "part", part)
        _put(params, "texture_set", texture_set)
        _put(params, "tool", tool)
    except ValueError as exc:
        return _err(exc)
    if not params:
        return _call("selection.get")
    return _call("selection.set", params)
