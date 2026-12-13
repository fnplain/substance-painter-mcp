"""Bridge operations — the actual Substance Painter API surface exposed to MCP.

Each op takes a plain dict and returns JSON-safe data. Nodes are addressed by
their integer ``uid`` so the client can refer to a layer across calls without
holding a Python object.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

import substance_painter.application as application
import substance_painter.baking as baking
import substance_painter.colormanagement as colormanagement
import substance_painter.event as spevent
import substance_painter.export as export
import substance_painter.layerstack as layerstack
import substance_painter.project as project
import substance_painter.resource as resource
import substance_painter.textureset as textureset
import substance_painter.ui as spui

from . import marshal
from . import exportcfg, painterlog, projectsettings, review, scope, stackwatch  # noqa: F401  (stackwatch: installs the watch)
from .registry import OpError, _missing_painter_api, dispatch, op, op_names, require

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _require_project() -> None:
    if not project.is_open():
        raise OpError("No project is open in Substance Painter.", kind="no_project")


def _enum_member(enum_type: Any, name: str, label: str) -> Any:
    """Resolve an enum member by name, listing the valid options on failure.

    Several of Painter's enums are native pybind types rather than
    ``enum.Enum``, so this goes through ``getattr`` instead of ``EnumType[name]``.
    """
    member = getattr(enum_type, name, None)
    if member is None:
        options = [
            attr
            for attr in dir(enum_type)
            if not attr.startswith("_") and attr[0].isupper()
        ]
        raise OpError(
            f"Unknown {label} {name!r}. Valid values: {', '.join(sorted(options))}",
            kind="bad_params",
        )
    return member


def _node(uid: int) -> Any:
    """Look up a node by uid.

    ``get_node_by_uid`` is annotated as returning ``List[...]`` but actually
    returns a single node object (verified against Painter 12.1.1 / API 0.3.5).
    Both shapes are handled so this keeps working if the annotation is ever
    made true.
    """
    found = layerstack.get_node_by_uid(int(uid))
    if isinstance(found, list):
        if not found:
            raise OpError(f"No layer or effect node with uid {uid}.", kind="unknown_node")
        return found[0]
    if found is None:
        raise OpError(f"No layer or effect node with uid {uid}.", kind="unknown_node")
    return found


def _texture_set(name: str | None) -> Any:
    _require_project()
    if name:
        try:
            return textureset.TextureSet.from_name(name)
        except Exception as exc:  # noqa: BLE001
            raise OpError(
                f"No texture set named {name!r}: {exc}", kind="unknown_texture_set"
            ) from exc
    sets = textureset.all_texture_sets()
    if not sets:
        raise OpError("Project has no texture sets.", kind="no_texture_set")
    return sets[0]


def _stack(texture_set_name: str | None, stack_name: str | None = None) -> Any:
    ts = _texture_set(texture_set_name)
    if stack_name:
        return ts.get_stack(stack_name)
    stacks = ts.all_stacks()
    if not stacks:
        raise OpError(f"Texture set {_tsname(ts)!r} has no stacks.", kind="no_stack")
    return stacks[0]


def _insert_position(params: dict[str, Any]) -> Any:
    """Build an InsertPosition from a caller-supplied description.

    Accepted forms::

        {"at": "top"}                              top of the texture set stack
        {"at": "above",  "uid": 12}
        {"at": "below",  "uid": 12}
        {"at": "inside", "uid": 12, "stack": "Substack"|"Content"|"Mask"}
    """
    at = params.get("at", "top")
    if at == "top":
        return layerstack.InsertPosition.from_textureset_stack(
            _stack(params.get("texture_set"), params.get("stack_name"))
        )

    uid = params.get("uid")
    if uid is None:
        raise OpError(f"Insert position {at!r} requires a 'uid'.", kind="bad_params")
    target = _node(uid)

    if at == "above":
        return layerstack.InsertPosition.above_node(target)
    if at == "below":
        return layerstack.InsertPosition.below_node(target)
    if at == "inside":
        stack_name = params.get("stack", "Substack")
        node_stack = _enum_member(layerstack.NodeStack, stack_name, "node stack")
        return layerstack.InsertPosition.inside_node(target, node_stack)

    raise OpError(
        f"Unknown insert position {at!r}. Use one of: top, above, below, inside.",
        kind="bad_params",
    )


def _normalize_usage(usage: str) -> str:
    """Convert a usage name into the token Painter's shelf query expects.

    The shelf syntax uses the enum name lowercased with separators stripped:
    ``SMART_MATERIAL`` -> ``smartmaterial``, ``BASE_MATERIAL`` -> ``basematerial``,
    ``COLOR_LUT`` -> ``colorlut``. Passing ``u:smart_material`` silently matches
    nothing rather than erroring, so callers may use either spelling here.
    """
    return usage.strip().lower().replace("_", "").replace(" ", "")


def _resource_from_params(params: dict[str, Any], key: str) -> Any:
    """Resolve a resource from either a full URL or a shelf search by name."""
    url = params.get(f"{key}_url")
    if url:
        return resource.ResourceID.from_url(url)

    name = params.get(f"{key}_name")
    if not name:
        raise OpError(
            f"Provide either {key}_url or {key}_name.", kind="bad_params"
        )

    usage = params.get(f"{key}_usage")
    usage_query = f"u:{_normalize_usage(usage)}" if usage else ""

    # Resources backed by .sbsar files are named "<file>/<graph>" (e.g.
    # "mg_dripping_rust/mg_dripping_rust"), and the free-text query does not
    # reliably match that. Resolve against the usage-filtered list instead, so
    # a caller can say "mg_dripping_rust", "Metal Edge Wear" or the full name.
    candidates = resource.search(usage_query) if usage_query else []
    wanted = name.strip().lower()

    def entry_names(res: Any) -> list[str]:
        full = res.identifier().name
        return [full.lower(), full.split("/")[-1].lower()]

    for predicate in (
        lambda res: wanted in entry_names(res),
        lambda res: any(wanted == n.replace("_", " ") for n in entry_names(res)),
        lambda res: any(wanted in n for n in entry_names(res)),
    ):
        hits = [res for res in candidates if predicate(res)]
        if hits:
            return hits[0].identifier()

    # Fall back to the text query, which does match display names / tags.
    query = f"{usage_query} {name}".strip()
    matches = resource.search(query)
    if matches:
        return matches[0].identifier()

    available = sorted({res.identifier().name.split("/")[-1] for res in candidates})[:40]
    raise OpError(
        f"No resource matching {name!r}"
        + (f" with usage {usage!r}" if usage else "")
        + (f". Available: {', '.join(available)}" if available else "."),
        kind="unknown_resource",
    )


# ---------------------------------------------------------------------------
# bridge / application
# ---------------------------------------------------------------------------


def _features() -> list[str]:
    """What this plugin build offers beyond plain ops, so a client can adapt to an older one."""
    import importlib.util

    feats = ["restrict", "policy", "reload", "unsupported_errors"]
    for name in ("sandbox", "selftest"):
        try:
            if importlib.util.find_spec(f"{__package__}.{name}") is not None:
                feats.append(name)
        except (ImportError, ValueError):
            pass
    return feats


@op("bridge.ping")
def bridge_ping(params: dict[str, Any]) -> dict[str, Any]:
    return {"pong": True, "ops": op_names(), "features": _features()}


# ---------------------------------------------------------------------------
# safety policy: what this connection may do (see policy.py)
# ---------------------------------------------------------------------------


@op("bridge.restrict")
def bridge_restrict(params: dict[str, Any]) -> dict[str, Any]:
    """Tighten this connection's policy (never loosen it): ``exec`` off | restricted | full,
    ``read_roots`` / ``write_roots`` lists of folders ("<project>", "<temp>", "<mcp_home>"
    and "~" allowed). A part that would loosen the policy is ignored and listed."""
    from . import policy

    session = policy.current_session()
    if session is None:
        raise OpError("bridge.restrict applies to a client connection; none is active.",
                      kind="bad_request")
    try:
        wanted = policy.from_params({"exec": params.get("exec"),
                                     "read_roots": params.get("read_roots"),
                                     "write_roots": params.get("write_roots")})
    except policy.PolicyError as exc:
        raise OpError(str(exc), kind=exc.kind) from exc
    before = session.policy
    after = before.tighten(wanted)
    ignored = []
    rank = policy.EXEC_MODES.index
    if params.get("exec") and rank(wanted.exec_mode) > rank(before.exec_mode):
        ignored.append(f"exec {wanted.exec_mode} (this connection is already {before.exec_mode})")
    for label, asked, now in (("read_roots", wanted.read_roots, after.read_roots),
                              ("write_roots", wanted.write_roots, after.write_roots)):
        for root in asked or ():
            if now is not None and root not in now:
                ignored.append(f"{label} {root} (only the part inside the folders "
                               "already allowed applies)")
    session.policy = after
    return {"effective": after.describe(), "ignored": ignored}


@op("bridge.policy")
def bridge_policy(params: dict[str, Any]) -> dict[str, Any]:
    """The plugin's base policy and the one this connection runs under."""
    from . import policy

    out = {"base": policy.base().describe(), "effective": policy.effective().describe()}
    try:
        from . import sinks

        out["sinks"] = sinks.describe()  # Painter functions whose file arguments are checked
    except ImportError:
        pass
    return out


@op("bridge.reload")
def bridge_reload(params: dict[str, Any]) -> dict[str, Any]:
    """Reload the plugin from disk (after reinstalling it), without python.exec. Scheduled on a
    timer because the reload tears down the server answering this request; reconnect after.
    The reload waits until no request is running: one that lets Qt run timers (a bake, a
    paint pump) must finish under the plugin and policy it started with."""
    from PySide6 import QtCore

    from . import policy

    give_up = time.monotonic() + RELOAD_WAIT_SECONDS

    def _reload() -> None:
        if policy.current_session() is not None:
            if time.monotonic() < give_up:
                QtCore.QTimer.singleShot(200, _reload)
            else:
                _log_warning("bridge.reload gave up: a request was still running after "
                             f"{RELOAD_WAIT_SECONDS:.0f} s. Call bridge.reload again.")
            return

        import importlib

        import substance_painter_plugins

        module = importlib.import_module(__package__)
        substance_painter_plugins.reload_plugin(module)

    QtCore.QTimer.singleShot(200, _reload)
    return {"scheduled": True}


#: How long a scheduled reload waits for running requests to finish before it gives up.
RELOAD_WAIT_SECONDS = 300.0


def _log_warning(message: str) -> None:
    try:
        import substance_painter.logging as splog

        splog.warning(f"[substance_painter_mcp_bridge] {message}")
    except Exception:  # noqa: BLE001 - logging must never fail the caller
        print(f"[substance_painter_mcp_bridge] {message}")


@op("app.info")
def app_info(params: dict[str, Any]) -> dict[str, Any]:
    """Versions, whether a project is open, and Painter's recent warnings and errors (read
    from its log file, since the project began opening; painterlog)."""
    return {
        "painter_version": marshal.value(application.version()),
        "api_version": marshal.value(application.version_info()),
        "project_open": project.is_open(),
        **painterlog.summary(),
    }


# ---------------------------------------------------------------------------
# project
# ---------------------------------------------------------------------------


#: The template the bridge last created a project from. Painter reports a project created
#: from a template as being at the template's path (and read only) until it is saved somewhere,
#: so the template path must never be taken for the project's own file. Cleared on open, close
#: and save_as.
_session: dict[str, Any] = {"template": None}


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _project_file() -> tuple[str | None, str | None]:
    """(the .spp the open project is saved as, the template it was made from while unsaved).

    The saved path is None for a project that has never been saved: Painter reports either no
    path or, for a project made from a template, the template's .spt (projects are .spp).
    """
    path = _try(project.file_path)
    path = str(path) if path else None
    template = _session["template"]
    if path and (path.lower().endswith(".spt") or (template and _same_file(path, template))):
        return None, template or path
    return path, (template if path is None else None)


def saved_project_path() -> str | None:
    """The open project's .spp, or None when it has never been saved."""
    return _project_file()[0] if _try(project.is_open) else None


def _needs_saving() -> bool:
    """Unsaved changes; an unreadable answer counts as yes, so nothing is closed unsaved."""
    dirty = _try(project.needs_saving)
    return True if dirty is None else bool(dirty)


@op("project.info")
def project_info(params: dict[str, Any]) -> dict[str, Any]:
    """The open project. file_path is the .spp it is saved as: null (never_saved) for a project
    not saved yet, whose template is reported separately and whose name is null until saved."""
    if not project.is_open():
        return {"open": False, **painterlog.summary()}

    saved, template = _project_file()
    info: dict[str, Any] = {
        "open": True,
        "file_path": saved,
        "never_saved": saved is None,
        "name": marshal.value(_try(project.name)) if saved or not template else None,
        "mesh_path": marshal.value(_try(project.last_imported_mesh_path)),
        "needs_saving": marshal.value(_try(project.needs_saving)),
    }
    if template:
        info["template"] = template
    info["texture_sets"] = [
        {
            "name": _tsname(ts),
            "resolution": marshal.value(_try(ts.get_resolution)),
        }
        for ts in textureset.all_texture_sets()
    ]
    info.update(painterlog.summary())     # e.g. a mesh polygon Painter could not triangulate
    return info


@op("project.status")
def project_status(params: dict[str, Any]) -> dict[str, Any]:
    """Report whether the project is loaded far enough to be worked on.

    ``project.create`` and ``project.open`` return before the project is
    actually usable - texture sets in particular appear only once Painter
    enters the edition state. The bridge cannot block waiting for this, because
    the load runs on the same Qt event loop that serves these requests, so the
    client polls this op instead.
    """
    is_open = project.is_open()
    busy = bool(_try(project.is_busy))
    in_edition = bool(_try(project.is_in_edition_state))

    texture_sets: list[str] = []
    if is_open and in_edition:
        try:
            texture_sets = [_tsname(ts) for ts in textureset.all_texture_sets()]
        except Exception:  # noqa: BLE001 - still loading
            texture_sets = []

    return {
        "open": is_open,
        "busy": busy,
        "in_edition": in_edition,
        "texture_sets": texture_sets,
        "ready": is_open and in_edition and not busy and bool(texture_sets),
    }


def _busy_reason() -> str | None:
    """What keeps the open project from being closed now, if anything."""
    from .projectops import _reload
    from .setops import queue_busy

    if _bake_state["running"] or queue_busy():
        return "a bake is running"
    if _reload["running"]:
        return "a mesh reload is running"
    if _try(project.is_busy):
        return "Painter is busy (baking, exporting, saving or loading)"
    from .eventops import pending_jobs

    jobs = pending_jobs()
    if jobs:
        # a queued layer edit or export would otherwise run on the next project
        return (f"background job(s) are queued or running: {', '.join(jobs[:5])}"
                f"{' and more' if len(jobs) > 5 else ''} (painter_jobs: wait for them, or "
                "cancel the queued ones)")
    return None


def _close_project(save: bool = False, discard: bool = False) -> dict[str, Any]:
    """Close the open project without ever losing unsaved changes by accident: with changes
    it refuses unless ``save`` (save to its own .spp first) or ``discard``."""
    if save and discard:
        raise OpError("Pass save or discard, not both.", kind="bad_params")
    busy = _busy_reason()
    if busy:
        raise OpError(f"Cannot close the project while {busy}. Wait for it to finish "
                      "(painter_wait_idle) and try again.", kind="busy")
    dirty = _needs_saving()
    saved, _template = _project_file()
    if dirty and not (save or discard):
        raise OpError("The project has unsaved changes. Save it first (painter_save_project), or "
                      "close with save=true to save it to its file or discard=true to lose the "
                      "changes.", kind="unsaved_changes")
    if dirty and save:
        if saved is None:
            raise OpError("The project has never been saved, so there is no file to save it to. "
                          "Save it with painter_save_project(file_path=\"...spp\") first, or "
                          "close it with discard to lose the changes.", kind="no_save_path")
        project.save()
        if _needs_saving():
            raise OpError("Saving did not finish, so the project was left open.",
                          kind="save_failed")
    native.invalidate_mesh()
    project.close()
    _session["template"] = None
    return {"file_path": saved, "saved": bool(dirty and save),
            "discarded_changes": bool(dirty and discard)}


_CLOSE_CURRENT = ("refuse", "save", "discard")


def _make_room(close_current: Any) -> dict[str, Any] | None:
    """Close the open project before project.create / project.open, as ``close_current``
    says: refuse (default), save (save to its own .spp, then close) or discard."""
    mode = str(close_current or "refuse").strip().lower()
    if mode not in _CLOSE_CURRENT:
        raise OpError(f"close_current is one of {', '.join(_CLOSE_CURRENT)}, not "
                      f"{close_current!r}.", kind="bad_params")
    if not project.is_open():
        return None
    if mode == "refuse":
        saved, _template = _project_file()
        what = saved or "a project that has never been saved"
        changes = ", with unsaved changes" if _needs_saving() else ""
        raise OpError(f"A project is already open ({what}{changes}). Pass close_current=\"save\" "
                      "to save it and close it first, or close_current=\"discard\" to close it "
                      "without saving.", kind="project_already_open")
    return _close_project(save=mode == "save", discard=mode == "discard")


def _require_file(path: Any, label: str) -> str:
    if not Path(str(path)).is_file():
        raise OpError(f"{label} not found: {path}", kind="bad_params")
    return str(path)


@op("project.create")
def project_create(params: dict[str, Any]) -> dict[str, Any]:
    """Create a project from a mesh. Settings (all optional): normal_map_format (OpenGL |
    DirectX), tangent_space_mode (PerVertex | PerFragment), project_workflow (Default | UVTile
    for UDIMs | TextureSetPerUVTile), default_texture_resolution, import_cameras,
    mesh_unit_scale, default_save_path, export_path, auto_unwrap (true or options), usd /
    gltf import options, mesh_map_file_paths, template_file_path. close_current: what to do
    with a project that is already open (refuse | save | discard; default refuse)."""
    native.invalidate_mesh()
    # everything is checked before an open project is closed to make room
    mesh = _require_file(require(params, "mesh_file_path"), "Mesh file")
    template = params.get("template_file_path")
    if template:
        template = os.path.abspath(_require_file(template, "Template file"))
    try:
        settings, applied, notes = projectsettings.create_settings(
            project, mesh,
            normal_map_format=params.get("normal_map_format"),
            tangent_space_mode=params.get("tangent_space_mode"),
            project_workflow=params.get("project_workflow"),
            default_texture_resolution=params.get("default_texture_resolution"),
            import_cameras=params.get("import_cameras"),
            mesh_unit_scale=params.get("mesh_unit_scale"),
            default_save_path=params.get("default_save_path"),
            export_path=params.get("export_path"),
            auto_unwrap=params.get("auto_unwrap"),
            usd=params.get("usd"),
            gltf=params.get("gltf"),
        )
    except projectsettings.SettingsError as exc:
        raise OpError(str(exc), kind="bad_params") from exc
    maps = params.get("mesh_map_file_paths") or []
    missing = [m for m in maps if not Path(m).is_file()]
    if missing:
        raise OpError(f"Mesh map files not found: {missing}", kind="bad_params")

    closed = _make_room(params.get("close_current"))
    _try(lambda: painterlog.mark(f"the bridge began creating this project from {Path(mesh).name}"))
    project.create(
        mesh_file_path=mesh,
        mesh_map_file_paths=maps,
        template_file_path=template,
        settings=settings,
    )
    _session["template"] = template or None
    out = project_info({})
    out["settings"] = applied
    if notes:
        out["notes"] = notes
    if closed:
        out["closed_previous"] = closed
    return out


@op("project.open")
def project_open(params: dict[str, Any]) -> dict[str, Any]:
    """Open a .spp. close_current: what to do with a project that is already open (refuse |
    save | discard; default refuse)."""
    native.invalidate_mesh()
    path = _require_file(require(params, "file_path"), "Project file")
    closed = _make_room(params.get("close_current"))
    _try(lambda: painterlog.mark(f"the bridge began opening {Path(path).name}"))
    project.open(path)
    _session["template"] = None
    out = project_info({})
    if closed:
        out["closed_previous"] = closed
    return out


@op("project.save")
def project_save(params: dict[str, Any]) -> dict[str, Any]:
    """Save to the project's own .spp, or to file_path (a .spp; mode Full | Incremental). A
    project that has never been saved (e.g. made from a template) needs file_path."""
    _require_project()
    path = params.get("file_path")
    if path:
        if str(path).lower().endswith(".spt"):
            raise OpError("Projects are saved as .spp. To write a template use "
                          "painter_project_file (action save_template).", kind="bad_params")
        # ProjectSaveMode is Full | Incremental - there is no "Overwrite".
        mode = params.get("mode", "Full")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        project.save_as(path, _enum_member(project.ProjectSaveMode, mode, "save mode"))
        _session["template"] = None
    else:
        saved, template = _project_file()
        if saved is None:
            made = f" (it was made from the template {template})" if template else ""
            raise OpError(f"This project has never been saved{made}, so it has no file of its own "
                          "to save to. Pass file_path, a .spp to save it as.", kind="no_save_path")
        project.save()
    saved, _template = _project_file()
    return {"saved": True, "file_path": saved or (os.path.abspath(path) if path else None)}


@op("project.close")
def project_close(params: dict[str, Any]) -> dict[str, Any]:
    """Close the project. With unsaved changes it refuses unless save (save to its own .spp
    first; a project never saved must be saved with a file_path first) or discard."""
    _require_project()
    out = _close_project(save=bool(params.get("save")), discard=bool(params.get("discard")))
    return {"open": False, **out}


# ---------------------------------------------------------------------------
# resources
# ---------------------------------------------------------------------------


@op("resource.search")
def resource_search(params: dict[str, Any]) -> dict[str, Any]:
    """Search the shelves.

    ``usage`` maps onto Painter's shelf query syntax (``u:smart_material``),
    which is how the client finds e.g. every rust smart material without
    knowing shelf layout.
    """
    query = params.get("query", "")
    usage = params.get("usage")
    if usage:
        query = f"u:{_normalize_usage(usage)} {query}".strip()

    limit = int(params.get("limit", 100))
    results = resource.search(query)
    return {
        "query": query,
        "total": len(results),
        "truncated": len(results) > limit,
        "resources": [marshal.resource_obj(r) for r in results[:limit]],
    }


# ---------------------------------------------------------------------------
# baking
# ---------------------------------------------------------------------------

#: Baking is asynchronous in API 0.3.5 (there is no synchronous ``bake``), so
#: the bridge tracks progress via events and the client polls ``baking.status``.
_bake_state: dict[str, Any] = {
    "running": False,
    "progress": 0.0,
    "status": None,
    "texture_set": None,
}
_bake_stop_source: Any = None
_bake_ui_mode: dict[str, Any] = {}  # the UI mode painter_bake started from, to go back to
_events_connected = False


def _on_bake_progress(event: Any) -> None:
    _bake_state["progress"] = float(getattr(event, "progress", 0.0))


def _on_bake_ended(event: Any) -> None:
    _bake_state["running"] = False
    _bake_state["progress"] = 1.0
    _bake_state["status"] = marshal.value(getattr(event, "status", None))
    if _bake_ui_mode.get("before") is not None:  # a painter_bake bake, not a queue's
        project.execute_when_not_busy(_leave_baking_mode)


def _leave_baking_mode() -> None:
    from .setops import return_ui_mode

    _bake_state["ui_mode"] = return_ui_mode(_bake_ui_mode.pop("before", None))


def _close_event() -> Any:
    """The event Painter sends when a project closes: ProjectClosed if this Painter has it,
    else ProjectAboutToClose."""
    return getattr(spevent, "ProjectClosed", None) or getattr(spevent, "ProjectAboutToClose", None)


def _on_project_closed(_evt: Any) -> None:
    """Lines Painter logs from now on belong to the next project (painterlog)."""
    _try(lambda: painterlog.mark("the previous project was closed"))


def connect_events() -> None:
    """Subscribe to Painter's baking events and project closes. Called once at plugin start."""
    global _events_connected
    if _events_connected:
        return
    spevent.DISPATCHER.connect_strong(spevent.BakingProcessProgress, _on_bake_progress)
    spevent.DISPATCHER.connect_strong(spevent.BakingProcessEnded, _on_bake_ended)
    closed = _close_event()
    if closed is not None:
        spevent.DISPATCHER.connect_strong(closed, _on_project_closed)
    if not painterlog.has_mark() and not _try(project.is_open):
        _try(lambda: painterlog.mark("the bridge started (no project was open)"))
    _events_connected = True


def disconnect_events() -> None:
    global _events_connected
    if not _events_connected:
        return
    spevent.DISPATCHER.disconnect(spevent.BakingProcessProgress, _on_bake_progress)
    spevent.DISPATCHER.disconnect(spevent.BakingProcessEnded, _on_bake_ended)
    closed = _close_event()
    if closed is not None:
        _try(lambda: spevent.DISPATCHER.disconnect(closed, _on_project_closed))
    _events_connected = False


@op("baking.get_parameters")
def baking_get_parameters(params: dict[str, Any]) -> dict[str, Any]:
    """Introspect baking parameters.

    The high-poly mesh path and cage//distance settings are not dedicated
    methods in this API version — they are string-keyed entries in the common
    parameter dict, so they are discovered here rather than hardcoded.
    """
    ts = _texture_set(params.get("texture_set"))
    bake_params = baking.BakingParameters.from_texture_set(ts)

    out: dict[str, Any] = {
        "texture_set": _tsname(ts),
        "common": marshal.properties(bake_params.common()),
        "enabled_bakers": marshal.value(bake_params.get_enabled_bakers()),
        "curvature_method": marshal.value(_try(bake_params.get_curvature_method)),
    }

    usage_name = params.get("baker")
    if usage_name:
        usage = _enum_member(baking.MeshMapUsage, usage_name, "mesh map usage")
        out["baker"] = {
            "usage": usage_name,
            "properties": marshal.properties(bake_params.baker(usage)),
        }
    return out


def _as_file_url(value: Any) -> Any:
    """Convert a filesystem path to a ``file:///`` URL.

    Baking's File/FileList parameters (``HipolyMesh``, ``CageMesh``) require a
    URL. A plain path is accepted without complaint and reads back unchanged,
    but the bake then silently produces nothing for every map that needs the
    high poly while still reporting ``BakingStatus.Success``. Normalising here
    turns that silent failure into a non-issue.
    """
    if not isinstance(value, str) or not value.strip():
        return value

    parts = [p.strip() for p in value.split(";") if p.strip()]
    urls = [p if "://" in p else Path(p).absolute().as_uri() for p in parts]
    return ";".join(urls)


def _coerce_common_value(prop_obj: Any, value: Any) -> Any:
    """Adapt a caller-supplied value to what the property expects."""
    widget = _try(getattr(prop_obj, "widget_type", None))
    if widget in ("File", "FileList"):
        return _as_file_url(value)
    return value


@op("baking.set_parameters")
def baking_set_parameters(params: dict[str, Any]) -> dict[str, Any]:
    """Set baking parameters by string key.

    ``common`` and ``baker`` values are matched against the Property objects
    returned by ``BakingParameters``; unknown keys are reported rather than
    silently ignored, since a silently dropped high-poly path is exactly the
    kind of failure that wastes a bake.
    """
    ts = _texture_set(params.get("texture_set"))
    bake_params = baking.BakingParameters.from_texture_set(ts)

    updates: dict[Any, Any] = {}
    unknown: list[str] = []

    common_props = bake_params.common()
    for key, value in (params.get("common") or {}).items():
        if key in common_props:
            updates[common_props[key]] = _coerce_common_value(common_props[key], value)
        else:
            unknown.append(f"common.{key}")

    for usage_name, values in (params.get("baker") or {}).items():
        usage = _enum_member(baking.MeshMapUsage, usage_name, "mesh map usage")
        baker_props = bake_params.baker(usage)
        for key, value in (values or {}).items():
            if key in baker_props:
                updates[baker_props[key]] = value
            else:
                unknown.append(f"{usage_name}.{key}")

    if unknown:
        raise OpError(
            "Unknown baking parameter keys: "
            + ", ".join(unknown)
            + ". Call baking.get_parameters to list valid keys.",
            kind="bad_params",
        )

    if updates:
        baking.BakingParameters.set(updates)

    if "enabled_bakers" in params:
        usages = [
            _enum_member(baking.MeshMapUsage, name, "mesh map usage")
            for name in params["enabled_bakers"]
        ]
        bake_params.set_enabled_bakers(usages)

    if "curvature_method" in params:
        bake_params.set_curvature_method(
            _enum_member(baking.CurvatureMethod, params["curvature_method"], "curvature method")
        )

    return baking_get_parameters({"texture_set": _tsname(ts)})


@op("baking.bake")
def baking_bake(params: dict[str, Any]) -> dict[str, Any]:
    """Start an asynchronous bake. Poll ``baking.status`` for completion."""
    global _bake_stop_source

    from .setops import _connect, bake_starting, queue_busy, ui_mode

    if _bake_state["running"] or queue_busy():
        raise OpError(
            "A bake is already running (or a bake queue between two sets).",
            kind="bake_in_progress",
        )

    ts = _texture_set(params.get("texture_set"))
    _bake_state.update(
        {"running": True, "progress": 0.0, "status": None, "texture_set": _tsname(ts)}
    )
    _bake_state.pop("ui_mode", None)
    _bake_ui_mode["before"] = ui_mode()
    _connect()  # follows the bake's start and progress, for a later cancel
    bake_starting()
    try:
        _bake_stop_source = baking.bake_async(ts)
    except Exception:
        _bake_state["running"] = False
        _bake_ui_mode.pop("before", None)
        raise
    return {"started": True, "texture_set": _tsname(ts)}


@op("baking.status")
def baking_status(params: dict[str, Any]) -> dict[str, Any]:
    return dict(_bake_state)


@op("baking.cancel")
def baking_cancel(params: dict[str, Any]) -> dict[str, Any]:
    """Stop the running painter_bake. The stop is sent once Painter has really started the
    bake (a stop sent at once wedged Painter 12.2's bake for good)."""
    if not _bake_state["running"] or _bake_stop_source is None:
        return {"cancelled": False, "reason": "no bake running"}
    from .setops import request_stop

    return {"cancelled": True, **request_stop(_bake_stop_source)}


# ---------------------------------------------------------------------------
# layer stack
# ---------------------------------------------------------------------------


@op("layers.tree")
def layers_tree(params: dict[str, Any]) -> dict[str, Any]:
    stack = _stack(params.get("texture_set"), params.get("stack_name"))
    deep = bool(params.get("deep", True))
    roots = layerstack.get_root_layer_nodes(stack)
    from .stackops import MASK_PAINT_NOTE, any_may_hold_paint, mask_out, mask_paint

    def masks(node: Any, d: dict[str, Any]) -> None:
        """Each layer's mask: background, enabled, and whether it may hold paint."""
        if d.get("has_mask"):
            d["mask"] = {**(mask_out(node) or {}), **(mask_paint(node) or {})}
        if isinstance(node, layerstack.GroupLayerNode):
            for child, cd in zip(_try(node.sub_layers) or [], d.get("sub_layers") or []):
                masks(child, cd)

    layers = []
    for n in roots:
        d = marshal.node(n, deep=deep)
        masks(n, d)
        layers.append(d)
    out: dict[str, Any] = {"layers": layers}
    if any_may_hold_paint(layers):
        out["mask_note"] = MASK_PAINT_NOTE
    return out


@op("layers.get")
def layers_get(params: dict[str, Any]) -> dict[str, Any]:
    node = _node(require(params, "uid"))
    return marshal.node(node, deep=bool(params.get("deep", True)))


def _insert(kind: str, params: dict[str, Any]) -> Any:
    _require_project()
    position = _insert_position(params)
    if kind == "fill":
        return layerstack.insert_fill(position)
    if kind == "paint":
        return layerstack.insert_paint(position)
    if kind == "group":
        return layerstack.insert_group(position)
    raise OpError(f"Unknown layer kind {kind!r}", kind="bad_params")


@op("layers.insert_fill")
def layers_insert_fill(params: dict[str, Any]) -> dict[str, Any]:
    node = _insert("fill", params)
    if params.get("name"):
        node.set_name(params["name"])
    return marshal.node(node)


@op("layers.insert_paint")
def layers_insert_paint(params: dict[str, Any]) -> dict[str, Any]:
    node = _insert("paint", params)
    if params.get("name"):
        node.set_name(params["name"])
    return marshal.node(node)


@op("layers.insert_group")
def layers_insert_group(params: dict[str, Any]) -> dict[str, Any]:
    node = _insert("group", params)
    if params.get("name"):
        node.set_name(params["name"])
    return marshal.node(node)


@op("layers.insert_smart_mask")
def layers_insert_smart_mask(params: dict[str, Any]) -> dict[str, Any]:
    _require_project()
    params.setdefault("mask_usage", "smart_mask")
    rid = _resource_from_params(params, "mask")
    position = _insert_position(params)
    nodes = layerstack.insert_smart_mask(position, rid)
    return {"nodes": [marshal.node(n) for n in nodes]}


@op("layers.insert_generator_effect")
def layers_insert_generator_effect(params: dict[str, Any]) -> dict[str, Any]:
    _require_project()
    params.setdefault("generator_usage", "generator")
    rid = _resource_from_params(params, "generator")
    position = _insert_position(params)
    node = layerstack.insert_generator_effect(position, rid)
    if params.get("name"):
        node.set_name(params["name"])
    return marshal.node(node)


@op("layers.insert_filter_effect")
def layers_insert_filter_effect(params: dict[str, Any]) -> dict[str, Any]:
    _require_project()
    params.setdefault("filter_usage", "filter")
    rid = _resource_from_params(params, "filter")
    position = _insert_position(params)
    node = layerstack.insert_filter_effect(position, rid)
    if params.get("name"):
        node.set_name(params["name"])
    return marshal.node(node)


@op("layers.insert_levels_effect")
def layers_insert_levels_effect(params: dict[str, Any]) -> dict[str, Any]:
    """Insert a levels effect and optionally set its curve.

    Useful for pushing contrast or crushing blacks on a channel — e.g. turning
    a flat mid-grey albedo into a graphic two-tone.

    ``levels`` accepts either scalars (mono) or 3-lists (RGB) for
    ``input_min``, ``input_max``, ``gamma``, ``output_min``, ``output_max``,
    plus a boolean ``clamp``.
    """
    _require_project()
    position = _insert_position(params)
    node = layerstack.insert_levels_effect(position)
    if params.get("name"):
        node.set_name(params["name"])

    values = params.get("levels")
    if values:
        if not isinstance(values, dict):
            raise OpError("'levels' must be an object.", kind="bad_params")
        current = node.get_parameters()
        rgb = isinstance(getattr(current, "input_min", None), tuple | list)
        kwargs: dict[str, Any] = {}
        for key in ("input_min", "input_max", "gamma", "output_min", "output_max"):
            if key not in values:
                continue
            val = values[key]
            if rgb:
                kwargs[key] = tuple(float(v) for v in val) if isinstance(val, list) \
                    else (float(val),) * 3
            else:
                kwargs[key] = float(val[0]) if isinstance(val, list) else float(val)
        if "clamp" in values:
            kwargs["clamp"] = bool(values["clamp"])
        for key, val in kwargs.items():
            setattr(current, key, val)
        node.set_parameters(current)

    return {**marshal.node(node), "levels": marshal.value(node.get_parameters())}


@op("layers.add_mask")
def layers_add_mask(params: dict[str, Any]) -> dict[str, Any]:
    node = _node(require(params, "uid"))
    background = _enum_member(
        layerstack.MaskBackground, params.get("background", "Black"), "mask background"
    )
    node.add_mask(background)
    return marshal.node(node, deep=True)


@op("layers.delete")
def layers_delete(params: dict[str, Any]) -> dict[str, Any]:
    """Delete a layer or effect node. Deleting a group removes its contents."""
    uids = params.get("uids")
    if uids is None:
        uids = [require(params, "uid")]
    if not isinstance(uids, list):
        raise OpError("'uids' must be a list of node ids.", kind="bad_params")

    deleted = []
    for uid in uids:
        node = _node(uid)
        name = str(_try(node.get_name))
        entry: dict[str, Any] = {"uid": int(uid), "name": name}
        inner = _sub_layer_uids(node)
        if inner:
            entry["layers_inside"] = inner      # gone with the group (the server tracks some)
        stackwatch.delete(node)
        deleted.append(entry)
    return {"deleted": deleted}


def _sub_layer_uids(node: Any) -> list[int]:
    """uids of every layer inside a group, at any depth."""
    out: list[int] = []
    todo = list(_try(node.sub_layers) or []) if isinstance(node, layerstack.GroupLayerNode) else []
    while todo:
        n = todo.pop()
        out.append(int(n.uid()))
        if isinstance(n, layerstack.GroupLayerNode):
            todo += list(_try(n.sub_layers) or [])
    return sorted(out)


@op("layers.set")
def layers_set(params: dict[str, Any]) -> dict[str, Any]:
    """Set common node attributes: name, visibility, opacity, blending mode."""
    node = _node(require(params, "uid"))

    channel = None
    if params.get("channel"):
        channel = _enum_member(textureset.ChannelType, params["channel"], "channel type")

    if "name" in params:
        node.set_name(params["name"])
    if "visible" in params:
        node.set_visible(bool(params["visible"]))

    # Outside a mask stack Painter requires an explicit channel for opacity and
    # blending; it raises a bare ValueError that does not say which argument is
    # missing, so the requirement is spelled out here instead.
    needs_channel = ("opacity" in params or "blending_mode" in params) and channel is None
    if needs_channel and not _try(node.is_in_mask_stack):
        raise OpError(
            "Setting opacity or blending mode on a layer requires a 'channel' "
            "(e.g. BaseColor, Roughness, Metallic, Normal, Height). Only nodes "
            "in a mask stack can be set without one.",
            kind="channel_required",
        )

    if "opacity" in params:
        node.set_opacity(float(params["opacity"]), channel)
    if "blending_mode" in params:
        node.set_blending_mode(
            _enum_member(layerstack.BlendingMode, params["blending_mode"], "blending mode"),
            channel,
        )
    return marshal.node(node)


# ---------------------------------------------------------------------------
# sources — the tunable parameters of generators and smart-material layers
# ---------------------------------------------------------------------------


def _coerce_to_current(prop_obj: Any, value: Any) -> Any:
    """Match a supplied number to the numeric type the property already holds.

    Substance sliders may be int- or float-typed and nothing in the exposed
    metadata distinguishes them, so passing 7.0 to an int slider fails with a
    bare "expected <int32> but got <float>". Coercing against the current value
    means the obvious call works.
    """
    current = _try(getattr(prop_obj, "value", None))
    # bool is a subclass of int; never coerce toggles.
    if isinstance(current, bool) or isinstance(value, bool):
        return value
    if not isinstance(current, int | float) or not isinstance(value, int | float):
        return value
    return int(round(value)) if isinstance(current, int) else float(value)


def _tunable_source(node: Any) -> Any:
    """Return the parameterised substance behind a node.

    Generator and filter effects expose their substance through ``get_source()``
    while fill layers/effects use ``get_material_source()``. Generators are the
    ones that matter most here (edge wear, dirt, curvature masks), so both
    paths are supported rather than only the fill case.
    """
    if isinstance(node, (layerstack.GeneratorEffectNode, layerstack.FilterEffectNode)):
        source = node.get_source()
    elif isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode)):
        source = node.get_material_source()
    else:
        raise OpError(
            f"Node type {node.get_type()} has no tunable substance parameters. "
            "Expected a generator, filter, or fill node.",
            kind="no_source",
        )

    if source is None:
        raise OpError("Node has no source assigned.", kind="no_source")
    if not hasattr(source, "get_properties"):
        raise OpError(
            "Node's source is not a substance and has no tunable parameters "
            f"(got {type(source).__name__}).",
            kind="no_source",
        )
    return source


_last_import_ms = 0


def import_name(file_path: str, name: str | None = None, keep_name: bool = False) -> str | None:
    """Resource name for an import. Re-importing under a name the project already holds
    leaves layers that use it on a spinner (P10), so every import gets a fresh name: the
    given name, else the file's name without extension (what Painter would pick), plus a
    millisecond suffix, never the same twice. The suffix is always added: Painter offers no
    dependable way to ask whether a project already embeds a resource of that name.
    ``keep_name``: the given name as is (no name: Painter derives one from the file)."""
    global _last_import_ms
    if keep_name:
        return name or None
    base = name or re.split(r"[\\/]", str(file_path))[-1].rsplit(".", 1)[0] or "resource"
    _last_import_ms = max(int(time.time() * 1000), _last_import_ms + 1)
    return f"{base}_{_last_import_ms}"


def _fresh_name(params: dict[str, Any]) -> str | None:
    return import_name(
        params.get("file_path") or "", params.get("name"), bool(params.get("keep_name"))
    )


@op("resource.import")
def resource_import(params: dict[str, Any]) -> dict[str, Any]:
    """Import a file into the project as a resource.

    Needed before a bitmap can be used as a fill layer's source — ``set_source``
    takes a ResourceID, not a file path.
    """
    _require_project()
    file_path = require(params, "file_path")
    usage_name = params.get("usage", "TEXTURE")
    usage = _enum_member(resource.Usage, usage_name.upper(), "resource usage")

    session = bool(params.get("session", False))
    importer = resource.import_session_resource if session else resource.import_project_resource
    imported = importer(file_path, usage, _fresh_name(params), params.get("group"))
    return marshal.resource_obj(imported)


@op("layers.set_fill_source")
def layers_set_fill_source(params: dict[str, Any]) -> dict[str, Any]:
    """Set a fill layer/effect channel's source to a bitmap or a uniform colour.

    This is how a pre-baked albedo becomes the base layer instead of being
    repainted from scratch.

    Provide exactly one of:
      * ``file_path``  - imported as a project resource, then assigned
      * ``resource_url`` - an already-imported resource
      * ``color``      - [r, g, b], components in 0..1
    """
    node = _node(require(params, "uid"))
    if not isinstance(node, layerstack.FillLayerNode | layerstack.FillEffectNode):
        raise OpError(
            f"Node {node.uid()} is a {node.get_type()}, not a fill layer or fill effect.",
            kind="bad_node_type",
        )

    channel_name = params.get("channel")
    channel = (
        _enum_member(textureset.ChannelType, channel_name, "channel type")
        if channel_name
        else None
    )

    if "color" in params:
        components = params["color"]
        # Color's 4th positional argument is color_space, not alpha - passing a
        # 4-component list would silently set a bogus colour space.
        if not isinstance(components, list) or len(components) != 3:
            raise OpError("'color' must be [r, g, b] with components in 0..1.", kind="bad_params")
        source: Any = colormanagement.Color(*[float(c) for c in components])
    elif params.get("resource_url"):
        source = resource.ResourceID.from_url(params["resource_url"])
    elif params.get("file_path"):
        usage = _enum_member(
            resource.Usage, params.get("usage", "TEXTURE").upper(), "resource usage"
        )
        imported = resource.import_project_resource(
            params["file_path"], usage, _fresh_name(params), params.get("group")
        )
        source = imported.identifier()
    else:
        raise OpError(
            "Provide one of 'file_path', 'resource_url' or 'color'.", kind="bad_params"
        )

    node.set_source(channel, source)
    return {
        "uid": node.uid(),
        "channel": channel_name,
        "source": marshal.value(_try(lambda: node.get_source(channel))),
    }


@op("source.get_parameters")
def source_get_parameters(params: dict[str, Any]) -> dict[str, Any]:
    """List a source's tunable parameters, with labels and value ranges.

    This is what makes conversational tuning possible: the client discovers
    that a rust generator exposes e.g. 'Dirt Level' rather than guessing.
    """
    node = _node(require(params, "uid"))
    source = _tunable_source(node)
    return {
        "uid": node.uid(),
        "resource": marshal.value(_try(lambda: source.resource_id)),
        "properties": marshal.properties(source.get_properties()),
        "presets": marshal.value(_try(source.get_preset_list)),
    }


@op("source.set_parameters")
def source_set_parameters(params: dict[str, Any]) -> dict[str, Any]:
    node = _node(require(params, "uid"))
    source = _tunable_source(node)
    values = require(params, "parameters")
    if not isinstance(values, dict):
        raise OpError("'parameters' must be an object.", kind="bad_params")

    known = source.get_properties()

    # Sliders may be int- or float-typed and the distinction is not visible from
    # the widget type, so 7.0 into an int slider fails with a bare type error.
    # Coerce against the property's current value instead of making callers guess.
    values = {
        key: _coerce_to_current(known[key], val) if key in known else val
        for key, val in values.items()
    }

    unknown = [key for key in values if key not in known]
    if unknown:
        raise OpError(
            "Unknown parameters: "
            + ", ".join(unknown)
            + ". Call source.get_parameters to list valid keys.",
            kind="bad_params",
        )

    source.set_parameters(values)
    return source_get_parameters({"uid": node.uid()})


@op("source.apply_preset")
def source_apply_preset(params: dict[str, Any]) -> dict[str, Any]:
    node = _node(require(params, "uid"))
    source = _tunable_source(node)
    source.apply_preset(require(params, "preset"))
    return source_get_parameters({"uid": node.uid()})


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


#: Painter needs a padding algorithm for every exported map, but supplying
#: ``exportParameters`` *replaces* the preset's defaults rather than merging with
#: them. Passing only fileFormat/sizeLog2 therefore drops padding and the whole
#: export fails with "padding algorithm could not be resolved" - an easy trap,
#: since the omitted key is not the one named in the error.
DEFAULT_PADDING_ALGORITHM = "infinite"


def _with_export_defaults(config: dict[str, Any]) -> dict[str, Any]:
    """Fill in export parameters that Painter requires but does not default."""
    entries = config.get("exportParameters")
    if not isinstance(entries, list):
        return config

    patched = []
    changed = False
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("parameters"), dict):
            parameters = entry["parameters"]
            if parameters and "paddingAlgorithm" not in parameters:
                entry = {**entry, "parameters": {
                    **parameters, "paddingAlgorithm": DEFAULT_PADDING_ALGORITHM,
                }}
                changed = True
        patched.append(entry)

    if not changed:
        return config
    return {**config, "exportParameters": patched}


@op("export.textures")
def export_textures(params: dict[str, Any]) -> dict[str, Any]:
    """Export texture maps.

    ``config`` is passed through to ``export_project_textures`` unchanged so
    the full export-preset schema stays available without this bridge having
    to model it.
    """
    _require_project()
    config = require(params, "config")
    if not isinstance(config, dict):
        raise OpError("'config' must be an object.", kind="bad_params")

    config = _with_export_defaults(config)
    result = export.export_project_textures(config)
    return {
        "status": marshal.value(_try(lambda: result.status)),
        "message": marshal.value(_try(lambda: result.message)),
        "textures": marshal.value(_try(lambda: result.textures)),
    }


@op("export.list_presets")
def export_list_presets(params: dict[str, Any]) -> dict[str, Any]:
    """List export presets.

    The built-in presets (including the glTF PBR one) are *not* shelf resources
    - ``resource.search("u:export")`` returns nothing. They come from
    ``export.list_predefined_export_presets()``. User-authored presets do live
    on the shelves, so both sources are merged here.
    """
    predefined = []
    for preset in _try(export.list_predefined_export_presets) or []:
        predefined.append(
            {
                "name": getattr(preset, "name", None),
                "url": getattr(preset, "url", None),
                "kind": "predefined",
            }
        )

    shelf = [
        {**marshal.resource_obj(r), "kind": "shelf"}
        for r in (_try(lambda: resource.search("u:exporttemplate")) or [])
    ]

    return {"presets": predefined + shelf, "total": len(predefined) + len(shelf)}


def _texture_set_info(names: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """Per texture set: document channels and baked mesh maps it really has (export names),
    whether it uses UV tiles, and its resolution. Maps it lacks are never put in a config,
    because one unresolvable map fails the whole export."""
    out: dict[str, dict[str, Any]] = {}
    for ts in textureset.all_texture_sets():
        name = str(_try(lambda ts=ts: _tsname(ts)) or ts)
        if names and name not in names:
            continue
        channels: list[str] = []
        try:
            for ch_type in ts.get_stack().all_channels():
                channels.append(exportcfg.doc_map_name(getattr(ch_type, "name", str(ch_type))))
        except Exception:  # noqa: BLE001 - layered materials: several stacks
            for st in _try(ts.all_stacks) or []:
                for ch_type in _try(st.all_channels) or {}:
                    n = exportcfg.doc_map_name(getattr(ch_type, "name", str(ch_type)))
                    if n not in channels:
                        channels.append(n)
        mesh_maps = []
        usage_enum = getattr(textureset, "MeshMapUsage", None)
        for map_name, member in exportcfg.MESH_MAPS.items():
            usage = getattr(usage_enum, member, None) if usage_enum is not None else None
            if usage is not None and _try(lambda u=usage: ts.get_mesh_map_resource(u)) is not None:
                mesh_maps.append(map_name)
        res = _try(ts.get_resolution)
        out[name] = {"channels": channels, "mesh_maps": mesh_maps,
                     "tiles": bool(_try(ts.has_uv_tiles)), "size": getattr(res, "width", None)}
    if names:
        missing = [n for n in names if n not in out]
        if missing:
            raise OpError(f"No texture set named {missing}. Have: {sorted(out) or 'none'}", kind="bad_params")
    return out


def _run_export(config: dict[str, Any]) -> tuple[str, str, list[str]]:
    result = export.export_project_textures(config)
    status = str(marshal.value(_try(lambda: result.status)))
    paths: list[str] = []
    for files in (_try(lambda: result.textures) or {}).values():
        paths += [str(p) for p in files]
    return status, str(_try(lambda: result.message) or ""), paths


@op("export.maps")
def export_maps(params: dict[str, Any]) -> dict[str, Any]:
    """Read back what Painter really computed: document channels ("basecolor", "roughness"..),
    baked mesh maps ("mesh:ambient_occlusion", "mesh:curvature", "mesh:position"..) and
    converted maps ("virtual:Normal_OpenGL") as small PNGs, for the server's surface engine.
    ``format`` / ``bit_depth``: for every map (default png; height, position and world-space
    normals at the format's deepest depth, the rest at its first). Each written file's depth
    is read back from its header and checked."""
    import time

    from . import imagehead

    _require_project()
    t0 = time.time()
    maps = params.get("maps") or ["basecolor", "roughness", "metallic", "height",
                                  "mesh:ambient_occlusion", "mesh:curvature"]
    size = int(params.get("size", 1024))
    out_dir = params.get("out_dir") or str(Path(tempfile.gettempdir()) / "substance_painter_mcp_readback")
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    info = _texture_set_info(params.get("texture_sets"))
    fmt, bits = params.get("format"), params.get("bit_depth")
    try:
        config, expected, skipped = exportcfg.readback_config(info, maps, size, out_dir, fmt, bits)
    except ValueError as exc:
        raise OpError(str(exc), kind="bad_params") from exc
    if not expected:
        return {"maps": [], "skipped": skipped, "texture_sets": info, "out_dir": out_dir}
    asked = {m["fileName"].split(".")[0]: m["parameters"]["bitDepth"]
             for p in config["exportPresets"] for m in p["maps"]}
    status, message, paths = _run_export(config)
    failed: list[dict[str, Any]] = []
    if "success" not in status.lower():
        # one bad map name fails everything: retry map by map and report which ones failed
        paths = []
        for spec in maps:
            cfg1, exp1, _ = exportcfg.readback_config(info, [spec], size, out_dir, fmt, bits)
            if not exp1:
                continue
            st1, msg1, p1 = _run_export(cfg1)
            if "success" in st1.lower():
                paths += p1
            else:
                failed.append({"map": spec, "status": st1, "message": msg1})
    matched = exportcfg.match_files(paths, expected)
    files = [(path, asked.get(f"$textureSet__{e['tag']}")) for e in matched
             for path in e["files"].values()]
    depths = imagehead.check(files)
    out = {"maps": matched, "skipped": skipped, "failed": failed,
           "status": status, "message": message, "size": size, "out_dir": out_dir,
           "texture_sets": info, "seconds": round(time.time() - t0, 2),
           "bit_depth_check": {k: depths[k] for k in ("checked", "mismatches")}}
    warnings = list(depths.get("warnings") or [])
    coarse = sorted({e["map"] for e in matched for path in e["files"].values()
                     if exportcfg.parse_spec(e["map"])[1] in ("position", "world_space_normals")
                     and (imagehead.read(path) or {}).get("bit_depth") == "8"})
    if coarse:
        warnings.append(f"{', '.join(coarse)} written at 8 bit: 256 steps across the bounding box "
                        "or the normal range, too coarse to rebuild positions or normals; use "
                        "bit_depth 16 or format exr")
    if warnings:
        out["warnings"] = warnings
    return out


@op("export.profile")
def export_profile(params: dict[str, Any]) -> dict[str, Any]:
    """Packed export for a game engine (unreal, unity_urp, unity_hdrp, godot, gltf), built from
    the channels each texture set has, then verified: every expected file is listed with the
    paths written, and anything missing or left out is reported."""
    _require_project()
    out_dir = require(params, "out_dir")
    info = _texture_set_info(params.get("texture_sets"))
    try:
        config, expected, omitted = exportcfg.profile_config(
            require(params, "profile"), info, out_dir, params.get("size"),
            params.get("format", "png"), params.get("padding", "infinite"))
    except ValueError as exc:
        raise OpError(str(exc), kind="bad_params") from exc
    if params.get("dry_run"):
        return {"dry_run": True, "config": config, "expected": expected, "omitted_channels": omitted}
    status, message, paths = _run_export(config)
    files = exportcfg.verify_files(paths, expected)
    for f in files:
        f["files"] = [p for p in f["files"] if Path(p).is_file() and Path(p).stat().st_size > 0]
    return {"status": status, "message": message, "files": files,
            "missing_files": [f["file"] for f in files if not f["files"]],
            "omitted_channels": omitted, "out_dir": out_dir}


# ---------------------------------------------------------------------------
# batching and history
# ---------------------------------------------------------------------------


def _all_trees() -> dict[str, list[dict[str, Any]]]:
    """Deep layer trees of every stack, keyed "texture set" (or "texture set/stack")."""
    out: dict[str, list[dict[str, Any]]] = {}
    for ts in textureset.all_texture_sets():
        name = str(_try(lambda ts=ts: _tsname(ts)) or ts)
        stacks = _try(ts.all_stacks) or []
        for st in stacks:
            key = name if len(stacks) == 1 else f"{name}/{_try(st.name) or len(out)}"
            out[key] = [marshal.node(n, deep=True) for n in layerstack.get_root_layer_nodes(st)]
    return out


def _undo_to(index: int, stack: Any = None, own: Any = None) -> bool:
    """Undo until Painter's history cursor is back at ``index``. False if history is unreachable.

    ``stack``: the QUndoStack ``index`` was read from (looking it up again could find another
    view's stack). ``own``: names of the history entries the caller made; an entry whose text
    is none of them is never undone (it is someone else's edit: undoing it, then making any
    new edit, would silently drop it from the history), and False is returned."""
    stack = stack if stack is not None else _undo_stack()
    if stack is None or index is None:
        return False
    guard = 0
    while stack.index() > index and stack.canUndo() and guard < 200:
        if own is not None:
            text = str(stack.undoText() or "")
            if not any(name and name in text for name in own):
                return False
        stack.undo()
        guard += 1
    return stack.index() <= index


@op("bridge.batch")
def bridge_batch(params: dict[str, Any]) -> dict[str, Any]:
    """Run several ops in one round trip, as one undo step with one texture recompute.
    ``calls``: [{"op", "params"}]; a string "$<i>.<field>" in params is replaced by a field
    of an earlier call's result (e.g. "$0.uid", or "$0.inserted.0.uid" deeper in; see
    ``exportcfg.substitute``).

    All or nothing: if a call fails, the calls before it are undone (``rollback``: false keeps
    them). ``dry_run``: run everything, report the results and what changed in the layer
    stacks, then undo it all. ``diff``: report what changed without undoing. After a rollback
    the results are left out (their uids name nodes that were undone): ``undone_calls`` lists
    the ops that ran."""
    calls = require(params, "calls")
    dry = bool(params.get("dry_run"))
    rollback = bool(params.get("rollback", True))
    want_diff = dry or bool(params.get("diff"))
    hist = _undo_stack() if project.is_open() else None
    start = hist.index() if hist is not None else None
    if dry and start is None:
        # without the history there is no way back: a "dry run" would simply apply the calls
        raise OpError("Dry run refused: Painter's history is not reachable right now, so the calls could not "
                      "be undone. Nothing was run. Try again, or run without dry_run.", kind="unsupported")
    before = review.flatten(_all_trees()) if want_diff and project.is_open() else None
    results: list[Any] = []
    failure = None
    from . import policy

    # every call runs under this connection's session, whatever happens around it
    session = policy.current_session()
    with scope.batch(), \
            scope.modification(params.get("name", "Claude: batch"), params.get("scoped", True)) as one:
        for i, call in enumerate(calls):
            try:
                name = call["op"]
                if name == "bridge.batch":
                    raise OpError("batches cannot be nested", kind="bad_params")
                if name == "bridge.reload":
                    raise OpError("bridge.reload cannot run inside a batch; call it on its own",
                                  kind="bad_params")
                call_params = exportcfg.substitute(call.get("params") or {}, results)
                if session is not None:
                    with policy.active(session):
                        results.append(dispatch(name, call_params))
                else:
                    results.append(dispatch(name, call_params))
            except Exception as exc:  # noqa: BLE001 - report which call failed
                failure = {"failed_at": i, "op": call.get("op") if isinstance(call, dict) else None,
                           "error": str(exc), "not_run": len(calls) - i - 1}
                break
    out: dict[str, Any] = {"results": results, "single_undo_step": bool(one)}
    if before is not None:
        out["changes"] = review.diff(before, review.flatten(_all_trees()))
    # the calls' warnings, where they are seen (a deep result can run to thousands of lines)
    lifted = [f"call {i} ({calls[i].get('op')}): {w}" for i, r in enumerate(results)
              if isinstance(r, dict) and isinstance(r.get("warnings"), list)
              for w in r["warnings"] if isinstance(w, str)]
    if lifted:
        out["warnings"] = lifted
    if failure:
        out.update(failure)
    if dry or (failure and rollback and results):
        # only this batch's own entry is undone: when it ran as one step, an entry with any
        # other name is someone else's edit, never undone here
        own = {str(params.get("name", "Claude: batch"))} if one else None
        undone = _undo_to(start, hist, own)
        out["dry_run" if dry else "rolled_back"] = undone
        if not undone:
            newest = str(_try(hist.undoText) or "") if hist is not None else ""
            if hist is not None and own is not None and newest and not any(n in newest for n in own):
                out["hint"] = (f"not undone: the newest history entry {newest!r} is not this batch's, so "
                               "undoing would have reverted another edit; the calls that ran are still "
                               "applied. Check painter_history and undo by hand")
            else:
                out["hint"] = ("could not undo automatically (history not reachable): the calls that ran are "
                               "still applied; undo in Painter")
        elif dry:
            out["hint"] = "nothing was kept: uids of nodes created in a dry run are no longer valid"
        else:
            # the results name nodes that no longer exist: never hand back their uids
            out["undone_calls"] = [c.get("op") if isinstance(c, dict) else None for c in calls[:len(results)]]
            del out["results"]
            out.pop("changes", None)
            out.pop("warnings", None)
            out["hint"] = ("all or nothing: the calls before the failing one were undone, so nothing "
                           "was kept and no node was created")
    elif failure and results:
        out["hint"] = "earlier calls were kept (rollback off); history.undo reverts them"
    return out


@op("layers.snapshot")
def layers_snapshot(params: dict[str, Any]) -> dict[str, Any]:
    """Flat summary of every node in every stack ({uid: name, type, path, ...}), for diffing.
    With ``against`` (an earlier snapshot's "nodes"), returns what changed since."""
    _require_project()
    now = review.flatten(_all_trees())
    if params.get("against") is not None:
        before = {int(k): v for k, v in params["against"].items()}
        return {"changes": review.diff(before, now), "nodes": now}
    return {"nodes": now, "count": len(now)}


# ---------------------------------------------------------------------------
# bake preflight, texture sets and channels, project audit
# ---------------------------------------------------------------------------


@op("baking.preflight")
def baking_preflight(params: dict[str, Any]) -> dict[str, Any]:
    """Check bake settings before a bake: high-poly and cage files exist and are file URLs,
    a baker is enabled, distances are sane; lists the maps already baked."""
    _require_project()
    info = _texture_set_info([params["texture_set"]] if params.get("texture_set") else None)
    reports = []
    for ts in textureset.all_texture_sets():
        name = str(_try(lambda ts=ts: _tsname(ts)) or ts)
        if name not in info:
            continue
        bake_params = baking.BakingParameters.from_texture_set(ts)
        enabled = [str(marshal.value(u)).split(".")[-1] for u in (_try(bake_params.get_enabled_bakers) or [])]
        reports.append(review.preflight(name, marshal.properties(bake_params.common()), enabled,
                                        info[name]["mesh_maps"], lambda p: Path(p).is_file()))
    return {"ok": all(r["ok"] for r in reports), "texture_sets": reports}


def _channel_info(stack: Any) -> list[dict[str, Any]]:
    out = []
    for ch_type, ch in (_try(stack.all_channels) or {}).items():
        out.append({"channel": getattr(ch_type, "name", str(ch_type)),
                    "format": marshal.value(_try(ch.format)), "bit_depth": _try(ch.bit_depth),
                    "label": _try(ch.label), "is_color": _try(ch.is_color)})
    return out


@op("textureset.list")
def textureset_list(params: dict[str, Any]) -> dict[str, Any]:
    """Texture sets with resolution, channels (type, format, bit depth), UV tiles, mesh names
    and which mesh maps are baked."""
    _require_project()
    info = _texture_set_info()
    out = []
    for ts in textureset.all_texture_sets():
        name = str(_try(lambda ts=ts: _tsname(ts)) or ts)
        res = _try(ts.get_resolution)
        stacks = _try(ts.all_stacks) or []
        out.append({"name": name,
                    "resolution": [getattr(res, "width", None), getattr(res, "height", None)],
                    "stacks": [{"name": _try(st.name), "channels": _channel_info(st)} for st in stacks],
                    "uv_tiles": len(_try(ts.all_uv_tiles) or []) if _try(ts.has_uv_tiles) else 0,
                    "meshes": list(_try(ts.all_mesh_names) or []),
                    "baked_mesh_maps": info.get(name, {}).get("mesh_maps", [])})
    return {"texture_sets": out}


@op("textureset.set_channel")
def textureset_set_channel(params: dict[str, Any]) -> dict[str, Any]:
    """Add, change or remove a channel of one texture set (Painter 12 names what it creates by
    its own scheme: asking for Emissive creates EmissionColor). ``channel``: BaseColor, Height,
    Roughness, Metallic, Normal, Opacity, Emissive, AO, User0.. ; ``format``: sRGB8, L8, RGB8,
    L16, RGB16, L16F, RGB16F, L32F, RGB32F (required to add or change); ``remove``: true to
    delete the channel. ``channels.set`` does the same on several sets, with a dry run."""
    from .setops import channels_set

    one = {k: params[k] for k in ("channel", "format", "remove", "label", "texture_set", "stack_name")
           if k in params}
    row = channels_set(one)["texture_sets"][0]
    if params.get("remove"):
        if not row.get("removed"):
            return {"removed": False, "note": row.get("note", "the texture set has no such channel")}
        return {"removed": True, "channels": row["channels"]}
    return {"added": row["added"], "edited": row["edited"], "channels": row["channels"]}


@op("textureset.set_resolution")
def textureset_set_resolution(params: dict[str, Any]) -> dict[str, Any]:
    """Set a texture set's resolution (powers of two, 128 to 8192; non-square as [w, h]).
    ``textureset.resolution`` does several sets at once, or scales them."""
    from .setops import textureset_resolution

    row = textureset_resolution({"texture_set": params.get("texture_set"),
                                 "size": require(params, "size")})["texture_sets"][0]
    out = {"texture_set": row["texture_set"], "resolution": row["after"]}
    if row["unchanged"]:
        out["unchanged"] = True
    return out


@op("project.audit")
def project_audit(params: dict[str, Any]) -> dict[str, Any]:
    """Tidy-up report: default-named, hidden, zero-opacity layers, empty groups, duplicate
    names, project resources no layer uses (including replaced mask images from this tool)."""
    _require_project()

    def urls(getter: Any) -> list[str]:
        return [str(_try(r.url) or r) for r in (_try(getter) or [])]

    # the shader, environment map and colour LUT are used by the display, not by layers:
    # they are never "unused", so they are left out of the judgement
    display_usages = {getattr(resource.Usage, n, None) for n in ("SHADER", "ENVIRONMENT", "COLOR_LUT")} - {None}
    candidates = []
    for rid in _try(resource.list_project_resources) or []:
        found = _try(lambda r=rid: resource.Resource.retrieve(r)) or []
        usages = set(_try(found[0].usages) or []) if found else set()
        if not (usages & display_usages):
            candidates.append(str(_try(rid.url) or rid))
    report = review.audit(_all_trees(), candidates,
                          urls(getattr(resource, "list_layer_stack_resources", lambda: [])))
    if not hasattr(resource, "list_layer_stack_resources"):
        report.pop("unused_project_resources", None)
        report.pop("unused_mask_images_from_this_tool", None)
        report["note"] = "this Painter version cannot list the resources layers use"
    report["texture_sets"] = {n: {"resolution": i["size"], "channels": len(i["channels"]),
                                  "baked_mesh_maps": i["mesh_maps"]} for n, i in _texture_set_info().items()}
    return report


_KEEP: dict[str, Any] = {}


def _main_window() -> Any:
    """The main window, with its Python wrapper kept alive.

    Confirmed live: ``get_main_window()`` hands out a temporary wrapper; when it is collected,
    wrappers of children found through it (the QUndoView, menu actions) start raising
    "Internal C++ object already deleted" although the Qt objects are alive. Holding one
    reference for the plugin's lifetime avoids that."""
    mw = _KEEP.get("mw")
    try:
        if mw is not None:
            mw.objectName()
            return mw
    except RuntimeError:
        pass
    _KEEP["mw"] = mw = spui.get_main_window()
    return mw


def _history_action(which: str) -> Any:
    """Painter's Python API has no undo call; the Edit menu's QAction is the supported route."""
    from PySide6 import QtGui

    std = QtGui.QKeySequence(QtGui.QKeySequence.StandardKey.Undo if which == "undo"
                             else QtGui.QKeySequence.StandardKey.Redo)
    seen = []
    by_text = None
    try:
        from shiboken6 import isValid
    except ImportError:  # pragma: no cover
        def isValid(_obj):
            return True
    from PySide6 import QtWidgets

    mw = _main_window()
    # confirmed live (12.x): Undo/Redo are owned by the Edit menu, not children of the main
    # window, and the text carries the step name ("Undo Claude: build ...").
    # Painter deletes and recreates menu actions, so every access to a wrapper may raise.
    pool = []
    for m in mw.findChildren(QtWidgets.QMenu):
        try:
            if isValid(m):
                pool.extend(m.actions())
        except RuntimeError:
            continue
    try:
        pool.extend(mw.findChildren(QtGui.QAction))
    except RuntimeError:
        pass
    for act in pool:
        try:
            if not isValid(act):
                continue
            text = str(act.text()).replace("&", "").strip()
            if not text:
                continue
            key = act.shortcut()
            low = text.lower()
            if key == std and which in low:
                return act
            if low == which or low.startswith(which + " "):
                by_text = by_text or act
            if key.toString():
                seen.append(f"{text} [{key.toString()}]")
        except RuntimeError:
            continue
    if by_text is not None:
        return by_text
    raise OpError(f"Could not find Painter's {which} action. Actions with shortcuts: {seen[:40]}", kind="unsupported")


def _undo_stack() -> Any:
    """Painter's real QUndoStack, reached through the History panel's QUndoView.

    Confirmed live (12.x): the main window owns one QUndoView whose ``stack()`` is the project
    history; ``undo()``/``redo()``/``text(i)`` work from the plugin thread. Returns None if a
    future build hides it, and the callers fall back to the Edit menu action.
    """
    from PySide6 import QtWidgets

    try:
        from shiboken6 import isValid
    except ImportError:  # pragma: no cover
        def isValid(_obj):
            return True
    for view in _main_window().findChildren(QtWidgets.QUndoView):
        try:
            if not isValid(view):
                continue
            stack = view.stack()
            if stack is None and view.group() is not None:
                stack = view.group().activeStack()
            if stack is not None:
                return stack
        except RuntimeError:
            continue
    return None


def _temporary_entry(text: str) -> bool:
    """Whether a history entry is one of export.layer's temporary edits (probe and matte
    fills, the anchor, hidden layers), which it undid itself: redoing one would bring them
    back into the stack."""
    from .exportops import TEMP_LABEL

    return TEMP_LABEL in str(text or "")


def _history(which: str, params: dict[str, Any]) -> dict[str, Any]:
    _require_project()
    steps = max(1, min(int(params.get("steps", 1)), 50))
    done = 0
    names = []
    stack = _undo_stack()
    blocked = None
    for _ in range(steps):
        if stack is not None:
            if not (stack.canUndo() if which == "undo" else stack.canRedo()):
                break
            text = str(stack.undoText() if which == "undo" else stack.redoText())
            if which == "redo" and _temporary_entry(text):
                blocked = text
                break
            names.append(text)
            stack.undo() if which == "undo" else stack.redo()
            done += 1
            continue
        act = _history_action(which)
        try:
            if not act.isEnabled():
                break
            name = str(act.text()).replace("&", "").strip()
        except RuntimeError:
            break
        if which == "redo" and _temporary_entry(name):
            blocked = name
            break
        try:
            act.trigger()
        except RuntimeError:
            pass  # the action is rebuilt while the step is applied
        names.append(name)
        done += 1
    out = {which: done, "requested": steps, "steps": names,
           "via": "undo_stack" if stack is not None else "menu_action",
           "note": "" if done == steps else f"nothing more to {which}"}
    if blocked is not None:
        out["note"] = (f"stopped before {blocked!r}: it is a temporary edit painter_export_layer / "
                       "probe_mask made and undid (probe or matte fills, an anchor, hidden layers); "
                       "redoing it would put them back into the stack. Nothing further was redone. "
                       "Any new edit drops it from the history")
        out["refused"] = blocked
    return out


@op("history.list")
def history_list(params: dict[str, Any]) -> dict[str, Any]:
    """The last ``limit`` history entries, newest last, and where the cursor is."""
    _require_project()
    stack = _undo_stack()
    if stack is None:
        raise OpError("Painter's undo stack is not reachable in this build", kind="unsupported")
    limit = max(1, min(int(params.get("limit", 20)), 200))
    count, index = stack.count(), stack.index()
    first = max(0, count - limit)
    return {"count": count, "index": index, "can_undo": stack.canUndo(), "can_redo": stack.canRedo(),
            "entries": [{"i": i, "text": str(stack.text(i)), "applied": i < index} for i in range(first, count)]}


@op("history.undo")
def history_undo(params: dict[str, Any]) -> dict[str, Any]:
    """Undo the last ``steps`` history entries (a batch / paint document / native build is one)."""
    return _history("undo", params)


@op("history.redo")
def history_redo(params: dict[str, Any]) -> dict[str, Any]:
    """Redo the next ``steps`` undone entries. Stops before an entry export.layer made and
    undid itself (its temporary probes would come back): ``refused`` names it."""
    return _history("redo", params)


# ---------------------------------------------------------------------------
# viewport capture
# ---------------------------------------------------------------------------


def _make_parent(path: str, what: str) -> None:
    """Create the folder ``path`` goes in, or say why it cannot be made."""
    parent = Path(path).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OpError(f"Could not create the folder {parent} for the {what}: "
                      f"{exc.strerror or exc}", kind=f"{what}_failed") from exc


def _why_unwritable(path: str) -> str:
    """The likely reason a file could not be written at ``path`` (Qt only says it failed)."""
    target = Path(path)
    if target.is_dir():
        return "that path is a folder; give a file name such as shot.png"
    if not target.parent.is_dir():
        return f"the folder {target.parent} does not exist"
    if not os.access(target.parent, os.W_OK):
        return f"no permission to write in {target.parent}"
    if target.exists() and not os.access(target, os.W_OK):
        return "the file exists and is read-only"
    return "the image could not be saved (disk full, or the file is open in another program?)"


@op("ui.screenshot")
def ui_screenshot(params: dict[str, Any]) -> dict[str, Any]:
    """Capture Painter's window to a PNG so the caller can see the result.

    Works with Painter covered by other windows or minimised (Windows): the window renders
    itself into a bitmap (``capture.window_image``, PrintWindow), and a minimised window is
    restored behind every other window for the capture. Screen pixels are read only when
    no other window covers Painter, so another application is never captured.
    """
    from PySide6 import QtGui, QtWidgets

    from . import capture, native
    from .views import _covered, _minimised

    window = spui.get_main_window()
    path = params.get("file_path") or str(
        Path(tempfile.gettempdir()) / "substance_painter_mcp_screenshot.png"
    )
    _make_parent(path, "screenshot")         # the path policy has already allowed this path
    pixmap, method = None, None
    with capture.behind(window, native.pump):
        native.pump(150)
        img = capture.window_image(window)
        if img is not None and not capture.looks_blank(img):
            pixmap, method = QtGui.QPixmap.fromImage(img), "PrintWindow"
        elif _minimised(window):
            raise OpError("Painter's window is minimised and could not be drawn for the capture",
                          kind="screenshot_failed")
        else:
            covered = _covered(window)
            if covered:
                raise OpError(f"another window covers {covered:.0%} of Painter; the screen is not "
                              "read so no other application is captured", kind="screenshot_covered")
            screen = window.screen() or QtGui.QGuiApplication.primaryScreen()
            pixmap = screen.grabWindow(window.winId()) if screen else None
            method = "grabWindow"
            if pixmap is None or pixmap.isNull():
                pixmap = window.grab()
                method = "widget.grab"

    max_width = int(params.get("max_width", 1600))
    if max_width and pixmap.width() > max_width:
        pixmap = pixmap.scaledToWidth(
            max_width, QtGui.Qt.TransformationMode.SmoothTransformation
        )

    if not pixmap.save(path, "PNG"):
        raise OpError(f"Could not write the screenshot to {path}: {_why_unwritable(path)}",
                      kind="screenshot_failed")

    QtWidgets.QApplication.processEvents()
    return {
        "file_path": path,
        "width": pixmap.width(),
        "height": pixmap.height(),
        "method": method,
    }


# ---------------------------------------------------------------------------
# escape hatch
# ---------------------------------------------------------------------------


@op("python.exec")
def python_exec(params: dict[str, Any]) -> dict[str, Any]:
    """Execute Python inside Painter, as the connection's exec mode allows: "full" runs any
    Python, "restricted" runs it in ``sandbox.py`` (Painter's API only: no files, processes,
    imports outside a short list or Python internals), "off" refuses (the guard already does).
    ``timeout`` (seconds, restricted mode) stops runaway Python loops.

    Deliberately last-resort: anything used more than once should become a
    first-class op so it is validated and discoverable.
    """
    from . import policy

    code = require(params, "code")
    mode = policy.effective().exec_mode
    if mode == "off":
        raise OpError("python.exec is turned off for this connection.", kind="exec_disabled")
    try:
        if mode == "restricted":
            return _python_exec_restricted(code, params.get("timeout", 30))
        return _python_exec_full(code)
    except OpError:
        raise
    except Exception as exc:  # noqa: BLE001 - the caller's code failed, not the bridge
        if isinstance(exc, (AttributeError, ImportError)) and _missing_painter_api(exc):
            raise  # dispatch reports it as kind "unsupported"
        raise OpError(str(exc), kind=type(exc).__name__,
                      traceback=traceback.format_exc()) from exc


def _python_exec_full(code: str) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "substance_painter": __import__("substance_painter"),
        "project": project,
        "layerstack": layerstack,
        "baking": baking,
        "resource": resource,
        "textureset": textureset,
        "export": export,
    }
    exec(compile(code, "<mcp>", "exec"), scope)  # noqa: S102 - intentional escape hatch
    return {"result": marshal.value(scope.get("result")), "mode": "full"}


#: Longest a restricted run may take: Painter's UI is frozen while Python runs on its thread.
_RESTRICTED_MAX_SECONDS = 120.0


def _python_exec_restricted(code: str, timeout: Any) -> dict[str, Any]:
    try:
        from . import sandbox
    except ImportError as exc:
        raise OpError("restricted exec needs sandbox.py, which this plugin install lacks; reinstall "
                      "the plugin (scripts/install_plugin.py)", kind="unsupported") from exc
    try:
        seconds = float(timeout)
    except (TypeError, ValueError) as exc:
        raise OpError("timeout must be a number of seconds", kind="bad_params") from exc
    if not 0 < seconds <= _RESTRICTED_MAX_SECONDS:  # also refuses NaN; the caller can't lift the cap
        raise OpError(f"timeout must be between 0 and {_RESTRICTED_MAX_SECONDS:g} seconds",
                      kind="bad_params")
    try:
        api = sandbox.painter_api(__import__("substance_painter"))
        out = sandbox.run(code, api, timeout=seconds)
    except sandbox.SandboxTimeout as exc:
        raise OpError(f"restricted Python stopped after {seconds:g} s: {exc}",
                      kind="timeout") from exc
    except sandbox.SandboxError as exc:
        problems = getattr(exc, "problems", None) or [str(exc)]
        raise OpError("restricted Python refused: " + "; ".join(str(p) for p in problems),
                      kind="sandbox_refused") from exc
    except getattr(sandbox, "RefusedName", ()) as exc:  # a withheld name, used and not caught
        raise OpError(f"restricted Python refused: {exc}", kind="sandbox_refused") from exc
    return {"result": marshal.value(out.get("result")), "output": out.get("output", ""),
            "mode": "restricted"}


def prop_or_method(obj: Any, attr: str, default: Any = None) -> Any:
    """Read a member that is a property on this Painter and a method on older ones.

    Painter 11.0 (Python API 0.3.4) made ``TextureSet.name`` / ``description`` (and
    ``UVTile``'s) properties and deprecated the methods. For old scripts the string the
    property returns can also be called, and each call writes "[Python] This method is
    deprecated, use the property with the same name instead." to Painter's log and status
    bar. So a string is used as is, never called; only anything else that is callable (the
    method of an older Painter) is called. Never ``str()`` a bound method: that gave
    "<bound method ...>" (P3)."""
    v = getattr(obj, attr, default)
    if isinstance(v, str):
        return str.__str__(v)  # a plain str, even from a callable str subclass
    return v() if callable(v) else v


def _tsname(ts) -> str:
    """A texture set's name (property on Painter 11+, method before): see prop_or_method."""
    return str(prop_or_method(ts, "name", ""))


def _try(getter: Any) -> Any:
    """Call a getter, returning None when the API raises for a missing value."""
    try:
        return getter()
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# native painting (real brush strokes and paths) - see native.py
# ---------------------------------------------------------------------------

from . import native  # noqa: E402


def _native(fn, *args):
    try:
        return fn(*args)
    except native.NativeError as exc:
        raise OpError(str(exc), kind=exc.kind) from exc


@op("paint.stroke")
def paint_stroke(params: dict[str, Any]) -> dict[str, Any]:
    """Paint native brush strokes along UV, world or screen points."""
    return _native(native.paint_stroke, params)


@op("paint.path")
def paint_path(params: dict[str, Any]) -> dict[str, Any]:
    """Create an editable Path-tool path through UV or world points."""
    return _native(native.paint_path, params)


@op("paint.select_tool")
def paint_select_tool(params: dict[str, Any]) -> dict[str, Any]:
    return _native(native.select_tool, require(params, "tool"))


@op("paint.set_brush")
def paint_set_brush(params: dict[str, Any]) -> dict[str, Any]:
    if params.get("layer_uid") is not None:
        _native(native._select_target, params)   # the brush toolbar needs a paintable target
    if params.get("tool"):
        _native(native.select_tool, params["tool"])
    return _native(native.set_brush, params)


@op("paint.get_brush")
def paint_get_brush(params: dict[str, Any]) -> dict[str, Any]:
    return _native(native.get_brush)


@op("paint.surface_lookup")
def paint_surface_lookup(params: dict[str, Any]) -> dict[str, Any]:
    return _native(native.surface_lookup, params)


@op("paint.viewport")
def paint_viewport(params: dict[str, Any]) -> dict[str, Any]:
    return _native(native.viewport_info)


@op("paint.set_camera")
def paint_set_camera(params: dict[str, Any]) -> dict[str, Any]:
    state = _native(native.camera_state)
    state.update({k: v for k, v in params.items() if k in state})
    if params.get("world_height") and "orthographic_height" not in params:
        state["orthographic_height"] = float(params["world_height"]) / _native(native.ortho_unit)
    _native(native.restore_camera, state)
    native.pump(60)
    return _native(native.camera_state)


# ---------------------------------------------------------------------------
# line-work masks (panel lines, rivets) - see panels.py
# ---------------------------------------------------------------------------


@op("mask.lines")
def mask_lines(params: dict[str, Any]) -> dict[str, Any]:
    """Panel lines / rivets / any line work -> black & white mask on a fill layer."""
    from . import panels

    try:
        with scope.modification("Claude: line mask", params.get("scoped", True)):
            return panels.build_line_mask(params)
    except (panels.PanelError, native.NativeError) as exc:
        raise OpError(str(exc), kind="bad_params") from exc


# ---------------------------------------------------------------------------
# seeing the model: views, picking, drawing on views - see views.py
# ---------------------------------------------------------------------------


def _views():
    from . import views

    return views


def _view_call(fn, *args):
    v = _views()
    try:
        return fn(*args)
    except (v.ViewError, native.NativeError) as exc:
        raise OpError(str(exc), kind="bad_params") from exc


@op("view.capture")
def view_capture(params: dict[str, Any]) -> dict[str, Any]:
    return _view_call(_views().capture, params)


@op("view.pick")
def view_pick(params: dict[str, Any]) -> dict[str, Any]:
    pts = require(params, "points")
    return {"hits": _view_call(_views().pick_json, require(params, "view_id"), pts)}


@op("view.reference")
def view_reference(params: dict[str, Any]) -> dict[str, Any]:
    return _view_call(_views().add_reference, params)


@op("view.draw")
def view_draw(params: dict[str, Any]) -> dict[str, Any]:
    """Draw shapes given in a view's (or a reference image's) coordinates."""
    v = _views()
    view_id = require(params, "view_id")
    shapes = []
    for sh in require(params, "shapes"):
        sh = dict(sh)
        if sh.get("ref_id"):
            sh["points"] = _view_call(v.ref_to_view, sh["ref_id"], sh["points"])
        shapes.append(sh)
    method = params.get("method", "mask")
    if method == "brush":
        result = _view_call(v.draw_brush, view_id, shapes, params)
    elif method == "mask":
        from . import panels

        groups: dict[str, list] = {}
        src_list = []
        for sh in shapes:
            src = {"type": "view", "view_id": view_id, "shapes": [sh]}
            if sh.get("fill"):
                src["fills"] = [sh["points"]]
                src["lines"] = bool(sh.get("outline", False))
                sh["closed"] = True
            for k in ("width", "width_px", "rivets", "value"):
                if sh.get(k) is not None:
                    src[k] = sh[k]
            src_list.append(src)
        mp = {k: params[k] for k in ("layer_name", "width", "width_px", "fill", "layer_uids", "output_dir",
                                     "image_only", "texture_set") if params.get(k) is not None}
        mp.setdefault("layer_name", "Drawn lines")
        mp["sources"] = src_list
        mp["exterior_only"] = False
        try:
            result = panels.build_line_mask(mp)
        except (panels.PanelError, v.ViewError, native.NativeError) as exc:
            raise OpError(str(exc), kind="bad_params") from exc
    else:
        raise OpError("method must be 'mask' or 'brush'", kind="bad_params")
    if params.get("verify", True):
        native.pump(900)
        vv = v.get_view(view_id)
        spec = {"name": vv["name"], "dir": list(vv["dir"]), "center": list(vv["center"]),
                "world_height": vv["world_height"], "id": f"{view_id}_check"}
        cap = _view_call(v.capture, {"views": [spec], "labels": False,
                                    "source": "viewport" if params.get("verify_source", "auto") != "mesh" else "mesh"})
        result["check_image"] = cap["views"][0]["image"]
        result["check_view_id"] = cap["views"][0]["view_id"]
        if cap["views"][0].get("warning"):
            result["check_warning"] = cap["views"][0]["warning"]
    return result


@op("surface.mesh")
def surface_mesh(params: dict[str, Any]) -> dict[str, Any]:
    """Export the mesh for the server-side surface engine; report texture-set resolutions."""
    from . import surfacelayers

    return surfacelayers.mesh_info(params)


@op("surface.apply")
def surface_apply(params: dict[str, Any]) -> dict[str, Any]:
    """Install compiled surface layers (one fill layer + bitmap mask per layer and texture set)."""
    from . import panels, surfacelayers

    try:
        return surfacelayers.apply(params)
    except panels.PanelError as exc:
        raise OpError(str(exc), kind="bad_params") from exc


@op("surface.find")
def surface_find(params: dict[str, Any]) -> dict[str, Any]:
    """Which painted surface layers are still in Painter (by uid, moves, then name); read only."""
    from . import surfacelayers

    _require_project()
    return surfacelayers.find(params)


@op("surface.build_native")
def surface_build_native(params: dict[str, Any]) -> dict[str, Any]:
    """Build a native, editable layer stack (generators, geometry masks, anchors, smart materials)."""
    from . import nativestack

    return nativestack.build(params)


@op("surface.scene")
def surface_scene(params: dict[str, Any]) -> dict[str, Any]:
    """Scene bounding sphere (for position-map generators) and mesh names per texture set."""
    import substance_painter.project as project
    import substance_painter.textureset as ts

    bb = project.get_scene_bounding_box()
    out = {"center": list(bb.center), "radius": bb.radius,
           "meshes": {_tsname(s): list(s.all_mesh_names()) for s in ts.all_texture_sets()}}
    # BoundingBox has dimensions, center and radius (no minimum / maximum on 12.2)
    dims = _try(lambda: list(bb.dimensions))
    if dims is not None:
        out["dimensions"] = dims
        out["minimum"] = [c - d / 2 for c, d in zip(out["center"], dims)]
        out["maximum"] = [c + d / 2 for c, d in zip(out["center"], dims)]
    return out


# ---------------------------------------------------------------------------
# refuse parameters an op does not read (worked out from this file's source)
# ---------------------------------------------------------------------------
# importing them registers their ops
from . import displayops, eventops, exportops, projectops, stackops, storeops, wearops  # noqa: E402,F401
from . import setops  # noqa: E402,F401  (channels, bake queue, texture sets)
from . import smartmat  # noqa: E402,F401  (smart materials on another mesh, projection scale)

try:  # smoke tests, capabilities report: optional, and never allowed to stop the bridge loading
    from . import selftest  # noqa: F401
except Exception:  # noqa: BLE001
    selftest = None

try:
    from . import paramcheck, registry

    _known: dict = {}
    _sources = [__file__, stackops.__file__, projectops.__file__, wearops.__file__,
                storeops.__file__, eventops.__file__, displayops.__file__, exportops.__file__,
                setops.__file__, smartmat.__file__]
    if selftest is not None:
        _sources.append(selftest.__file__)
    for _mod in _sources:
        with open(_mod, encoding="utf-8") as _fh:
            _known.update(paramcheck.known_params(_fh.read()))
    registry.set_known_params(_known)
except Exception:  # noqa: BLE001 - a convenience check must never stop the bridge loading
    pass
