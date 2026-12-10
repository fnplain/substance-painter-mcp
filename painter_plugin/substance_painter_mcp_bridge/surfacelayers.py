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
            entry = {"name": layer["name"], "texture_sets": {}}
            for ts_name, png in (layer.get("masks") or {}).items():
                tile = _udim_key(ts_name)
                if tile is None:
                    target = _legacy_tile_set(ts_name) or ts_name
                    r = panels._install_mask(target, png, layer["name"], uids.get(ts_name), layer.get("fill"))
                else:
                    r = _install_tile(tile, png, layer["name"], uids.get(ts_name), layer.get("fill"))
                entry["texture_sets"][ts_name] = r.get("layer_uid")
            out.append(entry)
    return {"layers": out, "seconds": round(time.time() - t0, 2), "single_undo_step": bool(one)}


def _udim_key(key: str):
    """"Body.1002" -> ("Body", 1, 0, 1002) when Body is a texture set with UV tiles; else None.
    The server compiles one mask per UDIM tile and names it this way."""
    import re

    import substance_painter.textureset as ts

    m = re.fullmatch(r"(.+)\.(\d{4})", key)
    if not m:
        return None
    names = {s.name() for s in ts.all_texture_sets()}
    if key in names or m.group(1) not in names:
        return None
    n = int(m.group(2)) - 1001
    return m.group(1), n % 10, n // 10, int(m.group(2))


def _legacy_tile_set(key: str):
    """Legacy "texture set per UV tile" projects: find the texture set holding tile "Body.1002"."""
    import re

    import substance_painter.textureset as ts

    m = re.fullmatch(r"(.+)\.(\d{4})", key)
    if not m:
        return None
    names = {s.name() for s in ts.all_texture_sets()}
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


def _install_tile(tile, png: str, name: str, layer_uid=None, fill=None) -> dict:
    """UDIM texture set: one fill layer per tile, inside a group named after the layer, each
    limited to its tile by a geometry mask and holding that tile's mask image. The image is
    applied in UV projection, which repeats across tiles; the geometry mask keeps only its own."""
    import substance_painter.layerstack as ls
    import substance_painter.textureset as ts

    ts_name, u, v, udim = tile
    if layer_uid is not None:
        return panels._install_mask(ts_name, png, name, layer_uid, fill)
    tset = ts.TextureSet.from_name(ts_name)
    stack = tset.get_stack()
    group = next((n for n in ls.get_root_layer_nodes(stack)
                  if n.get_name() == name and n.get_type() == ls.NodeType.GroupLayer), None)
    if group is None:
        group = ls.insert_group(ls.InsertPosition.from_textureset_stack(stack))
        group.set_name(name)
    r = panels._install_mask(ts_name, png, f"{name} {udim}", None, fill, group=group.uid())
    node = ls.get_node_by_uid(int(r["layer_uid"]))
    if isinstance(node, list):
        node = node[0]
    _tile_mask(node, tset, u, v)
    r["udim"] = udim
    return r


def mesh_info(params: dict[str, Any]) -> dict[str, Any]:
    """Export the current mesh (cached) and report texture-set resolutions."""
    import os
    import tempfile

    import substance_painter.textureset as ts

    from . import native

    native.mesh_index(bool(params.get("refresh")))
    path = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_mesh.obj")
    res = {}
    for s in ts.all_texture_sets():
        r = s.get_resolution()
        res[s.name()] = r.width
    return {"obj": path, "texture_sets": res}
