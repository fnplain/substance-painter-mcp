"""Channels, baking and texture sets.

* ``channels.set``          add, change or remove a channel on one, several or every texture set;
                            ``dry_run`` lists the layers whose content a removal would drop
* ``channels.usage``        per texture set and channel: format, memory, how many layers use it,
                            where it is hidden, and the channels no layer uses
* ``channels.layer``        hide, show or solo channels of layers. Hiding sets the channel's
                            blending to Disable (what Painter's layer stack does) and remembers
                            the previous mode in the project, so show puts it back
* ``display.channel_view``  the viewport's view: material, lighting, one channel or one mesh map
* ``bake.run``              bake queue: several sets one after the other, only some maps, at a
                            size; the sets' own settings are put back after each bake; progress,
                            cancel
* ``bake.maps``             every mesh map per texture set: baked or not, enabled for baking,
                            linked sets, output size; optionally written out as image files
* ``textureset.resolution`` one, several or all sets in one call (``set_resolutions``), by size
                            or by scale
* ``textureset.uv_tiles``   UDIM tiles: number, name, description, resolution, meshes; rename
* ``textureset.rename``     a texture set's name and description
"""

from __future__ import annotations

import inspect
import json
import math
import time
from typing import Any

import substance_painter.baking as baking
import substance_painter.event as spevent
import substance_painter.project as project
import substance_painter.textureset as textureset

from . import marshal, scope
from .ops import _channel_info as channel_info
from .ops import _enum_member, _node, _require_project, _texture_set, _try, prop_or_method
from .projectops import _channel_bytes
from .registry import OpError, op, require
from .stackops import CHANNEL_ALIASES, _cname, _norm, _walk, blending, channel_type, tsn

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def texture_sets(spec: Any) -> list[Any]:
    """Texture sets from None (the first one), "*" / "all", a name, or a list of names."""
    _require_project()
    if isinstance(spec, str) and spec.strip().lower() in ("*", "all"):
        return list(textureset.all_texture_sets())
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise OpError("An empty list of texture sets.", kind="bad_params")
        out = []
        for name in spec:
            ts = _texture_set(name)
            if ts not in out:
                out.append(ts)
        return out
    return [_texture_set(spec)]


def _listify(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def _mode(node: Any, ct: Any) -> Any:
    return _cname(_try(lambda: node.get_blending_mode(ct)))


def _stack_channels(node: Any) -> list[Any]:
    return list(_try(lambda: node.get_stack().all_channels()) or [])


def _layer_channels(node: Any) -> list[Any]:
    """The channels a layer or content effect works on: its active channels when it has some;
    otherwise every channel of its stack (paint layers and groups have no active channels, and
    a new fill starts with none enabled but still blends every channel)."""
    active = _try(lambda: node.active_channels)
    if active:
        return sorted(active, key=lambda c: str(_cname(c)))
    return _stack_channels(node)


#: nodes that hold painted content in any channel of the stack (no active channels in the API)
_PAINTED = ("PaintLayer", "PaintEffect")


def _content_channels(node: Any) -> tuple[list[Any], bool]:
    """(channels whose content a node holds, whether that is only possibly so). Fills and
    effects: their active channels. Paint layers and paint effects: every channel, since the
    API cannot tell which ones hold paint. Groups and instances: none of their own."""
    active = _try(lambda: node.active_channels)
    if active is not None:
        return list(active), False
    if str(_cname(_try(node.get_type))) in _PAINTED:
        return _stack_channels(node), True
    return [], False


def _texts(obj: Any, attr: str) -> Any:
    """A name or description that is a method on some API versions and a property on others
    (the property's string is never called: that logs a deprecation warning in Painter)."""
    return _try(lambda: prop_or_method(obj, attr))


def _set_text(obj: Any, attr: str, value: str) -> str:
    """Write a name / description through whatever this API version offers: a setter method,
    a property with a setter, or a method that takes the new value. Read back to confirm."""
    value = str(value)
    how = None
    setter = getattr(obj, "set_" + attr, None)
    desc = inspect.getattr_static(type(obj), attr, None)
    try:
        if callable(setter):
            setter(value)
            how = "set_" + attr
        elif desc is not None and hasattr(desc, "__set__"):
            setattr(obj, attr, value)
            how = "property"
        else:
            fn = getattr(obj, attr, None)
            takes = 0
            if callable(fn):
                try:
                    takes = len(inspect.signature(fn).parameters)
                except (TypeError, ValueError):
                    takes = 0
            if takes >= 1:
                fn(value)
                how = "method"
    except (ValueError, RuntimeError) as exc:
        raise OpError(f"Painter refused the {attr} {value!r}: {exc}", kind="bad_params") from exc
    if how is None:
        raise OpError(
            f"This Painter version has no way to change a {type(obj).__name__}'s {attr}.",
            kind="unsupported",
        )
    got = _texts(obj, attr)
    if got != value:
        raise OpError(f"Painter kept the {attr} {got!r} instead of {value!r}.", kind="unsupported")
    return how


# ---------------------------------------------------------------------------
# channels: add / change / remove on several sets, usage, hide / show / solo
# ---------------------------------------------------------------------------


def _new_channel_type(name: str) -> Any:
    """ChannelType for a channel to add: the exact member when named exactly, else the first
    alias (Painter 12 then creates its own variant: Emissive becomes EmissionColor)."""
    members = {m for m in dir(textureset.ChannelType) if m[:1].isupper()}
    if name in members:
        return getattr(textureset.ChannelType, name)
    return channel_type(name)


def _channel_users(stack: Any, ct: Any) -> list[dict[str, Any]]:
    """Layers and content effects that have ``ct`` enabled (their content in it would be lost);
    paint layers are listed as "may hold paint"."""
    users = []
    for node, path, where in _walk(stack):
        if where == "mask":
            continue
        chans, maybe = _content_channels(node)
        if ct not in chans:
            continue
        row = {"uid": node.uid(), "path": " / ".join(path), "hidden": _mode(node, ct) == "Disable"}
        if maybe:
            row["may_hold_paint"] = True
        users.append(row)
    return users


def _first_stack(ts: Any, name: Any = None) -> Any:
    """A texture set's stack by name, else its first one (``get_stack("")`` only works when the
    material is not layered)."""
    if name:
        return ts.get_stack(name)
    stacks = _try(ts.all_stacks) or []
    if not stacks:
        raise OpError(f"Texture set {tsn(ts)!r} has no stacks.", kind="no_stack")
    return stacks[0]


@op("channels.set")
def channels_set(params: dict[str, Any]) -> dict[str, Any]:
    """Add, change or remove ``channel`` on ``texture_set`` (a name, a list, or "*"; default the
    first set). ``format`` (sRGB8, L8, L16, L16F, L32F, RGB8, RGB16, RGB16F, RGB32F) is required
    to add or change; ``label`` names a User channel; ``remove``: true deletes it, and
    ``dry_run`` reports what would happen (for a removal, the layers whose content in that
    channel would be lost) without changing anything. Several sets are one undo step."""
    sets = texture_sets(params.get("texture_set"))
    name = require(params, "channel")
    remove = bool(params.get("remove"))
    dry = bool(params.get("dry_run"))
    fmt = (
        None
        if remove
        else _enum_member(textureset.ChannelFormat, require(params, "format"), "channel format")
    )
    label = params.get("label")
    results = []
    with scope.modification(
        f"Claude: {'remove' if remove else 'set'} channel {name}", not dry and len(sets) > 1
    ):
        for ts in sets:
            stack = _first_stack(ts, params.get("stack_name"))
            row: dict[str, Any] = {"texture_set": tsn(ts)}
            if remove:
                try:
                    ct = channel_type(name, stack)
                except OpError:
                    row.update({"removed": False, "note": "the texture set has no such channel"})
                    results.append(row)
                    continue
                row["channel"] = _cname(ct)
                users = _channel_users(stack, ct)
                row["content_lost_in"] = users
                if dry:
                    row["would_remove"] = True
                else:
                    stack.remove_channel(ct)
                    row["removed"] = True
                    row["channels"] = channel_info(stack)
            else:
                try:
                    ct = channel_type(name, stack)
                    has = True
                except OpError:
                    ct, has = _new_channel_type(name), False
                row["channel"] = _cname(ct)
                if dry:
                    row["would"] = "edit" if has else "add"
                else:
                    if has:
                        stack.edit_channel(ct, fmt, label)
                    else:
                        stack.add_channel(ct, fmt, label)
                    row.update({"added": not has, "edited": has, "channels": channel_info(stack)})
            results.append(row)
    out: dict[str, Any] = {"texture_sets": results}
    if dry:
        out["dry_run"] = True
    return out


@op("channels.usage")
def channels_usage(params: dict[str, Any]) -> dict[str, Any]:
    """Per texture set (``texture_set``: name, list or "*", default all) and channel: format,
    working memory, how many layers and content effects have it enabled, where it is hidden,
    and the channels no layer uses (candidates for removal: they still cost memory and export
    time). Fills and effects count for their enabled channels; a paint layer counts for every
    channel ("paint_layers"), since the API cannot tell which ones hold paint."""
    out = []
    for ts in texture_sets(params.get("texture_set") or "*"):
        res = _try(ts.get_resolution)
        px = (getattr(res, "width", 0) or 0) * (getattr(res, "height", 0) or 0)
        stacks = _try(ts.all_stacks) or []
        for st in stacks:
            chans: dict[str, dict[str, Any]] = {}
            for ct, ch in (_try(st.all_channels) or {}).items():
                chans[_cname(ct)] = {
                    "format": marshal.value(_try(ch.format)),
                    "mb": round(px * _channel_bytes(ch) / 2**20, 1),
                    "used_by": 0,
                    "paint_layers": 0,
                    "hidden_on": [],
                }
            for node, path, where in _walk(st):
                if where == "mask":
                    continue
                used, maybe = _content_channels(node)
                for ct in used:
                    c = chans.get(_cname(ct))
                    if c is None:
                        continue
                    c["used_by"] += 1
                    if maybe:
                        c["paint_layers"] += 1
                for ct in _stack_channels(node):
                    c = chans.get(_cname(ct))
                    if c is not None and _mode(node, ct) == "Disable":
                        c["hidden_on"].append({"uid": node.uid(), "path": " / ".join(path)})
            unused = sorted(n for n, c in chans.items() if c["used_by"] == 0)
            row: dict[str, Any] = {
                "texture_set": tsn(ts),
                "resolution": [getattr(res, "width", None), getattr(res, "height", None)],
                "channels": chans,
                "unused": unused,
                "unused_mb": round(sum(chans[n]["mb"] for n in unused), 1),
            }
            if len(stacks) > 1:
                row["stack"] = _try(st.name)
            out.append(row)
    return {"texture_sets": out}


_MEMO = "hidden_channel_blending"
#: blending a channel gets back when no earlier mode was remembered: Painter's defaults for a
#: new fill or paint layer (measured on 12.2: Height adds, Normal combines as a detail map)
DEFAULT_BLEND = {
    "Height": "LinearDodge",
    "Displacement": "LinearDodge",
    "Normal": "NormalMapDetail",
}


def _memo_load() -> dict[str, dict[str, Any]]:
    """{uid: {"texture_set", "layer", "modes": {channel: blending}}} from the project."""
    md = project.Metadata("claude")
    if _MEMO not in (_try(md.list) or []):
        return {}
    raw = _try(lambda: md.get(_MEMO))
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            out[str(k)] = v if isinstance(v.get("modes"), dict) else {"modes": dict(v)}
    return out


def _memo_save(memo: dict[str, dict[str, Any]]) -> None:
    project.Metadata("claude").set(_MEMO, json.dumps(memo, sort_keys=True))


def _fingerprint(node: Any) -> dict[str, Any]:
    ts = _try(node.get_texture_set)
    return {"texture_set": tsn(ts) if ts is not None else None, "layer": _try(node.get_name)}


def _memo_entry(memo: dict[str, dict[str, Any]], node: Any) -> tuple[dict[str, str], bool]:
    """The remembered modes of ``node`` and whether an entry under its uid was dropped because
    it was written for another layer (uids are only trusted with the same set and name)."""
    key = str(node.uid())
    fp = _fingerprint(node)
    entry = memo.get(key)
    stale = False
    if entry is not None and any(
        entry.get(k) is not None and entry.get(k) != v for k, v in fp.items()
    ):
        entry, stale = None, True
    if entry is None:
        entry = {**fp, "modes": {}}
        memo[key] = entry
    entry.update(fp)
    return entry["modes"], stale


def _hidden(node: Any) -> list[str]:
    return [str(_cname(ct)) for ct in _stack_channels(node) if _mode(node, ct) == "Disable"]


def _resolve(node: Any, names: Any, showing: bool = False) -> list[Any]:
    stack = node.get_stack()
    if isinstance(names, str) and names.strip().lower() in ("all", "*"):
        if showing:  # every hidden channel, enabled or not
            return [c for c in _stack_channels(node) if _mode(node, c) == "Disable"]
        return _layer_channels(node)
    return [channel_type(n, stack) for n in _listify(names)]


def _check_layer(uid: int, solo: Any) -> Any:
    node = _node(uid)
    if _try(node.is_in_mask_stack):
        raise OpError(
            f"{uid} is in a mask stack: mask effects have one blending mode, no channels.",
            kind="bad_node_type",
        )
    if not _try(node.has_blending):
        raise OpError(f"{uid} has no per-channel blending.", kind="bad_node_type")
    if solo:
        keep = channel_type(solo, node.get_stack())
        if keep not in _layer_channels(node):
            raise OpError(
                f"{_cname(keep)} is not enabled on {uid}; enable it first "
                "(painter_set_layer active_channels).",
                kind="bad_params",
            )
    return node


@op("channels.layer")
def channels_layer(params: dict[str, Any]) -> dict[str, Any]:
    """Hide, show or solo channels of layers or content effects (``uid`` or ``uids``) in one undo
    step. ``hide``: channel names or "all"; ``show``: names, "all" (every hidden one), or
    {channel: blending mode} to choose the mode; ``solo``: one channel stays, the layer's others
    are hidden. A hidden channel's blending is Disable, as in Painter's layer stack; the mode it
    had is remembered in the project (metadata "claude", with the layer's set and name) so
    ``show`` restores it, else Painter's default for a new layer. A uid that is gone or cannot
    be changed is skipped and listed in "skipped". With no uids: every layer that has hidden
    channels (``texture_set`` limits the search)."""
    uids = params.get("uids")
    if uids is None and params.get("uid") is not None:
        uids = [params["uid"]]
    hide, show, solo = params.get("hide"), params.get("show"), params.get("solo")
    memo = _memo_load()
    if not uids:
        if hide or show or solo:
            raise OpError("Name the layers: uid or uids.", kind="bad_params")
        found = []
        for ts in texture_sets(params.get("texture_set") or "*"):
            for st in _try(ts.all_stacks) or []:
                for node, path, where in _walk(st):
                    if where == "mask" or not _try(node.has_blending):
                        continue
                    h = _hidden(node)
                    if h:
                        entry = memo.get(str(node.uid())) or {}
                        same = all(entry.get(k) in (None, v) for k, v in _fingerprint(node).items())
                        found.append(
                            {
                                "uid": node.uid(),
                                "path": " / ".join(path),
                                "hidden": h,
                                "remembered": entry.get("modes", {}) if same else {},
                            }
                        )
        return {"layers_with_hidden_channels": found}
    if solo and (hide or show):
        raise OpError(
            "solo is on its own: it hides every other channel of the layer.", kind="bad_params"
        )
    if not (hide or show or solo):
        raise OpError("Give hide, show or solo.", kind="bad_params")
    # check every layer before changing any; a stale or unsuitable uid is skipped and reported
    nodes, skipped, first_error = [], [], None
    for u in _listify(uids):
        try:
            nodes.append((int(u), _check_layer(int(u), solo)))
        except Exception as exc:  # noqa: BLE001 - e.g. "This node is not valid" after an undo
            first_error = first_error or exc
            skipped.append({"uid": u, "reason": str(exc)})
    if not nodes:
        if isinstance(first_error, OpError):
            raise first_error
        raise OpError(f"No such layer: {skipped[0]['reason']}", kind="bad_node") from first_error
    out = []
    try:
        with scope.modification("Claude: layer channels"):
            for uid, node in nodes:
                modes, stale = _memo_entry(memo, node)
                to_hide: list[Any] = []
                to_show: dict[Any, Any] = {}
                if solo:
                    keep = channel_type(solo, node.get_stack())
                    to_hide = [c for c in _layer_channels(node) if c != keep]
                    to_show = {keep: None}
                if hide:
                    to_hide = _resolve(node, hide)
                if show:
                    if isinstance(show, dict):
                        to_show = {channel_type(k, node.get_stack()): v for k, v in show.items()}
                    else:
                        to_show = {c: None for c in _resolve(node, show, showing=True)}
                changed: dict[str, Any] = {}
                for ct in to_hide:
                    name = str(_cname(ct))
                    cur = _mode(node, ct)
                    if cur is None:
                        changed[name] = "skipped: the layer does not blend this channel"
                        continue
                    if cur != "Disable":
                        try:
                            node.set_blending_mode(blending("Disable"), ct)
                        except Exception as exc:  # noqa: BLE001 - e.g. a channel it does not use
                            changed[name] = f"skipped: {exc}"
                            continue
                        modes[name] = str(cur)
                        changed[name] = "hidden"
                for ct, mode in to_show.items():
                    name = str(_cname(ct))
                    cur = _mode(node, ct)
                    if cur == "Disable":
                        back = mode or modes.get(name) or DEFAULT_BLEND.get(name, "Normal")
                        node.set_blending_mode(blending(back), ct)
                        changed[name] = f"shown ({back})"
                    modes.pop(name, None)
                if not modes:
                    memo.pop(str(uid), None)
                row = {
                    "uid": uid,
                    "name": _try(node.get_name),
                    "changed": changed,
                    "hidden": _hidden(node),
                }
                if stale:
                    row["note"] = (
                        "modes remembered under this uid were for another layer and were dropped"
                    )
                out.append(row)
    finally:
        _memo_save(memo)  # what was changed before a failure must still be restorable
    result: dict[str, Any] = {"layers": out}
    if skipped:
        result["skipped"] = skipped
    return result


# ---------------------------------------------------------------------------
# the viewport's view: material, one channel, one mesh map
# ---------------------------------------------------------------------------

#: mesh map words -> the viewport menu's labels, normalised
_MESH_ALIASES = {
    "ao": ["ambientocclusion"],
    "ambientocclusion": ["ambientocclusion"],
    "occlusion": ["ambientocclusion"],
    "worldspacenormal": ["worldspacenormal"],
    "worldspacenormals": ["worldspacenormal"],
    "wsn": ["worldspacenormal"],
    "normal": ["normal"],
    "normalbase": ["normal"],
    "normals": ["normal"],
    "bentnormals": ["bentnormals", "bentnormal"],
    "bentnormal": ["bentnormals", "bentnormal"],
    "id": ["id"],
    "curvature": ["curvature"],
    "position": ["position"],
    "thickness": ["thickness"],
    "height": ["height"],
    "opacity": ["opacity"],
}
_HEADERS = {"singlechannel": "channel", "meshmaps": "mesh"}


def _channel_words(w: str) -> set[str]:
    words = {w}
    for key, vals in CHANNEL_ALIASES.items():
        group = {key} | {_norm(v) for v in vals}
        if w in group:
            words |= group
    return words


def view_items(items: list[str]) -> list[tuple[int, str, str]]:
    """(index, normalised label, section) of every selectable entry of the viewport's view menu:
    section "mode" (Lighting, Material), "channel" (after the "Single channel" header) or
    "mesh" (after "Mesh maps"). Headers are left out."""
    out, sec = [], "mode"
    for i, text in enumerate(items):
        n = _norm(text)
        if n in _HEADERS:
            sec = _HEADERS[n]
            continue
        out.append((i, n, sec))
    return out


def view_index(items: list[str], want: str) -> int | None:
    """Index in the viewport's view menu for ``want``: "material", "lighting", a channel
    ("roughness", "Base color", "SpecularRoughness"...), "mask", or a mesh map ("mesh:ao",
    "mesh: world space normal"). A bare name prefers a channel over a mesh map of the same name
    ("normal" is the channel; "mesh:normal" the baked map)."""
    raw = str(want).strip()
    low = raw.lower()
    mesh_only = False
    for prefix in ("mesh:", "mesh map:", "meshmap:", "mesh map ", "mesh "):
        if low.startswith(prefix):
            raw, mesh_only = raw[len(prefix) :], True
            break
    w = _norm(raw)
    entries = view_items(items)
    if not mesh_only:
        for sec, words in (("mode", {w}), ("channel", _channel_words(w))):
            for i, n, s in entries:
                if s == sec and n in words:
                    return i
    mesh_words = set(_MESH_ALIASES.get(w, [w]))
    for i, n, s in entries:
        if s == "mesh" and n in mesh_words:
            return i
    return None


def _view_widgets() -> tuple[Any, list[Any], dict[str, Any]]:
    """The viewport's view-mode combo box (visible one first), its twins, and the viewer's
    QActions (DISPLAY_MATERIAL, DISPLAY_NEXT_CHANNEL, ...). Found live on 12.2: a QComboBox
    whose parent is "viewermode_viewport_combobox"."""
    from PySide6 import QtWidgets

    combos, actions = [], {}
    for w in QtWidgets.QApplication.allWidgets():
        if isinstance(w, QtWidgets.QComboBox):
            parent = w.parent()
            pname = parent.objectName() if parent is not None else ""
            if pname == "viewermode_viewport_combobox" or w.objectName() == "viewmodebox":
                combos.append(w)
        for a in w.actions():
            name = a.objectName()
            if name.startswith("DISPLAY_") and name not in actions:
                actions[name] = a
    combos.sort(key=lambda c: (not c.isVisible(), c.objectName() == "viewmodebox"))
    return (combos[0] if combos else None), combos[1:], actions


def _process_events() -> None:
    try:
        from PySide6 import QtWidgets

        QtWidgets.QApplication.processEvents()
    except Exception:  # noqa: BLE001
        pass


def _step_to(combo: Any, idx: int, action: Any) -> bool:
    """Press the viewer's own shortcut action until the menu shows entry ``idx``."""
    if action is None:
        return False
    for _ in range(combo.count() + 1):
        if combo.currentIndex() == idx:
            return True
        action.trigger()
        _process_events()
    return combo.currentIndex() == idx


def _taken(combo: Any, twins: list[Any], wait: float = 0.5) -> bool:
    """The viewer applied the view: its other view menus follow the one we changed (seen
    live for every view it shows). With no other menu there is nothing to check."""
    if not twins:
        return True
    end = time.time() + wait
    while True:
        if all(t.currentText() == combo.currentText() for t in twins):
            return True
        if time.time() > end:
            return False
        _process_events()
        time.sleep(0.02)


#: the viewer's shortcut that cycles through each section of the menu
_STEP_ACTION = {"channel": "DISPLAY_NEXT_CHANNEL", "mesh": "DISPLAY_NEXT_ADDITIONAL_MAP"}


def _shortcut_to(combo: Any, items: list[str], idx: int, actions: dict[str, Any]) -> str | None:
    """Reach entry ``idx`` with the viewer's own actions: M for Material, C cycles the
    channels, B the mesh maps. Lighting has no shortcut."""
    sec = {i: s for i, _n, s in view_items(items)}.get(idx)
    if sec == "mode":
        act = actions.get("DISPLAY_MATERIAL") if _norm(items[idx]) == "material" else None
        if act is None:
            return None
        act.trigger()
        _process_events()
        return "shortcut" if combo.currentIndex() == idx else None
    act = actions.get(_STEP_ACTION.get(sec, ""))
    return "shortcut" if _step_to(combo, idx, act) else None


@op("display.channel_view")
def display_channel_view(params: dict[str, Any]) -> dict[str, Any]:
    """The 3D viewport's view (Painter's "Material" menu; shortcuts M, C, B): with ``view`` set it
    to "material", "lighting", a channel ("roughness", "base color", ...), "mask", or a mesh map
    ("mesh:ao", "mesh:curvature"); without, report the current view and the choices. ``method``:
    "menu" (pick the entry; default) or "shortcut" (press the viewer's own M / C / B actions until
    the menu shows it). Only the display changes, never the project."""
    combo, twins, actions = _view_widgets()
    if combo is None:
        raise OpError(
            "The viewport's view menu was not found. Is the 3D view open?", kind="unsupported"
        )
    items = [combo.itemText(i) for i in range(combo.count())]
    choices = {
        s: [items[i] for i, _n, sec in view_items(items) if sec == s]
        for s in ("mode", "channel", "mesh")
    }
    want = params.get("view")
    method = _norm(params.get("method") or "menu")
    if method not in ("menu", "shortcut"):
        raise OpError("method: menu or shortcut.", kind="bad_params")
    how = None
    if want:
        idx = view_index(items, want)
        if idx is None:
            raise OpError(
                f"No view {want!r} here. Modes: {choices['mode']}; channels: {choices['channel']}; "
                f"mesh maps (prefix mesh:): {choices['mesh']}.",
                kind="bad_params",
            )
        orig = combo.currentIndex()
        if orig == idx:
            how = "already"
        else:
            if method == "menu":
                combo.setCurrentIndex(idx)
                combo.activated.emit(idx)  # the viewer may only listen to user activation
                _process_events()
                how = "menu"
            if combo.currentIndex() != idx:  # not switched: step with the viewer's own shortcuts
                how = _shortcut_to(combo, items, idx, actions)
            if combo.currentIndex() == idx and not _taken(combo, twins):
                how = None  # the menu shows it, but the viewer did not apply it
            if how is None or combo.currentIndex() != idx:
                shown = combo.currentText()
                if combo.currentIndex() != orig:  # leave the view as it was
                    combo.setCurrentIndex(orig)
                    combo.activated.emit(orig)
                    _process_events()
                raise OpError(
                    f"Painter did not switch the view to {items[idx]!r} (its menu showed "
                    f"{shown!r}, its other view menus {[t.currentText() for t in twins]}; now "
                    f"{combo.currentText()!r}).",
                    kind="unsupported",
                )
    out: dict[str, Any] = {"view": combo.currentText(), "choices": choices}
    if how:
        out["switched_by"] = how
    if twins:
        out["other_views"] = [t.currentText() for t in twins]
    return out


# ---------------------------------------------------------------------------
# baking: queue with only some maps, at a size, settings put back
# ---------------------------------------------------------------------------

MAP_NAMES = (
    "AO",
    "Curvature",
    "ID",
    "Normal",
    "Position",
    "Thickness",
    "WorldSpaceNormal",
    "Height",
    "Opacity",
    "BentNormals",
)
_MAP_ALIASES = {
    "ambientocclusion": "AO",
    "occlusion": "AO",
    "ao": "AO",
    "wsn": "WorldSpaceNormal",
    "worldspacenormals": "WorldSpaceNormal",
    "normals": "Normal",
    "tangentnormal": "Normal",
    "normalbase": "Normal",
    "bentnormal": "BentNormals",
    "idmap": "ID",
    "colorid": "ID",
}


def map_usage(name: str) -> Any:
    """MeshMapUsage from a friendly name ("ao", "ambient occlusion", "world space normals")."""
    n = _norm(name)
    for m in MAP_NAMES:
        if _norm(m) == n:
            return _enum_member(textureset.MeshMapUsage, m, "mesh map")
    if n in _MAP_ALIASES:
        return _enum_member(textureset.MeshMapUsage, _MAP_ALIASES[n], "mesh map")
    return _enum_member(textureset.MeshMapUsage, str(name), "mesh map")


def _usages(maps: Any) -> list[Any]:
    if isinstance(maps, str) and maps.strip().lower() in ("all", "*"):
        return [
            getattr(textureset.MeshMapUsage, m)
            for m in MAP_NAMES
            if hasattr(textureset.MeshMapUsage, m)
        ]
    names = _listify(maps)
    if not names:
        raise OpError('maps: a list of mesh maps, or "all".', kind="bad_params")
    out = []
    for n in names:
        u = map_usage(n)
        if u not in out:
            out.append(u)
    return out


def log2_size(size: Any) -> tuple[int, int]:
    """Baking's OutputSize is (log2 width, log2 height): 2048 -> (11, 11)."""
    w, h = size if isinstance(size, (list, tuple)) else (size, size)
    out = []
    for v in (w, h):
        v = int(v)
        if v < 128 or v > 8192 or v & (v - 1):
            raise OpError(
                f"Bake size {v} is not a power of two between 128 and 8192.", kind="bad_params"
            )
        out.append(int(math.log2(v)))
    return out[0], out[1]


_q: dict[str, Any] = {
    "pending": [],
    "done": [],
    "current": None,
    "ending": None,
    "stop": None,
    "connected": False,
    "usages": None,
    "size": None,
    "keep": False,
    "cancelled": False,
    "skipped": [],
    "started": None,
    "finished": None,
    "ui_before": None,
    "ui_mode": None,
}


def _bake_state() -> dict[str, Any]:
    from . import ops

    return ops._bake_state


def _override(ts: Any, saved: dict[str, Any]) -> None:
    """Apply this run's maps / size to one texture set, noting in ``saved`` what to put back
    as each setting changes (so a failure halfway still restores the first one)."""
    bp = baking.BakingParameters.from_texture_set(ts)
    if _q["usages"] is not None:
        before = list(bp.get_enabled_bakers())
        bp.set_enabled_bakers(list(_q["usages"]))
        saved["enabled"] = before
    if _q["size"] is not None:
        prop = bp.common().get("OutputSize")
        if prop is None:
            raise OpError("This Painter has no OutputSize baking parameter.", kind="unsupported")
        before = prop.value()
        baking.BakingParameters.set({prop: tuple(_q["size"])})
        saved["size"] = before


def _restore(name: str, saved: dict[str, Any] | None) -> Any:
    if not saved:
        return None
    try:
        ts = _texture_set(name)
        bp = baking.BakingParameters.from_texture_set(ts)
        if "enabled" in saved:
            bp.set_enabled_bakers(saved["enabled"])
        if "size" in saved:
            baking.BakingParameters.set({bp.common()["OutputSize"]: saved["size"]})
        return True
    except Exception as exc:  # noqa: BLE001 - report, never stop the queue
        return f"could not put the settings back: {exc}"


def ui_mode() -> Any:
    """Painter's UI mode (Edition, Visualisation, Baking), or None where the API has none."""
    try:
        import substance_painter.ui as spui

        return spui.get_current_mode()
    except Exception:  # noqa: BLE001 - older API, or no UI service
        return None


def return_ui_mode(before: Any) -> Any:
    """Baking switches Painter to its Baking mode and leaves it there: go back to the mode
    Painter was in before (unless that was Baking). Returns the mode now, or an error."""
    if before is None:
        return None
    try:
        import substance_painter.ui as spui

        now = spui.get_current_mode()
        if now != before and _cname(now) == "Baking" and _cname(before) != "Baking":
            spui.switch_to_mode(before)
            now = spui.get_current_mode()
        return _cname(now)
    except Exception as exc:  # noqa: BLE001 - report it, the bake itself is done
        return f"could not leave the Baking mode: {exc}"


def _bake_next() -> None:
    state = _bake_state()
    while _q["pending"]:
        name = _q["pending"].pop(0)
        saved: dict[str, Any] = {}
        try:
            ts = _texture_set(name)
            _override(ts, saved)
            if _q["keep"]:
                saved = {}
            _q["current"] = {"texture_set": name, "started": time.time(), "saved": saved}
            state.update({"running": True, "progress": 0.0, "status": None, "texture_set": name})
            bake_starting()
            _q["stop"] = baking.bake_async(ts)
            return
        except Exception as exc:  # noqa: BLE001 - a set that cannot start is reported, the rest go on
            _q["current"] = None
            state["running"] = False
            _q["done"].append(
                {
                    "texture_set": name,
                    "status": "Error",
                    "error": str(exc),
                    "restored": _restore(name, saved),
                }
            )
    _q["current"] = None
    _q["stop"] = None
    if _q["started"] and not _q["finished"]:
        _q["finished"] = time.time()
        if any(d.get("status") != "Error" for d in _q["done"]):
            _q["ui_mode"] = return_ui_mode(_q.get("ui_before"))


def _on_bake_end(evt: Any) -> None:
    """BakingProcessEnded: note the result now, put settings back and start the next set once
    Painter is no longer busy finishing the bake."""
    stop = dict(_stop)
    _stop.clear()
    _live["began"] = None
    cur = _q.get("current")
    if cur is None:
        return
    _q["ending"] = {
        **cur,
        "status": marshal.value(getattr(evt, "status", None)),
        "seconds": round(time.time() - cur["started"], 1),
        "stop_answers": stop.get("answers") if stop.get("sent") else None,
    }
    _q["current"] = None
    _q["stop"] = None
    project.execute_when_not_busy(_after_bake)


def _after_bake() -> None:
    end = _q.get("ending")
    if end is not None:
        _q["ending"] = None
        row = {
            "texture_set": end["texture_set"],
            "status": end["status"],
            "seconds": end["seconds"],
            "restored": _restore(end["texture_set"], end.get("saved")),
        }
        if end.get("stop_answers") is not None:
            row["stop_answers"] = end["stop_answers"]
        _q["done"].append(row)
        if "cancel" in str(end["status"]).lower() or _q["cancelled"]:
            _q["skipped"] += _q["pending"]
            _q["pending"] = []
    _bake_next()


#: a stop for a running bake is only sent once Painter has said the bake started
#: (BakingProcessAboutToStart) and it has run this long, or once it has reported progress.
#: Live on 12.2, a stop requested in the same call as bake_async wedged the bake at 0 %: it
#: never ended, and even Painter's own "Cancel bake" button could not end it.
STOP_SETTLE = 1.0

#: the bake Painter is running now, from its events (queue or painter_bake)
_live: dict[str, Any] = {"began": None, "progress": 0.0, "progress_events": 0, "last": None}
#: a stop waiting to be sent: {"sources": [StopSource], "sent": time or None, "answers": [...]}
_stop: dict[str, Any] = {}


def _later(seconds: float, fn: Any) -> bool:
    """Run ``fn`` on Painter's main thread after ``seconds``; False when there is no Qt."""
    try:
        from PySide6 import QtCore

        QtCore.QTimer.singleShot(max(0, int(seconds * 1000)), fn)
        return True
    except Exception:  # noqa: BLE001 - no Qt (tests)
        return False


def bake_starting() -> None:
    """Forget the previous bake's events before a new bake_async."""
    _live.update({"began": None, "progress": 0.0, "progress_events": 0, "last": None})
    _live.pop("event_stop", None)
    _stop.clear()


def request_stop(source: Any) -> dict[str, Any]:
    """Stop the running bake through ``source`` (and the stop source of Painter's
    BakingProcessAboutToStart event), once Painter has really started it."""
    _connect()
    if not _stop:
        _stop.update({"sources": [source], "sent": None, "answers": None, "asked": time.time()})
    _schedule_stop()
    return stop_out() or {}


def stop_out() -> dict[str, Any] | None:
    if not _stop:
        return None
    if _stop.get("sent"):
        return {"stop": "sent", "answers": _stop.get("answers")}
    return {"stop": "held until Painter has started the bake"}


def _send_stop() -> None:
    if not _stop or _stop.get("sent"):
        return
    answers, seen = [], []
    for src in (_live.get("event_stop"), *_stop["sources"]):
        if src is None or any(src is x for x in seen):
            continue
        seen.append(src)
        try:
            answers.append(bool(src.request_stop()))  # True: "the stop request was possible"
        except Exception as exc:  # noqa: BLE001
            answers.append(f"refused: {exc}")
    _stop.update({"sent": time.time(), "answers": answers})


def _schedule_stop() -> None:
    if not _stop or _stop.get("sent"):
        return
    if _live["progress_events"]:
        _send_stop()
        return
    if _live["began"] is None:
        return  # held: _on_bake_start comes back here once Painter has started the bake
    wait = STOP_SETTLE - (time.time() - _live["began"])
    if wait <= 0 or not _later(wait, _schedule_stop):
        _send_stop()


def _on_bake_start(evt: Any) -> None:
    _live.update({"began": time.time(), "progress": 0.0, "progress_events": 0, "last": None})
    src = getattr(evt, "stop_source", None)
    if src is not None:
        _live["event_stop"] = src
    _schedule_stop()


def _on_bake_progress(evt: Any) -> None:
    _live["progress"] = float(getattr(evt, "progress", 0.0) or 0.0)
    _live["progress_events"] += 1
    _live["last"] = time.time()
    _schedule_stop()


def _connect() -> None:
    if not _q["connected"]:
        spevent.DISPATCHER.connect_strong(spevent.BakingProcessEnded, _on_bake_end)
        for name, fn in (
            ("BakingProcessAboutToStart", _on_bake_start),
            ("BakingProcessProgress", _on_bake_progress),
        ):
            cls = getattr(spevent, name, None)
            if cls is not None:
                spevent.DISPATCHER.connect_strong(cls, fn)
        _q["connected"] = True


def live_out(started: float) -> dict[str, Any]:
    """Progress of the running bake from Painter's events."""
    now = time.time()
    out: dict[str, Any] = {
        "progress": _live["progress"],
        "seconds_since_progress": round(now - (_live["last"] or started), 1),
    }
    if not _live["progress_events"] and now - started > 300:
        out["note"] = (
            "Painter has reported no progress for 5 minutes; if its bake log does not move "
            "either, the bake may be stuck"
        )
    held = stop_out()
    if held:
        out.update(held)
    return out


def _current_out(cur: dict[str, Any]) -> dict[str, Any]:
    out = {"texture_set": cur["texture_set"], "seconds": round(time.time() - cur["started"], 1)}
    out.update(live_out(cur["started"]))
    if _q.get("cancelled") and not _stop:
        out["note"] = "cancelled: this set finishes, the rest are skipped"
    return out


def bake_status() -> dict[str, Any]:
    cur = _q["current"]
    running = cur is not None or bool(_q["pending"]) or _q.get("ending") is not None
    out: dict[str, Any] = {
        "running": running,
        "current": None if cur is None else _current_out(cur),
        "pending": list(_q["pending"]),
        "done": list(_q["done"]),
    }
    if _q["usages"] is not None:
        out["maps"] = [_cname(u) for u in _q["usages"]]
    if _q["size"] is not None:
        out["size"] = [2 ** _q["size"][0], 2 ** _q["size"][1]]
    if _q["cancelled"]:
        out["cancelled"] = True
        out["skipped"] = list(_q["skipped"])
    if _q["started"] and not running and _q["finished"]:
        out["total_seconds"] = round(_q["finished"] - _q["started"], 1)
        if _q.get("ui_mode"):
            out["ui_mode"] = _q["ui_mode"]
    return out


def queue_busy() -> bool:
    """A queue is baking, waiting to start its next set, or finishing one."""
    return _q["current"] is not None or bool(_q["pending"]) or _q.get("ending") is not None


@op("bake.run")
def bake_run(params: dict[str, Any]) -> dict[str, Any]:
    """Bake ``texture_sets`` (names, a name, or "*") one after the other. ``maps``: bake only
    these (AO, Curvature, Normal, WorldSpaceNormal, ID, Position, Thickness, Height, Opacity,
    BentNormals, or "all"); ``size``: output size (2048 or [w, h]). Both apply to this run
    only: each set's enabled maps and size are put back when its bake ends, unless
    ``keep_settings``. When the queue ends Painter goes back to the UI mode it was in (baking
    switches it to the Baking mode). No texture_sets: progress (no project needed).
    ``cancel``: skip the sets not started yet; the running set finishes and its settings are
    put back. With ``stop_running`` the running set is also asked to stop, but only once
    Painter has really started it (a stop sent at once wedged Painter 12.2's bake)."""
    if params.get("cancel"):
        if not queue_busy():
            return {**bake_status(), "cancelled": False, "reason": "no bake queue is running"}
        _q["cancelled"] = True
        _q["skipped"] += _q["pending"]
        _q["pending"] = []
        if params.get("stop_running") and _q["current"] is not None and _q.get("stop"):
            request_stop(_q["stop"])
        return {"cancelled": True, **bake_status()}
    names = params.get("texture_sets")
    if not names:
        return bake_status()  # progress needs no project: the last run's result stays readable
    if queue_busy():
        raise OpError(
            "A bake queue is already running; poll it, or cancel it first.", kind="bake_in_progress"
        )
    if _bake_state().get("running"):
        raise OpError("A bake is already running (painter_bake).", kind="bake_in_progress")
    sets = texture_sets(names)
    usages = _usages(params["maps"]) if params.get("maps") else None
    size = log2_size(params["size"]) if params.get("size") else None
    _connect()
    _q.update(
        {
            "pending": [tsn(s) for s in sets],
            "done": [],
            "current": None,
            "ending": None,
            "stop": None,
            "usages": usages,
            "size": size,
            "keep": bool(params.get("keep_settings")),
            "cancelled": False,
            "skipped": [],
            "started": time.time(),
            "finished": None,
            "ui_before": ui_mode(),
            "ui_mode": None,
        }
    )
    _bake_next()
    return bake_status()


@op("bake.maps")
def bake_maps(params: dict[str, Any]) -> dict[str, Any]:
    """Every mesh map of ``texture_set`` (name, list or "*", default all): baked or not (and its
    resource), enabled for the next bake, and the sets it shares baking settings with; plus the
    output size, curvature method and the common-settings link group. "needs_bake": maps that
    are enabled but not baked yet. With ``export_dir``, the baked maps (or ``maps``) are written
    there at ``size`` (default the largest set's size): ``format`` (default png) and
    ``bit_depth`` (default: position, world-space normals and height at 16 bit, or 32f in
    exr; the rest at 8)."""
    sets = texture_sets(params.get("texture_set") or "*")
    common_group = [tsn(t) for t in (_try(baking.get_link_group_common_parameters) or [])]
    rows = []
    for ts in sets:
        name = tsn(ts)
        bp = baking.BakingParameters.from_texture_set(ts)
        enabled = {str(_cname(u)) for u in (_try(bp.get_enabled_bakers) or [])}
        maps: dict[str, Any] = {}
        for m in MAP_NAMES:
            usage = getattr(textureset.MeshMapUsage, m, None)
            if usage is None:
                continue
            rid = _try(lambda u=usage, t=ts: t.get_mesh_map_resource(u))
            linked = [
                tsn(t)
                for t in (_try(lambda u=usage, t=ts: baking.get_linked_texture_sets(t, u)) or [])
            ]
            entry: dict[str, Any] = {"baked": rid is not None, "bake_enabled": m in enabled}
            if rid is not None:
                entry["resource"] = _try(rid.url) or str(rid)
            others = [n for n in linked if n != name]
            if others:
                entry["linked_with"] = others
            maps[m] = entry
        size = _try(lambda b=bp: b.common()["OutputSize"].value())
        rows.append(
            {
                "texture_set": name,
                "baked": [m for m, e in maps.items() if e["baked"]],
                "not_baked": [m for m, e in maps.items() if not e["baked"]],
                "needs_bake": [m for m, e in maps.items() if e["bake_enabled"] and not e["baked"]],
                "enabled_bakers": sorted(enabled),
                "output_size": [2 ** int(size[0]), 2 ** int(size[1])]
                if isinstance(size, (list, tuple))
                else None,
                "curvature_method": marshal.value(_try(bp.get_curvature_method)),
                "common_settings_linked_with": [n for n in common_group if n != name]
                if name in common_group
                else [],
                "maps": maps,
            }
        )
    out: dict[str, Any] = {"texture_sets": rows}
    if params.get("export_dir"):
        from .exportcfg import MESH_MAPS
        from .ops import export_maps

        export_name = {v: k for k, v in MESH_MAPS.items()}
        wanted = [str(_cname(map_usage(m))) for m in _listify(params.get("maps"))] or sorted(
            {m for r in rows for m in r["baked"]}
        )
        if not wanted:
            raise OpError("Nothing is baked yet: no mesh map to write.", kind="nothing_baked")
        size = params.get("size") or max((r["output_size"] or [2048])[0] for r in rows)
        out["export"] = export_maps(
            {
                "maps": ["mesh:" + export_name[m] for m in wanted if m in export_name],
                "size": int(size),
                "out_dir": params["export_dir"],
                "texture_sets": [r["texture_set"] for r in rows],
                "format": params.get("format"),
                "bit_depth": params.get("bit_depth"),
            }
        )
    return out


# ---------------------------------------------------------------------------
# texture sets: resolution for many, UV tiles, names
# ---------------------------------------------------------------------------

_SIZES = (128, 256, 512, 1024, 2048, 4096, 8192)


def _check_size(w: int, h: int, name: str) -> None:
    for v in (w, h):
        if v not in _SIZES:
            raise OpError(
                f"{name}: {v} is not a power of two between 128 and 8192.", kind="bad_params"
            )


@op("textureset.resolution")
def textureset_resolution(params: dict[str, Any]) -> dict[str, Any]:
    """Resolution of ``texture_set`` (a name, a list, or "*"; default the first set): ``size``
    (2048, or [w, h]) for all of them in one call, or ``scale`` (0.5 halves each set, 2 doubles
    it). Sets already at the size are left alone (a no-op still costs a history entry)."""
    sets = texture_sets(params.get("texture_set"))
    size, scale = params.get("size"), params.get("scale")
    if (size is None) == (scale is None):
        raise OpError("Give size or scale.", kind="bad_params")
    rows, groups = [], {}
    for ts in sets:
        cur = ts.get_resolution()
        before = (int(cur.width), int(cur.height))
        if size is not None:
            want = tuple(
                int(v) for v in (size if isinstance(size, (list, tuple)) else (size, size))
            )
        else:
            want = (int(round(before[0] * float(scale))), int(round(before[1] * float(scale))))
        _check_size(want[0], want[1], tsn(ts))
        rows.append(
            {
                "texture_set": tsn(ts),
                "before": list(before),
                "after": list(want),
                "unchanged": want == before,
            }
        )
        if want != before:
            groups.setdefault(want, []).append(ts)
    calls = 0
    with scope.modification("Claude: texture set resolution", len(groups) > 1):
        for (w, h), group in groups.items():
            res = textureset.Resolution(w, h)
            if len(group) > 1 and hasattr(textureset, "set_resolutions"):
                textureset.set_resolutions(group, res)
            else:
                for ts in group:
                    ts.set_resolution(res)
            calls += 1
    for row, ts in zip(rows, sets, strict=True):
        got = _try(ts.get_resolution)
        if got is not None:
            row["after"] = [got.width, got.height]
    return {"texture_sets": rows, "changed": sum(not r["unchanged"] for r in rows), "calls": calls}


def _tile(ts: Any, key: Any) -> Any:
    key = str(key).strip()
    try:
        if "," in key:
            u, v = (int(x) for x in key.split(","))
        else:
            n = int(key) - 1001
            u, v = n % 10, n // 10
        return ts.uv_tile(u, v)
    except Exception as exc:  # noqa: BLE001
        raise OpError(
            f'No UV tile {key!r} in {tsn(ts)} (UDIM number like 1002, or "u,v").', kind="bad_params"
        ) from exc


@op("textureset.uv_tiles")
def textureset_uv_tiles(params: dict[str, Any]) -> dict[str, Any]:
    """UDIM tiles of ``texture_set``: number, u / v, name, description, resolution (its own or
    the set's) and meshes. ``names`` / ``descriptions`` {"1002": "Wing left"} rename them."""
    ts = _texture_set(params.get("texture_set"))
    if not _try(ts.has_uv_tiles):
        return {
            "texture_set": tsn(ts),
            "uv_tiles": [],
            "note": "This texture set does not use UV tiles (UDIM).",
        }
    changed = []
    for attr, values in (
        ("name", params.get("names")),
        ("description", params.get("descriptions")),
    ):
        for k, v in (values or {}).items():
            _set_text(_tile(ts, k), attr, v)
            changed.append({"tile": str(k), attr: v})
    default = ts.get_resolution()
    overrides = _try(ts.get_uvtiles_resolution) or {}
    tiles = []
    for t in ts.all_uv_tiles():
        r = overrides.get(t) or default
        tiles.append(
            {
                "udim": 1001 + t.u + 10 * t.v,
                "u": t.u,
                "v": t.v,
                "name": _texts(t, "name"),
                "description": _texts(t, "description"),
                "resolution": [r.width, r.height],
                "own_resolution": t in overrides,
                "meshes": list(_try(t.all_mesh_names) or []),
            }
        )
    out: dict[str, Any] = {"texture_set": tsn(ts), "uv_tiles": tiles}
    if changed:
        out["changed"] = changed
    return out


@op("textureset.rename")
def textureset_rename(params: dict[str, Any]) -> dict[str, Any]:
    """Rename ``texture_set`` (``name``) and / or set its ``description``. Exports, recipes
    and tools address sets by name, so use the new name afterwards."""
    ts = _texture_set(require(params, "texture_set"))
    old = tsn(ts)
    if not params.get("name") and params.get("description") is None:
        raise OpError("Give name and / or description.", kind="bad_params")
    if params.get("name") and params["name"] != old:
        if any(tsn(t) == params["name"] for t in textureset.all_texture_sets()):
            raise OpError(f"A texture set is already called {params['name']!r}.", kind="bad_params")
        _set_text(ts, "name", params["name"])
    if params.get("description") is not None:
        _set_text(ts, "description", params["description"])
    return {"texture_set": tsn(ts), "was": old, "description": _texts(ts, "description")}
