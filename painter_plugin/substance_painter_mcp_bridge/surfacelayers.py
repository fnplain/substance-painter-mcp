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
                r = panels._install_mask(ts_name, png, layer["name"], uids.get(ts_name), layer.get("fill"))
                entry["texture_sets"][ts_name] = r.get("layer_uid")
            out.append(entry)
    return {"layers": out, "seconds": round(time.time() - t0, 2), "single_undo_step": bool(one)}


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
