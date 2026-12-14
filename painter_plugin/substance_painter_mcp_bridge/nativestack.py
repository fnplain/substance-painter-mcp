"""Build a native, editable layer stack from a plan made by the server's surface.native.

Each plan layer becomes a fill layer (or a smart-material group) with:
  * an optional geometry mask (mesh names),
  * a black mask holding generator / bitmap / anchor-fed effects with blend modes,
  * an optional anchor point on top of its mask stack, so other layers can reuse it.
Re-running with the same layer names updates those layers in place (they are found by
name inside the target group and rebuilt), so the stack stays tidy.
"""
from __future__ import annotations

import time
from typing import Any

import substance_painter.colormanagement as cm
import substance_painter.layerstack as ls
import substance_painter.resource as rs
import substance_painter.textureset as ts

from . import panels, scope, stackwatch


def _res(kind: str, name: str):
    usage = {"generator": "u:generator", "filter": "u:filter", "smartmaterial": "u:smartmaterial"}[kind]
    hits = [r for r in rs.search(usage) if r.identifier().name.split("/")[0] == name
            or r.identifier().name == name]
    if not hits:
        raise ValueError(f"no {kind} resource named {name!r}")
    # prefer starter assets over user duplicates
    hits.sort(key=lambda r: 0 if "starter" in str(r.identifier().context).lower() else 1)
    return hits[0].identifier()


def _group(stack, name):
    for n in ls.get_root_layer_nodes(stack):
        if n.get_name() == name and n.get_type() == ls.NodeType.GroupLayer:
            return n
    g = ls.insert_group(ls.InsertPosition.from_textureset_stack(stack))
    g.set_name(name)
    return g


def _children(g):
    try:
        return list(g.sub_layers())
    except Exception:  # noqa: BLE001
        return []


def _set_params(src, params, colors=()):
    """Set known parameters; unknown names are skipped and returned (never fatal)."""
    p = {}
    known = set(src.get_parameters().keys())
    skipped = [k for k in params if k not in known]
    for k, v in params.items():
        if k not in known:
            continue
        if k in colors:
            p[k] = cm.Color(*[float(x) for x in v])
        elif isinstance(v, bool):
            p[k] = int(v)
        else:
            p[k] = v
    if p:
        src.set_parameters(p)
    return skipped


def build(params: dict[str, Any]) -> dict[str, Any]:
    from .ops import _tsname  # ops imports the helpers: import it when called

    t0 = time.time()
    group_name = params.get("group", "Claude stack")
    anchors: dict[tuple, Any] = {}
    out = []
    with scope.modification(params.get("undo_name", f"Claude: build {group_name}"),
                            params.get("scoped", True)) as one:
        for L in params["layers"]:
            made, skipped = {}, set()
            for tsn in L.get("texture_sets") or [_tsname(s) for s in ts.all_texture_sets()]:
                stack = ts.TextureSet.from_name(tsn).get_stack()
                g = _group(stack, group_name)
                for old in _children(g):
                    if old.get_name() == L["name"]:
                        stackwatch.delete(old)
                pos = ls.InsertPosition.inside_node(g, ls.NodeStack.Substack)
                if L.get("material"):
                    node = ls.insert_smart_material(pos, _res("smartmaterial", L["material"]))
                else:
                    node = ls.insert_fill(pos)
                    panels._apply_fill(node, L.get("fill"))
                node.set_name(L["name"])
                if L.get("opacity") is not None and L.get("material") is None:
                    for ch in node.active_channels:
                        node.set_opacity(float(L["opacity"]), ch)
                gm = (L.get("geometry_meshes") or {}).get(tsn)
                if gm:
                    node.set_geometry_mask_type(ls.GeometryMaskType.Mesh)
                    node.set_geometry_mask_enabled_meshes(gm)
                if not L.get("no_mask") and L.get("effects"):
                    node.add_mask(ls.MaskBackground.Black)
                    mpos = ls.InsertPosition.inside_node(node, ls.NodeStack.Mask)
                    for e in L["effects"]:
                        k = e["kind"]
                        if k == "bitmap":
                            png = (e.get("png") or {}).get(tsn)
                            if not png:
                                continue
                            r = rs.import_project_resource(png, rs.Usage.TEXTURE,
                                                           name=f"claude_{L['name']}_{tsn}_{int(time.time() * 1000)}",
                                                           group="claude_masks")
                            eff = ls.insert_fill(mpos)
                            eff.set_source(None, r.identifier())
                            eff.set_name(e.get("name") or "shape (build bitmap)")
                        elif k == "generator":
                            eff = ls.insert_generator_effect(mpos, _res("generator", e["resource"]))
                            skipped.update(f"{e['resource']}.{k}" for k in _set_params(
                                eff.get_source(), e.get("params", {}), e.get("colors", ())))
                        elif k == "filter":
                            eff = ls.insert_filter_effect(mpos, _res("filter", e["resource"]))
                            skipped.update(f"{e['resource']}.{k}" for k in _set_params(
                                eff.get_source(), e.get("params", {})))
                        elif k == "anchor_ref":
                            a = anchors.get((tsn, e["anchor"]))
                            if a is None:
                                continue
                            eff = ls.insert_fill(mpos)
                            eff.set_source(None, a)
                            eff.set_name(f"from anchor '{e['anchor']}'")
                        else:
                            continue
                        try:
                            eff.set_blending_mode(getattr(ls.BlendingMode, e.get("blend", "Normal")))
                        except Exception:  # noqa: BLE001
                            pass
                        if e.get("opacity") is not None:
                            eff.set_opacity(float(e["opacity"]))
                    for f in L.get("filters") or []:
                        eff = ls.insert_filter_effect(mpos, _res("filter", f["resource"]))
                        skipped.update(f"{f['resource']}.{k}" for k in _set_params(
                            eff.get_source(), f.get("params", {})))
                    if L.get("anchor"):
                        anchors[(tsn, L["anchor"])] = ls.insert_anchor_point_effect(mpos, L["anchor"])
                made[tsn] = node.uid()
            entry = {"name": L["name"], "layers": made}
            if skipped:
                # parameter names this Painter does not have: reported, never silently dropped
                entry["unknown_params"] = sorted(skipped)
            out.append(entry)
    return {"layers": out, "seconds": round(time.time() - t0, 2), "single_undo_step": bool(one)}
