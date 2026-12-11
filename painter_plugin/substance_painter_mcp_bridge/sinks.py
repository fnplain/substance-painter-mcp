"""Path checks where Painter's API actually touches files ("sinks").

``policy.guard`` checks an op's parameters before the op runs. Some ops turn what they are
given into a file name on the way (a resource spec such as ``{"resource": "x.png"}`` is
imported by ``stackops.resource_id``, ``display.set`` and ``fill.set`` take one, a name
becomes a file next to an export), so the guard alone cannot see every file Painter opens.
This module wraps the Painter functions that read or write files and checks the very value
Painter receives, under the policy of the connection whose request is running.

The checks apply only while a bridge request is running (``policy.current_session()``):
Painter's own UI and other plugins are never affected. ``install`` is idempotent and
``uninstall`` puts the original functions back (the plugin does both when it starts and
stops, so a reload swaps in the new checks). Each wrapper keeps the function it wraps as
``_sp_mcp_original``.
"""

from __future__ import annotations

import functools
import importlib
import os
import re
from collections.abc import Callable, Mapping
from typing import Any

from . import policy
from .registry import OpError

_MARK = "_sp_mcp_original"

#: (module under substance_painter, attribute ("Class.method" for a method), access for any
#: keyword argument whose name holds "path" or "file", checks by position). A check is
#: "read" / "write" (a path, or a list of paths), "name" (becomes a file name), "export_config"
#: (export.export_project_textures' JSON) or "bake_properties" (every mapping argument:
#: {Property: value}, where File and FileList properties hold paths). Positions count
#: ``self`` for a plain method.
SINKS: tuple[tuple[str, str, str, tuple[tuple[int, str], ...]], ...] = (
    ("resource", "import_project_resource", "read", ((0, "read"),)),
    ("resource", "import_session_resource", "read", ((0, "read"),)),
    ("resource", "Shelf.import_resource", "read", ((1, "read"), (3, "name"), (4, "name"))),
    ("resource", "Resource.set_custom_preview", "read", ((1, "read"),)),
    ("project", "open", "read", ((0, "read"),)),
    ("project", "create", "read", ((0, "read"), (1, "read"), (2, "read"))),
    ("project", "save_as", "write", ((0, "write"),)),
    ("project", "save_as_copy", "write", ((0, "write"),)),
    ("project", "save_as_template", "write", ((0, "write"),)),
    ("project", "reload_mesh", "read", ((0, "read"),)),
    ("export", "export_mesh", "write", ((0, "write"),)),
    ("export", "export_project_textures", "write", ((0, "export_config"),)),
    ("layerstack", "export_as_smart_material", "write", ((1, "name"), (2, "write"))),
    ("layerstack", "export_as_smart_mask", "write", ((1, "name"), (2, "write"))),
    ("layerstack", "create_smart_material", "write", ((1, "name"),)),
    ("layerstack", "create_smart_mask", "write", ((1, "name"),)),
    ("baking", "BakingParameters.set", "read", ((-1, "bake_properties"),)),
)

_PATH_KWARG = re.compile(r"path|file", re.I)
_FILE_WIDGETS = ("File", "FileList")
_BAKE_FILE_PROPS = ("HipolyMesh", "CageMesh")

# (owner, attribute, what was there before, label) for every wrapper put in place. Kept
# across importlib.reload so a reloaded module can still put the originals back.
_INSTALLED: list[tuple[Any, ...]] = globals().get("_INSTALLED", [])
_SKIPPED: list[str] = globals().get("_SKIPPED", [])


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------


def _refuse(label: str, exc: policy.PolicyError) -> OpError:
    return OpError(f"Painter's {label} was stopped: {exc}", kind=exc.kind)


def _check_path(label: str, value: Any, access: str) -> None:
    for text in _strings(value):
        for leaf in policy._leaves(text):
            try:
                policy.check_path(leaf, access)
            except policy.PolicyError as exc:
                raise _refuse(label, exc) from exc


def _check_name(label: str, value: Any, what: str = "name") -> None:
    try:
        policy.check_name(value, what)
    except policy.PolicyError as exc:
        raise _refuse(label, exc) from exc


def _strings(value: Any) -> list[str]:
    """The strings in a path argument: itself, or the items of a list or mapping of them."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    if isinstance(value, os.PathLike):
        return [os.fspath(value)]
    return []


def _export_file_name(label: str, name: str, export_path: Any) -> None:
    if any(bad in name for bad in ("\x00", ":")) or name[:1] in ("/", "\\") \
            or re.match(r"^[A-Za-z]:", name) \
            or any(part == ".." for part in re.split(r"[\\/]+", name)):
        raise OpError(f"Painter's {label} was stopped: fileName {name!r} may not be absolute or "
                      "contain '..', ':' or a NUL character (files go inside exportPath).",
                      kind="path_denied")
    if isinstance(export_path, str) and export_path.strip():
        _check_path(label, os.path.join(export_path, name), "write")


def _check_export_config(label: str, config: Any) -> None:
    if not isinstance(config, Mapping):
        return
    export_path = config.get("exportPath")
    if export_path is not None:
        _check_path(label, export_path, "write")
    stack: list[Any] = [config]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key == "fileName" and isinstance(value, str):
                    _export_file_name(label, value, export_path)
                else:
                    stack.append(value)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)


def _call(getter: Any) -> Any:
    try:
        return getter() if callable(getter) else None
    except Exception:  # noqa: BLE001 - a property that cannot say: decide by its value
        return None


def _check_bake_properties(label: str, values: Any) -> None:
    if not isinstance(values, Mapping):
        return
    for prop, value in values.items():
        name = prop if isinstance(prop, str) else _call(getattr(prop, "name", None)) or ""
        widget = _call(getattr(prop, "widget_type", None))
        is_file = widget in _FILE_WIDGETS or name in _BAKE_FILE_PROPS
        for text in _strings(value):
            for leaf in policy._leaves(text):
                if not is_file and not policy.looks_like_path(leaf, str(name)):
                    continue
                if "://" in leaf and not leaf.lower().startswith("file:"):
                    raise OpError(f"Painter's {label} was stopped: {name} {leaf!r} is not a file "
                                  "path or file:// URL.", kind="path_denied")
                try:
                    policy.check_path(leaf, "read")
                except policy.PolicyError as exc:
                    raise _refuse(label, exc) from exc


def _run_checks(label: str, keyword_access: str, checks: tuple[tuple[int, str], ...],
                args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    kinds = {kind for _, kind in checks}
    for index, kind in checks:
        if index < 0:
            values = [*args, *kwargs.values()]
        elif index < len(args):
            values = [args[index]]
        else:
            continue
        for value in values:
            if value is None:
                continue
            if kind in ("read", "write"):
                _check_path(label, value, kind)
            elif kind == "name":
                _check_name(label, value)
            elif kind == "export_config":
                _check_export_config(label, value)
            elif kind == "bake_properties":
                _check_bake_properties(label, value)
    for key, value in kwargs.items():
        if value is None:
            continue
        if "export_config" in kinds and isinstance(value, Mapping):
            _check_export_config(label, value)
        elif "name" in kinds and key in ("name", "group"):
            _check_name(label, value, key)
        elif _PATH_KWARG.search(key) and "bake_properties" not in kinds:
            _check_path(label, value, keyword_access)


# ---------------------------------------------------------------------------
# install / uninstall
# ---------------------------------------------------------------------------


def _unwrap(fn: Any) -> Any:
    seen = 0
    while hasattr(fn, _MARK) and seen < 16:
        fn = getattr(fn, _MARK)
        seen += 1
    return fn


def _wrap(fn: Callable[..., Any], label: str, keyword_access: str,
          checks: tuple[tuple[int, str], ...]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def checked(*args: Any, **kwargs: Any) -> Any:
        if policy.current_session() is not None:
            _run_checks(label, keyword_access, checks, args, kwargs)
        return fn(*args, **kwargs)

    checked.__dict__.pop(_MARK, None)  # functools.wraps copied it if fn was a wrapper
    setattr(checked, _MARK, fn)
    return checked


def _owner(module_name: str, attribute: str) -> tuple[Any, str] | None:
    try:
        owner: Any = importlib.import_module(f"substance_painter.{module_name}")
    except ImportError:
        return None
    *classes, name = attribute.split(".")
    for cls in classes:
        owner = getattr(owner, cls, None)
        if owner is None:
            return None
    return owner, name


def install() -> list[str]:
    """Wrap every sink this Painter has; returns their names. Safe to call again."""
    uninstall()
    _SKIPPED.clear()
    done = []
    for module_name, attribute, keyword_access, checks in SINKS:
        label = f"{module_name}.{attribute}"
        found = _owner(module_name, attribute)
        if found is None:
            _SKIPPED.append(f"{label} (not in this Painter)")
            continue
        owner, name = found
        raw = owner.__dict__.get(name) if isinstance(owner, type) else getattr(owner, name, None)
        if raw is None:
            _SKIPPED.append(f"{label} (not in this Painter)")
            continue
        if isinstance(raw, (staticmethod, classmethod)):
            original = _unwrap(raw.__func__)
            new: Any = type(raw)(_wrap(original, label, keyword_access, checks))
            restore: Any = type(raw)(original)
        elif callable(raw):
            original = _unwrap(raw)
            new = _wrap(original, label, keyword_access, checks)
            restore = original
        else:
            _SKIPPED.append(f"{label} (not a function)")
            continue
        try:
            setattr(owner, name, new)
        except (AttributeError, TypeError) as exc:
            _SKIPPED.append(f"{label} (cannot be wrapped: {exc})")
            continue
        _INSTALLED.append((owner, name, restore, label))
        done.append(label)
    return done


def uninstall() -> None:
    """Put back every function ``install`` wrapped."""
    while _INSTALLED:
        owner, name, restore = _INSTALLED.pop()[:3]
        try:
            setattr(owner, name, restore)
        except (AttributeError, TypeError):
            pass


def installed() -> list[str]:
    return sorted(entry[3] for entry in _INSTALLED)


def skipped() -> list[str]:
    return list(_SKIPPED)


def describe() -> dict[str, Any]:
    return {"installed": installed(), "skipped": skipped()}
