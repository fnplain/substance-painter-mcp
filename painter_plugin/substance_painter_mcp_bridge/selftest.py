"""Self-test and introspection: what this Painter build offers, whether undo really reverts the
bridge's edits, and a non-destructive end-to-end check of the bridge.

* ``bridge.environment``  versions and project state, safe to paste into a public issue.
* ``bridge.probe_api``    does ``substance_painter.x.y`` exist in this build, what is it, what is
  its signature, what does it contain. Nothing is ever called.
* ``bridge.capabilities`` which optional parts of Painter's API this build has, and what the API
  does not offer at all.
* ``bridge.verify_undo``  add one fill layer, undo it, confirm the layer stacks match the start.
* ``bridge.smoke_test``   read checks over the whole bridge, then a short edit sequence in one
  undo step that is undone and verified.

Edits are only made when they can be undone: an open, idle project, a reachable undo stack and
no redo steps that a new edit would discard. A test layer that undo does not remove is deleted
directly and reported, so nothing is left behind silently.

Results never spell out file paths (the plugin's folder and the home folder are masked in error
text): they end up in bug reports.
"""

from __future__ import annotations

import difflib
import enum
import importlib
import inspect
import os
import pkgutil
import platform
import re
import struct
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import substance_painter.application as application
import substance_painter.layerstack as layerstack
import substance_painter.project as project
import substance_painter.textureset as textureset

from . import marshal, ops, review, scope
from .registry import OpError, dispatch, op, op_names

PLUGIN_DIR = Path(__file__).resolve().parent

#: names given to what the tests create, so a left-over is recognisable in Painter
UNDO_CHECK_LAYER = "Claude undo check"
SMOKE_LAYER = "Claude smoke test"
SMOKE_LAYER_RENAMED = "Claude smoke test (renamed)"
SMOKE_COLOUR = "#b4643c"
#: history entries these tests leave behind after undoing them; discarding them loses nothing
UNDO_CHECK_STEP = "Claude: undo check"
SMOKE_STEP = "Claude: smoke test"
TEST_STEPS = (UNDO_CHECK_STEP, SMOKE_STEP)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _get(fn: Callable[[], Any]) -> Any:
    """``fn()``, or None when the API raises or is missing (pass a lambda so a missing
    attribute is caught too)."""
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return None


def _policy() -> Any:
    """The sibling policy module, or None when this plugin build has none."""
    try:
        from . import policy
    except ImportError:
        return None
    return policy


def _hist() -> Any:
    """Painter's QUndoStack, or None when it is not reachable."""
    try:
        return ops._undo_stack()
    except Exception:  # noqa: BLE001 - no main window, PySide missing, wrapper deleted
        return None


def _index(hist: Any) -> int | None:
    try:
        return int(hist.index())
    except Exception:  # noqa: BLE001
        return None


def _snapshot() -> dict[int, dict[str, Any]]:
    return review.flatten(ops._all_trees())


def _scrub(text: Any) -> str:
    """Error text without the plugin's folder, the folder it is installed in or the home folder
    spelled out (most specific first)."""
    s = str(text)
    for full, short in (
        (str(PLUGIN_DIR), "<plugin>"),
        (str(PLUGIN_DIR.parent), "<plugins>"),
        (os.path.expanduser("~"), "~"),
    ):
        if not full or len(full) < 3 or full == "~":
            continue
        for variant in {full, full.replace("\\", "/"), full.replace("/", "\\")}:
            s = re.sub(re.escape(variant), lambda _m, short=short: short, s, flags=re.IGNORECASE)
    return s


def _scrub_data(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub(value)
    if isinstance(value, dict):
        return {k: _scrub_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_data(v) for v in value]
    return value


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, _Fail):
        text = str(exc)
    elif isinstance(exc, OpError):
        text = f"{exc.kind}: {exc}"
    else:
        text = f"{type(exc).__name__}: {exc}"
    return _scrub(text)[:600]


def _count_nodes(nodes: list[dict[str, Any]]) -> int:
    n = 0
    for node in nodes or []:
        n += 1
        for key in ("sub_layers", "content_effects", "mask_effects"):
            n += _count_nodes(node.get(key) or [])
    return n


# ---------------------------------------------------------------------------
# bridge.environment
# ---------------------------------------------------------------------------


def _api_version() -> str | None:
    """The Python API's own version (``substance_painter/_version.py`` in 12.x), if exposed."""
    for name in ("substance_painter._version", "substance_painter"):
        try:
            mod = importlib.import_module(name)
        except Exception:  # noqa: BLE001
            continue
        for attr in ("__version__", "version", "API_VERSION", "api_version", "VERSION"):
            v = getattr(mod, attr, None)
            if isinstance(v, str) and v:
                return v
            if isinstance(v, tuple) and v and all(isinstance(x, int) for x in v):
                return ".".join(str(x) for x in v)
    return None


def _qt_versions() -> dict[str, Any]:
    out: dict[str, Any] = {"pyside6": None, "qt": None}
    try:
        import PySide6

        v = getattr(PySide6, "__version__", None)
        out["pyside6"] = v if isinstance(v, str) else None
        from PySide6 import QtCore

        q = _get(QtCore.qVersion)
        out["qt"] = q if isinstance(q, str) else None
    except Exception:  # noqa: BLE001 - not importable outside Painter
        pass
    return out


def _bridge_port() -> int | None:
    srv = sys.modules.get(f"{__package__}.server")
    port = getattr(getattr(srv, "_server", None), "_port", None)
    return port if isinstance(port, int) and not isinstance(port, bool) else None


@op("bridge.environment")
def bridge_environment(params: dict[str, Any]) -> dict[str, Any]:
    """Painter, Python, Qt and platform versions, the number of ops and the project state.
    Holds no file paths (only the plugin folder's name), so it can go into a public issue."""
    is_open = bool(_get(lambda: project.is_open()))
    state: dict[str, Any] = {
        "open": is_open,
        "busy": _get(lambda: bool(project.is_busy())),
        "in_edition": _get(lambda: bool(project.is_in_edition_state())),
    }
    if is_open:
        state["needs_saving"] = _get(lambda: bool(project.needs_saving()))
    pol = _policy()
    summary = _get(lambda: pol.effective().summary()) if pol is not None else None
    return {
        "painter_version": marshal.value(_get(lambda: application.version())),
        "painter_version_info": marshal.value(_get(lambda: application.version_info())),
        "api_version": _api_version(),
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_bits": struct.calcsize("P") * 8,
        "platform": platform.platform(),
        "machine": platform.machine(),
        **_qt_versions(),
        "ops": len(op_names()),
        "plugin_folder": PLUGIN_DIR.name,
        "plugin_parent_folder": PLUGIN_DIR.parent.name,
        "bridge_port": _bridge_port(),
        "engine_computations": _get(lambda: bool(application.engine_computations_status())),
        "policy": _scrub(summary) if isinstance(summary, str) else None,
        "project": state,
    }


# ---------------------------------------------------------------------------
# bridge.probe_api - resolve a dotted path without calling anything
# ---------------------------------------------------------------------------


def _is_property(obj: Any) -> bool:
    if isinstance(obj, (property, types.GetSetDescriptorType, types.MemberDescriptorType)):
        return True
    # enum.property, types.DynamicClassAttribute and native static properties
    return hasattr(type(obj), "__get__") and hasattr(obj, "fget") and not inspect.isclass(obj)


def _is_enum_class(obj: Any) -> bool:
    if not inspect.isclass(obj):
        return False
    if issubclass(obj, enum.Enum):
        return True
    return isinstance(_get(lambda: obj.__members__), dict)  # pybind11 enums


def _kind(obj: Any) -> str:
    if inspect.ismodule(obj):
        return "module"
    if _is_property(obj):
        return "property"
    if inspect.isclass(obj):
        return "enum" if _is_enum_class(obj) else "class"
    if inspect.isroutine(obj) or isinstance(obj, (staticmethod, classmethod)):
        return "function"
    return "value"


def _step(parent: Any, name: str) -> Any:
    """``parent.name`` without running anything it does not have to: an instance's properties
    are returned as descriptors rather than read."""
    if inspect.ismodule(parent):
        return getattr(parent, name)
    found = inspect.getattr_static(parent, name)
    if inspect.isclass(parent) and not _is_property(found):
        # enum members, static and class methods, as the class hands them out
        return getattr(parent, name)
    if isinstance(found, (staticmethod, classmethod)):
        return found.__func__
    return found


def _resolve(path: str) -> dict[str, Any]:
    """Import the longest module prefix of ``path``, then walk the rest attribute by attribute.
    ``depth``: how many parts resolved; ``obj``: the object at that depth (None if none)."""
    parts = path.split(".")
    obj, depth = None, 0
    for i in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
        except Exception:  # noqa: BLE001 - not a module, or one that does not import here
            continue
        depth = i
        break
    if obj is None:
        return {"found": False, "obj": None, "depth": 0, "parts": parts}
    for j in range(depth, len(parts)):
        try:
            obj = _step(obj, parts[j])
        except Exception:  # noqa: BLE001 - AttributeError, or a descriptor that refuses
            return {"found": False, "obj": obj, "depth": j, "parts": parts}
    return {"found": True, "obj": obj, "depth": len(parts), "parts": parts}


def _doc_line(obj: Any) -> str | None:
    try:
        doc = obj.__dict__.get("__doc__") if inspect.isclass(obj) else getattr(obj, "__doc__", None)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(doc, str):
        return None
    for line in inspect.cleandoc(doc).splitlines():
        if line.strip():
            return _scrub(line.strip())[:300]
    return None


def _signature(obj: Any, name: str) -> str | None:
    kind = _kind(obj)
    if kind not in ("function", "class"):
        return None
    target = obj.__func__ if isinstance(obj, (staticmethod, classmethod)) else obj
    try:
        return str(inspect.signature(target))
    except (TypeError, ValueError):
        pass
    # native (pybind11) functions carry it as the first docstring line: "name(arg: type) -> ret"
    line = _doc_line(target)
    if line and line.startswith(name + "("):
        return line[len(name) :]
    return None


_STDLIB = frozenset(sys.stdlib_module_names)  # Python 3.10+


def _imported_from_elsewhere(member: Any) -> bool:
    """A module member that is a standard-library import (``List``, ``dataclass``, ``os``)."""
    if inspect.ismodule(member):
        return not member.__name__.startswith(("substance_painter", "_substance_painter"))
    if inspect.isclass(member) or inspect.isroutine(member) or type(member).__module__ == "typing":
        mod = getattr(member, "__module__", None)
        return isinstance(mod, str) and mod.split(".")[0] in _STDLIB
    return False


def _members(obj: Any, limit: int) -> dict[str, Any]:
    is_module = inspect.ismodule(obj)
    if is_module:
        names = {k for k in vars(obj) if not k.startswith("_")}
        path = getattr(obj, "__path__", None)
        if path:  # submodules not imported yet are listed too (read from disk, not imported)
            found = _get(lambda: list(pkgutil.iter_modules(path))) or []
            names |= {m.name for m in found if not m.name.startswith("_")}
    else:
        names = {k for k in (_get(lambda: dir(obj)) or []) if not k.startswith("_")}
    out, skipped = [], 0
    for name in sorted(names):
        if is_module and name not in vars(obj):
            out.append({"name": name, "kind": "module"})  # a submodule not imported yet
            continue
        try:
            member = _step(obj, name)
        except Exception:  # noqa: BLE001
            out.append({"name": name, "kind": "unknown"})
            continue
        if is_module and _imported_from_elsewhere(member):
            skipped += 1
            continue
        out.append({"name": name, "kind": _kind(member)})
    result: dict[str, Any] = {
        "members": out[:limit],
        "member_count": len(out),
        "truncated": len(out) > limit,
    }
    if skipped:
        result["standard_library_names_skipped"] = skipped
    return result


def _short_value(obj: Any) -> str:
    if isinstance(obj, enum.Enum):
        return f"{type(obj).__name__}.{obj.name}"
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return _scrub(repr(obj))[:200]
    if (
        isinstance(obj, (tuple, list))
        and len(obj) <= 16
        and all(x is None or isinstance(x, (bool, int, float, str)) for x in obj)
    ):
        return _scrub(repr(obj))[:200]
    return f"<{type(obj).__name__} object>"


@op("bridge.probe_api")
def bridge_probe_api(params: dict[str, Any]) -> dict[str, Any]:
    """Look up ``path`` (dotted, under ``substance_painter``) in this Painter build without
    calling it: exists, kind (module | class | function | enum | property | value), signature,
    the docstring's first line. ``members``: true also lists public member names with their
    kinds (up to ``limit``, default 200). A missing path answers exists: false with the nearest
    parent that does exist and close names, not an error."""
    path = str(params.get("path", "substance_painter")).strip()
    parts = path.split(".")
    if parts[0] != "substance_painter" or not all(p.isidentifier() for p in parts):
        raise OpError(
            f"path must be a dotted name under substance_painter (e.g. "
            f"substance_painter.layerstack.insert_fill), not {path!r}.",
            kind="bad_params",
        )
    if any(p.startswith("__") for p in parts):
        raise OpError("Double-underscore attributes are not probed.", kind="bad_params")
    try:
        limit = max(1, min(int(params.get("limit", 200)), 5000))
    except (TypeError, ValueError) as exc:
        raise OpError("limit must be a whole number.", kind="bad_params") from exc
    want_members = bool(params.get("members", False))

    r = _resolve(path)
    if not r["found"]:
        out: dict[str, Any] = {
            "path": path,
            "exists": False,
            "missing": parts[r["depth"]] if r["depth"] < len(parts) else None,
            "nearest_parent": ".".join(parts[: r["depth"]]) or None,
        }
        if r["obj"] is not None:
            out["parent_kind"] = _kind(r["obj"])
            candidates = _members(r["obj"], 100000)["members"]
            out["did_you_mean"] = difflib.get_close_matches(
                parts[r["depth"]], [m["name"] for m in candidates], n=5, cutoff=0.5
            )
            out["hint"] = "probe the nearest parent with members: true to list what it has"
        return out

    obj = r["obj"]
    kind = _kind(obj)
    out = {
        "path": path,
        "exists": True,
        "kind": kind,
        "signature": _signature(obj, parts[-1]),
        "doc": _doc_line(obj) if kind != "value" else None,
    }
    if kind == "value":
        out["type"] = type(obj).__name__
        out["value"] = _short_value(obj)
    if kind == "enum":
        values = _get(lambda: list(obj.__members__)) or []
        out["values"] = [str(v) for v in values][:limit]
    if want_members and kind != "property":
        out.update(_members(obj, limit))
    return out


# ---------------------------------------------------------------------------
# bridge.capabilities
# ---------------------------------------------------------------------------

#: (name, the API it needs (alternatives), what it gives the bridge)
FEATURES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "one_undo_step",
        ("substance_painter.layerstack.ScopedModification",),
        "a build or batch is one undo step with one texture recompute",
    ),
    ("javascript", ("substance_painter.js.evaluate",), "shader parameters and other alg.* calls"),
    (
        "events",
        ("substance_painter.event.DISPATCHER",),
        "bake progress and busy-state notifications",
    ),
    ("async_bake", ("substance_painter.baking.bake_async",), "baking mesh maps"),
    (
        "linked_bake_settings",
        ("substance_painter.baking.set_linked_group",),
        "one bake configuration shared by several texture sets",
    ),
    (
        "mesh_reload",
        ("substance_painter.project.reload_mesh",),
        "swapping the mesh while keeping the layers",
    ),
    (
        "mesh_export",
        ("substance_painter.export.export_mesh",),
        "exporting the mesh; painting by UV needs it for surface lookups",
    ),
    (
        "smart_material_export",
        ("substance_painter.layerstack.export_as_smart_material",),
        "saving a group as a .spsm smart material file",
    ),
    (
        "smart_mask_export",
        ("substance_painter.layerstack.export_as_smart_mask",),
        "saving a mask stack as a smart mask file",
    ),
    ("udim_workflow", ("substance_painter.project.ProjectWorkflow",), "UDIM (UV tile) projects"),
    (
        "geometry_masks",
        (
            "substance_painter.layerstack.GeometryMaskType",
            "substance_painter.layerstack.GeometryMaskMeshParams",
        ),
        "limiting a layer to some meshes or UV tiles",
    ),
    (
        "tone_mapping",
        ("substance_painter.display.get_tone_mapping",),
        "reading and setting the tone mapping",
    ),
    (
        "color_lut",
        ("substance_painter.display.set_color_lut_resource",),
        "setting the viewport colour LUT",
    ),
)

#: what Painter 12.2's API does not offer at all (Python or JavaScript), with how the bridge copes
NOT_IN_PAINTER_API: tuple[tuple[str, str], ...] = (
    (
        "environment_exposure_and_rotation",
        "Only in the Display Settings panel: the display module and alg.display cover the "
        "environment map, colour LUT, tone mapping and camera only.",
    ),
    (
        "renderer_and_msaa_settings",
        "Viewport renderer, antialiasing (MSAA), shadows and the other viewer settings have no "
        "Python or JavaScript call.",
    ),
    (
        "delete_unused_project_resources",
        "The resource module cannot delete a project or session resource "
        "(replace_project_resources only swaps one); File > Clean removes unused ones and clears "
        "the history.",
    ),
    (
        "paint_strokes",
        "No call paints or reads a stroke (strokes are not accessible from the Python API); this "
        "server paints by sending tablet events to the 3D viewport instead (paint.stroke, "
        "paint.path).",
    ),
    (
        "move_or_duplicate_layers",
        "No move or duplicate call in Python or JavaScript; the bridge re-creates layers from a "
        "recipe and deletes the original for a move.",
    ),
    (
        "undo_redo",
        "No undo call in the API; the bridge drives the History panel's QUndoStack, or the Edit "
        "menu's action when the stack is not reachable.",
    ),
)


def _feature(needs: tuple[str, ...], gives: str) -> dict[str, Any]:
    for path in needs:
        if _resolve(path)["found"]:
            return {"available": True, "needs": path, "gives": gives}
    r = _resolve(needs[0])
    nearest = ".".join(r["parts"][: r["depth"]]) or None
    why = f"{' or '.join(needs)}: not in this Painter build"
    if nearest and nearest != needs[0]:
        why += f" (nearest existing: {nearest})"
    return {"available": False, "needs": " or ".join(needs), "gives": gives, "why": why}


def _policy_state() -> dict[str, Any]:
    pol = _policy()
    if pol is None:
        return {"present": False, "note": "policy module not present"}
    try:
        state = {"present": True, **_scrub_data(pol.effective().describe())}
    except Exception as exc:  # noqa: BLE001
        return {"present": True, "error": _error_text(exc)}
    try:
        from . import sinks

        # Painter functions whose file arguments are checked where they are used
        state["file_checks"] = sinks.describe()
    except Exception:  # noqa: BLE001 - an older plugin without sinks.py
        pass
    return state


@op("bridge.capabilities")
def bridge_capabilities(params: dict[str, Any]) -> dict[str, Any]:
    """Which optional parts of Painter's API this build has ({available, needs, gives, why}),
    whether the undo stack is reachable, what the API does not offer at all, the connection's
    policy and the op count. Only looks: nothing is called that changes anything."""
    features = {name: _feature(needs, gives) for name, needs, gives in FEATURES}
    hist = _hist()
    features["undo_stack"] = {
        "available": hist is not None,
        "needs": "the History panel's QUndoStack (QUndoView, through PySide6)",
        "gives": "exact undo, history.list, dry runs and rollbacks of batches, bridge.verify_undo",
    }
    if hist is None:
        features["undo_stack"]["why"] = (
            "the History panel's undo stack was not found (no main window, or this "
            "build hides it); undo falls back to the Edit menu action"
        )
    camera = _resolve("substance_painter.display.Camera")["found"]
    features["native_painting"] = {
        "available": camera,
        "needs": "substance_painter.display.Camera and the 3D viewport widget",
        "gives": "brush strokes and paths painted with Painter's own tools "
        "(paint.stroke, paint.path)",
        "note": "probed by presence only; paint.stroke confirms it on the live viewport",
    }
    if not camera:
        features["native_painting"]["why"] = (
            "substance_painter.display.Camera: not in this Painter build"
        )
    return {
        "painter_version": marshal.value(_get(lambda: application.version())),
        "features": features,
        "available": sorted(k for k, v in features.items() if v["available"]),
        "missing": sorted(k for k, v in features.items() if not v["available"]),
        "not_in_painter_api": [{"name": n, "why": why} for n, why in NOT_IN_PAINTER_API],
        "policy": _policy_state(),
        "ops": len(op_names()),
    }


# ---------------------------------------------------------------------------
# edit, undo, verify
# ---------------------------------------------------------------------------


class _Skip(Exception):
    """A check that cannot run here (no project, no undo stack, ...)."""


class _Fail(Exception):
    """A check that ran and found something wrong."""


def _mutation_blocker(discard_redo: bool) -> tuple[str, str] | None:
    """(why, kind) when a test edit could not be undone safely; None when it can."""
    if not _get(lambda: project.is_open()):
        return "No project is open in Substance Painter, so there is nothing to edit.", "no_project"
    if _get(lambda: project.is_busy()):
        return "Painter is busy (loading, baking or computing); try again when it is idle.", "busy"
    if _get(lambda: project.is_in_edition_state()) is False:
        return "The project is still loading (Painter is not in its edition state yet).", "busy"
    hist = _hist()
    if hist is None:
        return (
            "Painter's undo stack is not reachable (the History panel's QUndoStack was not found), "
            "so a test edit could not be undone. Nothing was changed.",
            "unsupported",
        )
    try:
        first, count = int(hist.index()), int(hist.count())
        redo = [str(hist.text(i)) for i in range(first, count)] if hist.canRedo() else []
    except Exception as exc:  # noqa: BLE001
        return (
            f"Painter's undo stack did not answer ({_error_text(exc)}). Nothing was changed.",
            "unsupported",
        )
    # a new edit discards the redo steps; only the ones these tests left behind may go unasked
    theirs = [t for t in redo if t not in TEST_STEPS]
    if theirs and not discard_redo:
        steps = f"{len(redo)} undone step" + ("" if len(redo) == 1 else "s")
        return (
            f"Painter's history has {steps} that can still be redone; a test edit would discard "
            "them. Redo them or make any edit first, or pass discard_redo: true. Nothing was "
            "changed.",
            "redo_pending",
        )
    return None


def _cleanup(created: list[int], before: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Delete the test's own layers directly (when undo did not), and say what is still left."""
    deleted, failed = [], []
    with scope.modification("Claude: remove test layer"):
        for uid in created:
            try:
                node = ops._node(uid)
            except Exception:  # noqa: BLE001 - already gone
                continue
            try:
                layerstack.delete_node(node)
                deleted.append(uid)
            except Exception as exc:  # noqa: BLE001
                failed.append({"uid": uid, "error": _error_text(exc)})
    left = review.diff(before, _snapshot())
    clean = not (left["added"] or left["removed"] or left["changed"])
    return {"deleted": deleted, "failed": failed, "clean": clean, "left_over": left}


def _round_trip(label: str, body: Callable[[list[int]], None], hist: Any) -> dict[str, Any]:
    """Run ``body`` inside one ``scope.modification(label)`` block, undo back to the history index
    recorded before it, and confirm the layer stacks and the index match the start exactly.

    ``body`` appends the uid of every layer it creates to the list it is given. If undo does not
    restore the start, those layers are deleted directly and the result says what is left."""
    start = _index(hist)
    before = _snapshot()
    created: list[int] = []
    error = None
    with scope.modification(label) as one:
        try:
            body(created)
        except Exception as exc:  # noqa: BLE001 - reported; the undo below still runs
            error = exc
    mid = _snapshot()
    after_edit = _index(hist)
    out: dict[str, Any] = {
        "start_index": start,
        "index_after_edit": after_edit,
        "created": list(created),
        "made": review.diff(before, mid),
    }
    if error is not None:
        out["error"] = _error_text(error)
    out["single_undo_step"] = bool(one) and start is not None and after_edit == start + 1
    if start is not None and after_edit is not None and after_edit > start:
        out["history_entry"] = _scrub(_get(lambda: hist.text(start)) or "")
    t = time.perf_counter()
    if start is not None and after_edit is not None and after_edit > start:
        out["undone"] = bool(ops._undo_to(start))
    else:
        # no history entry was added: undoing would revert the person's own last step instead
        out["undone"] = False
    after = _snapshot()
    now = _index(hist)
    out["index_now"] = now
    out["undo_steps"] = (after_edit - now) if after_edit is not None and now is not None else None
    out["undo_seconds"] = round(time.perf_counter() - t, 3)
    out["restored"] = after == before and now is not None and now == start
    if not out["restored"]:
        out["left_over"] = review.diff(before, after)
        if now != start:
            out["left_over"]["history_index"] = [start, now]
        out["cleanup"] = _cleanup(created, before)
    return out


def _left_over_text(rt: dict[str, Any]) -> str:
    parts = []
    if rt.get("index_now") != rt.get("start_index"):
        parts.append(
            f"undo did not get back to history index {rt.get('start_index')} "
            f"(now {rt.get('index_now')})"
        )
    left = rt.get("left_over") or {}
    if left.get("added") or left.get("removed") or left.get("changed"):
        parts.append(f"after undo the layer stacks differ from the start: {left.get('summary')}")
    cleanup = rt.get("cleanup") or {}
    if cleanup.get("deleted"):
        parts.append(f"deleted the test layer(s) {cleanup['deleted']} directly")
    if cleanup.get("failed"):
        parts.append(f"could not delete {cleanup['failed']}")
    if cleanup:
        parts.append(
            "nothing is left over in the layer stacks"
            if cleanup.get("clean")
            else f"still left over: {cleanup['left_over']['summary']}; check the layer stack"
        )
    return "; ".join(parts) or "undo did not restore the start"


@op("bridge.verify_undo")
def bridge_verify_undo(params: dict[str, Any]) -> dict[str, Any]:
    """Check that undo really reverts the bridge's edits: insert one fill layer at the top of the
    first texture set (one history step), undo back to where the history was, and confirm the
    layer stacks and the history index match the start exactly. If they do not, the test layer
    is deleted directly and the result lists what is left over. Needs an open, idle project and
    Painter's undo stack. Refuses when undone steps that can still be redone would be discarded
    by the test edit (``discard_redo``: true allows it); steps these tests left behind do not
    count."""
    t0 = time.perf_counter()
    blocked = _mutation_blocker(bool(params.get("discard_redo", False)))
    if blocked:
        raise OpError(blocked[0], kind=blocked[1])
    hist = _hist()
    steps: list[str] = []
    start = _index(hist)
    nodes = len(_snapshot())
    steps.append(f"recorded history index {start} and {nodes} node(s) in the layer stacks")
    where: dict[str, Any] = {}

    def body(created: list[int]) -> None:
        stack = ops._stack(None)
        where["texture_set"] = ops._tsname(ops._texture_set(None))
        node = layerstack.insert_fill(layerstack.InsertPosition.from_textureset_stack(stack))
        created.append(int(node.uid()))
        _get(lambda: node.set_name(UNDO_CHECK_LAYER))

    rt = _round_trip(UNDO_CHECK_STEP, body, hist)
    uid = rt["created"][0] if rt["created"] else None
    appeared = uid is not None and any(a["uid"] == uid for a in rt["made"]["added"])
    if uid is None:
        steps.append(f"could not insert the test layer: {rt.get('error')}")
    else:
        steps.append(
            f"inserted fill layer {uid} at the top of {where.get('texture_set')!r}"
            + (" as one history step" if rt["single_undo_step"] else "")
        )
        steps.append(
            "the layer is in the stack" if appeared else "the layer did NOT appear in the stack"
        )
    if rt["undone"]:
        steps.append(f"undid {rt['undo_steps']} step(s) back to history index {rt['start_index']}")
    if rt["restored"]:
        steps.append("the layer stacks and the history index match the start exactly")
    else:
        steps.append(_left_over_text(rt))
    ok = bool(rt["restored"] and appeared and "error" not in rt)
    out: dict[str, Any] = {
        "ok": ok,
        "steps": steps,
        "seconds": round(time.perf_counter() - t0, 3),
        "history_index": start,
        "undo_steps": rt["undo_steps"],
        "single_undo_step": rt["single_undo_step"],
        "history_entry": rt.get("history_entry"),
    }
    if "error" in rt:
        out["error"] = rt["error"]
    if not rt["restored"]:
        out["left_over"] = rt["left_over"]
        out["cleanup"] = rt["cleanup"]
    return out


# ---------------------------------------------------------------------------
# bridge.smoke_test
# ---------------------------------------------------------------------------


def _need_project() -> None:
    if not _get(lambda: project.is_open()):
        raise _Skip("no project is open")


def _c_environment() -> Any:
    env = dispatch("bridge.environment", {})
    return (
        f"Painter {env.get('painter_version') or '?'}, Python {env.get('python')}, "
        f"{env.get('ops')} ops",
        env,
    )


def _c_project() -> Any:
    status = dispatch("project.status", {})
    if not status.get("open"):
        return "no project is open: the checks that need one are skipped"
    info = dispatch("project.info", {})
    sets = info.get("texture_sets") or []
    ready = "ready" if status.get("ready") else "not ready yet"
    return f"open, {ready}, {len(sets)} texture set(s), needs saving: {info.get('needs_saving')}"


def _c_texture_sets() -> Any:
    _need_project()
    sets = dispatch("textureset.list", {}).get("texture_sets") or []
    if not sets:
        raise _Fail("the project lists no texture sets")
    desc = []
    for s in sets:
        channels = sum(len(st.get("channels") or []) for st in s.get("stacks") or [])
        if not channels:
            raise _Fail(f"texture set {s.get('name')!r} lists no channels")
        size = (s.get("resolution") or [None])[0]
        desc.append(f"{s.get('name')} ({size}px, {channels} channels)")
    return f"{len(sets)} texture set(s): " + ", ".join(desc)


def _c_layer_trees() -> Any:
    _need_project()
    parts = []
    for ts in textureset.all_texture_sets():
        name = ops._tsname(ts)
        stacks = _get(lambda ts=ts: ts.all_stacks()) or [None]
        for st in stacks:
            sname = _get(lambda st=st: st.name()) if st is not None else None
            call: dict[str, Any] = {"texture_set": name}
            if sname:
                call["stack_name"] = sname
            roots = dispatch("layers.tree", call).get("layers") or []
            label = f"{name}/{sname}" if sname else name
            parts.append(f"{label}: {len(roots)} layer(s), {_count_nodes(roots)} node(s)")
    if not parts:
        raise _Fail("no layer stacks found")
    return "; ".join(parts)


def _c_resource_search() -> Any:
    out = dispatch("resource.search", {"query": "", "usage": "environment", "limit": 3})
    total = int(out.get("total") or 0)
    if total and not out.get("resources"):
        raise _Fail(f"the search counted {total} result(s) but returned none")
    return f"{total} environment map(s) on the shelves" + (
        "" if total else " (the shelves may still be loading)"
    )


def _c_history() -> Any:
    _need_project()
    if _hist() is None:
        raise _Skip("Painter's undo stack is not reachable")
    out = dispatch("history.list", {"limit": 3})
    entries = out.get("entries") or []
    last = f", last step {_scrub(entries[-1].get('text'))!r}" if entries else ""
    return f"history index {out.get('index')} of {out.get('count')}{last}"


def _c_display() -> Any:
    _need_project()
    out = dispatch("display.get", {})
    shaders = out.get("shaders")
    sh = (
        f"{len(shaders)} shader(s)"
        if isinstance(shaders, list)
        else f"shaders not readable ({shaders})"
    )
    return f"tone mapping {out.get('tone_mapping')}, {sh}"


def _c_bake_preflight() -> Any:
    _need_project()
    reports = dispatch("baking.preflight", {}).get("texture_sets") or []
    problems = sum(len(r.get("problems") or []) for r in reports)
    warnings = sum(len(r.get("warnings") or []) for r in reports)
    return (
        f"{len(reports)} texture set(s) checked: {problems} problem(s) and {warnings} warning(s) "
        "in the bake settings"
    )


def _c_safety() -> Any:
    pol = _policy()
    if pol is None:
        raise _Skip("policy module not present")
    desc = _scrub_data(pol.effective().describe())
    mode = desc.get("exec")
    notes, problems = [f"exec mode {mode}"], []
    if mode != "full":
        try:
            dispatch("python.exec", {"code": "import os"})
        except Exception as exc:  # noqa: BLE001 - any refusal is what this looks for
            notes.append(
                "python.exec of 'import os' is refused "
                f"({getattr(exc, 'kind', type(exc).__name__)})"
            )
        else:
            problems.append(f"python.exec ran 'import os' although the exec mode is {mode}")
    else:
        notes.append("python.exec runs any Python in this mode (not tried)")
    error_type = getattr(pol, "PolicyError", None)
    try:
        pol.check_path(str(PLUGIN_DIR / "x.py"), "write")  # only asks the rule; nothing is written
    except Exception as exc:  # noqa: BLE001
        if error_type is not None and isinstance(exc, error_type):
            notes.append(
                "writing a .py file into the plugin's folder is refused "
                f"({getattr(exc, 'kind', '')})"
            )
        else:
            problems.append(f"check_path raised {_error_text(exc)} instead of a PolicyError")
    else:
        problems.append("the policy allows writing a .py file into the plugin's own folder")
    if problems:
        raise _Fail("; ".join(problems))
    return "; ".join(notes), {"policy": desc}


READ_CHECKS: dict[str, Callable[[], Any]] = {
    "environment": _c_environment,
    "project": _c_project,
    "texture_sets": _c_texture_sets,
    "layer_trees": _c_layer_trees,
    "resource_search": _c_resource_search,
    "history": _c_history,
    "display": _c_display,
    "bake_preflight": _c_bake_preflight,
    "safety": _c_safety,
}
CHECKS = (*READ_CHECKS, "edits")
EDIT_STEPS = (
    "edits.insert_fill",
    "edits.fill_colour",
    "edits.add_mask",
    "edits.rename",
    "edits.levels_effect",
)


def _entry(name: str, status: str, seconds: float, detail: str, data: Any = None) -> dict[str, Any]:
    out = {"name": name, "status": status, "seconds": round(seconds, 3), "detail": detail}
    if data is not None:
        out["data"] = data
    return out


def _run(name: str, fn: Callable[[], Any]) -> dict[str, Any]:
    """Run one check; a failure is recorded, never raised."""
    t = time.perf_counter()
    try:
        got = fn()
    except _Skip as exc:
        return _entry(name, "skip", time.perf_counter() - t, _scrub(exc))
    except Exception as exc:  # noqa: BLE001 - a failing check never stops the others
        return _entry(name, "fail", time.perf_counter() - t, _error_text(exc))
    detail, data = got if isinstance(got, tuple) else (got, None)
    return _entry(name, "pass", time.perf_counter() - t, _scrub(detail), data)


def _hex_close(a: Any, b: str, tol: int = 3) -> bool:
    try:
        x = [int(str(a).lstrip("#")[i : i + 2], 16) for i in (0, 2, 4)]
        y = [int(b.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4)]
    except ValueError:
        return False
    return all(abs(p - q) <= tol for p, q in zip(x, y, strict=True))


def _edit_checks(
    mutate: bool, discard_redo: bool
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The mutating part: one undo step of edits on a new test layer, each step verified, then
    undone and the start verified exactly."""
    if not mutate:
        return [_entry("edits", "skip", 0, "mutate is false: no test edits were made")], None
    blocked = _mutation_blocker(discard_redo)
    if blocked:
        return [_entry("edits", "skip", 0, blocked[0])], None
    hist = _hist()
    results: list[dict[str, Any]] = []
    made: dict[str, Any] = {}

    def insert() -> str:
        out = dispatch("layers.insert_fill", {"at": "top", "name": SMOKE_LAYER})
        made["uid"] = uid = int(out["uid"])
        made["created"].append(uid)
        if uid not in _snapshot():
            raise _Fail(f"layers.insert_fill answered uid {uid} but the layer is not in the stack")
        return f"fill layer {uid} inserted at the top of {ops._tsname(ops._texture_set(None))!r}"

    def colour() -> str:
        channels = [c["channel"] for c in ops._channel_info(ops._stack(None))]
        if not channels:
            raise _Fail("the stack lists no channels")
        channel, value = (
            ("BaseColor", SMOKE_COLOUR) if "BaseColor" in channels else (channels[0], 0.5)
        )
        out = dispatch("fill.set", {"uid": made["uid"], "channels": {channel: value}})
        got = (out.get("channels") or {}).get(channel)
        if not isinstance(got, dict):
            raise _Fail(
                f"{channel} is not set on the fill after fill.set "
                f"(active: {out.get('active_channels')})"
            )
        if isinstance(value, str) and not _hex_close(got.get("color"), value):
            raise _Fail(f"{channel} reads back {got}, not {value}")
        if not isinstance(value, str) and abs(float(got.get("value", -1)) - value) > 0.02:
            raise _Fail(f"{channel} reads back {got}, not {value}")
        return f"{channel} reads back {got}"

    def mask() -> str:
        out = dispatch("layers.add_mask", {"uid": made["uid"], "background": "Black"})
        if not out.get("has_mask"):
            raise _Fail("the layer has no mask after layers.add_mask")
        return "black mask added"

    def rename() -> str:
        out = dispatch("layers.set", {"uid": made["uid"], "name": SMOKE_LAYER_RENAMED})
        if out.get("name") != SMOKE_LAYER_RENAMED:
            raise _Fail(f"the layer is called {out.get('name')!r} after layers.set")
        return f"renamed to {SMOKE_LAYER_RENAMED!r}"

    def levels() -> str:
        out = dispatch(
            "layers.insert_levels_effect", {"at": "inside", "uid": made["uid"], "stack": "Mask"}
        )
        layer = dispatch("layers.get", {"uid": made["uid"]})
        if not any(e.get("uid") == out.get("uid") for e in layer.get("mask_effects") or []):
            raise _Fail(f"levels effect {out.get('uid')} is not in the layer's mask stack")
        return f"levels effect {out.get('uid')} in the mask"

    def body(created: list[int]) -> None:
        made["created"] = created
        results.append(_run(EDIT_STEPS[0], insert))
        for name, fn in zip(EDIT_STEPS[1:], (colour, mask, rename, levels), strict=True):
            if "uid" not in made:
                results.append(_entry(name, "skip", 0, "the test layer could not be inserted"))
            else:
                results.append(_run(name, fn))

    rt = _round_trip(SMOKE_STEP, body, hist)
    if rt["restored"]:
        detail = (
            f"undid {rt['undo_steps']} step(s) back to history index {rt['start_index']}; "
            "the layer stacks match the start exactly"
        )
        if not rt["single_undo_step"]:
            detail += " (the edits were not grouped into one undo step)"
        status = "pass"
    else:
        detail, status = _left_over_text(rt), "fail"
    results.append(_entry("edits.undo_restores", status, rt["undo_seconds"], _scrub(detail)))
    return results, rt


@op("bridge.smoke_test")
def bridge_smoke_test(params: dict[str, Any]) -> dict[str, Any]:
    """Non-destructive end-to-end check of the bridge. Read checks: environment, project,
    texture_sets, layer_trees, resource_search, history, display, bake_preflight, safety. With
    ``mutate`` (default true), an open idle project and Painter's undo stack: "edits" inserts a
    fill layer, sets a colour, adds a black mask, renames it and adds a levels effect in one undo
    step, verifies each, then undoes it and confirms the layer stacks match the start exactly.
    ``checks``: run only these names. ``discard_redo``: allow the edits even when undone steps
    could still be redone (the edit discards them; steps these tests left behind do not count).
    Every check is reported as pass, fail or skip; a failing check never stops the others."""
    t0 = time.perf_counter()
    mutate = bool(params.get("mutate", True))
    discard_redo = bool(params.get("discard_redo", False))
    wanted = params.get("checks")
    if isinstance(wanted, str):
        wanted = [wanted]
    if wanted is not None:
        if not isinstance(wanted, list) or not all(isinstance(w, str) for w in wanted):
            raise OpError("checks must be a list of check names.", kind="bad_params")
        unknown = [w for w in wanted if w not in CHECKS]
        if unknown:
            raise OpError(
                f"Unknown check(s) {unknown}. Checks: {', '.join(CHECKS)}", kind="bad_params"
            )
    selected = [c for c in CHECKS if wanted is None or c in wanted]

    is_open = bool(_get(lambda: project.is_open()))
    saving_before = _get(lambda: bool(project.needs_saving())) if is_open else None
    index_before = _index(_hist()) if is_open else None
    results: list[dict[str, Any]] = []
    rt = None
    for name in selected:
        if name == "edits":
            entries, rt = _edit_checks(mutate, discard_redo)
            results.extend(entries)
        else:
            results.append(_run(name, READ_CHECKS[name]))
    saving_after = _get(lambda: bool(project.needs_saving())) if is_open else None
    index_after = _index(_hist()) if is_open else None

    passed = sum(r["status"] == "pass" for r in results)
    failed = [r["name"] for r in results if r["status"] == "fail"]
    skipped = [r for r in results if r["status"] == "skip"]
    ran = passed + len(failed)
    if failed:
        summary = f"{len(failed)} of {ran} check(s) failed ({', '.join(failed)}); {passed} passed"
    else:
        summary = f"All {passed} check(s) that ran passed"
    if skipped:
        reasons = sorted(
            {
                re.split(r":\s|;\s|\.\s|\.$|\s\(", r["detail"], maxsplit=1)[0].strip()
                for r in skipped
            }
        )
        summary += f", {len(skipped)} skipped ({'; '.join(reasons)})"
    summary += "."
    if rt is not None and rt["restored"] and saving_before is False and saving_after:
        summary += (
            " Painter now marks the project as modified although every test edit was undone; the "
            "layer stacks are exactly as before, so there is nothing new to save."
        )
    elif rt is not None and not rt["restored"]:
        summary += (
            " Undo did not restore the start: see edits.undo_restores for what was cleaned up."
        )
    out: dict[str, Any] = {
        "ok": not failed,
        "passed": passed,
        "failed": len(failed),
        "skipped": len(skipped),
        "checks": results,
        "summary": summary,
        "seconds": round(time.perf_counter() - t0, 3),
        "needs_saving": {"before": saving_before, "after": saving_after},
        "history_index": {"before": index_before, "after": index_after},
    }
    if rt is not None:
        out["edits"] = {
            k: rt.get(k)
            for k in ("single_undo_step", "history_entry", "undo_steps", "start_index", "index_now")
        }
        if not rt["restored"]:
            out["edits"]["left_over"] = rt.get("left_over")
            out["edits"]["cleanup"] = rt.get("cleanup")
    return out
