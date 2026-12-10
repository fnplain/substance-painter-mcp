"""Offline stand-ins for Painter's procedural generators.

The native planner maps these mask terms to real Painter generators (editable sliders).
The same terms evaluate here too, so a layer document can be previewed, checked and
iterated on without Painter. They are approximations built from the same inputs Painter
uses (ambient occlusion, convex / concave edges, world position, grunge noise), so the
preview shows *where* wear and dirt land; Painter's exact texture differs in detail.

  sphere     3D Distance:   1 at the centre, falling to 0 at ``radius``
  edge_wear  Metal Edge Wear: chips along sharp convex edges, broken up by grunge
  dirt       Dirt:          occlusion + concave creases, broken up by grunge
  curvature  Curvature:     0.5 flat, > 0.5 convex, < 0.5 concave
  ao         Ambient occlusion (1 = open)
  cavity     inverted ambient occlusion (1 = occluded)
"""
from __future__ import annotations

import json

import numpy as np

from . import edges as E
from . import fields as F
from . import occlusion as O


def _levels(x, level, contrast):
    """Painter-like level/contrast: level moves the threshold, contrast sharpens it."""
    lo = 1.0 - float(level)
    width = max(1e-3, 1.0 - float(contrast)) * 0.5
    return np.clip((x - (lo - width / 2)) / width, 0, 1)


def _grunge(comp, at, seed, scale):
    return comp.eval({"noise": {"scale": scale, "octaves": 4, "seed": int(seed)}}, at)


def _median_texel(at):
    return float(np.median(at.texel[at.inside])) if at.inside.any() else 1.0


def _edge_band(comp, at, kind, min_angle, radius):
    key = ("gen_edges", kind, float(min_angle))
    if key not in comp._edge_cache:
        comp._edge_cache[key] = E.feature_edges(comp.mesh, min_angle, kind)
    return F.band(at, comp._edge_cache[key], radius, 1.0)


def sphere(comp, a, at):
    c = np.asarray(a["center"], np.float64)
    d = np.linalg.norm(at.pos.astype(np.float64) - c, axis=-1)
    r = 1.0 - d / float(a["radius"])
    h = float(a.get("hardness", 0.5))
    return (np.clip(np.nan_to_num(r), 0, 1) ** (2.0 * (1 - h) + 0.25)).astype(np.float32) * at.valid


def edge_wear(comp, a, at):
    level = float(a.get("level", 0.75))
    tex = _median_texel(at)
    radius = tex * (1.5 + 10.0 * level)
    b = _edge_band(comp, at, "convex", float(a.get("min_angle", 25)), radius)
    g = _grunge(comp, at, a.get("seed", 0), tex * 40)
    x = b - float(a.get("grunge", 0.3)) * (1 - g) * 1.2
    return (_levels(x, 0.5, float(a.get("contrast", 0.5))) * at.valid).astype(np.float32)


def dirt(comp, a, at):
    ao = O.ambient_occlusion(comp.mesh, comp.atlases)[_name(comp, at)]
    tex = _median_texel(at)
    crease = _edge_band(comp, at, "concave", 25, tex * 12)
    occ = np.clip((1 - ao) * 1.4 + 0.6 * crease, 0, 1)
    g = _grunge(comp, at, a.get("seed", 0), tex * 60)
    x = occ * (1 - float(a.get("grunge", 0.3)) * (1 - g))
    return (_levels(x, float(a.get("level", 0.75)), float(a.get("contrast", 0.5))) * at.valid).astype(np.float32)


def curvature(comp, a, at):
    tex = _median_texel(at)
    cv = _edge_band(comp, at, "convex", 20, tex * 3) - _edge_band(comp, at, "concave", 20, tex * 3)
    c = np.clip(0.5 + 0.5 * cv, 0, 1)
    bal, con = float(a.get("balance", 0.5)), float(a.get("contrast", 0.0))
    return (_levels(c, 1 - bal, con) * at.valid).astype(np.float32)


def ao(comp, a, at):
    return O.ambient_occlusion(comp.mesh, comp.atlases)[_name(comp, at)] * at.valid


def cavity(comp, a, at):
    occ = 1.0 - O.ambient_occlusion(comp.mesh, comp.atlases)[_name(comp, at)]
    bal, con = float(a.get("balance", 0.5)), float(a.get("contrast", 0.0))
    # Painter's balance 0.5 = neutral; higher balance spreads the mask further
    x = np.clip(occ + (bal - 0.5), 0, 1)
    return (_levels(x, 0.5, con) if con > 0 else x).astype(np.float32) * at.valid


def anchor(comp, a, at):
    name = a if isinstance(a, str) else a["name"]
    m = comp.anchors.get((name, _name(comp, at)))
    if m is None:
        raise KeyError(f"anchor '{name}' is used before a layer defines it")
    return m


def _name(comp, at):
    for k, v in comp.atlases.items():
        if v is at:
            return k
    raise KeyError("atlas not in compiler")


OPS = {"sphere": sphere, "edge_wear": edge_wear, "dirt": dirt, "curvature": curvature, "ao": ao, "cavity": cavity,
       "anchor": anchor}


def cache_tag(expr) -> str:
    """Anchor masks depend on other layers, so they must not be served from the mask cache."""
    return "anchor" if '"anchor"' in json.dumps(expr, default=str) else ""
