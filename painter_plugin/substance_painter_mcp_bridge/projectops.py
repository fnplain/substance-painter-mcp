"""Project-level ops: display and shader settings, painting symmetry, project files, shelves
and smart assets, active texture set, UV-tile resolution, mesh maps, bake queues, idle state,
and configurable validation.

Display: environment map, colour LUT and tone mapping come from Python's ``display`` module;
shader parameters from the JavaScript API (``alg.shaders``, confirmed present in 12.2); the
painting symmetry toggle is the main window's ``SYMMETRY`` action (confirmed present in 12.2).
Exposure and environment rotation have no API in either language.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import substance_painter.baking as baking
import substance_painter.event as spevent
import substance_painter.export as export
import substance_painter.layerstack as layerstack
import substance_painter.project as project
import substance_painter.resource as resource
import substance_painter.textureset as textureset

from . import marshal, projectsettings, scope
from .ops import _enum_member, _main_window, _node, _require_project, _texture_set, _try
from .registry import OpError, op, require
from .stackops import _norm, resource_id, tsn

# ---------------------------------------------------------------------------
# JavaScript bridge
# ---------------------------------------------------------------------------


def js_eval(code: str) -> Any:
    """Evaluate JavaScript in Painter. ``js.evaluate`` returns parsed data in 12.2 (a JSON
    string in older builds); both are handled."""
    import substance_painter.js as js

    try:
        out = js.evaluate(code)
    except Exception as exc:  # noqa: BLE001
        raise OpError(f"JavaScript error: {exc}", kind="js_error") from exc
    if isinstance(out, str):
        try:
            return json.loads(out)
        except ValueError:
            return out
    return out


def _shaders() -> list[dict[str, Any]]:
    return (
        js_eval(
            "(function(){var out=[];var inst=alg.shaders.instances();"
            "for(var i=0;i<inst.length;i++){var s=inst[i];var p=null;"
            "try{p=alg.shaders.parameters(s.id);}catch(e){p='error: '+e;}"
            "out.push({instance:s,parameters:p});}return out;})()"
        )
        or []
    )


def _shader_id(shaders: list[dict[str, Any]], which: Any) -> Any:
    if which is None:
        if len(shaders) == 1:
            return shaders[0]["instance"].get("id")
        raise OpError(
            "Several shader instances: name one with 'shader' (id or label): "
            + ", ".join(
                str(s["instance"].get("label") or s["instance"].get("id")) for s in shaders
            ),
            kind="bad_params",
        )
    for s in shaders:
        inst = s["instance"]
        if str(inst.get("id")) == str(which) or _norm(inst.get("label", "")) == _norm(which):
            return inst.get("id")
    raise OpError(
        f"No shader instance {which!r}. Have: "
        + ", ".join(str(s["instance"].get("label")) for s in shaders),
        kind="bad_params",
    )


def _set_shader_params(shader: Any, values: dict[str, Any]) -> dict[str, Any]:
    shaders = _shaders()
    sid = _shader_id(shaders, shader)
    current = next(s for s in shaders if s["instance"].get("id") == sid)["parameters"]
    if isinstance(current, dict):
        names = {_norm(k): k for k in current}
        unknown = [k for k in values if k not in current and _norm(k) not in names]
        if unknown:
            raise OpError(
                f"Shader has no parameter(s) {unknown}. Parameters: {sorted(current)}",
                kind="bad_params",
            )
        values = {(k if k in current else names[_norm(k)]): v for k, v in values.items()}
    payload = json.dumps(values)
    how = js_eval(
        "(function(){var id=" + json.dumps(sid) + ";var v=" + payload + ";"
        "try{alg.shaders.setParameters(id,v);return 'setParameters';}catch(e){"
        "for(var k in v){var p=alg.shaders.parameter(id,k);p.value=v[k];}return 'parameter.value';}})()"
    )
    after = js_eval("alg.shaders.parameters(" + json.dumps(sid) + ")")
    mismatched = {
        k: after.get(k)
        for k in values
        if isinstance(after, dict) and _differs(after.get(k), values[k])
    }
    return {"shader": sid, "via": how, "set": values, "not_applied": mismatched or None}


def _differs(have: Any, want: Any) -> bool:
    if isinstance(have, dict) and "value" in have:
        have = have["value"]
    if isinstance(have, (int, float)) and isinstance(want, (int, float)):
        return abs(float(have) - float(want)) > 1e-4
    return have != want


# ---------------------------------------------------------------------------
# display
# ---------------------------------------------------------------------------


def _symmetry_action() -> Any:
    """The paint tools' "Enable symmetry" action (objectName SYMMETRY). Confirmed live: it is
    not a child of the main window, so every widget's actions are searched."""
    from PySide6 import QtGui, QtWidgets

    cached = _SYM.get("action")
    try:
        if cached is not None and cached.objectName() == "SYMMETRY":
            return cached
    except RuntimeError:
        pass
    candidates = []
    try:
        candidates += list(_main_window().findChildren(QtGui.QAction))
    except Exception:  # noqa: BLE001
        pass
    for w in QtWidgets.QApplication.allWidgets():
        try:
            candidates += list(w.actions())
        except RuntimeError:
            continue
    for a in candidates:
        try:
            if a.objectName() == "SYMMETRY" and a.isCheckable():
                _SYM["action"] = a
                return a
        except RuntimeError:
            continue
    return None


_SYM: dict[str, Any] = {}


def _display_state(with_shaders: bool) -> dict[str, Any]:
    import substance_painter.display as display

    out: dict[str, Any] = {}
    env = _try(display.get_environment_resource)
    out["environment"] = marshal.value(env) if env is not None else None
    lut = _try(display.get_color_lut_resource)
    out["color_lut"] = marshal.value(lut) if lut is not None else None
    try:
        out["tone_mapping"] = display.get_tone_mapping().name
    except Exception as exc:  # noqa: BLE001 - colour-managed (OCIO / ACE) projects
        out["tone_mapping"] = f"n/a ({exc})"
    act = _try(_symmetry_action)
    out["painting_symmetry"] = act.isChecked() if act is not None else "not found"
    if with_shaders:
        try:
            out["shaders"] = _shaders()
        except OpError as exc:
            out["shaders"] = str(exc)
    return out


@op("display.get")
def display_get(params: dict[str, Any]) -> dict[str, Any]:
    """Environment map, colour LUT, tone mapping, painting symmetry, and (``shaders``: true,
    default) every shader instance with its parameters."""
    _require_project()
    return _display_state(bool(params.get("shaders", True)))


@op("display.set")
def display_set(params: dict[str, Any]) -> dict[str, Any]:
    """Any of: environment (environment map name or URL), color_lut (LUT name or URL),
    tone_mapping (Linear | ACES; not in colour-managed projects), shader_parameters
    ({name: value}, of ``shader`` = id or label when there are several), painting_symmetry
    (true / false: the paint tools' mirror toggle)."""
    import substance_painter.display as display

    _require_project()
    done: dict[str, Any] = {}
    if params.get("environment"):
        display.set_environment_resource(resource_id(params["environment"], ("ENVIRONMENT",)))
        done["environment"] = True
    if params.get("color_lut"):
        display.set_color_lut_resource(resource_id(params["color_lut"], ("COLOR_LUT",)))
        done["color_lut"] = True
    if params.get("tone_mapping"):
        tm = _enum_member(display.ToneMappingFunction, params["tone_mapping"], "tone mapping")
        try:
            display.set_tone_mapping(tm)
        except RuntimeError as exc:
            raise OpError(
                f"Tone mapping: {exc} (colour-managed projects set the view transform in "
                "Project configuration).",
                kind="color_managed",
            ) from exc
        done["tone_mapping"] = params["tone_mapping"]
    if params.get("shader_parameters"):
        if not isinstance(params["shader_parameters"], dict):
            raise OpError("shader_parameters: {name: value}.", kind="bad_params")
        done["shader"] = _set_shader_params(params.get("shader"), params["shader_parameters"])
    if "painting_symmetry" in params:
        act = _symmetry_action()
        if act is None:
            raise OpError(
                "Painting symmetry action not found in this Painter build.", kind="not_available"
            )
        want = bool(params["painting_symmetry"])
        if act.isChecked() != want:
            act.trigger()
        done["painting_symmetry"] = act.isChecked()
    if not done:
        raise OpError(
            "Nothing to set: environment, color_lut, tone_mapping, shader_parameters, "
            "painting_symmetry.",
            kind="bad_params",
        )
    return {"set": done, "now": _display_state(False)}


# ---------------------------------------------------------------------------
# project files
# ---------------------------------------------------------------------------

_reload = {"running": False, "status": None, "path": None, "started": None, "seconds": None}


@op("project.file")
def project_file(params: dict[str, Any]) -> dict[str, Any]:
    """action: save_copy (path: a backup .spp, the open project stays where it is),
    save_template (path .spt, texture_set), export_mesh (path .obj/.fbx/.gltf/.usd/.dae/.ply,
    mesh: base | triangulated | tessellated | tessellated_recompute_normals),
    reload_mesh (path, preserve_strokes default true, import_cameras, auto_unwrap, usd;
    asynchronous: poll with action reload_status), reload_status."""
    _require_project()
    action = _norm(require(params, "action"))
    path = params.get("path")
    if action in ("savecopy", "backup"):
        project.save_as_copy(os.path.abspath(require(params, "path")))
        return {
            "saved_copy": os.path.abspath(path),
            "exists": os.path.isfile(os.path.abspath(path)),
        }
    if action in ("savetemplate", "template"):
        ts = _texture_set(params.get("texture_set"))
        project.save_as_template(os.path.abspath(require(params, "path")), tsn(ts))
        return {"template": os.path.abspath(path), "exists": os.path.isfile(os.path.abspath(path))}
    if action == "exportmesh":
        option_name = {
            "base": "BaseMesh",
            "triangulated": "TriangulatedMesh",
            "tessellated": "TessellationNormalsBaseMesh",
            "tessellatedrecomputenormals": "TessellationRecomputeNormals",
        }.get(_norm(params.get("mesh", "base")))
        if option_name is None:
            raise OpError(
                "mesh: base, triangulated, tessellated, tessellated_recompute_normals.",
                kind="bad_params",
            )
        result = export.export_mesh(
            os.path.abspath(require(params, "path")), getattr(export.MeshExportOption, option_name)
        )
        return {
            "status": marshal.value(result.status),
            "message": result.message,
            "path": os.path.abspath(path),
            "exists": os.path.isfile(os.path.abspath(path)),
        }
    if action == "reloadmesh":
        if _reload["running"]:
            raise OpError("A mesh reload is already running.", kind="busy")
        try:
            settings, applied, notes = projectsettings.reload_settings(
                project, require(params, "path"),
                preserve_strokes=params.get("preserve_strokes", True),
                import_cameras=params.get("import_cameras", False),
                auto_unwrap=params.get("auto_unwrap"),
                usd=params.get("usd"),
            )
        except projectsettings.SettingsError as exc:
            raise OpError(str(exc), kind="bad_params") from exc
        _reload.update(
            {
                "running": True,
                "status": None,
                "path": os.path.abspath(require(params, "path")),
                "started": time.time(),
                "seconds": None,
                "settings": applied,
                "notes": notes,
            }
        )

        def done(status):
            _reload.update(
                {
                    "running": False,
                    "status": marshal.value(status),
                    "seconds": round(time.time() - (_reload["started"] or time.time()), 1),
                }
            )

        project.reload_mesh(_reload["path"], settings, done)
        return dict(_reload)
    if action == "reloadstatus":
        return dict(_reload)
    raise OpError(
        "action: save_copy, save_template, export_mesh, reload_mesh, reload_status.",
        kind="bad_params",
    )


@op("project.metadata")
def project_metadata(params: dict[str, Any]) -> dict[str, Any]:
    """Key/value notes saved inside the .spp (``context``, default "claude"): ``set``
    {key: value} and/or read ``keys`` (default all; ``list_only`` returns just the key names,
    for contexts holding large values)."""
    _require_project()
    md = project.Metadata(str(params.get("context") or "claude"))
    for k, v in (params.get("set") or {}).items():
        md.set(str(k), v)
    if params.get("list_only"):
        return {"keys": list(md.list())}
    keys = params.get("keys") or list(md.list())
    return {"metadata": {k: md.get(k) for k in keys if k in md.list()}}


# ---------------------------------------------------------------------------
# shelves and smart assets
# ---------------------------------------------------------------------------


@op("resource.shelves")
def resource_shelves(params: dict[str, Any]) -> dict[str, Any]:
    """Configured shelves (name, path, writable, crawling) and the project's outdated resources."""
    shelves = []
    for sh in resource.Shelves.all():
        shelves.append(
            {
                "name": sh.name(),
                "path": _try(sh.path),
                "writable": _try(sh.can_import_resources),
                "crawling": _try(sh.is_crawling),
            }
        )
    out: dict[str, Any] = {"shelves": shelves}
    if project.is_open():
        outdated = _try(resource.list_project_outdated_resources) or {}
        out["outdated"] = [
            {"old": marshal.value(a), "new": marshal.value(b)} for a, b in outdated.items()
        ]
    return out


@op("resource.update_outdated")
def resource_update_outdated(params: dict[str, Any]) -> dict[str, Any]:
    """Replace every outdated project resource with its newer shelf version (Painter's own
    atomic replacement)."""
    _require_project()
    outdated = resource.list_project_outdated_resources()
    if not outdated:
        return {"replaced": 0}
    result = resource.replace_project_resources(
        outdated, bool(params.get("allow_parameters_mismatch", False))
    )
    return {
        "replaced": len(outdated),
        "status": marshal.value(result.status),
        "errors": [
            {"old": marshal.value(e.old_resource_id), "details": list(e.details)}
            for e in (result.errors or [])
        ],
    }


def _exported(write, path: str, ext: str) -> dict[str, Any]:
    """Run a smart-asset export and find the file it really wrote (the API's ``path`` may be
    taken as the file or as its folder, and the extension may be added)."""
    full = os.path.abspath(path)
    if not full.lower().endswith(ext):
        full += ext
    folder = os.path.dirname(full)
    os.makedirs(folder, exist_ok=True)
    t0 = time.time() - 1.0

    def fresh(d):
        try:
            return [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(ext)
                    and os.path.getmtime(os.path.join(d, f)) >= t0]
        except OSError:
            return []

    write(full)
    found = [full] if os.path.isfile(full) else fresh(folder) + (fresh(full) if os.path.isdir(full) else [])
    if not found:
        raise OpError(f"Painter reported no error but wrote no {ext} file at {full} or in {folder}.",
                      kind="not_written")
    return {"file": found[0], "exists": True, "bytes": os.path.getsize(found[0])}


@op("resource.save_smart")
def resource_save_smart(params: dict[str, Any]) -> dict[str, Any]:
    """Save a group as a smart material, or a layer's mask as a smart mask (``kind``:
    material | mask), either to the shelf (no ``path``) or to a file (``path`` .spsm / .spmsk)."""
    node = _node(require(params, "uid"))
    kind = _norm(params.get("kind", "material"))
    name = str(params.get("name") or _try(node.get_name) or "Claude asset")
    path = params.get("path")
    if kind == "material":
        if not isinstance(node, layerstack.GroupLayerNode):
            raise OpError(
                "A smart material is made from a group (put the layers in one first).",
                kind="bad_node_type",
            )
        if not node.sub_layers():
            raise OpError("The group is empty; Painter writes no smart material for it.",
                          kind="empty_group")
        if path:
            return _exported(lambda p: layerstack.export_as_smart_material(node, name, p), path, ".spsm")
        else:
            res = layerstack.create_smart_material(node, name)
            return {"shelf_resource": marshal.value(res)}
    elif kind == "mask":
        if not isinstance(node, layerstack.LayerNode) or not node.has_mask():
            raise OpError(
                "A smart mask is made from a layer that has a mask.", kind="bad_node_type"
            )
        if path:
            return _exported(lambda p: layerstack.export_as_smart_mask(node, name, p), path, ".spmsk")
        else:
            res = layerstack.create_smart_mask(node, name)
            return {"shelf_resource": marshal.value(res)}
    else:
        raise OpError("kind: material or mask.", kind="bad_params")


@op("resource.import_shelf")
def resource_import_shelf(params: dict[str, Any]) -> dict[str, Any]:
    """Import a file into a writable shelf (``shelf``, default the user shelf) so it persists
    across projects. usage: TEXTURE, ALPHA, SMART_MATERIAL, ENVIRONMENT, ..."""
    path = os.path.abspath(require(params, "file_path"))
    if not os.path.isfile(path):
        raise OpError(f"No file {path}", kind="bad_params")
    shelf = (
        resource.Shelves.user_shelf()
        if not params.get("shelf")
        else next((s for s in resource.Shelves.all() if s.name() == params["shelf"]), None)
    )
    if shelf is None or not shelf.can_import_resources():
        raise OpError(
            "That shelf is missing or not writable; resource.shelves lists them.", kind="bad_params"
        )
    usage = _enum_member(resource.Usage, str(params.get("usage", "TEXTURE")).upper(), "usage")
    res = shelf.import_resource(path, usage, params.get("name"), params.get("group"))
    return {"resource": marshal.value(res), "shelf": shelf.name()}


# ---------------------------------------------------------------------------
# texture sets: active set, UV-tile resolution, mesh maps
# ---------------------------------------------------------------------------


@op("textureset.active")
def textureset_active(params: dict[str, Any]) -> dict[str, Any]:
    """Get, or set (``texture_set``), the texture set shown and painted in the viewport."""
    _require_project()
    if params.get("texture_set"):
        textureset.set_active_stack(_texture_set(params["texture_set"]).get_stack())
    st = textureset.get_active_stack()
    return {"active": tsn(st.material())}


@op("textureset.tile_resolution")
def textureset_tile_resolution(params: dict[str, Any]) -> dict[str, Any]:
    """Per-UV-tile resolution: ``tiles`` {"1001": 4096, "1002": 1024, ...} (UDIM numbers or
    "u,v"), or ``reset`` [tiles] to return them to the texture set's size."""
    ts = _texture_set(params.get("texture_set"))
    if not ts.has_uv_tiles():
        raise OpError("This texture set has no UV tiles.", kind="no_uv_tiles")

    def tile(key):
        key = str(key)
        if "," in key:
            u, v = (int(x) for x in key.split(","))
        else:
            n = int(key) - 1001
            u, v = n % 10, n // 10
        return ts.uv_tile(u, v)

    if params.get("tiles"):
        res = {}
        for k, size in params["tiles"].items():
            size = int(size)
            if size < 128 or size > 8192 or size & (size - 1):
                raise OpError(
                    f"Tile {k}: {size} is not a power of two in 128..8192.", kind="bad_params"
                )
            res[tile(k)] = textureset.Resolution(size, size)
        ts.set_uvtiles_resolution(res)
    if params.get("reset"):
        ts.reset_uvtiles_resolution([tile(k) for k in params["reset"]])
    cur = ts.get_uvtiles_resolution() or {}
    return {
        "texture_set": tsn(ts),
        "default": marshal.value(ts.get_resolution()),
        "overrides": {f"{1001 + t.u + 10 * t.v}": [r.width, r.height] for t, r in cur.items()},
    }


@op("textureset.mesh_map")
def textureset_mesh_map(params: dict[str, Any]) -> dict[str, Any]:
    """Use an external image as a baked mesh map (``map``: AO, Curvature, Normal, ID, Position,
    Thickness, WorldSpaceNormal, Height, Opacity, BentNormals) from ``file_path`` or a
    ``resource``; ``clear``: true unsets it. Generators read these maps."""
    ts = _texture_set(params.get("texture_set"))
    usage = _enum_member(textureset.MeshMapUsage, require(params, "map"), "mesh map")
    if params.get("clear"):
        ts.set_mesh_map_resource(usage, None)
    else:
        if params.get("file_path"):
            rid = resource.import_project_resource(
                os.path.abspath(params["file_path"]), resource.Usage.TEXTURE
            ).identifier()
        else:
            rid = resource_id(require(params, "resource"), ("TEXTURE",))
        ts.set_mesh_map_resource(usage, rid)
    return {
        "texture_set": tsn(ts),
        "map": params["map"],
        "resource": marshal.value(_try(lambda: ts.get_mesh_map_resource(usage))),
    }


# ---------------------------------------------------------------------------
# baking several texture sets, linked settings
# ---------------------------------------------------------------------------

_queue: dict[str, Any] = {"pending": [], "done": [], "current": None, "connected": False}


def _bake_next() -> None:
    if not _queue["pending"]:
        _queue["current"] = None
        return
    name = _queue["pending"].pop(0)
    _queue["current"] = {"texture_set": name, "started": time.time()}
    _queue["stop"] = baking.bake_async(_texture_set(name))  # StopSource: cancels this set


def _on_bake_end(evt: Any) -> None:
    cur = _queue.get("current")
    if cur is None:
        return
    _queue["done"].append(
        {
            "texture_set": cur["texture_set"],
            "status": marshal.value(getattr(evt, "status", None)),
            "seconds": round(time.time() - cur["started"], 1),
        }
    )
    if "cancel" in str(getattr(evt, "status", "")).lower():
        _queue["pending"].clear()
    project.execute_when_not_busy(_bake_next)


@op("baking.queue")
def baking_queue(params: dict[str, Any]) -> dict[str, Any]:
    """Bake several texture sets one after the other (``texture_sets``: names or "*"), or poll
    (no texture_sets) for progress. Each set uses its own baking parameters; link them first
    with baking.link to share one configuration."""
    _require_project()
    names = params.get("texture_sets")
    if names:
        if _queue["current"] is not None:
            raise OpError("A bake queue is already running.", kind="bake_in_progress")
        sets = (
            textureset.all_texture_sets()
            if names in ("*", "all")
            else [_texture_set(n) for n in names]
        )
        if not _queue["connected"]:
            spevent.DISPATCHER.connect_strong(spevent.BakingProcessEnded, _on_bake_end)
            _queue["connected"] = True
        _queue.update({"pending": [tsn(s) for s in sets], "done": []})
        _bake_next()
    return {
        "current": _queue["current"],
        "pending": list(_queue["pending"]),
        "done": list(_queue["done"]),
    }


@op("baking.link")
def baking_link(params: dict[str, Any]) -> dict[str, Any]:
    """Share baking settings between texture sets: ``texture_sets`` (names or "*") follow
    ``reference``'s common parameters (high poly, cage, distances, size), and with ``maps``
    (AO, Curvature, ...) those bakers' settings too. ``unlink``: true removes all links."""
    _require_project()
    if params.get("unlink"):
        baking.unlink_all_common_parameters()
        for name in params.get("maps") or []:
            baking.unlink_all(_enum_member(textureset.MeshMapUsage, name, "mesh map"))
        return {"unlinked": True}
    names = require(params, "texture_sets")
    group = (
        textureset.all_texture_sets() if names in ("*", "all") else [_texture_set(n) for n in names]
    )
    ref = _texture_set(params.get("reference") or tsn(group[0]))
    if ref not in group:
        group = [ref] + list(group)
    baking.set_linked_group_common_parameters(group, ref)
    for name in params.get("maps") or []:
        baking.set_linked_group(group, ref, _enum_member(textureset.MeshMapUsage, name, "mesh map"))
    return {
        "linked": [tsn(t) for t in baking.get_link_group_common_parameters()],
        "reference": tsn(ref),
    }


# ---------------------------------------------------------------------------
# idle: has Painter finished computing?
# ---------------------------------------------------------------------------

_activity = {"texture": 0.0, "stack": 0.0, "connected": False}


def _touch(key):
    def f(_evt):
        _activity[key] = time.time()

    return f


_TOUCH_TEXTURE = _touch("texture")
_TOUCH_STACK = _touch("stack")


def connect_activity() -> None:
    if _activity["connected"]:
        return
    for cls, cb in (
        ("TextureStateEvent", _TOUCH_TEXTURE),
        ("LayerStacksModelDataChanged", _TOUCH_STACK),
    ):
        evt = getattr(spevent, cls, None)
        if evt is not None:
            spevent.DISPATCHER.connect_strong(evt, cb)
    _activity["connected"] = True


@op("project.idle")
def project_idle(params: dict[str, Any]) -> dict[str, Any]:
    """Is Painter done? busy flag, engine computations, and seconds since the last texture
    recompute and layer-stack change. The MCP tool polls this until textures have been quiet
    for a moment, so read-backs and exports never catch a half-computed stack."""
    connect_activity()
    now = time.time()
    import substance_painter.application as application

    return {
        "open": project.is_open(),
        "busy": bool(project.is_open() and project.is_busy()),
        "engine_computations": _try(application.engine_computations_status),
        "since_texture_update": round(now - _activity["texture"], 2)
        if _activity["texture"]
        else None,
        "since_stack_change": round(now - _activity["stack"], 2) if _activity["stack"] else None,
    }


# ---------------------------------------------------------------------------
# validation with rules
# ---------------------------------------------------------------------------

_BYTES = {"8": 1, "16": 2, "16F": 2, "32F": 4}


def _channel_bytes(ch: Any) -> int:
    fmt = getattr(_try(ch.format), "name", str(_try(ch.format)))
    comps = 3 if fmt.startswith(("RGB", "sRGB")) else 1
    depth = fmt.replace("sRGB", "").replace("RGB", "").replace("L", "") or "8"
    return comps * _BYTES.get(depth, 1)


@op("project.validate")
def project_validate(params: dict[str, Any]) -> dict[str, Any]:
    """Check the project against rules. Every rule is optional:
    name_pattern (regex every layer name must match, e.g. "^[A-Z][A-Za-z0-9_ ]+$"),
    forbidden_names (regexes; default Painter's "Fill layer 3"-style names), max_resolution,
    min_resolution, max_texture_mb (sum over sets of resolution x channels x bytes, what the
    working textures cost), required_channels, max_layers (per texture set),
    max_depth (group nesting)."""
    import re

    _require_project()
    pat = re.compile(params["name_pattern"]) if params.get("name_pattern") else None
    forbidden = [
        re.compile(p, re.I)
        for p in params.get(
            "forbidden_names",
            [r"^(fill|paint) layer( \d+)?$", r"^layer \d+$", r"^group \d+$", r"^folder \d+$"],
        )
    ]
    problems: list[dict[str, Any]] = []
    total_bytes = 0
    sets_out = []
    from .stackops import _walk, channel_type

    for ts in textureset.all_texture_sets():
        res = ts.get_resolution()
        w, h = int(res.width), int(res.height)
        st = ts.get_stack()
        chans = _try(lambda st=st: dict(st.all_channels())) or {}
        set_bytes = sum(w * h * _channel_bytes(ch) for ch in chans.values())
        total_bytes += set_bytes
        layers = 0
        for node, path, where in _walk(st):
            if where == "layer":
                layers += 1
            name = str(_try(node.get_name))
            where_s = f"{tsn(ts)}: {' > '.join(path)} (uid {node.uid()})"
            if pat and where == "layer" and not pat.search(name):
                problems.append({"rule": "name_pattern", "at": where_s})
            if where == "layer" and any(f.search(name) for f in forbidden):
                problems.append({"rule": "forbidden_names", "at": where_s})
            if params.get("max_depth") is not None and len(path) - 1 > int(params["max_depth"]):
                problems.append({"rule": "max_depth", "at": where_s})
        if params.get("max_resolution") and max(w, h) > int(params["max_resolution"]):
            problems.append({"rule": "max_resolution", "at": tsn(ts), "value": w})
        if params.get("min_resolution") and min(w, h) < int(params["min_resolution"]):
            problems.append({"rule": "min_resolution", "at": tsn(ts), "value": w})
        if params.get("max_layers") is not None and layers > int(params["max_layers"]):
            problems.append({"rule": "max_layers", "at": tsn(ts), "value": layers})
        for want in params.get("required_channels") or []:
            try:
                channel_type(want, st)
            except OpError:
                problems.append({"rule": "required_channels", "at": tsn(ts), "missing": want})
        sets_out.append(
            {
                "texture_set": tsn(ts),
                "resolution": w,
                "channels": len(chans),
                "layers": layers,
                "texture_mb": round(set_bytes / 2**20, 1),
            }
        )
    mb = round(total_bytes / 2**20, 1)
    if params.get("max_texture_mb") is not None and mb > float(params["max_texture_mb"]):
        problems.append({"rule": "max_texture_mb", "value": mb, "limit": params["max_texture_mb"]})
    return {"ok": not problems, "problems": problems, "texture_mb": mb, "texture_sets": sets_out}


__all__ = ["js_eval", "connect_activity", "scope"]


# ---------------------------------------------------------------------------
# Substance 3D Assets window (Painter's built-in store): read-only probe
# ---------------------------------------------------------------------------

_ASSETS_WORDS = ("substance 3d assets", "substance3dassets", "s3d assets", "assetstore", "asset store")


def _qt_text(w: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for attr in ("windowTitle", "text", "placeholderText", "toolTip", "accessibleName", "title"):
        fn = getattr(w, attr, None)
        if callable(fn):
            v = _try(fn)
            if isinstance(v, str) and v.strip():
                out[attr] = v.strip()[:120]
    return out


def _qcall(obj: Any, attr: str) -> Any:
    fn = getattr(obj, attr, None)
    return _try(fn) if callable(fn) else None


def _qt_node(w: Any) -> dict[str, Any]:
    node: dict[str, Any] = {"class": _try(lambda: w.metaObject().className()) or type(w).__name__,
                            "name": _qcall(w, "objectName") or ""}
    node.update(_qt_text(w))
    vis = _qcall(w, "isVisible")
    if vis is not None:
        node["visible"] = bool(vis)
    geo = _qcall(w, "geometry")
    if geo is not None:
        node["rect"] = [geo.x(), geo.y(), geo.width(), geo.height()]
    return node


def _quick_tree(item: Any, depth: int, budget: list[int]) -> dict[str, Any]:
    node: dict[str, Any] = {"class": _try(lambda: item.metaObject().className()) or type(item).__name__,
                            "name": _qcall(item, "objectName") or ""}
    for prop in ("text", "placeholderText", "title", "source", "visible", "enabled"):
        v = _try(lambda p=prop: item.property(p))
        if v is not None and not callable(v):
            node[prop] = str(v)[:120] if not isinstance(v, (bool, int, float)) else v
    kids = _qcall(item, "childItems") or _qcall(item, "children") or []
    if depth > 0 and kids:
        node["children"] = []
        for k in kids:
            if budget[0] <= 0:
                node["truncated"] = True
                break
            budget[0] -= 1
            node["children"].append(_quick_tree(k, depth - 1, budget))
    return node


def _widget_tree(w: Any, depth: int, budget: list[int]) -> dict[str, Any]:
    node = _qt_node(w)
    cls = node["class"]
    if "QuickWidget" in cls or "QuickView" in cls:
        node["qml_source"] = str(_try(lambda: w.source().toString()) or "")
        root = _qcall(w, "rootObject")
        if root is not None:
            node["qml_root"] = _quick_tree(root, depth, budget)
    if "WebEngineView" in cls:
        u = _try(w.url)  # scheme://host/path only: the query carries session-ish parameters
        node["web_url"] = f"{u.scheme()}://{u.host()}{u.path()}" if u is not None else ""
    kids = [c for c in (_qcall(w, "children") or []) if hasattr(c, "isWidgetType") and _qcall(c, "isWidgetType")]
    if depth > 0 and kids:
        node["children"] = []
        for k in kids:
            if budget[0] <= 0:
                node["truncated"] = True
                break
            budget[0] -= 1
            node["children"].append(_widget_tree(k, depth - 1, budget))
    return node


@op("ui.assets_panel_probe")
def ui_assets_panel_probe(params: dict[str, Any]) -> dict[str, Any]:
    """Describe how Painter's built-in Substance 3D Assets window is built (widgets, QML or
    web view), without clicking or typing anything. Used to write a driver for searching it
    and downloading from it. ``depth`` (default 8) and ``max_nodes`` (default 600) bound the
    report."""
    from PySide6 import QtWidgets

    depth = int(params.get("depth", 8))
    budget = [int(params.get("max_nodes", 600))]
    docks = []
    matches = []
    for w in QtWidgets.QApplication.allWidgets():
        text = " ".join(str(v) for v in _qt_text(w).values()) + " " + str(_qcall(w, "objectName") or "")
        low = _norm(text) if text.strip() else ""
        if isinstance(w, QtWidgets.QDockWidget):
            docks.append({"title": _qcall(w, "windowTitle"), "name": _qcall(w, "objectName"),
                          "visible": bool(_qcall(w, "isVisible"))})
        if low and any(_norm(k) in low for k in _ASSETS_WORDS):
            matches.append(w)
    # keep outermost matches only (a dock and its title label both match)
    def inside_another(w: Any) -> bool:
        return any(m is not w and _try(lambda m=m: m.isAncestorOf(w)) for m in matches)

    outer = [w for w in matches if not inside_another(w)]
    panels = [_widget_tree(w, depth, budget) for w in outer[:3]]
    return {
        "found": bool(panels),
        "panels": panels,
        "docks": docks,
        "hint": None if panels else (
            "No Substance 3D Assets window found. Open it once (Window menu > Views > Substance 3D "
            "Assets, or the Assets window's Substance 3D Assets tab) and probe again."),
    }
