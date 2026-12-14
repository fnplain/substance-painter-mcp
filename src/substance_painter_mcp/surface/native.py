"""Layer document -> a *native, editable* Painter layer-stack plan.

Where Painter has an editable construct for a mask term, the plan uses it, so the
person can keep adjusting it in Painter with normal sliders:

  parts          -> the layer's geometry mask (mesh names), per texture set
  facing         -> World Space Normals generator (direction, balance, contrast)
  gradient       -> 3D Linear Gradient generator (two world points)
  sphere         -> 3D Distance generator (world point, radius)
  edge_wear      -> Metal Edge Wear generator (level, contrast, grunge)
  dirt           -> Dirt generator (level, contrast, grunge)
  curvature/ao   -> Curvature / Ambient Occlusion generators
  cavity         -> Ambient Occlusion generator, inverted (1 in occluded areas)
  anchor ref     -> a fill effect fed by another layer's anchor point (e.g. grime that
                    follows the panel lines, and updates when they change)

Everything else (curves, traced lines, text, decals, boxes, discs, noise combos) is
compiled by the field engine to a bitmap fill effect, still followed by native effects
and exposed through an anchor point. Materials can be a flat fill (basecolor/roughness/
metallic/height...) or a smart material from the library ("material": "Steel Painted").

Position-based generators read Painter's baked position map, which is normalised by the
scene bounding sphere: n = (p - center) / (2 * radius) + 0.5 (measured).
"""
from __future__ import annotations

import copy
import numpy as np

BLEND = {"mul": "Multiply", "union": "Lighten", "add": "LinearDodge", "sub": "Subtract", "first": "Normal"}


class SceneFrame:
    def __init__(self, center, radius):
        self.c = np.asarray(center, float)
        self.r = float(radius)

    def norm(self, p):
        return ((np.asarray(p, float) - self.c) / (2 * self.r) + 0.5).tolist()

    def norm_len(self, d):
        return float(d) / (2 * self.r)


def _facing_params(a):
    d = np.asarray(a["dir"], float)
    d /= np.linalg.norm(d)
    lo, hi = float(a.get("lo", 0.0)), float(a.get("hi", 1.0))
    xl, xh = (lo + 1) / 2, (hi + 1) / 2
    names = ("rightleft", "topbottom", "frontback")
    # Balance is where the mask crosses 0.5 along (n.dir + 1) / 2: measured live 2026-12-11,
    # balance 0.08 covered 88 % of a fuselage facing up, 0.49 covered 55 % (more balance,
    # less coverage). The earlier 1 - centre mapping put the mask on the wrong faces.
    p = {"ws_balance": float(np.clip((xl + xh) / 2, 0, 1)),
         "ws_contrast": float(np.clip(1.0 - (xh - xl), 0, 1))}
    for i, n in enumerate(names):
        p[f"ws_direction_{n}_opacity"] = float(abs(d[i]))
        # Painter's +X is "right", +Y "top", +Z "front"; invert when the wanted side is negative
        p[f"ws_direction_{n}_invert"] = int(d[i] < 0)
    return {"kind": "generator", "resource": "mg_world_space_normals", "params": p}


def native_term(expr, frame: SceneFrame, avoid=()):
    """Native effect for a single mask term, or None if it needs a bitmap. Ops listed in
    ``avoid`` are never made native (e.g. "facing" when Painter's baked normals are faceted)."""
    if not isinstance(expr, dict) or len(expr) != 1:
        return None
    (op, a), = expr.items()
    if op in avoid:
        return None
    if op == "facing":
        return _facing_params(a)
    if op == "gradient":
        return {"kind": "generator", "resource": "3d_linear_gradient",
                "params": {"point_1_world": frame.norm(a["start"]), "point_2_world": frame.norm(a["end"])},
                "colors": ["point_1_world", "point_2_world"]}
    if op == "sphere":
        n = frame.norm(a["center"])
        return {"kind": "generator", "resource": "3d_distance",
                "params": {"position_x": n[0], "position_y": n[1], "position_z": n[2],
                           "light_radius": frame.norm_len(a["radius"]) * float(a.get("radius_scale", 2.0)),
                           "histogram_contrast": float(a.get("hardness", 0.5))}}
    if op == "edge_wear":
        return {"kind": "generator", "resource": "mg_metal_edge_wear",
                "params": {"Wear_Level": float(a.get("level", 0.75)), "Wear_Contrast": float(a.get("contrast", 0.5)),
                           "Grunge_Amount": float(a.get("grunge", 0.3)), "$randomseed": int(a.get("seed", 0))}}
    if op == "dirt":
        return {"kind": "generator", "resource": "mg_dirt",
                "params": {"dirt_level": float(a.get("level", 0.75)), "dirt_contrast": float(a.get("contrast", 0.5)),
                           "grunge_amount": float(a.get("grunge", 0.3)), "$randomseed": int(a.get("seed", 0))}}
    if op == "curvature":
        return {"kind": "generator", "resource": "mg_curvature",
                "params": {"global_balance": float(a.get("balance", 0.5)), "global_contrast": float(a.get("contrast", 0.0))}}
    if op == "ao":
        return {"kind": "generator", "resource": "mg_ambient_occlusion", "params": dict(a.get("params", {}))}
    if op == "cavity":
        return {"kind": "generator", "resource": "mg_ambient_occlusion",
                "params": {"global_invert": 1, "global_balance": float(a.get("balance", 0.5)),
                           "global_contrast": float(a.get("contrast", 0.0))}}
    if op == "anchor":
        return {"kind": "anchor_ref", "anchor": a if isinstance(a, str) else a["name"]}
    return None


def plan_layer(layer: dict, frame: SceneFrame, mesh_by_ts: dict[str, list[str]], avoid=()):
    """Split a layer's mask into: geometry mask meshes, native effects, and the residual
    expression that must be compiled to a bitmap. Returns (plan, residual_expr or None)."""
    plan = {k: copy.deepcopy(layer.get(k)) for k in ("name", "fill", "material", "opacity", "blend", "anchor",
                                                  "texture_sets", "filters") if layer.get(k) is not None}
    mask = layer.get("mask", "all")
    effects, residual, parts = [], [], None
    if mask == "all" or mask is None:
        terms, combine = [], "mul"
    elif isinstance(mask, dict) and len(mask) == 1 and next(iter(mask)) in ("mul", "union", "add"):
        combine = next(iter(mask))
        terms = list(mask[combine])
    else:
        terms, combine = [mask], "mul"
    for t in terms:
        if combine == "mul" and isinstance(t, dict) and set(t) <= {"parts", "not_parts"} and len(t) == 1 \
                and parts is None:
            (k, v), = t.items()
            v = v if isinstance(v, list) else [v]
            parts = v if k == "parts" else [m for names in mesh_by_ts.values() for m in names if m not in v]
            continue
        e = native_term(t, frame, avoid)
        if e is None:
            residual.append(t)
        else:
            effects.append(e)
    if parts is not None:
        plan["geometry_meshes"] = {ts: [p for p in parts if p in names] for ts, names in mesh_by_ts.items()}
        plan["texture_sets"] = [ts for ts, v in plan["geometry_meshes"].items() if v]
    res_expr = None
    if residual:
        res_expr = residual[0] if len(residual) == 1 else {combine: residual}
        from .compose import build_effect_name

        effects.insert(0, {"kind": "bitmap", "name": build_effect_name(res_expr)})
    for i, e in enumerate(effects):
        e["blend"] = "Normal" if i == 0 else BLEND[combine]
    plan["effects"] = effects
    if not effects and parts is None:
        plan["no_mask"] = True
    return plan, res_expr
