"""Controllable wear layers: edge wear, dirt, dust, rust ... built from a plan.

The MCP side (``src/substance_painter_mcp/wear.py``) turns a preset plus friendly knobs
(amount, contrast, breakup, scale, seed, facing ...) into a plan. This op builds it as normal,
editable Painter layers, one per texture set, as one undo step:

    fill layer  (material / colours from ``fill``)
      geometry mask  (``parts`` / ``exclude_parts``)
      mask  =  generator(s) / filters / levels, multiplied together

Knobs are matched to the generator's real parameters by key, short name or label, so the
same plan works across Painter versions. A knob that matches nothing is reported under
``unresolved``, never silently dropped; exact ``parameters`` are strict and raise.
"""
from __future__ import annotations

from typing import Any

import substance_painter.layerstack as layerstack

from . import scope, stackwatch
from .ops import _try
from .registry import OpError, op, require
from .stackops import (
    _norm,
    _stacks,
    _value_in,
    _value_out,
    apply_fill,
    geometry_mask_out,
    insert_effect,
    set_geometry_mask,
    tsn,
)


def _soft_parts(ts: Any, wanted: list[str]) -> list[str]:
    """Mesh names of ``ts`` matching any of ``wanted`` (exact, normalised, substring, /regex/)."""
    import re

    have = list(_try(ts.all_mesh_names) or [])
    out = []
    for w in wanted:
        if len(w) > 2 and w.startswith("/") and w.endswith("/"):
            pat = re.compile(w[1:-1], re.I)
            hits = [m for m in have if pat.search(m)]
        else:
            hits = [m for m in have if m == w] or [m for m in have if _norm(m) == _norm(w)] or [
                m for m in have if _norm(w) in _norm(m)
            ]
        out += [m for m in hits if m not in out]
    return out


def _is_wear_layer(node: Any) -> bool:
    """What wear.add builds: a fill layer whose mask holds effects. Only such a layer, in the
    same container, is replaced by a wear of the same name; a group, a paint layer or a plain
    fill that happens to share the name is never deleted."""
    return (
        isinstance(node, layerstack.FillLayerNode)
        and not isinstance(node, layerstack.GroupLayerNode)
        and bool(_try(node.has_mask))
        and bool(_try(node.mask_effects))
    )


def _container(stack: Any, group: Any) -> tuple[Any, list[Any]]:
    """(InsertPosition at the top of the stack or of group ``group``, existing siblings)."""
    if not group:
        return layerstack.InsertPosition.from_textureset_stack(stack), list(
            layerstack.get_root_layer_nodes(stack)
        )
    for n in layerstack.get_root_layer_nodes(stack):
        if isinstance(n, layerstack.GroupLayerNode) and n.get_name() == group:
            return layerstack.InsertPosition.inside_node(n, layerstack.NodeStack.Substack), list(
                n.sub_layers()
            )
    g = layerstack.insert_group(layerstack.InsertPosition.from_textureset_stack(stack))
    g.set_name(str(group))
    return layerstack.InsertPosition.inside_node(g, layerstack.NodeStack.Substack), []


def resolve_knobs(source: Any, knobs: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Match each knob ({"names": [...], "value": v}) to one parameter of ``source``.
    Exact key / short name / label first, then the first parameter whose label or key
    contains a candidate. Returns ({knob: {"param", "value"}}, unresolved knob names)."""
    props = source.get_properties()
    alias: dict[str, str] = {}
    for key, prop in props.items():
        for a in (key, _try(prop.short_name), _try(prop.label)):
            if a:
                alias.setdefault(_norm(a), key)
    done: dict[str, Any] = {}
    unresolved: list[str] = []
    values: dict[str, Any] = {}
    taken: set[str] = set()
    for knob, spec in knobs.items():
        names = spec.get("names") or [knob]
        key = next((alias[_norm(n)] for n in names if _norm(n) in alias and alias[_norm(n)] not in taken), None)
        if key is None:
            for n in names:
                hits = [k for a, k in alias.items() if _norm(n) and _norm(n) in a and k not in taken]
                if hits:
                    key = hits[0]
                    break
        if key is None:
            unresolved.append(knob)
            continue
        cur = _try(props[key].value)
        if _try(props[key].widget_type) == "Combobox" and not isinstance(spec["value"], (int, float)):
            unresolved.append(knob)
            continue
        values[key] = _value_in(spec["value"], cur)
        taken.add(key)
        done[knob] = {"param": key, "label": _try(props[key].label), "value": spec["value"]}
    if values:
        source.set_parameters(values)
    return done, unresolved


def _tunables(source: Any) -> list[dict[str, Any]]:
    out = []
    for key, prop in (_try(source.get_properties) or {}).items():
        out.append({"param": key, "label": _try(prop.label), "value": _value_out(_try(prop.value))})
    return out


def build_layer(stack: Any, params: dict[str, Any], describe: bool) -> dict[str, Any] | None:
    tset = stack.material()
    parts = params.get("parts") or []
    excl = params.get("exclude_parts") or []
    gm = None
    if parts or excl:
        if parts:
            hit = _soft_parts(tset, parts)
            if not hit:
                return None  # this texture set has none of the parts
            gm = {"meshes": hit}
        else:
            hit = _soft_parts(tset, excl)
            gm = {"exclude_meshes": hit} if hit else None
    pos, siblings = _container(stack, params.get("group"))
    name = str(require(params, "name"))
    replaced: list[dict[str, Any]] = []
    kept: list[str] = []
    if params.get("replace", True):
        for n in siblings:
            if _try(n.get_name) != name:
                continue
            if _is_wear_layer(n):
                replaced.append(stackwatch.delete(n))
            else:
                t = _try(n.get_type)
                kept.append(f"{name!r} (uid {n.uid()}, a {getattr(t, 'name', t)}) has the wear's name "
                            "but is not a wear layer (a fill layer with a mask); it was kept")
        if replaced:
            pos, _ = _container(stack, params.get("group"))
    layer = layerstack.insert_fill(pos)
    layer.set_name(name)
    warnings = kept + (apply_fill(layer, params.get("fill") or {}).get("warnings") or [])
    if gm:
        set_geometry_mask(layer, gm)
    if params.get("opacity") is not None:
        for ch in layer.active_channels:
            layer.set_opacity(float(params["opacity"]), ch)
    effects_out = []
    unresolved_all: list[str] = []
    for i, e in enumerate(params.get("mask") or []):
        # placement is always this layer's mask: an "above" / "below" / "uid" in a plan entry
        # (extra_mask is passed through as given) would put the effect next to another node
        spec = {k: v for k, v in e.items() if k not in ("knobs", "blend", "above", "below", "uid", "stack")}
        spec.update(uid=layer.uid(), stack="mask")
        spec.setdefault("mask_background", "black")
        if "blend" in e or i:
            spec["blending_mode"] = e.get("blend", "Multiply")
        nodes = insert_effect(spec)
        item: dict[str, Any] = {"uid": nodes[0].uid(), "kind": e["kind"], "resource": e.get("resource")}
        if len(nodes) > 1:
            item["uids"] = [n.uid() for n in nodes]
        sources = [s for s in (_try(n.get_source) if hasattr(n, "get_source") else None for n in nodes)
                   if s is not None and hasattr(s, "get_properties")]
        if e.get("knobs"):
            left = dict(e["knobs"])
            done_all: dict[str, Any] = {}
            for src in sources:  # a smart mask has several: each knob goes to the first that has it
                done, _ = resolve_knobs(src, left)
                done_all.update(done)
                left = {k: v for k, v in left.items() if k not in done}
            item["knobs"] = done_all
            if left:
                item["unresolved"] = sorted(left)
                unresolved_all += [f"{e.get('resource')}.{k}" for k in sorted(left)]
        if describe and len(sources) == 1:
            item["parameters"] = _tunables(sources[0])
        effects_out.append(item)
    out = {
        "texture_set": tsn(layer.get_texture_set()),
        "uid": layer.uid(),
        "geometry_mask": geometry_mask_out(layer),
        "mask_effects": effects_out,
    }
    if replaced:
        out["replaced"] = replaced  # [{uid, name, type, nodes}] of the wear layers removed
    if warnings:
        out["warnings"] = warnings
    if unresolved_all:
        out["unresolved"] = unresolved_all
    return out


@op("wear.add")
def wear_add(params: dict[str, Any]) -> dict[str, Any]:
    """Build one wear layer per texture set from a plan (see module docstring)."""
    if not params.get("mask"):
        raise OpError("A wear plan needs at least one mask effect.", kind="bad_params")
    stacks = _stacks(params.get("texture_sets", "*"))
    layers, skipped = [], []
    with scope.modification(f"Claude: {params.get('name', 'wear')}") as one:
        for i, st in enumerate(stacks):
            got = build_layer(st, params, describe=bool(params.get("describe", True)) and i == 0)
            if got is None:
                skipped.append(tsn(st.material()))
            else:
                layers.append(got)
    if not layers:
        raise OpError(
            f"No texture set has a part matching {params.get('parts')}.", kind="unknown_mesh"
        )
    out: dict[str, Any] = {"name": params["name"], "layers": layers, "single_undo_step": bool(one)}
    if skipped:
        out["texture_sets_without_parts"] = skipped
    return out
