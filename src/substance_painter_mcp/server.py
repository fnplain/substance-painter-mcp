"""MCP server exposing Substance 3D Painter as conversational tools.

Tools are thin wrappers over bridge ops. They exist to give the model good
names, argument documentation and error messages; anything not wrapped is still
reachable through :func:`painter_call`.
"""

from __future__ import annotations

import json
import time
from typing import Any

try:                                    # mcp 1.x
    from mcp.server.fastmcp import FastMCP, Image
except ModuleNotFoundError:             # mcp 2.x renamed FastMCP to MCPServer
    from mcp.server.mcpserver import Image
    from mcp.server.mcpserver import MCPServer as FastMCP

from . import safety
from .bridge import BridgeError, PainterBridge

mcp = FastMCP(
    "substance-painter",
    instructions=(
        "Drives a running Substance 3D Painter: the plugin runs inside it, so Painter must be open. "
        "Look before changing: painter_project_info / painter_layer_tree / painter_find_layers. "
        "Build with painter_insert_layer + painter_set_fill + painter_add_effect, wear with "
        "painter_add_wear, region masks and decals with painter_surface_build / "
        "painter_surface_paint. Materials for a described surface: asset_search (look at "
        "its contact sheet), then asset_apply; Adobe's store inside Painter: painter_store_search, "
        "painter_store_item, and painter_store_download only after the person agrees to that item. Every tool call is one undo step (painter_undo). Check the "
        "result with painter_screenshot or painter_surface_readback before saying it is done. "
        "Anything without a tool: painter_list_ops then painter_call."
    ),
)
# Every new connection first applies this server's safety settings in the plugin
# (bridge.restrict); an older plugin that cannot is checked here instead (safety.py).
_bridge = PainterBridge(restrictions=safety.restrict_params(), precheck=safety.precheck)


def _project_dir() -> str | None:
    """The open project's folder (for the "<project>" folder in the safety settings)."""
    import os

    info = _bridge.call("project.info", {}, timeout=10)
    path = (info or {}).get("file_path")
    return os.path.dirname(os.path.abspath(path)) if path else None


safety.P.project_dir_lookup = _project_dir  # for the "<project>" folder, asked only when set


def _layer_changes(op: str, params: dict[str, Any], result: Any) -> list[tuple[str, dict, Any]]:
    """(op, params, result) of the deletes and edits in a call (the calls of a batch included)."""
    if op == "bridge.batch" and isinstance(result, dict) and isinstance(result.get("results"), list):
        if result.get("dry_run"):          # undone again: nothing was kept
            return []
        calls = params.get("calls") if isinstance(params.get("calls"), list) else []
        out = []
        for call, res in zip(calls, result["results"]):
            if isinstance(call, dict):
                sub = call.get("params") if isinstance(call.get("params"), dict) else {}
                out += _layer_changes(str(call.get("op")), sub, res)
        return out
    if op in ("layers.delete", "layers.edit") and isinstance(result, dict):
        return [(op, params if isinstance(params, dict) else {}, result)]
    return []


def _track_layers(op: str, params: dict[str, Any], result: Any) -> None:
    """Keep the surface engine's layer per name current when a layer it made is deleted or
    moved (a move re-creates the layer under a new uid) by any other tool. A copy also comes
    back with a new uid, but the original stays: the layer per name keeps the original.

    The paint document kept in the project is left as it is: a delete can be undone
    (painter_undo, a workflow trial) and the server may not know the layer at all after a
    restart. Deleted layers are handled when read: the read-back's compare leaves them out,
    painter_surface_document lists them as "not_in_painter", remove_json drops them."""
    import sys

    service = sys.modules.get(__name__.rsplit(".", 1)[0] + ".surface.service")
    if service is None:            # the engine was never used: nothing to keep current
        return
    try:
        deleted, moved = [], {}
        for name, call_params, res in _layer_changes(op, params, result):
            if name == "layers.delete":
                for d in res.get("deleted") or []:
                    if isinstance(d, dict):
                        deleted += [d.get("uid"), *(d.get("layers_inside") or [])]
            elif call_params.get("move") and not call_params.get("copy"):
                moved.update({e["uid"]: e["new_uid"] for e in res.get("edited") or []
                              if isinstance(e, dict) and e.get("new_uid") is not None and e.get("uid") is not None})
        if deleted or moved:
            service.SESSION.layer_changes([u for u in deleted if u is not None], moved)
    except Exception:  # noqa: BLE001 - bookkeeping must never fail the call it follows
        pass


def _call(op: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> str:
    """Run an op and render the result as JSON text for the model."""
    try:
        result = _bridge.call(op, params or {}, timeout=timeout)
        _track_layers(op, params or {}, result)
    except BridgeError as exc:
        payload: dict[str, Any] = {"error": str(exc), "kind": exc.kind}
        if exc.traceback_text:
            payload["traceback"] = exc.traceback_text
        return json.dumps(payload, indent=2)
    return json.dumps(result, indent=2, default=str)


# ---------------------------------------------------------------------------
# status & discovery
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_status() -> str:
    """Check whether Substance Painter is reachable and report versions.

    Call this first if anything else fails — it distinguishes "Painter isn't
    running" from "the operation was invalid". Also reports the safety settings (exec mode,
    allowed folders) and whether the Painter plugin enforces them, and recent_warnings:
    Painter's own warnings and errors since the project began opening (read from Painter's
    log file; each message once with its count, the newest 20).
    """
    text = _call("app.info", timeout=10)
    try:
        out = json.loads(text)
    except ValueError:
        return text
    if isinstance(out, dict):
        out["safety"] = safety.describe(_bridge)
    return json.dumps(out, indent=2, default=str)


@mcp.tool()
def painter_list_ops() -> str:
    """List every operation the bridge supports, for use with painter_call."""
    return _call("bridge.ping", timeout=10)


@mcp.tool()
def painter_call(op: str, params_json: str = "{}") -> str:
    """Invoke any bridge operation directly.

    Escape hatch for operations without a dedicated tool. Use painter_list_ops
    to discover names. The safety settings apply here too: "python.exec" follows the exec
    mode, and file paths in params are checked (painter_status shows the settings).

    Args:
        op: Operation name, e.g. "layers.tree".
        params_json: JSON object of parameters.
    """
    try:
        params = json.loads(params_json) if params_json.strip() else {}
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"params_json is not valid JSON: {exc}"})
    if not isinstance(params, dict):
        return json.dumps({"error": "params_json must be a JSON object"})
    if op == "bridge.reload":
        return json.dumps({"error": _RELOAD_REFUSED})
    return _call(op, params)


_RELOAD_REFUSED = ("bridge.reload is not available through the MCP tools: it would restart the "
                   "plugin under requests that are still running. Run scripts/reload_plugin.py, "
                   "or turn the plugin off and on again in Painter's Python menu.")


# ---------------------------------------------------------------------------
# project
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_project_info() -> str:
    """Report the open project: its .spp, mesh, texture sets and resolutions.

    file_path is null (never_saved: true) until the project is saved; a project made from a
    template then reports the template separately and has no name yet. recent_warnings:
    Painter's own warnings and errors since the project began opening, e.g. a mesh polygon
    it could not triangulate (see painter_status).
    """
    return _call("project.info")


@mcp.tool()
def painter_create_project(
    mesh_file_path: str,
    template_file_path: str | None = None,
    default_texture_resolution: int | None = None,
    normal_map_format: str | None = None,
    import_cameras: bool | None = None,
    project_workflow: str | None = None,
    tangent_space_mode: str | None = None,
    mesh_unit_scale: float | None = None,
    auto_unwrap_json: str | bool | dict | None = None,
    usd_json: str | dict | None = None,
    gltf_json: str | dict | None = None,
    mesh_map_file_paths_json: str | list | None = None,
    export_path: str | None = None,
    default_save_path: str | None = None,
    close_current: str = "refuse",
) -> str:
    """Create a project from a mesh, with Painter's project settings.

    The new project has no file until painter_save_project(file_path=...) saves it.

    Args:
        mesh_file_path: Absolute path to the low-poly mesh (fbx, obj, dae, ply, abc, gltf, glb,
            usd, usda, usdc, usdz).
        template_file_path: Optional .spt template (these settings override it).
        default_texture_resolution: Texture set size, a power of two from 128 to 8192.
        normal_map_format: "OpenGL" or "DirectX".
        tangent_space_mode: "PerVertex" or "PerFragment" (per pixel).
        import_cameras: Import cameras from the mesh file.
        project_workflow: "UVTile" for a UDIM mesh (one texture set per material holding its
            UV tiles), "Default" otherwise, "TextureSetPerUVTile" (legacy). Only at creation.
        mesh_unit_scale: Scale for meshes without units (.obj not in centimetres); 0 = the
            file's own.
        auto_unwrap_json: true, or options: {"recompute_seams", "recompute_uv_islands",
            "recompute_packing", "margin_size" (0-20), "island_orientation" (RotateFreely,
            AlignWith3DMesh, KeepOriginal), "avoid_elongated_uv_islands", "create_fewer_seams",
            "uv_tiles": {"count": n} or {"texel_density": d, "reference_resolution": r}
            (UDIM projects)}. Unwraps the mesh on import.
        usd_json: USD import options {"scope_name": "/root/geo", "variants": [{"primPath",
            "setName", "selectionName"}], "subdivision_level", "frame"}.
        gltf_json: glTF import options {"invert_normal_maps": true}.
        mesh_map_file_paths_json: Baked mesh map images to import with the mesh.
        export_path: Default texture export folder of the project.
        default_save_path: Default folder for saving the project.
        close_current: A project already open: "refuse" (default, an error), "save" (save it
            to its own .spp and close it) or "discard" (close it, losing unsaved changes).
    """
    params: dict[str, Any] = {"mesh_file_path": mesh_file_path}
    if close_current and close_current != "refuse":  # left out: older plugins do not know it
        params["close_current"] = close_current
    try:
        for key, value in (("auto_unwrap", auto_unwrap_json), ("usd", usd_json), ("gltf", gltf_json),
                           ("mesh_map_file_paths", mesh_map_file_paths_json)):
            if value is None or value == "":
                continue
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                value = value.strip().lower() == "true"
            params[key] = value if isinstance(value, (bool, dict, list)) else _json_arg(value, key)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    for key, value in (("template_file_path", template_file_path),
                       ("default_texture_resolution", default_texture_resolution),
                       ("normal_map_format", normal_map_format), ("import_cameras", import_cameras),
                       ("project_workflow", project_workflow), ("tangent_space_mode", tangent_space_mode),
                       ("mesh_unit_scale", mesh_unit_scale), ("export_path", export_path),
                       ("default_save_path", default_save_path)):
        if value is not None and value != "":
            params[key] = value
    created = _call("project.create", params)
    if '"error"' in created:
        return created
    try:
        applied = {k: v for k, v in json.loads(created).items()
                   if k in ("settings", "notes", "closed_previous")}
    except ValueError:
        applied = {}
    ready = _wait_until_project_ready()
    if not applied:
        return ready
    try:
        return json.dumps({**json.loads(ready), **applied}, indent=2, default=str)
    except ValueError:
        return ready


@mcp.tool()
def painter_open_project(file_path: str, close_current: str = "refuse") -> str:
    """Open an existing .spp project.

    Args:
        file_path: The .spp to open.
        close_current: A project already open: "refuse" (default, an error), "save" (save it
            to its own .spp and close it) or "discard" (close it, losing unsaved changes).
    """
    params: dict[str, Any] = {"file_path": file_path}
    if close_current and close_current != "refuse":  # left out: older plugins do not know it
        params["close_current"] = close_current
    opened = _call("project.open", params)
    if '"error"' in opened:
        return opened
    ready = _wait_until_project_ready()
    try:
        closed = json.loads(opened).get("closed_previous")
        if closed:
            return json.dumps({**json.loads(ready), "closed_previous": closed}, indent=2, default=str)
    except (ValueError, AttributeError, TypeError):
        pass
    return ready


def _wait_until_project_ready(max_wait_seconds: int = 600) -> str:
    """Poll until Painter has finished loading the project.

    Creating or opening a project returns before it is usable — texture sets in
    particular do not exist until Painter enters the edition state. Returning
    early makes the very next call fail with "Project has no texture sets", so
    the wait happens here rather than being every caller's problem.
    """
    deadline = time.time() + max_wait_seconds
    status: dict[str, Any] = {}
    while time.time() < deadline:
        try:
            status = _bridge.call("project.status", {})
        except BridgeError as exc:
            return json.dumps({"error": str(exc), "kind": exc.kind})
        if status.get("ready"):
            return _call("project.info")
        time.sleep(1.0)

    return json.dumps(
        {
            "warning": "Project did not finish loading in time.",
            "waited_seconds": max_wait_seconds,
            "last_status": status,
        },
        indent=2,
        default=str,
    )


@mcp.tool()
def painter_save_project(file_path: str | None = None) -> str:
    """Save the project to its .spp, or to file_path (a .spp) to save it as a new file.

    A project never saved (just created, or made from a template) needs file_path.
    """
    return _call("project.save", {"file_path": file_path} if file_path else {})


# ---------------------------------------------------------------------------
# resources
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_search_resources(query: str = "", usage: str | None = None, limit: int = 50) -> str:
    """Search Painter's shelves for materials, generators, masks and presets.

    Args:
        query: Free text, e.g. "rust".
        usage: Filter by usage — one of smart_material, smart_mask, generator,
            filter, procedural, alpha, texture, export, base_material, shader,
            environment, brush, tool, particle, color_lut, font.
        limit: Maximum number of results to return.
    """
    params: dict[str, Any] = {"query": query, "limit": limit}
    if usage:
        params["usage"] = usage
    return _call("resource.search", params)


# ---------------------------------------------------------------------------
# baking
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_get_baking_parameters(
    texture_set: str | None = None, baker: str | None = None
) -> str:
    """Inspect baking settings, including the high-poly mesh path and cage options.

    The high-poly path and cage/max-distance settings live in the returned
    "common" list as string keys — read them here before setting them, since
    the exact key names come from Painter, not from this server.

    Args:
        texture_set: Texture set name; defaults to the first one.
        baker: Optionally include one baker's own settings, e.g. "AO",
            "Curvature", "Normal", "Thickness", "Position", "WorldSpaceNormal".
    """
    params: dict[str, Any] = {}
    if texture_set:
        params["texture_set"] = texture_set
    if baker:
        params["baker"] = baker
    return _call("baking.get_parameters", params)


@mcp.tool()
def painter_set_baking_parameters(
    common_json: str = "{}",
    baker_json: str = "{}",
    enabled_bakers: list[str] | None = None,
    curvature_method: str | None = None,
    texture_set: str | None = None,
) -> str:
    """Set baking settings by key.

    Args:
        common_json: JSON object of common parameters, e.g.
            {"HipolyMesh": "C:/path/high.fbx", "MaxFrontalDistance": 0.01}.
            Use painter_get_baking_parameters for the real key names.
        baker_json: JSON object keyed by baker name, e.g.
            {"AO": {"SecondaryRays": 128}}.
        enabled_bakers: Which mesh maps to bake.
        curvature_method: e.g. "FromMesh" or "PerPixel".
        texture_set: Texture set name; defaults to the first one.
    """
    try:
        common = json.loads(common_json or "{}")
        baker = json.loads(baker_json or "{}")
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"Invalid JSON: {exc}"})

    params: dict[str, Any] = {"common": common, "baker": baker}
    if enabled_bakers:
        params["enabled_bakers"] = enabled_bakers
    if curvature_method:
        params["curvature_method"] = curvature_method
    if texture_set:
        params["texture_set"] = texture_set
    return _call("baking.set_parameters", params)


@mcp.tool()
def painter_bake(
    texture_set: str | None = None, wait: bool = True, max_wait_seconds: int = 1800
) -> str:
    """Bake mesh maps.

    Baking is asynchronous in Painter's API. With ``wait`` this polls until the
    bake finishes and returns the final status; otherwise it returns as soon as
    the bake has started and you can poll painter_baking_status yourself. Painter is put
    back in the mode it was in before the bake (it switches to its Baking mode to bake).

    Args:
        texture_set: Texture set name; defaults to the first one.
        wait: Block until the bake completes.
        max_wait_seconds: Give up waiting after this long (the bake keeps running).
    """
    params: dict[str, Any] = {}
    if texture_set:
        params["texture_set"] = texture_set

    started = _call("baking.bake", params)
    if not wait:
        return started
    if '"error"' in started:
        return started

    deadline = time.time() + max_wait_seconds
    while time.time() < deadline:
        time.sleep(2.0)
        try:
            state = _bridge.call("baking.status", {})
        except BridgeError as exc:
            return json.dumps({"error": str(exc), "kind": exc.kind})
        if not state.get("running"):
            return json.dumps({"finished": True, **state}, indent=2, default=str)

    return json.dumps(
        {
            "finished": False,
            "timed_out_after_seconds": max_wait_seconds,
            "note": "The bake is still running in Painter; poll painter_baking_status.",
        },
        indent=2,
    )


@mcp.tool()
def painter_baking_status(cancel: bool = False, stop_running: bool = False) -> str:
    """Progress of the current or most recent bake (painter_bake) and bake queue
    (painter_bake_sets): running, progress, sets done with their status and time, sets
    pending.

    cancel=true on a queue skips the sets not started; the set Painter is baking finishes and
    the settings the queue changed are put back. stop_running=true also stops that set (and
    a single painter_bake is always stopped): the stop is sent once Painter has really
    started the bake, because a stop sent at once wedged Painter 12.2's bake for good.
    """
    out: dict[str, Any] = {}
    stop_single = cancel
    try:
        params = {"cancel": True, "stop_running": stop_running} if cancel else {}
        out["queue"] = _bridge.call("bake.run", params, timeout=15)
        stop_single = cancel and not out["queue"].get("cancelled")
    except BridgeError as exc:  # e.g. a bridge without the queue: still report the single bake
        out["queue"] = {"error": str(exc), "kind": exc.kind}
    try:
        op = "baking.cancel" if stop_single else "baking.status"
        out["bake"] = _bridge.call(op, {}, timeout=15)
    except BridgeError as exc:
        out["bake"] = {"error": str(exc), "kind": exc.kind}
    return json.dumps(out, indent=2, default=str)


# ---------------------------------------------------------------------------
# layer stack
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_layer_tree(texture_set: str | None = None, deep: bool = True) -> str:
    """Show the layer stack, including groups, effects and masks.

    Every node has a "uid" — pass it to the layer and source tools to target
    that specific layer. A layer's "mask" gives its background and may_hold_paint: a guess
    (the API cannot read mask pixels) that strokes no effect explains are in it;
    painter_inspect_layer(probe_mask=true) checks.
    """
    params: dict[str, Any] = {"deep": deep}
    if texture_set:
        params["texture_set"] = texture_set
    return _call("layers.tree", params)


@mcp.tool()
def painter_insert_smart_material(
    material_name: str | None = None,
    material_url: str | None = None,
    at: str = "top",
    uid: int | None = None,
    stack: str = "Substack",
    name: str | None = None,
    source_size: float | None = None,
    match_scale: bool = False,
) -> str:
    """Insert a smart material from the shelf into the layer stack.

    "warnings" names the parts tied to the mesh the material was made on (masks with no
    effects, which may hold painted or polygon-fill content, paint layers and paint
    effects): on another mesh they cover unrelated areas.

    Painter sizes triplanar and other 3D projections relative to the mesh's longest
    bounding-box side, so a material made on a bigger mesh comes out denser on a smaller
    one. "projection_scale" reports this mesh's size, the 3D-projected fills and, when the
    source size is known (given, or recorded when painter_assets saved the material), the
    factor; a difference over 5% is warned about.

    Args:
        material_name: Shelf name, e.g. "Rust Fine". Resolved by search.
        material_url: Exact resource URL, if you already have one.
        at: "top", "above", "below" or "inside".
        uid: Target node uid, required unless at="top".
        stack: For at="inside" — "Substack", "Content" or "Mask".
        name: Rename the inserted group.
        source_size: longest bounding-box side of the mesh the material was made on, in
            scene units (cm for most FBX files).
        match_scale: multiply the 3D-projected fills' tiling by this mesh's size / the
            source size, in the same undo step. Needs the source size.
    """
    params: dict[str, Any] = {"at": at, "stack": stack}
    if source_size is not None:
        params["source_size"] = source_size
    if match_scale:
        params["match_scale"] = True
    if material_name:
        params["material_name"] = material_name
    if material_url:
        params["material_url"] = material_url
    if uid is not None:
        params["uid"] = uid
    if name:
        params["name"] = name
    return _call("layers.insert_smart_material", params)


@mcp.tool()
def painter_insert_layer(
    kind: str = "fill",
    at: str = "top",
    uid: int | None = None,
    stack: str = "Substack",
    name: str | None = None,
    texture_set: str | None = None,
    fill_json: str | dict | None = None,
    instance_of: int | None = None,
) -> str:
    """Insert a fill, paint or group layer, or an instance of a layer.

    Args:
        kind: "fill", "paint", "group" or "instance" (of instance_of: it follows every
            edit of that layer; may sit in another texture set).
        at: "top", "above", "below" or "inside".
        uid: Target node uid, required unless at="top".
        stack: For at="inside" — "Substack", "Content" or "Mask".
        name: Name for the new layer.
        texture_set: for at="top", which texture set (default the first).
        fill_json: for kind="fill", set it up in the same undo step (as painter_set_fill:
            {"channels": {"BaseColor": "#8a8f94", "Roughness": 0.35, "Metallic": 1}}).

    A group with Normal blending blends its layers on their own first: a Multiply / Overlay
    layer inside it blends only with the layers below it in the group (nothing, as the lowest
    one). For a folder whose layers should blend with the whole stack, set the group to
    PassThrough (painter_set_layer blending_mode="PassThrough"); painter_set_layer warns when
    a layer's blending has no effect for this reason.
    """
    if kind not in {"fill", "paint", "group", "instance"}:
        return json.dumps({"error": "kind must be one of: fill, paint, group, instance"})
    params: dict[str, Any] = {"at": at, "stack": stack}
    if uid is not None:
        params["uid"] = uid
    if texture_set:
        params["texture_set"] = texture_set
    if kind == "instance":
        if instance_of is None:
            return json.dumps({"error": "kind=instance needs instance_of (the layer uid)"})
        inst: dict[str, Any] = {"uid": instance_of}
        if name:
            inst["name"] = name
        if at == "top" and texture_set:
            inst["texture_set"] = texture_set
        elif at != "top" or uid is not None:
            inst["at"] = params
        return _call("layers.instance", inst)
    if name:
        params["name"] = name
    if kind == "fill" and fill_json is not None:
        try:
            fill = _json_arg(fill_json, "fill_json")
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if not isinstance(fill, dict):
            return json.dumps({"error": "fill_json must be an object"})
        calls = [{"op": "layers.insert_fill", "params": params},
                 {"op": "fill.set", "params": {"uid": "$0.uid", **fill}}]
        return _call("bridge.batch", {"calls": calls, "name": f"Claude: {name or 'fill'}"}, timeout=120)
    return _call(f"layers.insert_{kind}", params)


@mcp.tool()
def painter_insert_generator(
    generator_name: str,
    uid: int,
    at: str = "inside",
    stack: str = "Mask",
    name: str | None = None,
) -> str:
    """Insert a generator effect, typically into a layer's mask.

    Generators such as Curvature, Dirt, Metal Edge Wear and Position are how
    wear is driven by baked mesh maps. Insert into stack="Mask" to use the
    generator as a mask for the layer.

    Args:
        generator_name: Shelf name of the generator, e.g. "Metal Edge Wear".
        uid: The layer to attach the generator to.
        at: Usually "inside".
        stack: "Mask" or "Content".
        name: Name for the effect.
    """
    params: dict[str, Any] = {
        "generator_name": generator_name,
        "uid": uid,
        "at": at,
        "stack": stack,
    }
    if name:
        params["name"] = name
    return _call("layers.insert_generator_effect", params)


@mcp.tool()
def painter_set_fill_source(
    uid: int,
    channel: str | None = None,
    file_path: str | None = None,
    resource_url: str | None = None,
    color: list[float] | None = None,
    usage: str = "TEXTURE",
) -> str:
    """Set a fill layer's channel source to an image file or a flat colour.

    Use this to bring an existing baked texture in as a base layer — e.g. an
    albedo that already carries detail which cannot be regenerated
    procedurally. The file is imported into the project automatically.

    Args:
        uid: A fill layer or fill effect node.
        channel: Target channel, e.g. "BaseColor", "Roughness", "Metallic",
            "Normal", "Height". Omit only in mono-channel contexts such as masks.
        file_path: Image to import and assign.
        resource_url: An already-imported resource, instead of file_path.
        color: [r, g, b] in 0..1, for a flat colour source.
        usage: Resource usage for an imported file; TEXTURE is right for bitmaps.
    """
    params: dict[str, Any] = {"uid": uid, "usage": usage}
    if channel:
        params["channel"] = channel
    if file_path:
        params["file_path"] = file_path
    if resource_url:
        params["resource_url"] = resource_url
    if color is not None:
        params["color"] = color
    return _call("layers.set_fill_source", params, timeout=600)


@mcp.tool()
def painter_import_resource(
    file_path: str, usage: str = "TEXTURE", name: str | None = None, keep_name: bool = False
) -> str:
    """Import a file into the project as a resource.

    Args:
        file_path: File to import.
        usage: e.g. TEXTURE, ALPHA, ENVIRONMENT, SMART_MATERIAL.
        name: Resource name (default: the file name without extension). Every import gets
            a millisecond suffix ("m_bolt_bg_1797095300029"), with or without a name,
            since re-importing under a name the project holds leaves layers that use it
            on a spinner; the result carries the final name and URL.
        keep_name: use the name (or Painter's name from the file) exactly, no suffix. Only
            for a name the project does not hold yet.
    """
    params: dict[str, Any] = {"file_path": file_path, "usage": usage}
    if name:
        params["name"] = name
    if keep_name:
        params["keep_name"] = True
    return _call("resource.import", params, timeout=600)


@mcp.tool()
def painter_add_mask(uid: int, background: str = "Black") -> str:
    """Add a mask to a layer or group.

    Args:
        uid: Node to mask.
        background: "Black" (hide all) or "White" (show all).
    """
    return _call("layers.add_mask", {"uid": uid, "background": background})


@mcp.tool()
def painter_delete_layer(uid: int) -> str:
    """Delete a layer or effect node. Deleting a group also removes its contents. A layer
    painter_surface_paint made stays in the paint document kept in the project (painter_undo
    can bring the layer back): painter_surface_document lists it as "not_in_painter", and its
    remove_json drops it from the document."""
    return _call("layers.delete", {"uid": uid})


@mcp.tool()
def painter_screenshot(file_path: str | None = None, max_width: int = 1600) -> list:
    """Capture Substance Painter's whole window (UI + viewport) and return it
    as an image. For looking at the model itself prefer painter_capture_views
    (labelled, pointable views). Painter may be covered by other windows or minimised
    (Windows): it renders itself for the capture and never shows another application.
    """
    params: dict[str, Any] = {"max_width": max_width}
    if file_path:
        params["file_path"] = file_path
    result, text = _call_raw("ui.screenshot", params, timeout=120)
    out: list = [text]
    if result:
        img = _image(result.get("file_path"))
        if img is not None:
            out.append(img)
    return out


@mcp.tool()
def painter_set_layer(
    uid: int | None = None,
    name: str | None = None,
    visible: bool | None = None,
    opacity: float | None = None,
    blending_mode: str | None = None,
    channel: str | None = None,
    uids_json: str | list[int] | None = None,
    mask: str | None = None,
    geometry_mask_json: str | dict | None = None,
    active_channels_json: str | list[str] | None = None,
    collapsed: bool | None = None,
    select: bool | str | None = None,
    move_json: str | dict | None = None,
    copy_json: str | dict | None = None,
) -> str:
    """Edit one layer or effect (uid) or several (uids_json), as ONE undo step.

    Args:
        name / visible: rename, show or hide.
        opacity: 0..1; blending_mode: Normal, Multiply, Overlay, Screen, LinearDodge,
            Subtract, Darken, Lighten, Replace, PassThrough, NormalMapCombine, ...
            Applied to every channel (or the mask, for effects in a mask stack); give
            channel ("BaseColor", "Roughness", ...) to change just one.
        mask: black | white (add the mask, or set its background), remove, enable,
            disable, invert.
        geometry_mask_json: restrict the layer to mesh parts or UV tiles, a clean mask with
            no pixels: {"meshes": ["Canopy", "/wheel/"]} / {"exclude_meshes": [...]} /
            {"uv_tiles": [1001, 1002]} / null for everything. Names match loosely; /regex/.
        active_channels_json: ["BaseColor", "Roughness"] or "all".
        collapsed: fold or unfold a group.
        select: select it in the Layers panel (true, or "Content" / "Mask" /
            "GeometryMask" to pick which part); native brush strokes paint the selection.
        move_json / copy_json: {"above": uid} | {"below": uid} | {"inside": group uid} |
            {"top": "<texture set>"}; copy keeps the original (also to another texture
            set). Painter's API has no move: the layer is re-created there (new uid) and
            the old one deleted; layers with paint strokes (in the layer, a paint effect or a
            mask painted on directly) or with instances are refused.
    """
    try:
        uids = _json_arg(uids_json, "uids_json")
        params: dict[str, Any] = {"uids": uids if isinstance(uids, list) else [uids]} if uids else {}
        if not params:
            if uid is None:
                return json.dumps({"error": "give uid or uids_json"})
            params["uid"] = uid
        if name is not None:
            params["name"] = name
        if visible is not None:
            params["visible"] = visible
        if opacity is not None:
            params["opacity"] = {channel: opacity} if channel else opacity
        if blending_mode is not None:
            params["blending_mode"] = {channel: blending_mode} if channel else blending_mode
        if mask is not None:
            params["mask"] = mask
        if geometry_mask_json is not None:
            gm = _json_arg(geometry_mask_json, "geometry_mask_json")
            params["geometry_mask"] = gm
        if active_channels_json is not None:
            params["active_channels"] = _json_or_word(active_channels_json, "active_channels_json", ("all", "*"))
        if collapsed is not None:
            params["collapsed"] = collapsed
        if select:
            params["select"] = select
        if move_json is not None:
            params["move"] = _json_arg(move_json, "move_json")
        if copy_json is not None:
            params["copy"] = _json_arg(copy_json, "copy_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return _call("layers.edit", params, timeout=120)


# ---------------------------------------------------------------------------
# tuning
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_get_parameters(uid: int) -> str:
    """List the tunable parameters of a generator, filter or fill node.

    This is the key tool for look-dev: it reports each parameter's key, label,
    widget type, current value and any enum options, plus the available
    presets. Read it before setting anything so you use real parameter names.
    """
    return _call("source.get_parameters", {"uid": uid})


@mcp.tool()
def painter_set_parameters(uid: int, parameters_json: str) -> str:
    """Set parameters on a generator, filter or fill node.

    Args:
        uid: Target node.
        parameters_json: JSON object of parameter keys to values, e.g.
            {"Dirt Level": 0.7}. Use painter_get_parameters for valid keys.
    """
    try:
        parameters = json.loads(parameters_json)
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"parameters_json is not valid JSON: {exc}"})
    if not isinstance(parameters, dict):
        return json.dumps({"error": "parameters_json must be a JSON object"})
    return _call("source.set_parameters", {"uid": uid, "parameters": parameters})


@mcp.tool()
def painter_apply_preset(uid: int, preset: str) -> str:
    """Apply a named preset to a generator or filter node."""
    return _call("source.apply_preset", {"uid": uid, "preset": preset})


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_list_export_presets() -> str:
    """List available export presets, e.g. the glTF PBR preset."""
    return _call("export.list_presets")


@mcp.tool()
def painter_export_textures(config_json: str) -> str:
    """Export texture maps.

    Args:
        config_json: JSON export configuration passed to Painter's
            export_project_textures. Typical shape:
            {
              "exportPath": "C:/out",
              "exportShaderParams": false,
              "defaultExportPreset": "<preset url from painter_list_export_presets>",
              "exportList": [{"rootPath": "<texture set name>"}],
              "exportParameters": [{"parameters": {"fileFormat": "png", "sizeLog2": 12}}]
            }
    """
    try:
        config = json.loads(config_json)
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"config_json is not valid JSON: {exc}"})
    if not isinstance(config, dict):
        return json.dumps({"error": "config_json must be a JSON object"})
    return _call("export.textures", {"config": config})


# ---------------------------------------------------------------------------
# native painting: real brush strokes and paths
# ---------------------------------------------------------------------------



def _json_arg(text: Any, name: str) -> Any:
    """Accept either a JSON string or an already-decoded value (clients send both)."""
    if text is None or text == "":
        return None
    if not isinstance(text, str):
        return text
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} is not valid JSON: {exc}") from exc


def _json_or_word(text: Any, name: str, words: tuple[str, ...] = ()) -> Any:
    """A *_json argument whose docs also allow a bare word: "keep", "all", "Triplanar", a
    part name. ``words`` (lower case) are matched case-insensitively, bare or JSON-quoted,
    and returned in that spelling. Any other text that is not JSON and does not start like
    a JSON list, object or string is returned as the bare word; malformed JSON is an error."""
    if not isinstance(text, str):
        return text
    word = text.strip()
    if word.lower() in words:
        return word.lower()
    try:
        value = _json_arg(word, name)
    except ValueError:
        if not word or word[0] in "[{\"":
            raise
        return word
    if isinstance(value, str) and value.strip().lower() in words:
        return value.strip().lower()
    return value


@mcp.tool()
def painter_paint_stroke(
    strokes_json: str | list[Any],
    space: str = "uv",
    layer_uid: int | None = None,
    target: str | None = None,
    tool: str | None = "paint",
    brush_json: str | dict[str, Any] | None = None,
    smooth: bool = True,
    texture_set: str | None = None,
    restore_camera: bool = True,
) -> str:
    """Paint real brush strokes with Painter's own brush engine.

    This drives the Paint tool natively (like a pen tablet with pressure), so the
    result is ordinary paint on a paint layer or mask: current brush, alpha,
    material, symmetry and undo all apply. Accuracy is about half a texel in UV
    space. The camera is moved to look straight at each part of the stroke and
    restored afterwards.

    Args:
        strokes_json: JSON list of strokes, each a list of points, e.g.
            '[[[0.2,0.5],[0.3,0.55],[0.4,0.5]], [[0.6,0.4,0.3],[0.7,0.4,1.0]]]'.
            A few control points are enough: with smooth=true a curve is fitted
            through them and the stroke follows the surface between them.
        space: "uv", "world" or "screen" (see coordinates below).
        layer_uid: paint layer (or layer with a mask) to paint into. Default: the
            currently selected layer. Create one with painter_insert_layer(kind="paint").
        target: "content" or "mask" - paint into the layer's mask instead of its content.
        tool: "paint", "eraser", "smudge", "clone", "projection" or null to keep the
            current tool.
        brush_json: optional brush settings applied first, same keys as
            painter_set_brush, e.g. '{"size": 4, "flow": 80, "color": "#FF2020"}'.
        smooth: fit a Catmull-Rom curve through the points (false = straight segments).
        texture_set: texture set whose UVs are meant (default: the active one).
        restore_camera: put the user's view back afterwards.

    Coordinates:
      space="uv" (default, most precise): [u, v] in the texture set's UV space,
        (0, 0) = bottom-left of the texture, (1, 1) = top-right, like the 2D view.
        Points off every UV island are skipped (the stroke breaks there).
      space="world": [x, y, z] scene positions; each point snaps to the nearest surface.
      space="screen": [x, y] in the 3D viewport, 0..1 from the top-left, for the
        current camera (pair with painter_screenshot).
    A point may carry pressure as a 3rd (uv/screen) or 4th (world) value, 0..1,
    or be an object {"uv": [u, v], "pressure": 0.6}.
    """
    try:
        strokes = _json_arg(strokes_json, "strokes_json")
        brush = _json_arg(brush_json, "brush_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    params: dict[str, Any] = {
        "strokes": strokes,
        "space": space,
        "smooth": smooth,
        "restore_camera": restore_camera,
    }
    for key, value in (
        ("layer_uid", layer_uid),
        ("target", target),
        ("tool", tool),
        ("brush", brush),
        ("texture_set", texture_set),
    ):
        if value is not None:
            params[key] = value
    return _call("paint.stroke", params, timeout=600)


@mcp.tool()
def painter_paint_path(
    points_json: str | list[Any],
    space: str = "uv",
    mode: str = "path",
    layer_uid: int | None = None,
    target: str | None = None,
    brush_json: str | dict[str, Any] | None = None,
    close: bool = False,
    texture_set: str | None = None,
) -> str:
    """Create a native, editable Path-tool path through surface points.

    Paths stay editable in Painter afterwards (move vertices, change brush,
    resolution independent). Each vertex is placed exactly on the given point.

    Args:
        points_json: JSON list of vertices, e.g. '[[0.1,0.4],[0.25,0.3],[0.4,0.4]]'
            (uv) or '[[x,y,z], ...]' (world). At least two.
        space: "uv" or "world".
        mode: "path" (paint along path), "path_fill" (filled shape), "path_ribbon",
            "path_erase" or "path_smudge".
        layer_uid / target: where to paint, as in painter_paint_stroke.
        brush_json: brush settings to apply first (see painter_set_brush).
        close: close the path into a loop.

    Coordinates:
      space="uv" (default, most precise): [u, v] in the texture set's UV space,
        (0, 0) = bottom-left of the texture, (1, 1) = top-right, like the 2D view.
        Points off every UV island are skipped (the stroke breaks there).
      space="world": [x, y, z] scene positions; each point snaps to the nearest surface.
      space="screen": [x, y] in the 3D viewport, 0..1 from the top-left, for the
        current camera (pair with painter_screenshot).
    A point may carry pressure as a 3rd (uv/screen) or 4th (world) value, 0..1,
    or be an object {"uv": [u, v], "pressure": 0.6}.
    """
    try:
        points = _json_arg(points_json, "points_json")
        brush = _json_arg(brush_json, "brush_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    params: dict[str, Any] = {"points": points, "space": space, "mode": mode, "close": close}
    for key, value in (
        ("layer_uid", layer_uid),
        ("target", target),
        ("brush", brush),
        ("texture_set", texture_set),
    ):
        if value is not None:
            params[key] = value
    return _call("paint.path", params, timeout=600)


@mcp.tool()
def painter_set_brush(
    tool: str | None = None,
    size: float | None = None,
    flow: float | None = None,
    opacity: float | None = None,
    spacing: float | None = None,
    color: str | None = None,
    colors_json: str | dict[str, Any] | None = None,
    channels_json: str | dict[str, Any] | None = None,
    layer_uid: int | None = None,
    target: str | None = None,
) -> str:
    """Set the active painting tool's brush and material, like the toolbar/properties UI.

    Painter has brush settings only while a paint layer or a mask is selected and a painting
    tool is active; with a fill layer selected the call fails with kind "no_paint_target".
    Pass layer_uid to select the paint layer first.

    Args:
        layer_uid: paint layer (or masked layer) to select first; target "content" | "mask".
        tool: optionally switch tool first ("paint", "eraser", "path", "path_fill", ...).
        size, flow, opacity (stroke opacity), spacing: toolbar values (0-100).
        color: base colour as hex, e.g. "#C03020".
        colors_json: other colour channels, e.g. '{"Emissive": "#00FF00"}'.
        channels_json: material sliders by their label in the Properties panel,
            e.g. '{"Roughness": 0.3, "Metallic": 1, "Height": -0.2}'. Use
            painter_get_brush to see which labels the current tool exposes.
    """
    try:
        colors = _json_arg(colors_json, "colors_json")
        channels = _json_arg(channels_json, "channels_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    params: dict[str, Any] = {}
    for key, value in (
        ("tool", tool),
        ("size", size),
        ("flow", flow),
        ("opacity", opacity),
        ("spacing", spacing),
        ("color", color),
        ("colors", colors),
        ("channels", channels),
        ("layer_uid", layer_uid),
        ("target", target),
    ):
        if value is not None:
            params[key] = value
    return _call("paint.set_brush", params)


@mcp.tool()
def painter_get_brush() -> str:
    """Read the current tool's brush values and the material controls it exposes."""
    return _call("paint.get_brush")


def _check_lookup_points(points: Any, space: str) -> None:
    """Refuse lookup points of the wrong shape before asking Painter (the plugin checks too):
    a 4th number used to pass silently as stroke pressure."""
    sp = str(space).lower()
    if sp not in ("uv", "world"):
        raise ValueError(f"space must be 'uv' or 'world', got {space!r}")
    dims, key = (2, "uv") if sp == "uv" else (3, "position")
    shape = "[u, v]" if dims == 2 else "[x, y, z]"

    def num(c: Any) -> bool:
        return isinstance(c, (int, float)) and not isinstance(c, bool)

    if not isinstance(points, list) or not points:
        raise ValueError(f"points_json must be a non-empty list of {sp} points, each {shape}")
    if all(num(c) for c in points):
        raise ValueError(f"points_json is a list of points: wrap a single point as [{shape}]")
    for i, raw in enumerate(points):
        coords = raw.get(key) if isinstance(raw, dict) else raw
        if not isinstance(coords, list) or len(coords) != dims or not all(num(c) for c in coords):
            got = f"{len(coords)} values" if isinstance(coords, list) else repr(raw)[:60]
            raise ValueError(f"point {i}: a {sp} point is exactly {dims} numbers {shape} "
                             f"(or {{\"{key}\": {shape}}}); got {got}")


@mcp.tool()
def painter_surface_lookup(points_json: str | list[Any], space: str = "uv", refresh_mesh: bool = False) -> str:
    """Map UV or world points to surface positions and normals (no painting).

    points_json: a list of points. space="uv": [u, v] each (0..1, active texture set);
    space="world": [x, y, z] each, in scene units (cm for FBX), e.g. [[1.5, 20, -3]].
    Exactly 2 or 3 numbers per point ({"uv": [..]} / {"position": [..]} also work); anything
    else is refused. World points return the nearest surface point and its "distance";
    a "warning" lists points that lie off the mesh. A UV point off every island gives null.
    Useful to check that UV coordinates land on an island before painting, or to get world
    positions for painter_set_camera. refresh_mesh re-reads the mesh after it was reloaded.
    """
    try:
        points = _json_arg(points_json, "points_json")
        _check_lookup_points(points, space)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return _call(
        "paint.surface_lookup", {"points": points, "space": space, "refresh": refresh_mesh}
    )


@mcp.tool()
def painter_get_camera() -> str:
    """Viewport size, the 3D camera and the mesh.

    camera: position, rotation [x, y, z] degrees, projection, orthographic_height
    (Painter's normalised value) and world_height (visible height in scene units).
    mesh: bounding box (bbox_min / bbox_max), triangle count, texture sets (materials)
    and OBJ groups, to pick positions, axes and group names for painter_line_mask.

    Positions, sizes and world_height are in Painter's scene units, the units the mesh
    was imported in: centimetres for FBX, so 100 x Blender's metres (a 2 m part spans 200).
    Read the mesh's bounding box here before choosing a center or world_height.
    """
    return _call("paint.viewport")


@mcp.tool()
def painter_set_camera(
    position_json: str | list[float] | None = None,
    rotation_json: str | list[float] | None = None,
    projection_type: str | None = None,
    orthographic_height: float | None = None,
    field_of_view: float | None = None,
    world_height: float | None = None,
) -> str:
    """Move the 3D camera, e.g. before painting in screen space or taking a screenshot.

    rotation is [x, y, z] in degrees, applied as Rx(x) * Ry(y); at [0, 0, 0] the
    camera looks down -Z with +Y up. projection_type: "Perspective" or "Orthographic".
    position and world_height (visible height, orthographic) are in Painter's scene units
    (centimetres for FBX meshes); painter_get_camera shows the mesh's bounding box.
    """
    params: dict[str, Any] = {}
    try:
        if position_json:
            params["position"] = _json_arg(position_json, "position_json")
        if rotation_json:
            params["rotation"] = _json_arg(rotation_json, "rotation_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    for key, value in (
        ("projection_type", projection_type),
        ("orthographic_height", orthographic_height),
        ("field_of_view", field_of_view),
        ("world_height", world_height),
    ):
        if value is not None:
            params[key] = value
    return _call("paint.set_camera", params)


@mcp.tool()
def painter_line_mask(
    sources_json: str | list[Any],
    layer_name: str = "Panel lines",
    width: float | None = None,
    width_px: float | None = None,
    exterior_only: bool = True,
    fill_json: str | dict[str, Any] | None = None,
    texture_set: str | None = None,
    layer_uids_json: str | dict[str, Any] | None = None,
    output_dir: str | None = None,
    image_only: bool = False,
    dry_run: bool = False,
) -> str:
    """Panel lines, rivets and other line work as a crisp black/white mask.

    Builds 3D line work on the mesh, keeps it to the outer skin, rasterizes it
    in UV space at texture resolution (white lines, everything else exactly
    black, antialiased, each line clipped to its own UV island so nothing
    bleeds across the atlas) and puts it on a new fill layer: black mask +
    fill effect holding the bitmap. One layer per texture set touched.
    Fast (seconds for a whole aircraft) and fully re-runnable.

    Args:
        sources_json: list of line sources. Each is an object with "type":
          - "sections": parallel plane cuts. axis "x"|"y"|"z"|[x,y,z],
            spacing (scene units) or count, optional start/end.
            Best for fuselage frames (axis along the length) and stringers.
          - "plane": one cut. origin [x,y,z], normal [x,y,z].
          - "edges": mesh edges. kind "group_boundary" | "material_boundary" |
            "open_boundary" | "sharp" (angle_deg) | "uv_seam", or a list.
            Group/open boundaries outline control surfaces, doors, flaps.
          - "polyline": your own line. points [[x,y,z],...] (space "world") or
            [[u,v],...] (space "uv", needs material); closed true for a loop.
          Common keys: group / material (name or glob, e.g. "Wing*"),
          min_length, width / width_px (override), lines (false = rivets only),
          side, value (0..1 grey level), exterior_only, min_sky.
          "rivets": {"spacing": 5, "offset": 2.5 or [2.5,-2.5] (rows either
          side), "diameter": 0.8 or "diameter_px": 2, "shape": "circle"|"square"}.
        width: default line width in Painter's scene units (centimetres for FBX
            meshes, so 100 x Blender's metres; see painter_get_camera's mesh bbox).
        width_px: default line width in texels instead (default 2 if neither).
        exterior_only: drop line parts inside the model (cockpit tub, intakes,
            inner faces) using ray-cast sky visibility.
        fill_json: channel values for the fill layer content, e.g.
            {"basecolor": "#0a0a0a", "height": -0.4}. Default: dark base colour.
            Only listed channels are active.
        texture_set: limit to one texture set (or a list).
        layer_uids_json: {"<texture set>": layer_uid} to update existing layers'
            masks instead of creating new ones.
        output_dir: where to keep the mask PNGs (default: temp folder).
        image_only: only write the PNGs, no layers.
        dry_run: only count chains / rivets and report timings.

    Returns per texture set: layer_uid, png path, resolution; per source:
    chain counts and length; timings in seconds.

    Mesh coordinates: use painter_surface_lookup / painter_get_camera to find
    positions; the mesh bounding box is in painter_get_camera's mesh info.
    """
    try:
        sources = _json_arg(sources_json, "sources_json")
        fill = _json_arg(fill_json, "fill_json")
        uids = _json_arg(layer_uids_json, "layer_uids_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    params: dict[str, Any] = {"sources": sources, "layer_name": layer_name,
                              "exterior_only": exterior_only, "image_only": image_only,
                              "dry_run": dry_run}
    for key, value in (("width", width), ("width_px", width_px), ("fill", fill),
                       ("texture_set", texture_set), ("layer_uids", uids), ("output_dir", output_dir)):
        if value is not None:
            params[key] = value
    return _call("mask.lines", params, timeout=900)


# ---------------------------------------------------------------------------
# seeing the model and drawing on what you see
# ---------------------------------------------------------------------------


def _call_raw(op: str, params: dict[str, Any], timeout: float | None = None) -> tuple[dict | None, str]:
    try:
        result = _bridge.call(op, params, timeout=timeout)
        _track_layers(op, params, result)
    except BridgeError as exc:
        payload: dict[str, Any] = {"error": str(exc), "kind": exc.kind}
        if exc.traceback_text:
            payload["traceback"] = exc.traceback_text
        return None, json.dumps(payload, indent=2)
    return result, json.dumps(result, indent=2, default=str)


def _image(path: str | None):
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    fmt = "jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "png"
    return Image(data=data, format=fmt)


@mcp.tool()
def painter_capture_views(
    views_json: str | list[Any] | None = None,
    source: str = "auto",
    mode: str = "shaded",
    labels: bool = True,
    parts_json: str | list[Any] | None = None,
    hide_json: str | list[Any] | None = None,
    max_size: int = 900,
) -> list:
    """LOOK at the model: labelled orthographic views, returned as an image.

    Start every painting task here. Each view gets an id; point at anything in
    the image as [x, y] in 0..1 of that view (yellow ticks: x right, y down
    from the top-left) and use painter_pick / painter_draw with that view id.

    Args:
        views_json: list of view names or objects. Names: front, back, left,
            right, top, bottom, front_right, front_left, back_right, back_left,
            below_front_right, below_back_left. Painter axes: +Y up, +Z front, +X
            right; a name is the side the camera is on: "right" = camera on +X looking
            along -X (screen right = -Z, up = +Y), "left" = camera on -X (screen right
            = +Z), "front" = camera on +Z (screen right = +X), "back" = camera on -Z
            (screen right = -X), "top" looks down -Y (screen right = +X, front at the
            bottom), "bottom" looks up +Y. painter_surface_view uses the same views.
            Object form: {"name": "right", "id": "nose_side", "dir": [x,y,z]
            (towards the camera), "center": [x,y,z], "world_height": 400,
            "world_width": 600 (zoom: the area to show, whole; a side not given equals
            the other, and the image's aspect decides which side is exact: Painter's
            viewport may be portrait), "parts": ["Fuselage"],
            "hide": ["Landing Gear*"], "source": "viewport"|"mesh", "size": 1000}.
            Default: front_right, right, top, front. Each view reports visible_world
            (the width, height and centre it shows) and visible_parts (share of the
            image per part, from the mesh seen by the same camera).
            center and world sizes are in Painter's scene units, the units the mesh
            was imported in: centimetres for FBX, so 100 x Blender's metres (a 2 m wide
            wing is 200 across). painter_get_camera gives the mesh's bbox_min / bbox_max.
        source: "viewport" = Painter's real render (textures, current layers);
            brings Painter's window to the top for about a second per view.
            "mesh" = built-in render, works even when Painter is hidden,
            never disturbs the screen. "auto" = viewport unless parts are
            filtered or the viewport is covered.
        mode: mesh render colouring: "shaded", "parts" (each part its own
            colour) or "texture_sets".
        labels: draw part names on the image.
        parts_json / hide_json: only show / hide parts (glob patterns).
        max_size: longest side of each view in the image.
    """
    try:
        views = _json_arg(views_json, "views_json")
        parts = _json_arg(parts_json, "parts_json")
        hide = _json_arg(hide_json, "hide_json")
    except ValueError as exc:
        return [json.dumps({"error": str(exc)})]
    params: dict[str, Any] = {"source": source, "mode": mode, "labels": labels, "max_size": max_size}
    if views is not None:
        params["views"] = views
    if parts is not None:
        params["parts"] = parts
    if hide is not None:
        params["hide"] = hide
    result, text = _call_raw("view.capture", params, timeout=300)
    out: list = [text]
    if result:
        img = _image(result.get("sheet_jpg") or result.get("sheet"))
        if img is not None:
            out.append(img)
    return out


@mcp.tool()
def painter_pick(view_id: str, points_json: str | list[Any]) -> str:
    """What is at these image points? Surface position, normal, UV, texture
    set and part for each [x, y] (0..1) in a captured view. null = empty."""
    try:
        pts = _json_arg(points_json, "points_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return _call("view.pick", {"view_id": view_id, "points": pts})


@mcp.tool()
def painter_draw(
    view_id: str,
    shapes_json: str | list[Any],
    method: str = "mask",
    layer_name: str = "Drawn lines",
    width_px: float | None = None,
    width: float | None = None,
    fill_json: str | dict[str, Any] | None = None,
    layer_uids_json: str | dict[str, Any] | None = None,
    layer_uid: int | None = None,
    target: str | None = None,
    brush_json: str | dict[str, Any] | None = None,
    verify: bool = True,
) -> list:
    """Draw on the model by drawing on a view image (from painter_capture_views).

    Lines go exactly where they are in the image: every point is ray-cast
    onto the surface the view shows. Returns a fresh check image of the same
    view so you can see the result and correct it.

    Args:
        view_id: the view the coordinates belong to.
        shapes_json: list of {"points": [[x, y], ...] (0..1 in the view),
            "closed": bool, "fill": true (mask method: fill the closed shape on
            the visible surface, e.g. a marking, a painted panel; "outline": true
            to also draw its edge), "value": 0..1 grey level in the mask,
            optional "width_px"/"width", "rivets": {"spacing",
            "offset", "diameter_px"}, or "ref_id" to give points in a
            reference image's coordinates (see painter_add_reference)}.
            Native brush points may carry pressure as a 3rd value.
        method: "mask" = crisp line work baked into a black/white mask on a
            fill layer (one per texture set touched; fast, resolution exact).
            "brush" = native Painter brush strokes, as if drawn by hand in
            that view (pressure, current brush; paint lands on what is visible).
        layer_name / width_px / width / fill_json / layer_uids_json: as in
            painter_line_mask (mask method).
        layer_uid / target / brush_json: where and how to paint (brush method),
            as in painter_paint_stroke.
        verify: return a check image of the view after drawing.
    """
    try:
        shapes = _json_arg(shapes_json, "shapes_json")
        fill = _json_arg(fill_json, "fill_json")
        uids = _json_arg(layer_uids_json, "layer_uids_json")
        brush = _json_arg(brush_json, "brush_json")
    except ValueError as exc:
        return [json.dumps({"error": str(exc)})]
    params: dict[str, Any] = {"view_id": view_id, "shapes": shapes, "method": method,
                              "layer_name": layer_name, "verify": verify}
    for key, value in (("width_px", width_px), ("width", width), ("fill", fill), ("layer_uids", uids),
                       ("layer_uid", layer_uid), ("target", target), ("brush", brush)):
        if value is not None:
            params[key] = value
    result, text = _call_raw("view.draw", params, timeout=900)
    out: list = [text]
    if result and result.get("check_image"):
        img = _image(result["check_image"])
        if img is not None:
            out.append(img)
    return out


@mcp.tool()
def painter_add_reference(
    image_path: str,
    view_id: str,
    pairs_json: str | list[Any],
    opacity: float = 0.5,
    ref_id: str | None = None,
) -> list:
    """Align a reference image (blueprint, panel diagram, photo) to a view.

    Give matching points, each [[rx, ry], [vx, vy]]: the same feature in the
    reference (0..1 of the reference image) and in the view (0..1), e.g. nose
    tip, tail tip, wing tip. 2 pairs = scale/rotate/shift, 3+ = affine.
    Returns the overlay image and fit error in pixels. Then trace the
    reference with painter_draw shapes that carry "ref_id" and points in the
    reference image's own coordinates.
    """
    try:
        pairs = _json_arg(pairs_json, "pairs_json")
    except ValueError as exc:
        return [json.dumps({"error": str(exc)})]
    params: dict[str, Any] = {"image": image_path, "view_id": view_id, "pairs": pairs, "opacity": opacity}
    if ref_id:
        params["id"] = ref_id
    result, text = _call_raw("view.reference", params, timeout=120)
    out: list = [text]
    if result:
        img = _image(result.get("image"))
        if img is not None:
            out.append(img)
    return out


# ---------------------------------------------------------------------------
# escape hatch
# ---------------------------------------------------------------------------


def painter_exec(code: str, timeout: float = 30) -> str:
    params: dict[str, Any] = {"code": code}
    if safety.POLICY.exec_mode == "restricted":
        params["timeout"] = timeout
    return _call("python.exec", params, timeout=max(60.0, float(timeout) + 30.0))


# The description says what the exec mode allows; with PAINTER_MCP_EXEC=off the tool is not
# offered at all (python.exec through painter_call / painter_batch is refused too).
painter_exec.__doc__ = safety.EXEC_DOCS.get(safety.POLICY.exec_mode, safety.EXEC_DOCS["full"])
if safety.POLICY.exec_mode != "off":
    mcp.tool()(painter_exec)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# surface engine: see the model with world coordinates, paint by description
# ---------------------------------------------------------------------------


def _surface():
    try:
        from .surface.service import SESSION
    except ImportError as exc:  # numpy / scipy / pillow missing
        raise RuntimeError(
            "the surface engine needs numpy, scipy and pillow in the MCP server's Python "
            f"(pip install 'substance-painter-mcp[surface]'): {exc}") from exc
    return SESSION


@mcp.tool()
def painter_surface_load(refresh: bool = False) -> str:
    """Prepare the surface engine for the open project (run once per project/mesh).

    Exports the mesh from Painter and builds, for every texture set, a geometry atlas:
    the 3D position, normal and part of every texel. After this, painting is described
    in world coordinates and part names (painter_surface_paint) and is seamless across
    UV seams and texture sets at any resolution.

    Texture sets are named as in Painter. The exported mesh keeps the material name it was
    imported with (often "DefaultMaterial"), so each material is matched to the texture set
    that holds its meshes ("material_map" lists any renames; "unmatched_materials" any it
    could not match). "texture_sets" gives Painter's resolution per set; "atlas_resolution"
    appears only where the engine's atlas differs from it.
    """
    info, err = _call_raw("surface.mesh", {"refresh": refresh}, timeout=300)
    if info is None:
        return err
    try:
        return json.dumps(_surface().load(info["obj"], info.get("texture_sets"),
                                          material_map=info.get("material_map"),
                                          unmapped_materials=info.get("unmapped_materials"),
                                          baked_mesh_maps=info.get("baked_mesh_maps")), indent=2)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": str(exc)})


@mcp.tool()
def painter_surface_view(view: str = "top", mode: str = "parts", fit_json: str | list[Any] | None = None,
                         hide_parts_json: str | list[Any] | None = None, labels: bool = True,
                         grid: bool = True, size: int = 1100, channel: str = "basecolor") -> list:
    """LOOK at the model with a world-coordinate grid and part names drawn on it.

    Offline render (does not touch Painter's window). Read world coordinates straight off
    the labelled grid to place paint; point at things by pixel [x, y] on this image for
    painter_surface_pick or for "trace" curves in painter_surface_paint (use the returned
    view_id).

    Args:
        view: top, bottom, left, right, front, back, three_quarter_front, three_quarter_rear.
            Painter axes (+Y up, +Z front, +X right), the same views as
            painter_capture_views: "right" = camera on +X looking along -X (screen right =
            -Z, up = +Y); "left" = camera on -X (screen right = +Z); "front" = camera on +Z
            (screen right = +X); "back" = camera on -Z (screen right = -X); "top" looks down
            -Y (screen right = +X, front at the bottom); "bottom" looks up +Y. The image
            header states the axes of every view.
        mode: parts (colour per part), clay, painted (preview of the last
            painter_surface_paint document), painter (what Painter really shows, after
            painter_surface_readback) or difference (white where Painter's base colour
            differs from the preview). parts and clay show only the low-poly mesh: pockets,
            holes and parting lines that exist only in the baked normal map are invisible.
            Before placing text or decals, read back "mesh:curvature" and look with
            mode="painter", channel="mesh:curvature" (the result's "baked_detail" says so).
        channel: for mode painter: any map that was read back ("basecolor", "roughness",
            "mesh:curvature", ...). Maps other than basecolor are shown unlit.
        fit_json: zoom: a part name, list of part names, or [[x,y,z lo], [x,y,z hi]] box.
        hide_parts_json: part names to hide (e.g. landing gear).
    """
    try:
        fit = _json_or_word(fit_json, "fit_json")
        hide = _json_arg(hide_parts_json, "hide_parts_json") or []
        r = _surface().view(view, mode, fit, hide, px=size, labels=labels, grid=grid, channel=channel)
    except Exception as exc:  # noqa: BLE001
        return [json.dumps({"error": str(exc)})]
    out: list = [json.dumps({k: v for k, v in r.items() if k != "image"}, indent=2, default=str)]
    img = _image(r["image"])
    if img is not None:
        out.append(img)
    return out


@mcp.tool()
def painter_surface_readback(maps_json: str | list[Any] | None = None, size: int = 1024,
                             texture_sets_json: str | list[Any] | None = None,
                             view: str | None = "three_quarter_front") -> list:
    """SEE WHAT PAINTER REALLY MADE, without touching its window or camera.

    Exports the project's actual texture maps at a small size and loads them into the
    surface engine. Use it after painting, building a native stack or baking to check the
    real result from any angle (painter_surface_view mode="painter"), not just the preview.

    Also returned: "compare" = where Painter's base colour differs from the preview of the
    last painter_surface_paint document (a mask Painter did not refresh, a hidden layer...).
    Baked mesh maps become engine inputs: {"baked": "curvature"} / {"baked":
    "ambient_occlusion"} masks, and the offline dirt / cavity / ao / curvature previews then
    use Painter's own bake instead of an approximation.

    Args:
        maps_json: document channels by name ("basecolor", "roughness", "metallic", "height",
            "normal", "opacity", "emissive"), baked mesh maps as "mesh:<name>"
            (ambient_occlusion, curvature, position, thickness, world_space_normals, id,
            normal_base) and converted maps as "virtual:<name>" (Normal_OpenGL, AO_Mixed).
            Default: basecolor, roughness, metallic, height, baked AO and curvature.
            Maps a texture set does not have are skipped and listed.
        size: export resolution, a power of two from 16 to 8192 (it need not match the
            texture set's or the engine's resolution). 1024 is enough to judge a result.
        view: render this view of the real base colour straight away (null to skip).
    """
    try:
        if isinstance(size, bool) or not isinstance(size, int) or not 16 <= size <= 8192 \
                or size & (size - 1):
            raise ValueError(f"size must be a power of two from 16 to 8192, not {size!r}")
        S = _surface()
        S.need()
        params: dict[str, Any] = {"size": size}
        maps = _json_arg(maps_json, "maps_json")
        if maps:
            params["maps"] = maps
        sets = _json_arg(texture_sets_json, "texture_sets_json")
        if sets:
            params["texture_sets"] = sets
    except Exception as exc:  # noqa: BLE001
        return [json.dumps({"error": str(exc)})]
    got, err = _call_raw("export.maps", params, timeout=600)
    if got is None:
        return [err]
    out: list = []
    try:
        summary = S.readback(got.get("maps") or [], gone=_painted_layers_gone(S))
        summary.update({k: got[k] for k in ("skipped", "failed", "seconds") if got.get(k)})
        if got.get("status") and "success" not in str(got["status"]).lower():
            summary["export_status"] = [got["status"], got.get("message")]
        out.append(json.dumps(summary, indent=2, default=str))
        if view and "basecolor" in summary["maps"]:
            r = S.view(view, "painter", labels=False, grid=False)
            img = _image(r["image"])
            if img is not None:
                out.append(img)
    except Exception as exc:  # noqa: BLE001
        err_out: dict[str, Any] = {"error": str(exc)}
        err_out.update({k: got[k] for k in ("skipped", "failed", "status", "message") if got.get(k)})
        out.append(json.dumps(err_out, default=str))
    return out


@mcp.tool()
def painter_batch(calls_json: str | list[Any], name: str = "Claude: batch", dry_run: bool = False,
                  rollback: bool = True, diff: bool = False) -> str:
    """Run several bridge ops in ONE round trip, as ONE undo step with ONE texture recompute.

    Much faster than separate calls when building or editing several layers, and the person
    can revert all of it with a single Ctrl+Z (or painter_undo).

    Args:
        calls_json: [{"op": "<op name from painter_list_ops>", "params": {...}}, ...].
            A string "$<i>.<field>" inside params is replaced with a field of the i-th
            call's result (counted from 0), e.g. insert a fill then mask it:
            [{"op": "layers.insert_fill", "params": {"name": "Rust"}},
             {"op": "layers.add_mask", "params": {"uid": "$0.uid", "background": "Black"}}]
            The path can go deeper, a number picking a list item: "$0.inserted.0.uid" is
            the uid of the first node effects.insert returned. "$<i>" alone is the whole
            result. The reference must be the whole string ("layer $0.uid" stays text),
            keeps the value's type, and takes letters, digits and _ only (no negative
            indexes). A missing field or index fails that call.
            Stops at the first failing call and reports it.
        name: label of the undo entry in Painter's history.
        dry_run: run everything, return the results and "changes" (layer-stack nodes added,
            removed, changed), then undo it all. Use it to try a risky edit safely.
        rollback: all or nothing (default): if a call fails, the calls before it are undone
            (the result then has no uids, only "undone_calls").
        diff: return "changes" for a real run too.
    """
    try:
        calls = _json_arg(calls_json, "calls_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if isinstance(calls, list) and any(isinstance(c, dict) and c.get("op") == "bridge.reload"
                                       for c in calls):
        return json.dumps({"error": _RELOAD_REFUSED})
    return _call("bridge.batch", {"calls": calls, "name": name, "dry_run": dry_run, "rollback": rollback,
                                  "diff": diff}, timeout=600)


@mcp.tool()
def painter_undo(steps: int = 1, redo: bool = False) -> str:
    """Undo (or redo) history steps in Painter. A painter_surface_paint document, a
    painter_surface_build stack and a painter_batch are each one step. Redo stops before the
    temporary edits painter_export_layer / probe_mask made and undid (they would put probe
    fills back into the stack) and says so in "refused"."""
    return _call("history.redo" if redo else "history.undo", {"steps": steps})


@mcp.tool()
def painter_history(limit: int = 20) -> str:
    """The last history entries in Painter (newest last) and the undo cursor, to see what a
    painter_undo would revert before calling it."""
    return _call("history.list", {"limit": limit})


@mcp.tool()
def painter_export_engine(profile: str, out_dir: str, size: int | None = None,
                          texture_sets_json: str | list[Any] | None = None, file_format: str = "png",
                          dry_run: bool = False) -> str:
    """Export packed textures for a game engine and VERIFY the files.

    Profiles: unreal (BaseColor, Normal DirectX, OcclusionRoughnessMetallic, Emissive),
    unity_urp (BaseMap+alpha, Normal, MetallicSmoothness, Occlusion, Emission),
    unity_hdrp (BaseMap, Normal, MaskMap, Emission), godot (albedo, normal, orm, emission),
    gltf (baseColor, normal, occlusionRoughnessMetallic, emissive).

    The export is built from the channels each texture set actually has. The result lists
    every expected file with the paths written, "missing_files" (expected, not written) and
    "omitted_channels" (packed channels left empty because the texture set has no such
    channel). For any other layout use painter_export_textures with a preset.

    Args:
        size: texture size in pixels (power of two); default: each texture set's own size.
        dry_run: return the export configuration and expected files without exporting.
    """
    try:
        sets = _json_arg(texture_sets_json, "texture_sets_json")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    params: dict[str, Any] = {"profile": profile, "out_dir": out_dir, "format": file_format, "dry_run": dry_run}
    if size:
        params["size"] = size
    if sets:
        params["texture_sets"] = sets
    return _call("export.profile", params, timeout=1800)


@mcp.tool()
def painter_bake_preflight(texture_set: str | None = None) -> str:
    """CHECK BEFORE BAKING. Catches what makes a bake silently useless: a high-poly path
    that is missing or not a file:/// URL (Painter reports success and bakes nothing), no
    baker enabled, a missing cage file, zero ray distances. Also lists maps already baked.

    If the surface engine is loaded (painter_surface_load) the mesh's UVs are checked too:
    faces with no UV area, stacked islands, faces across a tile border, uneven texel density,
    wasted UV space. "ok": false means fix the listed problems first.
    """
    out, err = _call_raw("baking.preflight", {"texture_set": texture_set} if texture_set else {}, timeout=60)
    if out is None:
        return err
    try:
        S = _surface()
        if S.mesh is not None:
            from .surface.verify import uv_report

            out["uv"] = uv_report(S.mesh, S.atlases)
        else:
            out["uv"] = "not checked: call painter_surface_load first"
    except Exception as exc:  # noqa: BLE001
        out["uv"] = f"not checked: {exc}"
    return json.dumps(out, indent=2, default=str)


@mcp.tool()
def painter_texture_sets() -> str:
    """Texture sets: resolution, channels (type, format, bit depth), UV tiles, mesh names
    and the mesh maps that are baked."""
    return _call("textureset.list", {})


def _sets_arg(value: Any) -> Any:
    """Texture sets: None, "*" / "all", a bare name, or a JSON list of names."""
    if value is None or isinstance(value, list):
        return value
    text = str(value).strip()
    if text.lower() in ("*", "all"):
        return "*"
    return _json_arg(text, "texture_set") if text.startswith("[") else text


@mcp.tool()
def painter_set_channel(channel: str, channel_format: str | None = None, remove: bool = False,
                        texture_set: str | list[str] | None = None, label: str | None = None,
                        dry_run: bool = False) -> str:
    """Add, change or remove a channel, on one texture set, several, or all.

    Args:
        channel: BaseColor, Height, Roughness, Metallic, Normal, Opacity, Emissive, AO,
            Specularlevel, Displacement, User0 .. (an unknown name returns the valid ones).
        channel_format: required to add or change: sRGB8 (colour), L8 / L16 / L16F / L32F
            (greyscale), RGB8 / RGB16 / RGB16F / RGB32F. E.g. Emissive sRGB8, Opacity L8,
            Height L16F.
        remove: delete the channel. Its content in every layer is lost (undoable); the result
            lists those layers under "content_lost_in".
        texture_set: a name, "*" for every set, or a JSON list; default the first set.
            Several sets are one undo step.
        dry_run: report what would be added, changed or removed (and which layers would lose
            content) without changing anything. painter_channels(action="usage") shows which
            channels no layer uses.
    """
    try:
        params: dict[str, Any] = {"channel": channel}
        sets = _sets_arg(texture_set)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if remove:
        params["remove"] = True
    elif not channel_format:
        return json.dumps({"error": "channel_format is required to add or change a channel"})
    else:
        params["format"] = channel_format
    if sets:
        params["texture_set"] = sets
    if label:
        params["label"] = label
    if dry_run:
        params["dry_run"] = True
    return _call("channels.set", params)


@mcp.tool()
def painter_set_resolution(size: int | None = None, texture_set: str | list[str] | None = None,
                           scale: float | None = None) -> str:
    """Set texture set resolution (128 .. 8192, power of two), for one set, several or all in
    one call.

    Args:
        size: the new size, e.g. 2048.
        texture_set: a name, "*" for every set, or a JSON list; default the first set.
        scale: instead of size, scale each set's own size: 0.5 halves, 2 doubles.

    Sets already at the size are left alone. Procedural layers and this tool's masks are
    resolution independent; after a change call painter_surface_load again so new masks are
    compiled at the new size."""
    try:
        sets = _sets_arg(texture_set)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    params: dict[str, Any] = {}
    if size is not None:
        params["size"] = size
    if scale is not None:
        params["scale"] = scale
    if sets:
        params["texture_set"] = sets
    return _call("textureset.resolution", params)


@mcp.tool()
def painter_audit() -> str:
    """Tidy-up report before hand-off or export: default-named layers ("Fill layer 3"),
    hidden and zero-opacity layers, empty groups, duplicate names, project resources no
    layer uses (including mask images replaced by repaints, which bloat the .spp), and per
    texture set the resolution, channel count and baked maps. Each example layer comes as
    {uid, texture_set, path: "Group > Layer"} (as painter_find_layers gives it; a name may
    hold "/"), duplicates as {texture_set, group, name, uids}."""
    return _call("project.audit", {}, timeout=120)


@mcp.tool()
def painter_surface_pick(view_id: str, points_json: str | list[Any], ref_id: str | None = None) -> str:
    """3D surface info (world position, normal, part, texture set, uv) under pixels
    [[x, y], ...] of a painter_surface_view image, or (with ref_id) under pixels of a
    reference picture registered with painter_surface_reference. A point on stacked
    (mirrored) UVs whose texels another copy also shows gets "stacked_uv": paint there
    appears on both copies."""
    try:
        pts = _json_arg(points_json, "points_json")
        return json.dumps(_surface().pick(view_id, pts, ref_id=ref_id), indent=2, default=str)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": str(exc)})


@mcp.tool()
def painter_surface_reference(image_path: str, view: str = "top", mode: str = "similarity",
                              fit_json: str | list[Any] | None = None,
                              hide_parts_json: str | list[Any] | None = None) -> list:
    """REGISTER a reference picture (blueprint, photo or render of the real thing, on a plain
    background) to a view of the model, automatically, by silhouette. No point pairs needed;
    a rotated or mirrored reference is detected (a left/right symmetric shape cannot tell
    mirroring apart: check the returned mirror_ambiguous).

    Returns ref_id, fit quality (silhouette IoU, boundary error in px, mismatch_fraction =
    share of outline that disagrees, e.g. stores or a different wing sweep, which the robust
    fit ignores) and an overlay image (model + reference with the world grid) to check it.

    Then:
      * measure points on the ORIGINAL reference image: painter_surface_pick(ref_id=...),
        or "trace": [{"ref_id": "r1", "points": [[x, y], ...]}] in curves/band masks;
      * paint straight from the reference: {"reference": {"ref_id": "r1", "mode": "color",
        "color": "#c83a3a", "tol": 0.15}} (colour key, e.g. roundels, walkways),
        "mode": "dark_lines" (panel lines / outlines, "width_px": 2.5) or "luma".
        Values land only on texels that view sees (depth tested), so combine with "levels".

    Args:
        view: the model view the picture shows (top, bottom, left, right, front, back).
        mode: similarity (uniform scale, default) or affine (non-uniform, e.g. squashed scans).
    """
    try:
        fit = _json_or_word(fit_json, "fit_json")
        hide = _json_arg(hide_parts_json, "hide_parts_json") or []
        safety.check_local(image_path, "read")
        r = _surface().reference(image_path, view, mode, fit, hide)
    except Exception as exc:  # noqa: BLE001
        return [json.dumps({"error": str(exc)})]
    out: list = [json.dumps({k: v for k, v in r.items() if k != "overlay"}, indent=2, default=str)]
    img = _image(r["overlay"])
    if img is not None:
        out.append(img)
    return out


@mcp.tool()
def painter_surface_reference_lines(ref_id: str, threshold: float = 0.25, width_px: float = 2.5,
                                    min_len_px: float = 12) -> list:
    """EXTRACT the panel lines / outlines of a registered reference picture as clean 3D chains.

    Dark lines of the picture -> 1-px centrelines (T and X junctions closed, simplified) ->
    lifted onto the model surface through the registered view. Returns a chains JSON path:
    paint it at any constant world width with {"curves": {"chains": <path>, "width": 1.5}},
    or load, prune and edit it first. The preview shows the centrelines (red) on the overlay;
    lines the reference draws where the model has different detail should be checked.

    Args:
        threshold: 0..1 line strength to keep (lower = more, fainter lines).
        width_px: typical line width in reference pixels.
        min_len_px: drop shorter fragments (view pixels).
    """
    try:
        r = _surface().reference_lines(ref_id, threshold, width_px, min_len_px)
    except Exception as exc:  # noqa: BLE001
        return [json.dumps({"error": str(exc)})]
    out: list = [json.dumps({k: v for k, v in r.items() if k != "preview"}, indent=2, default=str)]
    img = _image(r["preview"])
    if img is not None:
        out.append(img)
    return out


def _painted_layers_gone(S) -> dict[str, list[str]]:
    """{layer name: [texture sets]} of the last paint document's layers that were installed in
    Painter and are no longer there (deleted since painted). Moves are followed and the engine's
    layer per name updated. Empty if the plugin cannot tell (it predates surface.find)."""
    last = getattr(S, "_last", None) or {}
    painted = getattr(S, "painted", set())
    ask = []
    for L in last.get("layers", []):
        sets = sorted(k for k in L.get("masks") or {} if (L["name"], k) in painted)
        if sets:
            ask.append({"name": L["name"], "texture_sets": sets,
                        "layer_uids": {k: v for k, v in S.layer_uids.get(L["name"], {}).items() if k in sets}})
    if not ask:
        return {}
    got, _ = _call_raw("surface.find", {"layers": ask}, timeout=60)
    gone: dict[str, list[str]] = {}
    for e in (got or {}).get("layers") or []:
        if e.get("found"):
            S.layer_uids.setdefault(e["name"], {}).update(e["found"])
        if e.get("missing"):
            gone[e["name"]] = list(e["missing"])
    return gone


def _remove_from_surface_document(kind: str, names: list[str]) -> dict:
    """Drop layers by name from the layer document kept in the project's metadata."""
    from .surface import saved as SV

    key = f"{kind}_document"
    cur, err = _call_raw("project.metadata", {"context": SV.CONTEXT, "keys": [key]}, timeout=60)
    if cur is None:
        return {"removed": [], "why": json.loads(err).get("error", err) if err else "no project"}
    txt = (cur.get("metadata") or {}).get(key)
    if not isinstance(txt, str):
        return {"removed": [], "why": f"no saved {kind} document in this project"}
    doc, removed = SV.remove(json.loads(txt), names)
    if removed:
        res, err = _call_raw("project.metadata", {"context": SV.CONTEXT, "set": {key: SV.dumps(doc)},
                                                  "list_only": True}, timeout=120)
        if res is None:
            return {"removed": [], "why": err}
    return {"removed": removed}


def _save_surface_document(kind: str, doc: dict | None, base_dir: str = ".") -> dict:
    """Merge ``doc`` into the layer document kept in the project's metadata (saved with the
    .spp), so its layers can be read back and edited after a restart."""
    from .surface import saved as SV

    if not doc:
        return {"saved": False, "why": "nothing compiled"}
    try:
        new, files = SV.storable(doc, base_dir)
        key = f"{kind}_document"
        got, err = _call_raw("project.metadata", {"context": SV.CONTEXT, "list_only": True}, timeout=60)
        if got is None:
            return {"saved": False, "why": json.loads(err).get("error", err) if err else "no project"}
        have = set(got.get("keys") or [])
        old = None
        if key in have:
            cur, _ = _call_raw("project.metadata", {"context": SV.CONTEXT, "keys": [key]}, timeout=60)
            txt = ((cur or {}).get("metadata") or {}).get(key)
            old = json.loads(txt) if isinstance(txt, str) else None
        merged = SV.merge(old, new)
        put = {key: SV.dumps(merged)}
        put.update({SV.FILE_PREFIX + k: SV.pack_file(v) for k, v in files.items() if SV.FILE_PREFIX + k not in have})
        res, err = _call_raw("project.metadata", {"context": SV.CONTEXT, "set": put, "list_only": True}, timeout=120)
        if res is None:
            return {"saved": False, "why": err}
        return {"saved": True, "layers": len(merged.get("layers", [])), "files_added": len(put) - 1,
                "note": "kept in the project; painter_surface_document reads it back (save the project to keep it)"}
    except Exception as exc:  # noqa: BLE001
        return {"saved": False, "why": str(exc)}


@mcp.tool()
def painter_surface_document(kind: str = "paint", remove_json: str | list[str] | None = None) -> str:
    """READ BACK the layer document kept in the open project, to edit and re-send it.

    Every painter_surface_paint (kind="paint") and painter_surface_build (kind="build") call
    merges its layers into a document saved in the project's metadata, so lines, text, decals
    and wear settings stay editable after the MCP server or Painter restarts (save the
    project). Lines once drawn on views come back as their 3D chains; files the document
    used (chains JSON, decal images) are restored to disk and the paths point at them.
    Edit a layer and send the document (or just that layer) to the same tool again.

    Deleting a paint layer in Painter (painter_delete_layer or by hand) leaves it in the
    document, as a delete can be undone; layers with no layer in Painter (deleted there, or
    painting nothing) are listed as "not_in_painter". remove_json: ["<layer name>", ...]
    drops layers from the kept document (their Painter layers stay; delete those with
    painter_delete_layer)."""
    from .surface import saved as SV

    key = f"{kind}_document"
    removed = None
    if remove_json is not None:
        try:
            names = _json_or_word(remove_json, "remove_json")
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        names = [str(names)] if isinstance(names, (str, int, float)) else names
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return json.dumps({"error": "remove_json: a list of layer names"})
        r = _remove_from_surface_document(kind, names)
        if r.get("why"):
            return json.dumps({"error": r["why"]})
        removed = {"removed": r["removed"], "not_in_document": [n for n in names if n not in r["removed"]]}
    got, err = _call_raw("project.metadata", {"context": SV.CONTEXT, "keys": [key]}, timeout=120)
    if got is None:
        return err
    txt = (got.get("metadata") or {}).get(key)
    if not isinstance(txt, str):
        ks, _ = _call_raw("project.metadata", {"context": SV.CONTEXT, "list_only": True}, timeout=60)
        kinds = sorted(k[: -len("_document")] for k in (ks or {}).get("keys", []) if k.endswith("_document"))
        return json.dumps({"error": f"no saved {kind} document in this project", "saved_kinds": kinds})
    doc = json.loads(txt)
    need = sorted(SV.referenced(doc))
    files = {}
    if need:
        fs, _ = _call_raw("project.metadata", {"context": SV.CONTEXT, "keys": [SV.FILE_PREFIX + k for k in need]},
                          timeout=120)
        files = {k[len(SV.FILE_PREFIX):]: v for k, v in ((fs or {}).get("metadata") or {}).items()}
    doc, missing = SV.restore(doc, files)
    out: dict[str, Any] = {"document": doc, "layers": [L.get("name") for L in doc.get("layers", [])]}
    if missing:
        out["missing_files"] = missing
    if removed is not None:
        out.update(removed)
    if kind == "paint" and out["layers"]:
        found, _ = _call_raw("surface.find", {"layers": [{"name": n} for n in out["layers"]]}, timeout=60)
        absent = [e["name"] for e in (found or {}).get("layers") or [] if not e.get("found")]
        if absent:
            out["not_in_painter"] = absent
            out["not_in_painter_note"] = ("no Painter layer has these names: deleted since painted (or they paint "
                                          "nothing). Re-sending the document makes them again; remove_json drops them")
    return json.dumps(out, default=str)


@mcp.tool()
def painter_surface_paint(document_json: str | dict[str, Any], apply: bool = True,
                          preview_view: str | None = "three_quarter_front") -> list:
    """PAINT by description: a layer document compiled to masks and installed as fill layers.

    document: {"layers": [{"name", "fill": {"basecolor": "#rrggbb", "roughness": 0.5,
    "metallic": 0, "height": ..}, "opacity": 1, "texture_sets": [optional filter],
    "mask": <expression>}, ...]}, bottom layer first. Re-sending a layer with the
    same name updates it in place, also after it was moved (a deleted one is made anew; the
    result says "relinked" / "recreated"). Each result layer says whether its "mask" was
    compiled or reused, and what changed in "painter"; the document is kept in the project
    (painter_surface_document reads it back after a restart). Optional document keys: "mask_bits": 8|16|"auto"
    (soft masks are 16-bit by default), "expect_symmetry": true.

    Every call also self-checks each layer: every term that covers nothing (named, with
    the likely cause), parts it lands on (catch overspill), anomalies
    the result would show (breaks across UV seams, lines too thin for the texel grid,
    beading, pinholes, stray specks, sub-texel dots, island-gutter faults, posterised
    gradients), and (with "expect_symmetry": true in the document) left/right symmetry.

    Mask expressions (world units = Painter's scene units, cm for FBX meshes; Painter axes;
    read coordinates from painter_surface_view):
      Selection:  "all" | {"parts": [names]} | {"not_parts": [names]}
      {"box": {"lo": [x,y,z], "hi": [x,y,z], "feather": 0}}   (null = unbounded)
      {"halfspace": {"origin", "normal", "feather"}} | {"gradient": {"start", "end", "ease"}}
      {"facing": {"dir": [0,1,0], "lo": 0, "hi": 1}}           (upper surfaces, belly...)
      {"sphere": {"center", "radius", "hardness": 0.5}}       (soft 3D spot: scorch, fade)
      {"noise": {"scale": 20, "octaves": 4, "seed": 0, "stretch": [1,1,1]}}  (seamless 3D)
      Lines and details:
      {"curves": {"chains": [{"points": [[x,y,z],..], "closed": false}] | "file.json", "width": 1.5}}
      {"curves": {"trace": [{"view_id": "s1", "points": [[px,py],..], "closed": false}], "width": 1.5}}
          (lines drawn on a painter_surface_view image, projected onto the surface;
           or {"ref_id": "r1", "points": ..} measured on a registered reference picture)
      {"band": {...same as curves..., "radius": 4, "power": 1}}  (soft falloff around lines)
      {"rivets": {"chains": .., "pitch": 4, "offset": 1.2, "radius": 0.25, "sides": "both|left|right|center"}}
          (rivet rows beside panel lines, evenly spaced, never narrower than 2.5 texels)
      {"disc": {"center", "radius", "normal"}}   (roundels, single rivets, bolt heads)
      {"text": {"text", "center", "right", "up", "height", "font"}}  (serials, stencils)
      {"decal": {"image": path, "center", "right", "up", "size": [w, h], "max_angle": 70}}
          (paints the image's alpha if it has transparency, else its brightness: white paints)
          text and decal project along -(right x up) onto the surface nearest to center along
          that axis (center may sit off the surface, in front or behind), painting only the
          first surface each ray meets within "depth" of it (default: half the rectangle's
          diagonal) and facing within max_angle. Place them on baked-detail views (see
          painter_surface_view) so they miss pockets and holes the low-poly does not show.
      {"reference": {"ref_id": "r1", "mode": "color|dark_lines|luma", "color": "#rrggbb", "tol": 0.15}}
          (values taken from a reference picture registered with painter_surface_reference)
      Wear and grime (seam-free; painter_surface_build turns them into Painter's own generators):
      {"edge_wear": {"level": 0.75, "contrast": 0.5, "grunge": 0.3, "seed": 0}}  (chipped convex edges)
      {"dirt": {"level": 0.75, "contrast": 0.5, "grunge": 0.3, "seed": 0}}       (grime in occluded areas)
      {"cavity": {"balance": 0.5, "contrast": 0}} | {"ao": {}}   (occlusion; cavity = 1 - ao)
      {"curvature": {"balance": 0.5, "contrast": 0}}             (0.5 flat, >0.5 convex, <0.5 concave)
      {"edges": {"kind": "convex|concave", "min_angle": 40, "radius": 2, "power": 1.5}}  (raw edge band)
      {"baked": "ambient_occlusion" | {"map": .., "channel": 0}}  (a baked map read back from Painter)
      {"anchor": "name"}  the mask of an earlier layer that set "anchor": "name" (e.g. dirt only
          inside the panel lines)
      Combining:
      {"union"|"intersect"|"mul"|"add": [..]}, {"sub": [a, b]}, {"invert": m},
      {"levels": [m, lo, hi]}, {"scale": [m, k]}, {"threshold": [m, t]}
    """
    try:
        doc = _json_arg(document_json, "document_json")
        safety.check_document_files(doc)
        S = _surface()
        res = S.compile(doc)
        from .surface.service import check

        checks = check(S, res, symmetric=bool(doc.get("expect_symmetry", False)))
    except Exception as exc:  # noqa: BLE001
        return [json.dumps({"error": str(exc)})]
    from .surface.service import layer_report

    summary: dict[str, Any] = {"compile_seconds": res["seconds"],
                               "layers": [layer_report(L, False) for L in res["layers"]],
                               "self_check": checks}
    if res.get("adjusted"):
        summary["adjusted"] = res["adjusted"]
    if apply:
        S.plan_apply(res)
        applied, err = _call_raw("surface.apply", {"layers": res["layers"]}, timeout=600)
        if applied is None:
            summary["apply_error"] = json.loads(err)
        else:
            # the plugin answers one entry per layer sent, in order (layer_report checks the name)
            got = applied.get("layers") if isinstance(applied.get("layers"), list) else []
            got = got if len(got) == len(res["layers"]) else [None] * len(res["layers"])
            summary["layers"] = [layer_report(L, True, e) for L, e in zip(res["layers"], got, strict=True)]
            S.remember(applied, res)
            summary["painter"] = applied
            summary["kept_in_project"] = _save_surface_document(
                "paint", getattr(S, "last_doc", None), getattr(S, "last_base_dir", "."))
    out: list = [json.dumps(summary, indent=2, default=str)]
    if preview_view:
        try:
            r = S.view(preview_view, "painted", labels=False, grid=False)
            img = _image(r["image"])
            if img is not None:
                out.append(img)
        except Exception as exc:  # noqa: BLE001
            out.append(json.dumps({"preview_error": str(exc)}))
    return out


@mcp.tool()
def painter_surface_build(document_json: str | dict[str, Any], group: str = "Claude stack") -> str:
    """BUILD a native, editable Painter layer stack from a layer document.

    Same document as painter_surface_paint, but every term Painter can express natively
    becomes a real, adjustable Painter construct instead of a baked image:
      {"parts": [...]} inside a "mul"  -> geometry mask (mesh names)
      {"facing": {"dir", "lo", "hi"}}   -> World Space Normals generator
      {"gradient": {"start", "end"}}    -> 3D Linear Gradient generator
      {"sphere": {"center", "radius"}}  -> 3D Distance generator
      {"edge_wear": {"level", "contrast", "grunge", "seed"}} -> Metal Edge Wear generator
      {"dirt": {"level", "contrast", "grunge", "seed"}}      -> Dirt generator
      {"curvature": {...}}, {"ao": {...}}                    -> Curvature / AO generators
      {"anchor": "name"}  -> reuse another layer's mask (that layer sets "anchor": "name")
    Other terms (curves, traced lines, text, decals, boxes, noise) become one bitmap effect
    in the same mask. A layer may use "material": "<smart material name>" instead of "fill",
    and "filters": [{"resource": "blur", "params": {...}}] for extra mask filters.
    Layers go into the group ``group`` in every texture set; re-sending a layer name
    rebuilds just that layer.
    "facing" is painted as a bitmap instead when Painter's baked world-space normals turn out
    faceted (checked once by a small read-back; reported under "notes"). Force either way
    with "bitmap_terms": ["facing"] or "native_terms": ["facing"] in the document.
    "cavity", "ao" and "dirt" are likewise painted as bitmaps from the engine's own occlusion
    when Painter's baked ambient occlusion jumps across UV seams (more than 1 % of seam edges);
    "native_terms": ["cavity", "ao", "dirt"] keeps Painter's generators.
    """
    try:
        doc = _json_arg(document_json, "document_json")
        safety.check_document_files(doc)
        doc.setdefault("group", group)
        scene, err = _call_raw("surface.scene", {}, timeout=60)
        if scene is None:
            return err
        from .surface.service import compile_native

        S = _surface()
        if "world_space_normals" not in S.baked_health and '"facing"' in json.dumps(doc):
            # one small read-back decides whether Painter's direction generator can be trusted
            got, _ = _call_raw("export.maps", {"maps": ["mesh:world_space_normals"], "size": 512}, timeout=120)
            if got and got.get("maps"):
                try:
                    S.readback(got["maps"])
                except RuntimeError:   # nothing matched: the build goes on without the check
                    pass
            S.baked_health.setdefault("world_space_normals", {})
        plan = compile_native(S, doc, scene)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": str(exc)})
    built, err = _call_raw("surface.build_native", plan, timeout=600)
    if built is None:
        return err
    out = {"plan_seconds": plan["seconds"], "painter": built,
           "kept_in_project": _save_surface_document("build", getattr(S, "last_native_doc", None))}
    for k in ("notes", "self_check"):
        if plan.get(k):
            out[k] = plan[k]
    return json.dumps(out, indent=2, default=str)


# tools_pro: texturing tools beyond plain wrappers (fills, effects, recipes, display, ...);
# tools_display: shaders per texture set, colour management, Display Settings, symmetry, selection;
# tools_assets: finding, downloading and applying materials (Painter may be closed, except
# for apply); tools_events: events and background jobs; tools_export: export with any preset,
# saved .spexp presets, mesh export; tools_workflow: record tool calls as named workflows and
# replay them; profiles: optional smaller tool set (PAINTER_MCP_PROFILE=core|texturing)
from . import profiles as _profiles  # noqa: E402
from . import (  # noqa: E402,F401
    tools_assets,
    tools_channels,  # channels, bake maps, texture sets
    tools_display,
    tools_events,
    tools_export,
    tools_pro,
    tools_safety,
    tools_workflow,
)

_profiles.apply(mcp)
