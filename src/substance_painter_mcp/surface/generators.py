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

import numpy as np

from . import fields as F
from . import occlusion as O


def _levels(x, level, contrast):
    """Painter-like level/contrast: level moves the threshold, contrast sharpens it."""
    lo = 1.0 - float(level)
    width = max(1e-3, 1.0 - float(contrast)) * 0.5
    return np.clip((x - (lo - width / 2)) / width, 0, 1).astype(np.float32)


def _grunge(comp, at, dom, seed, scale):
    return comp._noise({"scale": float(scale), "octaves": 4, "seed": int(seed)}, at, dom)


def _edge_band(comp, at, dom, kind, min_angle, radius):
    a = {"kind": kind, "min_angle": float(min_angle)}
    return F.band_v(at, dom, comp._edges(a, F.band_spacing(radius, comp.mesh.diag)), radius, 1.0)


def _name(comp, at):
    for k, v in comp.atlases.items():
        if v is at:
            return k
    raise KeyError("atlas not in compiler")


def _ao(comp, at, dom):
    baked = at.cache.get(("baked", "ambient_occlusion"))      # Painter's own bake, once read back
    if baked is not None and baked.ndim == 1:
        return baked[dom]
    return O.ambient_occlusion(comp.mesh, comp.atlases)[_name(comp, at)][dom]


def sphere(comp, a, at, dom):
    c = np.asarray(a["center"], np.float64)
    d = np.linalg.norm(at.P[dom].astype(np.float64) - c, axis=-1)
    r = np.clip(1.0 - d / float(a["radius"]), 0, 1)
    h = float(a.get("hardness", 0.5))
    return (r ** (2.0 * (1 - h) + 0.25)).astype(np.float32)


def edge_wear(comp, a, at, dom):
    level = float(a.get("level", 0.75))
    tex = at.tex_med
    b = _edge_band(comp, at, dom, "convex", float(a.get("min_angle", 25)), tex * (1.5 + 10.0 * level))
    g = _grunge(comp, at, dom, a.get("seed", 0), tex * 40)
    x = b - float(a.get("grunge", 0.3)) * (1 - g) * 1.2
    return _levels(x, 0.5, float(a.get("contrast", 0.5)))


def _dirt_grunge(comp, at, dom, seed):
    """Two-scale grunge, contrast-stretched (plain fBm sits near 0.5 and reads as flat):
    blotches of ~25 texels plus a fine grain of ~5 texels, in world space (seam-free)."""
    tex = at.tex_med
    coarse = comp._noise({"scale": tex * 25, "octaves": 3, "seed": int(seed)}, at, dom)
    fine = comp._noise({"scale": tex * 5, "octaves": 2, "seed": int(seed) + 101}, at, dom)
    g = 0.6 * np.clip((coarse - 0.5) * 2.5 + 0.5, 0, 1) + 0.4 * np.clip((fine - 0.5) * 3.0 + 0.5, 0, 1)
    return g.astype(np.float32)


def dirt(comp, a, at, dom):
    tex = at.tex_med
    dom = np.asarray(dom)
    crease = _edge_band(comp, at, dom, "concave", 25, tex * 12)
    occ = np.clip((1 - _ao(comp, at, dom)) * 1.4 + 0.6 * crease, 0, 1)
    amount = float(a.get("grunge", 0.3))
    x = occ
    if amount > 0:
        on = np.nonzero(occ > 0.02)[0]          # grunge only where there is dirt to break up
        x = occ.copy()
        if len(on):
            g = _dirt_grunge(comp, at, dom[on], a.get("seed", 0))
            x[on] = occ[on] * (1 - 1.6 * amount * (1 - g)) - 0.5 * amount * (1 - g)
    return _levels(np.clip(x, 0, 1), float(a.get("level", 0.75)), float(a.get("contrast", 0.5)))


def curvature(comp, a, at, dom):
    baked = at.cache.get(("baked", "curvature"))
    if baked is not None and baked.ndim == 1:
        return _levels(baked[dom], 1 - float(a.get("balance", 0.5)), float(a.get("contrast", 0.0)))
    tex = at.tex_med
    cv = _edge_band(comp, at, dom, "convex", 20, tex * 3) - _edge_band(comp, at, dom, "concave", 20, tex * 3)
    c = np.clip(0.5 + 0.5 * cv, 0, 1)
    return _levels(c, 1 - float(a.get("balance", 0.5)), float(a.get("contrast", 0.0)))


def ao(comp, a, at, dom):
    return _ao(comp, at, dom).astype(np.float32)


def cavity(comp, a, at, dom):
    occ = 1.0 - _ao(comp, at, dom)
    bal, con = float(a.get("balance", 0.5)), float(a.get("contrast", 0.0))
    # Painter's balance 0.5 = neutral; higher balance spreads the mask further
    x = np.clip(occ + (bal - 0.5), 0, 1)
    return (_levels(x, 0.5, con) if con > 0 else x).astype(np.float32)


def anchor(comp, a, at, dom):
    name = a if isinstance(a, str) else a["name"]
    v = comp.anchors.get((name, _name(comp, at)))
    if v is None:
        raise KeyError(f"anchor '{name}' is used before a layer defines it")
    return v[dom]


OPS = {"sphere": sphere, "edge_wear": edge_wear, "dirt": dirt, "curvature": curvature, "ao": ao,
       "cavity": cavity, "anchor": anchor}
COST = {"sphere": 1, "edge_wear": 5, "dirt": 6, "curvature": 4, "ao": 3, "cavity": 3, "anchor": 1}
