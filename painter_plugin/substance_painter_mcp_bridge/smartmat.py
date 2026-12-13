"""Smart materials on a mesh other than the one they were made on.

``layers.insert_smart_material`` inserts a shelf smart material and reports what does not carry
over to another mesh: painted strokes and polygon-fill selections are stored on the faces / UVs
of the mesh they were made on, so on a new mesh they land on unrelated areas.
"""
from __future__ import annotations

from typing import Any

import substance_painter.layerstack as layerstack

from . import marshal
from .ops import _insert_position, _require_project, _resource_from_params, _try
from .registry import op
from .stackops import _children, _cname, _subtree, geometry_mask_out, mask_out

MESH_WARNING = (
    "If this smart material was made on another mesh, check these parts: painted strokes and "
    "polygon-fill selections are stored on the faces / UVs of the mesh they were made on, so "
    "on this mesh they cover unrelated areas (repaint or clear them)."
)


def _ref(node: Any) -> dict[str, Any]:
    return {"uid": node.uid(), "name": _try(node.get_name)}


def mesh_dependent(root: Any) -> dict[str, list[dict[str, Any]]]:
    """Parts under ``root`` tied to the mesh they were made on: masks that may hold painted or
    polygon-fill content (a mask with no effects: the rule painter_stack_recipe warns with),
    paint layers, paint effects and geometry masks (they pick meshes by name)."""
    out: dict[str, list[dict[str, Any]]] = {
        "masks": [], "paint_layers": [], "paint_effects": [], "geometry_masks": []}
    for node in _subtree(root):
        kind = _cname(_try(node.get_type))
        if kind == "PaintLayer":
            out["paint_layers"].append(_ref(node))
        elif kind == "PaintEffect":
            owner = _try(node.get_parent)
            out["paint_effects"].append({
                **_ref(node), "in": "mask" if _try(node.is_in_mask_stack) else "content",
                "of": _ref(owner) if owner is not None else None})
        if isinstance(node, layerstack.LayerNode):
            if mask_out(node) and not any(w == "mask" for w, _c in _children(node)):
                out["masks"].append({**_ref(node), "background": mask_out(node)["background"]})
            gm = geometry_mask_out(node)
            if gm:
                out["geometry_masks"].append({**_ref(node), **gm})
    return {k: v for k, v in out.items() if v}


def mesh_warning(found: dict[str, list[dict[str, Any]]]) -> str | None:
    """One warning naming every mesh-dependent part (None when there is none)."""
    if not found:
        return None

    def names(items: list[dict[str, Any]]) -> str:
        return ", ".join(f"{i['name']!r} (uid {i['uid']})" for i in items)

    parts = []
    if found.get("masks"):
        parts.append("masks with no effects, which may hold painted or polygon-fill content, on "
                     + names(found["masks"]))
    if found.get("paint_layers"):
        parts.append("paint layers " + names(found["paint_layers"]))
    if found.get("paint_effects"):
        parts.append("paint effects " + ", ".join(
            f"{e['name']!r} (uid {e['uid']}, {e['in']} of {(e.get('of') or {}).get('name')!r})"
            for e in found["paint_effects"]))
    if found.get("geometry_masks"):
        parts.append("geometry masks (they pick meshes / UV tiles by name) on "
                     + names(found["geometry_masks"]))
    return f"{MESH_WARNING} Mesh-dependent: " + "; ".join(parts) + "."


@op("layers.insert_smart_material")
def layers_insert_smart_material(params: dict[str, Any]) -> dict[str, Any]:
    """Insert a shelf smart material (``material_name`` or ``material_url``) at a position
    (``at``, ``uid``, ``stack``, ``texture_set``), optionally renamed (``name``). Warns about
    painted / polygon-fill content, which belongs to the mesh it was made on."""
    _require_project()
    rid = _resource_from_params({"material_url": params.get("material_url"),
                                 "material_name": params.get("material_name"),
                                 "material_usage": params.get("material_usage", "smart_material")},
                                "material")
    position = _insert_position({"at": params.get("at", "top"), "uid": params.get("uid"),
                                 "stack": params.get("stack", "Substack"),
                                 "texture_set": params.get("texture_set"),
                                 "stack_name": params.get("stack_name")})
    node = layerstack.insert_smart_material(position, rid)
    if params.get("name"):
        node.set_name(params["name"])
    out = marshal.node(node, deep=True)
    found = mesh_dependent(node)
    if found:
        out["mesh_dependent"] = found
        out["warnings"] = [mesh_warning(found)]
    return out
