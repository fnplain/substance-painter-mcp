"""Smart materials on a mesh other than the one they were made on.

``layers.insert_smart_material`` inserts a shelf smart material and reports what does not carry
over to another mesh:

* painted strokes and polygon-fill selections are stored on the faces / UVs of the mesh they
  were made on, so on a new mesh they land on unrelated areas;
* Painter sizes triplanar and other 3D projections (and the baked Position map) relative to the
  mesh's longest bounding-box side (measured live on 12.2: a material made on a 329.6 cm rifle
  came out 2.73x denser on a 120.9 cm receiver). A smart material file carries no size, so the
  size of the source mesh is recorded when this bridge saves a smart material (a small JSON
  registry in its data folder), or given as ``source_size``; ``match_scale`` then multiplies
  the inserted fills' tiling by target / source in the same undo step.

``projections.scale`` multiplies the tiling of every matching fill under some nodes, in one
undo step. The exec sandbox can edit one fill's projection parameters too (get, change the
dataclass fields, set back); this op is the bulk tool for a whole stack.
"""
from __future__ import annotations

import os
import time
from typing import Any

import substance_painter.layerstack as layerstack
import substance_painter.project as project

from . import marshal, scope
from .exportops import _data_dir, _read_json, _write_json
from .ops import _insert_position, _node, _require_project, _resource_from_params, _try
from .registry import OpError, op, require
from .stackops import _children, _cname, _subtree, geometry_mask_out, mask_out

#: relative difference between source and target size below which nothing is said or scaled
SIZE_TOLERANCE = 0.05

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


# ---------------------------------------------------------------------------
# mesh size: the scene's longest side, and the size a smart material was made at
# ---------------------------------------------------------------------------


def scene_size() -> float | None:
    """The scene's longest bounding-box side (scene units), which Painter normalises 3D
    projections and the Position map by. None when the box cannot be read."""
    box = _try(project.get_scene_bounding_box)
    dims = _try(lambda: [float(d) for d in box.dimensions]) if box is not None else None
    return max(dims) if dims else None


def _registry_file() -> str:
    return os.path.join(_data_dir(), "smart_material_sizes.json")


def record_source(names: list[str]) -> dict[str, Any] | None:
    """Remember the current scene size under each smart material name (lower case)."""
    size = scene_size()
    if size is None:
        return None
    box = _try(project.get_scene_bounding_box)
    dims = _try(lambda: [round(float(d), 4) for d in box.dimensions])
    entry = {"size": round(size, 4), "dimensions": dims, "project": _try(project.file_path),
             "recorded": time.strftime("%Y-%m-%d %H:%M:%S")}
    data = _read_json(_registry_file())
    for n in {str(n).strip().lower() for n in names if n and str(n).strip()}:
        data[n] = entry
    _write_json(_registry_file(), data)
    return entry


def recorded_source(rid: Any) -> dict[str, Any] | None:
    """The size recorded for a smart material resource, by its name."""
    name = str(_try(lambda: rid.name) or "")
    data = _read_json(_registry_file())
    for key in (name, name.rsplit("/", 1)[-1]):
        got = data.get(key.strip().lower())
        if isinstance(got, dict) and isinstance(got.get("size"), (int, float)) and got["size"] > 0:
            return got
    return None


# ---------------------------------------------------------------------------
# projection tiling
# ---------------------------------------------------------------------------

_MODE_NAMES = {"triplanar": "Triplanar", "planar": "Planar", "spherical": "Spherical",
               "cylindrical": "Cylindrical", "warp": "Warp", "uv": "UV",
               "uvsettouvset": "UVSetToUVSet"}


def _wanted_modes(modes: Any) -> set[str] | None:
    """Mode names to touch; None means every 3D projection (the ones sized by the mesh)."""
    if modes in (None, "3d", ["3d"]):
        return None
    if isinstance(modes, str):
        modes = [modes]
    if not isinstance(modes, list):
        raise OpError("modes: a list such as ['Triplanar', 'Planar'], or '3d'.", kind="bad_params")
    out = set()
    for m in modes:
        key = "".join(c for c in str(m).lower() if c.isalnum())
        if key not in _MODE_NAMES:
            raise OpError(f"Unknown projection mode {m!r}; use {sorted(set(_MODE_NAMES.values()))} "
                          "or '3d'.", kind="bad_params")
        out.add(_MODE_NAMES[key])
    return out


def scale_projections(roots: list[Any], factor: float, modes: Any = None, scale_3d: bool = False,
                      apply: bool = True) -> dict[str, list[dict[str, Any]]]:
    """Multiply uv_transformation.scale (and with ``scale_3d`` projection_3d.scale) of every
    fill layer / fill effect under ``roots`` whose projection mode matches. Fills sized in
    physical units (scale_mode other than Factors) are skipped: they do not follow the mesh."""
    wanted = _wanted_modes(modes)
    changed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[int] = set()
    for root in roots:
        for node in _subtree(root):
            get_mode = getattr(node, "get_projection_mode", None)
            if node.uid() in seen or get_mode is None:
                continue
            seen.add(node.uid())
            mode = _try(get_mode)
            name = _cname(mode) if mode is not None else None
            if name in (None, "Fill"):
                continue
            if wanted is None and not _try(lambda m=mode: layerstack.is_3d_projection_mode(m)):
                continue
            if wanted is not None and name not in wanted:
                continue
            entry = {"uid": node.uid(), "name": _try(node.get_name), "mode": name}
            params = _try(node.get_projection_parameters)
            t = getattr(params, "uv_transformation", None)
            if t is None or not isinstance(t.scale, (list, tuple)):
                skipped.append({**entry, "reason": "no tiling scale"})
                continue
            scale_mode = _cname(t.scale_mode) if t.scale_mode is not None else "Factors"
            if scale_mode != "Factors":
                skipped.append({**entry, "reason": f"scale_mode {scale_mode}: a physical size, "
                                                   "not relative to the mesh"})
                continue
            entry["scale"] = {"before": [float(v) for v in t.scale],
                              "after": [round(float(v) * factor, 6) for v in t.scale]}
            p3 = getattr(params, "projection_3d", None)
            if scale_3d and p3 is not None and isinstance(p3.scale, (list, tuple)):
                entry["scale_3d"] = {"before": [float(v) for v in p3.scale],
                                     "after": [round(float(v) * factor, 6) for v in p3.scale]}
            if apply:
                t.scale = entry["scale"]["after"]
                if "scale_3d" in entry:
                    p3.scale = entry["scale_3d"]["after"]
                node.set_projection_parameters(params)
            changed.append(entry)
    return {"changed": changed, "skipped": skipped}


@op("projections.scale")
def projections_scale(params: dict[str, Any]) -> dict[str, Any]:
    """Multiply the tiling scale of every fill under ``uids`` (recursively: sub-layers,
    content and mask effects) whose projection is in ``modes`` (default: every 3D projection)
    by ``factor``, as one undo step. ``scale_3d`` also multiplies projection_3d.scale;
    ``dry_run`` reports before / after without changing anything."""
    _require_project()
    uids = params.get("uids")
    if uids is None:
        uids = [require(params, "uid")]
    if not isinstance(uids, list) or not uids:
        raise OpError("'uids' must be a non-empty list of node ids.", kind="bad_params")
    try:
        factor = float(require(params, "factor"))
    except (TypeError, ValueError) as exc:
        raise OpError("factor must be a number.", kind="bad_params") from exc
    if not factor > 0:
        raise OpError("factor must be greater than 0.", kind="bad_params")
    roots = [_node(u) for u in uids]
    dry = bool(params.get("dry_run"))
    with scope.modification(params.get("name", "Claude: scale projections"), not dry) as one:
        got = scale_projections(roots, factor, params.get("modes"), bool(params.get("scale_3d")),
                                apply=not dry)
    out: dict[str, Any] = {"factor": factor, "changed": len(got["changed"]),
                           "nodes": got["changed"]}
    if got["skipped"]:
        out["skipped"] = got["skipped"]
    if dry:
        out["dry_run"] = True
    elif got["changed"]:
        out["single_undo_step"] = bool(one)
    if not got["changed"] and not got["skipped"]:
        out["hint"] = "no fill with a matching projection under these nodes"
    return out


# ---------------------------------------------------------------------------
# the insert
# ---------------------------------------------------------------------------


def _size_warning(n: int, source: float, source_from: str, target: float, factor: float,
                  uid: int) -> str:
    ratio = 1 / factor if factor < 1 else factor
    looks = "denser" if factor < 1 else "coarser"
    return (f"Size mismatch: the material was made on a mesh {source:g} units long "
            f"({source_from}); this mesh is {target:g} (longest bounding-box side). Painter sizes "
            f"triplanar and 3D projections relative to that side, so its {n} such fill(s) come out "
            f"{ratio:.2f}x {looks}. Insert with match_scale=true, or call "
            f"painter_scale_projections(uids=[{uid}], factor={factor:.5f}).")


@op("layers.insert_smart_material")
def layers_insert_smart_material(params: dict[str, Any]) -> dict[str, Any]:
    """Insert a shelf smart material (``material_name`` or ``material_url``) at a position
    (``at``, ``uid``, ``stack``, ``texture_set``), optionally renamed (``name``). Warns about
    painted / polygon-fill content, which belongs to the mesh it was made on, and reports the
    size its 3D projections are relative to. ``source_size``: the longest bounding-box side of
    the mesh it was made on (else the size recorded when it was saved here, if any);
    ``match_scale``: multiply the 3D projections' tiling by this mesh's size / that size."""
    _require_project()
    rid = _resource_from_params({"material_url": params.get("material_url"),
                                 "material_name": params.get("material_name"),
                                 "material_usage": params.get("material_usage", "smart_material")},
                                "material")
    position = _insert_position({"at": params.get("at", "top"), "uid": params.get("uid"),
                                 "stack": params.get("stack", "Substack"),
                                 "texture_set": params.get("texture_set"),
                                 "stack_name": params.get("stack_name")})
    target = scene_size()
    source, source_from = None, None
    if params.get("source_size") is not None:
        try:
            source = float(params["source_size"])
        except (TypeError, ValueError):
            source = 0.0
        if not source > 0:
            raise OpError("source_size: the longest bounding-box side of the mesh the material was "
                          "made on, a number above 0.", kind="bad_params")
        source_from = "given"
    else:
        rec = recorded_source(rid)
        if rec:
            source = float(rec["size"])
            source_from = f"recorded when it was saved, {rec.get('recorded')}"
    match = bool(params.get("match_scale"))
    if match and (source is None or target is None):
        raise OpError("match_scale needs the size of the mesh the material was made on (none is "
                      "recorded for it): pass source_size, its longest bounding-box side in scene "
                      "units." if target is not None else
                      "match_scale: the scene's bounding box cannot be read. Nothing was inserted.",
                      kind="bad_params")
    factor = target / source if source and target else None
    differs = factor is not None and abs(factor - 1) > SIZE_TOLERANCE
    with scope.modification(f"Claude: {params.get('name') or 'smart material'}", match and differs):
        node = layerstack.insert_smart_material(position, rid)
        if params.get("name"):
            node.set_name(params["name"])
        projected = scale_projections([node], factor if match and differs else 1.0,
                                      apply=match and differs)
    out = marshal.node(node, deep=True)
    warnings: list[str] = []
    found = mesh_dependent(node)
    if found:
        out["mesh_dependent"] = found
        warnings.append(mesh_warning(found))
    fills = projected["changed"] + projected["skipped"]
    counts: dict[str, int] = {}
    for f in fills:
        counts[f["mode"]] = counts.get(f["mode"], 0) + 1
    report: dict[str, Any] = {"target_size": round(target, 4) if target else None,
                              "fills_3d": counts}
    if source:
        report.update(source_size=source, source_from=source_from)
    if factor is not None:
        report["factor"] = round(factor, 6)
    if match and differs:
        report["scaled"] = projected["changed"]
        if projected["skipped"]:
            report["not_scaled"] = projected["skipped"]
    elif match:
        report["scaled"] = []
        report["note"] = f"sizes within {SIZE_TOLERANCE:.0%}: nothing scaled"
    generators = sum(1 for n in _subtree(node) if _cname(_try(n.get_type)) == "GeneratorEffect")
    if differs and not match and projected["changed"]:
        warnings.append(_size_warning(len(projected["changed"]), source, source_from, target,
                                      factor, node.uid()))
    if differs and generators:
        warnings.append(f"Its {generators} generator(s) may read the Position map (edge wear, "
                        "dirt, grunge ...), which follows the mesh size too; fill scale cannot "
                        "compensate them: check them.")
    if source is None and fills:
        report["note"] = ("triplanar / 3D projection scale is relative to this mesh's longest "
                          "side (target_size). If the material was made on a mesh of another "
                          "size, insert with source_size (that mesh's longest side) and "
                          "match_scale=true.")
    out["projection_scale"] = report
    if warnings:
        out["warnings"] = warnings
    return out
