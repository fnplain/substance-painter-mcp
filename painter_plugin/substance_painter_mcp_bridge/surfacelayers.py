"""Install a compiled surface layer document: one fill layer per document layer,
per texture set, with the channel values from ``fill`` and the compiled PNG as a
bitmap in a black mask. Re-running with ``layer_uids`` swaps the bitmaps in place.

The heavy work (evaluating masks on the geometry atlas) happens outside Painter;
this only imports PNGs and wires layers, so it is fast and cannot touch image memory.
"""
from __future__ import annotations

import time
from typing import Any

from . import panels, scope


def apply(params: dict[str, Any]) -> dict[str, Any]:
    t0 = time.time()
    out = []
    # one undo step, one texture recompute for the whole document ("scoped": false to opt out)
    with scope.modification(params.get("undo_name", "Claude: paint layers"), params.get("scoped", True)) as one:
        for layer in params.get("layers", []):
            uids = layer.get("layer_uids") or {}
            entry: dict[str, Any] = {"name": layer["name"], "texture_sets": {}}
            keep = set(layer.get("unchanged") or ())
            for ts_name, png in (layer.get("masks") or {}).items():
                # the uid the server holds can be stale: the layer was moved (re-created under a
                # new uid), undone, deleted, or the server restarted and holds none
                node, how = find_layer(ts_name, layer["name"], uids.get(ts_name))
                if how in ("moved", "by_name") and uids.get(ts_name) is not None:
                    entry.setdefault("relinked", {})[ts_name] = {"from": uids.get(ts_name), "to": node.uid()}
                elif how in ("gone", "ambiguous"):
                    entry.setdefault("recreated", {})[ts_name] = (
                        f"layer {uids.get(ts_name)} no longer exists: a new layer was made"
                        if how == "gone" else
                        "several layers made by this tool have this name; a new one was made "
                        "(delete or rename the extra ones)")
                if node is not None and ts_name in keep:
                    # the mask image did not change: no re-import (each import stays in the .spp)
                    if layer.get("fill_changed") and layer.get("fill"):
                        panels._apply_fill(node, layer.get("fill"))
                        entry.setdefault("fill_updated", []).append(ts_name)
                    entry["texture_sets"][ts_name] = node.uid()
                    entry.setdefault("mask_image_kept", []).append(ts_name)
                    continue
                uid = node.uid() if node is not None else None
                tile = _udim_key(ts_name)
                eff_name = layer.get("effect_name")
                if tile is None:
                    target = _legacy_tile_set(ts_name) or ts_name
                    r = panels._install_mask(target, png, layer["name"], uid, layer.get("fill"),
                                             effect_name=eff_name)
                else:
                    r = _install_tile(tile, png, layer["name"], uid, layer.get("fill"), eff_name)
                entry["texture_sets"][ts_name] = r.get("layer_uid")
            out.append(entry)
    return {"layers": out, "seconds": round(time.time() - t0, 2), "single_undo_step": bool(one)}


def find_layer(ts_key: str, name: str, uid=None):
    """(node, how) of the layer this tool made for ``name`` in a texture set (or UDIM tile).
    how: "uid" (``uid`` is still that layer), "moved" (a move re-created it under a new uid),
    "by_name" (found by its name and mask), "gone" (``uid`` names no layer and none was found),
    "ambiguous" (several candidates), "none" (no uid given and none found)."""
    node = _existing(uid)
    if node is not None:
        return node, "uid"
    if uid is not None:
        from . import stackwatch

        new = stackwatch.moved_to(uid)
        node = _existing(new) if new is not None else None
        if node is not None:
            return node, "moved"
    hits = _by_name(ts_key, name)
    if len(hits) == 1:
        return hits[0], "by_name"
    if hits:
        return None, "ambiguous"
    return None, "none" if uid is None else "gone"


def find(params: dict[str, Any]) -> dict[str, Any]:
    """Which of the layers this tool painted are still in Painter. ``layers``: [{"name",
    "layer_uids": {texture set: uid}, "texture_sets": [...]}]. Per layer: "found" {texture set:
    uid} (following moves), "missing" [texture sets with no such layer], "ambiguous" [texture
    sets with several]. Without texture sets, every texture set is searched (UDIM tile layers
    included) and "found" lists where the layer is."""
    import substance_painter.textureset as ts

    from .ops import _tsname

    out = []
    layers = [(str(layer["name"]), layer.get("layer_uids") or {}, layer) for layer in params.get("layers") or []]
    # layers given by name only: each texture set's stack is walked once for all of them
    bare = {name for name, uids, layer in layers if not (layer.get("texture_sets") or uids)}
    anywhere = {}
    if bare:
        for s in ts.all_texture_sets():
            anywhere[_tsname(s)] = _anywhere_many(_tsname(s), bare)
    for name, uids, layer in layers:
        keys = list(layer.get("texture_sets") or uids)
        entry: dict[str, Any] = {"name": name, "found": {}, "missing": [], "ambiguous": []}
        if keys:
            for key in keys:
                node, how = find_layer(key, name, uids.get(key))
                if node is not None:
                    entry["found"][key] = node.uid()
                else:
                    entry["ambiguous" if how == "ambiguous" else "missing"].append(key)
        else:
            for ts_name, per_name in anywhere.items():
                hits = per_name.get(name)
                if hits:
                    entry["found"][ts_name] = hits[0].uid() if len(hits) == 1 else [h.uid() for h in hits]
        out.append(entry)
    return {"layers": out}


def _anywhere(ts_name: str, name: str) -> list:
    """Layers this tool made for ``name`` in a texture set: the layer itself, or its UDIM tile
    layers ("<name> 1002")."""
    return _anywhere_many(ts_name, {name}).get(name, [])


def _anywhere_many(ts_name: str, names) -> dict[str, list]:
    """{name: layers this tool made for it} in a texture set, for every name in ``names``, in one
    walk of the stack: the layer itself, or its UDIM tile layers ("<name> 1002")."""
    import re

    import substance_painter.layerstack as ls
    import substance_painter.textureset as ts

    names = set(names)
    tiled = re.compile(r"(.*) \d{4}", re.DOTALL)
    try:
        todo = list(ls.get_root_layer_nodes(ts.TextureSet.from_name(ts_name).get_stack()))
    except Exception:  # noqa: BLE001
        return {}
    hits: dict[str, list] = {}
    while todo:
        n = todo.pop()
        try:
            if n.get_type() == ls.NodeType.GroupLayer:
                todo += list(n.sub_layers())
                continue
            label = n.get_name()
            m = tiled.fullmatch(label or "")
            wanted = names & {label, m.group(1) if m else label}
            if wanted and _ours(n):
                for name in wanted:
                    hits.setdefault(name, []).append(n)
        except Exception:  # noqa: BLE001
            continue
    return hits


def _ours(n) -> bool:
    """A fill layer this tool made: its mask holds one of its bitmap effects (see _our_effect)."""
    import substance_painter.layerstack as ls

    try:
        return (n.get_type() == ls.NodeType.FillLayer and n.has_mask()
                and any(_our_effect(e.get_name()) for e in n.mask_effects()))
    except Exception:  # noqa: BLE001
        return False


def _existing(uid):
    """The layer node with this uid, or None if it no longer exists. Painter can hand back a
    node for a uid whose layer was deleted, moved or undone, which then fails on every use
    with "This node is not valid": such a node counts as gone."""
    import substance_painter.layerstack as ls

    if uid is None:
        return None
    try:
        node = ls.get_node_by_uid(int(uid))
        if isinstance(node, list):
            node = node[0] if node else None
        if node is None or int(node.uid()) != int(uid):
            return None
        node.get_name()
        node.get_type()
    except Exception:  # noqa: BLE001
        return None
    return node


def _by_name(ts_key: str, name: str) -> list:
    """The fill layers this tool made for ``name`` in that texture set (or UDIM tile), anywhere
    in its stack (a layer moved into a group is still found)."""
    import substance_painter.layerstack as ls
    import substance_painter.textureset as ts

    tile = _udim_key(ts_key)
    ts_name = tile[0] if tile else (_legacy_tile_set(ts_key) or ts_key)
    want = f"{name} {tile[3]}" if tile else name
    try:
        todo = [(n, None) for n in ls.get_root_layer_nodes(ts.TextureSet.from_name(ts_name).get_stack())]
    except Exception:  # noqa: BLE001
        return []

    hits = []
    while todo:
        n, parent = todo.pop()
        try:
            if n.get_type() == ls.NodeType.GroupLayer:
                todo += [(c, n) for c in n.sub_layers()]
                continue
            if n.get_name() == want and _ours(n):
                hits.append((n, parent))
        except Exception:  # noqa: BLE001
            continue
    if tile and len(hits) > 1:      # a tile's layer sits in the group named after the layer
        inside = [h for h in hits if h[1] is not None and h[1].get_name() == name]
        hits = inside or hits
    return [n for n, _parent in hits]


def _our_effect(name) -> bool:
    """A mask effect this tool installs: named after its mask, "text 'SAFE' (bitmap)" (or
    "lines (bitmap)", the one name used before). painter_surface_build's bitmap effects are
    another tool's: "text 'SAFE' (build bitmap)" (no " (bitmap)" suffix), "shape (bitmap)"
    before that."""
    name = str(name or "")
    return name.endswith(" (bitmap)") and name != "shape (bitmap)"


def _udim_key(key: str):
    """"Body.1002" -> ("Body", 1, 0, 1002) when Body is a texture set with UV tiles; else None.
    The server compiles one mask per UDIM tile and names it this way."""
    import re

    import substance_painter.textureset as ts

    from .ops import _tsname

    m = re.fullmatch(r"(.+)\.(\d{4})", key)
    if not m:
        return None
    names = {_tsname(s) for s in ts.all_texture_sets()}
    if key in names or m.group(1) not in names:
        return None
    n = int(m.group(2)) - 1001
    return m.group(1), n % 10, n // 10, int(m.group(2))


def _legacy_tile_set(key: str):
    """Legacy "texture set per UV tile" projects: find the texture set holding tile "Body.1002"."""
    import re

    import substance_painter.textureset as ts

    from .ops import _tsname

    m = re.fullmatch(r"(.+)\.(\d{4})", key)
    if not m:
        return None
    names = {_tsname(s) for s in ts.all_texture_sets()}
    base, udim = m.groups()
    for cand in (f"{base}_{udim}", f"{base}.{udim}", f"{base} {udim}", f"{base}{udim}"):
        if cand in names:
            return cand
    return None


def _tile_mask(node, tset, u: int, v: int) -> None:
    """Limit a layer to one UV tile (geometry mask). 0.3.7 API first, older setters after."""
    import substance_painter.layerstack as ls

    tile = tset.uv_tile(u, v)
    params_cls = getattr(ls, "GeometryMaskUVTilesParams", None)
    if params_cls is not None:
        for kw in ({"uv_tiles": [tile], "inclusion_list": True}, {"uv_tiles": [tile]}):
            try:
                node.set_geometry_mask(params_cls(**kw))
                return
            except TypeError:
                continue
    node.set_geometry_mask_type(ls.GeometryMaskType.UVTile)
    node.set_geometry_mask_enabled_uv_tiles([tile])


def _install_tile(tile, png: str, name: str, layer_uid=None, fill=None, effect_name=None) -> dict:
    """UDIM texture set: one fill layer per tile, inside a group named after the layer, each
    limited to its tile by a geometry mask and holding that tile's mask image. The image is
    applied in UV projection, which repeats across tiles; the geometry mask keeps only its own."""
    import substance_painter.layerstack as ls
    import substance_painter.textureset as ts

    ts_name, u, v, udim = tile
    if layer_uid is not None:
        return panels._install_mask(ts_name, png, name, layer_uid, fill, effect_name=effect_name)
    tset = ts.TextureSet.from_name(ts_name)
    stack = tset.get_stack()
    group = next((n for n in ls.get_root_layer_nodes(stack)
                  if n.get_name() == name and n.get_type() == ls.NodeType.GroupLayer), None)
    if group is None:
        group = ls.insert_group(ls.InsertPosition.from_textureset_stack(stack))
        group.set_name(name)
    r = panels._install_mask(ts_name, png, f"{name} {udim}", None, fill, group=group.uid(), effect_name=effect_name)
    node = ls.get_node_by_uid(int(r["layer_uid"]))
    if isinstance(node, list):
        node = node[0]
    _tile_mask(node, tset, u, v)
    r["udim"] = udim
    return r


def mesh_info(params: dict[str, Any]) -> dict[str, Any]:
    """Export the current mesh (cached) and report, per texture set, its resolution, and which
    texture set each OBJ material is (the OBJ keeps the material name the mesh was imported
    with, so a renamed texture set does not match it by name)."""
    import os
    import tempfile

    import substance_painter.textureset as ts

    from . import native
    from .ops import _tsname

    idx = native.mesh_index(bool(params.get("refresh")))
    path = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_mesh.obj")
    res = {}
    for s in ts.all_texture_sets():
        res[_tsname(s)] = s.get_resolution().width
    out = {"obj": path, "texture_sets": res, "material_map": dict(getattr(idx, "material_map", {}) or {})}
    try:        # which sets have baked maps (detail the low-poly lacks: see painter_surface_view)
        from .ops import _texture_set_info

        out["baked_mesh_maps"] = {n: list(i.get("mesh_maps") or []) for n, i in _texture_set_info().items()}
    except Exception:  # noqa: BLE001 - optional: the engine then simply does not know
        pass
    unmapped = getattr(idx, "unmapped_materials", None)
    if unmapped:
        out["unmapped_materials"] = dict(unmapped)
    return out
