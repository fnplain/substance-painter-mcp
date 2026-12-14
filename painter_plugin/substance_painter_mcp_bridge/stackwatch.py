"""Nodes that disappear as a side effect: a before / after uid diff of the layer stacks.

A mask fill effect once vanished from a live project with no call aimed at it and no delete
in the history (ERRORS.md P22). Every op that can edit the layer stacks now runs inside
:func:`watch`: the uids (with name, path and texture set) of every node are read before and
after, and a node that is gone afterwards without the op having said it would remove it is
reported in the result as ``unexpected_removals`` (an error message gets the same list).

Ops that delete on purpose go through :func:`delete` (or call :func:`expect` first), so a
deliberate delete is not reported; the node and everything inside it count as expected.
Nested ops (the calls of a batch) share the outermost watch. ``SP_MCP_STACK_WATCH=0``
turns the check off.
"""
from __future__ import annotations

import os
from typing import Any

from . import registry

#: ops that edit (or might edit) the layer stacks; read-only ones like stack.capture are
#: included where a suspicion has to be ruled out cheaply
WATCHED = frozenset({
    "bridge.batch", "effects.insert", "fill.set", "wear.add", "stack.apply", "stack.capture",
    "layers.add_mask", "layers.delete", "layers.edit", "layers.instance", "layers.set",
    "layers.set_fill_source", "layers.insert_fill", "layers.insert_paint", "layers.insert_group",
    "layers.insert_filter_effect", "layers.insert_generator_effect", "layers.insert_levels_effect",
    "layers.insert_smart_mask", "layers.insert_smart_material", "projections.scale",
    "source.set_parameters", "source.apply_preset",
    "resource.import", "resource.import_shelf", "resource.update_outdated",
    "channels.layer", "channels.set", "textureset.set_channel",
    "surface.apply", "surface.build_native", "mask.lines", "export.maps", "export.layer",
})

#: at most this many removed nodes are listed (the count is always given)
LIST_MAX = 50

_state: dict[str, Any] = globals().get("_state") or {"depth": 0, "expected": set()}


def _try(fn: Any) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return None


def _children(node: Any) -> list[tuple[str, Any]]:
    import substance_painter.layerstack as ls

    out: list[tuple[str, Any]] = []
    if isinstance(node, ls.GroupLayerNode):
        out += [("layer", c) for c in (_try(node.sub_layers) or [])]
    if isinstance(node, ls.LayerNode):
        out += [("content", e) for e in (_try(node.content_effects) or [])]
        if _try(node.has_mask):
            out += [("mask", e) for e in (_try(node.mask_effects) or [])]
    return out


def subtree_uids(node: Any) -> set[int]:
    """The uid of ``node`` and of every layer and effect inside it."""
    out = set()
    todo = [node]
    while todo:
        n = todo.pop()
        uid = _try(n.uid)
        if uid is not None:
            out.add(int(uid))
        todo += [c for _w, c in _children(n)]
    return out


def snapshot() -> dict[int, dict[str, Any]] | None:
    """{uid: {name, path, where, texture_set}} of every node in every stack; None when no
    project is open or the stacks cannot be read."""
    try:
        import substance_painter.layerstack as ls
        import substance_painter.project as project
        import substance_painter.textureset as textureset

        if not project.is_open():
            return None
        out: dict[int, dict[str, Any]] = {}
        for ts in textureset.all_texture_sets():
            # a string property on Painter 11+ (calling it logs a deprecation), a method before
            name = _try(lambda ts=ts: ts.name if isinstance(ts.name, str) else ts.name())
            todo: list[tuple[Any, list[str], str]] = []
            for st in ts.all_stacks():
                todo += [(r, [], "layer") for r in reversed(list(ls.get_root_layer_nodes(st)))]
            while todo:
                node, path, where = todo.pop()
                me = path + [str(_try(node.get_name))]
                out[int(node.uid())] = {"name": me[-1], "path": " > ".join(me), "where": where,
                                        "texture_set": str(name)}
                todo += [(c, me, w) for w, c in reversed(_children(node))]
        return out
    except Exception:  # noqa: BLE001 - the check must never break the op it watches
        return None


def expect(node: Any) -> None:
    """``node`` (and everything inside it) is about to be removed on purpose."""
    if _state["depth"]:
        _state["expected"] |= subtree_uids(node)


def delete(node: Any) -> dict[str, Any]:
    """Delete ``node`` on purpose; returns {uid, name, type, nodes} of what was removed."""
    import substance_painter.layerstack as ls

    uids = subtree_uids(node)
    t = _try(node.get_type)
    info = {"uid": int(node.uid()), "name": _try(node.get_name),
            "type": getattr(t, "name", None) or (str(t) if t is not None else None),
            "nodes": len(uids)}
    if _state["depth"]:
        _state["expected"] |= uids
    ls.delete_node(node)
    return info


def moved(old: int, new: int) -> None:
    """A move re-created node ``old`` as ``new`` (Painter's API has no move). Kept for callers
    that still hold the old uid, such as the surface engine's layer per name."""
    m = _state.setdefault("moved", {})
    m[int(old)] = int(new)
    while len(m) > 4096:
        m.pop(next(iter(m)))


def moved_to(uid: int) -> int | None:
    """The uid that node ``uid`` has after the moves made since the plugin loaded; None if it
    was not moved."""
    m = _state.get("moved") or {}
    u, seen = int(uid), set()
    while u in m and u not in seen:
        seen.add(u)
        u = m[u]
    return None if u == int(uid) else u


def removed(before: dict[int, dict[str, Any]] | None,
            after: dict[int, dict[str, Any]] | None, expected: set[int]) -> list[dict[str, Any]]:
    if before is None or after is None:
        return []
    return [{"uid": u, **v} for u, v in before.items() if u not in after and u not in expected]


def _message(gone: list[dict[str, Any]]) -> str:
    names = ", ".join(f"{g['path']} (uid {g['uid']}, {g['texture_set']})" for g in gone[:5])
    more = f" and {len(gone) - 5} more" if len(gone) > 5 else ""
    return (f"{len(gone)} node(s) this call did not target disappeared from the layer stack: "
            f"{names}{more}. Check painter_history and undo if this was not wanted.")


def enabled() -> bool:
    value = os.environ.get("SP_MCP_STACK_WATCH", "1").strip().lower()
    return value not in ("0", "false", "off", "no")


def watch(name: str, params: dict[str, Any], run: Any) -> Any:
    """Run ``run()`` (the op ``name``); report nodes it removed without saying so."""
    if _state["depth"]:  # inside a batch: the outermost watch covers it
        return run()
    if name not in WATCHED or not enabled():
        return run()
    before = snapshot()
    _state["depth"], _state["expected"] = 1, set()
    try:
        result = run()
    except registry.OpError as exc:
        gone = removed(before, snapshot(), _state["expected"])
        if gone:
            raise registry.OpError(f"{exc} {_message(gone)}", kind=exc.kind) from exc
        raise
    finally:
        _state["depth"] = 0
    gone = removed(before, snapshot(), _state["expected"])
    _state["expected"] = set()
    if gone and isinstance(result, dict):
        result["unexpected_removals"] = {"count": len(gone), "nodes": gone[:LIST_MAX],
                                         "warning": _message(gone)}
    return result


registry.set_watch(watch)
