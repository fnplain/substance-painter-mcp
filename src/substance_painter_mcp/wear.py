"""Wear presets -> a ``wear.add`` plan (pure; no Painter needed, so it is unit-tested).

A preset is a material (what the wear looks like) plus a mask recipe (where it appears),
both made of Painter's own generators so every value stays a slider the person can keep
adjusting. Friendly knobs are the same for every preset:

  amount     how much of the surface it covers            0..1
  sharpness  soft gradient (0) .. crisp hard edge (1)     0..1
  breakup    how much noise breaks it into chips/patches  0..1
  scale      size of that breakup noise                   1..16 (generator units)
  width      edge width / edge smoothness                 0..16 (edge presets)
  seed       random variation                             int

Parameter names were read from Painter 12.2's shelf (probe 2026-12-11); the bridge also
matches by label, and reports any knob it cannot place instead of dropping it.
"""
from __future__ import annotations

import copy
from typing import Any

import numpy as np

# knob -> candidate parameter names, per generator
_EDGE = {
    "amount": ["Wear_Level"], "sharpness": ["Wear_Contrast"], "breakup": ["Grunge_Amount"],
    "scale": ["grunge_scale", "Grunge_Scale"], "width": ["Edges_Smoothness"],
    "curvature": ["Curvature_Weight"], "cavity_mask": ["Ambient_Occlusion_Masking"],
    "triplanar": ["Use_Triplanar"], "seed": ["$randomseed"],
}
_DIRT = {
    "amount": ["dirt_level"], "sharpness": ["dirt_contrast"], "breakup": ["grunge_amount"],
    "scale": ["Grunge_Scale", "grunge_scale"], "edge_mask": ["edges_masking"],
    "triplanar": ["Use_Triplanar"], "seed": ["$randomseed"],
}
_RUST = {
    "amount": ["Rust_Spreading"], "sharpness": ["Rust_Contrast"], "drips": ["Drips_Intensity"],
    "drip_smoothness": ["Drips_Smoothness"], "softness": ["Spreading_Smoothness"],
    "seed": ["$randomseed"],
}
_AO = {"amount": ["global_balance"], "sharpness": ["global_contrast"], "blur": ["global_blur"]}
_CURV = {"amount": ["global_balance"], "sharpness": ["global_contrast"], "blur": ["global_blur"]}

GENERATORS = {
    "edge": ("mg_metal_edge_wear", _EDGE),
    "edge_soft": ("mg_fiber_glass_edge_wear", _EDGE),
    "dirt": ("mg_dirt", _DIRT),
    "rust": ("mg_dripping_rust", _RUST),
    "cavity": ("mg_ambient_occlusion", _AO),
    "curvature": ("mg_curvature", _CURV),
}

#: what each preset looks like and which generator places it. Fills are OpenPBR-safe
#: channel names (the bridge maps Roughness/Metallic to whatever the texture set has).
PRESETS: dict[str, dict[str, Any]] = {
    "edge_wear": {
        "title": "Edge wear", "gen": "edge",
        "fill": {"material": "pbr:steel", "channels": {"Roughness": 0.35}},
        "defaults": {"amount": 0.55, "sharpness": 0.6, "breakup": 0.45},
        "about": "paint chipped off convex edges, showing bare metal underneath",
    },
    "edge_scuff": {
        "title": "Edge scuffs", "gen": "edge_soft",
        "fill": {"channels": {"Roughness": 0.22}},
        "defaults": {"amount": 0.5, "sharpness": 0.35, "breakup": 0.3},
        "about": "edges rubbed smooth and shiny, colour unchanged (roughness only)",
    },
    "edge_primer": {
        "title": "Chipped to primer", "gen": "edge",
        "fill": {"channels": {"BaseColor": "#7d8069", "Roughness": 0.7, "Metallic": 0.0}},
        "defaults": {"amount": 0.5, "sharpness": 0.7, "breakup": 0.55},
        "about": "top coat chipped on edges, showing the primer coat",
    },
    "dirt": {
        "title": "Dirt", "gen": "dirt",
        "fill": {"channels": {"BaseColor": "#4b3d2c", "Roughness": 0.9, "Metallic": 0.0}},
        "defaults": {"amount": 0.6, "sharpness": 0.5, "breakup": 0.4},
        "about": "dirt collecting in corners and crevices, broken up by grunge",
    },
    "grime": {
        "title": "Cavity grime", "gen": "cavity", "invert": True,
        "fill": {"channels": {"BaseColor": "#2c2822", "Roughness": 0.85, "Metallic": 0.0}},
        "defaults": {"amount": 0.5, "sharpness": 0.3},
        "about": "dark grime in occluded cavities and creases (ambient occlusion, inverted)",
    },
    "dust": {
        "title": "Dust", "gen": None, "facing": "up",
        "fill": {"channels": {"BaseColor": "#a99f8c", "Roughness": 0.95, "Metallic": 0.0}},
        "defaults": {"amount": 0.45, "sharpness": 0.4, "breakup": 0.5},
        "about": "dust settled on up-facing surfaces, broken up by dirt noise",
    },
    "rust": {
        "title": "Rust", "gen": "rust",
        "fill": {"channels": {"BaseColor": "#5e2e17", "Roughness": 0.9, "Metallic": 0.0}},
        "defaults": {"amount": 0.45, "sharpness": 0.55, "drips": 0.25},
        "about": "rust spreading from edges and cavities with drips running down",
    },
    "water_stains": {
        "title": "Water stains", "gen": "rust",
        "fill": {"channels": {"BaseColor": "#3a3a36", "Roughness": 0.6}},
        "defaults": {"amount": 0.15, "sharpness": 0.4, "drips": 0.6},
        "opacity": 0.6,
        "about": "dark streaks running down from edges",
    },
    "sun_fade": {
        "title": "Sun fade", "gen": None, "facing": "up",
        "fill": {"channels": {"BaseColor": "#e6e1d5"}},
        "defaults": {"amount": 0.6, "sharpness": 0.2},
        "opacity": 0.3,
        "about": "colour bleached on surfaces facing the sky (base colour only)",
    },
}

DIRECTIONS = {
    "up": (0, 1, 0), "top": (0, 1, 0), "down": (0, -1, 0), "bottom": (0, -1, 0),
    "front": (0, 0, 1), "back": (0, 0, -1), "right": (1, 0, 0), "left": (-1, 0, 0),
    "+y": (0, 1, 0), "-y": (0, -1, 0), "+z": (0, 0, 1), "-z": (0, 0, -1),
    "+x": (1, 0, 0), "-x": (-1, 0, 0),
}

KNOBS = ("amount", "sharpness", "breakup", "scale", "width", "seed", "drips", "curvature",
         "cavity_mask", "edge_mask", "blur", "softness", "drip_smoothness", "triplanar")


def _dir(v: Any) -> tuple[float, float, float]:
    if isinstance(v, str):
        key = v.strip().lower()
        if key not in DIRECTIONS:
            raise ValueError(f"facing {v!r}: use one of {sorted(DIRECTIONS)} or [x, y, z]")
        return DIRECTIONS[key]
    d = np.asarray(v, float)
    if d.shape != (3,) or not np.linalg.norm(d):
        raise ValueError("facing must be a direction name or [x, y, z]")
    return tuple(d / np.linalg.norm(d))


def facing_effect(direction: Any, amount: float = 0.5, sharpness: float = 0.4) -> dict[str, Any]:
    """World Space Normals generator: 1 on faces pointing along ``direction``. ``amount``
    widens the cone (0: only faces looking straight that way, 1: up to side-on faces)."""
    from .surface.native import _facing_params

    amount = float(np.clip(amount, 0, 1))
    lo = float(np.clip(1.0 - 1.6 * amount, -1.0, 0.9))
    hi = float(min(1.0, lo + 0.05 + 0.9 * (1.0 - float(np.clip(sharpness, 0, 1)))))
    p = _facing_params({"dir": list(_dir(direction)), "lo": lo, "hi": hi})
    return {"kind": "generator", "resource": "mg_world_space_normals", "parameters": p["params"],
            "name": f"facing {direction if isinstance(direction, str) else 'custom'}"}


POSITION_BALANCE_GAIN = 4.0


def height_effect(spec: Any, scene: dict[str, Any] | None = None) -> dict[str, Any]:
    """Position generator along height: {"from": "bottom"|"top", "amount": 0..1,
    "sharpness": 0..1}. Covers the lower (or upper) ``amount`` of the model's height.

    Painter's position map is normalised by the scene's bounding sphere,
    n = (y - centre) / (2 r) + 0.5, so a flat model spans only a sliver of 0..1; the cut is
    placed in those units from the scene box. Balance is the cut; invert flips the side
    after the cut (measured: balance 0.3 covered 99.5 % from the top and 0 % inverted)."""
    if isinstance(spec, str):
        spec = {"from": spec}
    side = str(spec.get("from", "bottom")).lower()
    if side not in ("bottom", "top"):
        raise ValueError("height.from: 'bottom' or 'top'")
    a = float(np.clip(spec.get("amount", 0.3), 0, 1))
    if scene and scene.get("minimum") and scene.get("maximum"):
        y0, y1 = float(scene["minimum"][1]), float(scene["maximum"][1])
    elif scene:
        y0 = float(scene["center"][1]) - float(scene["radius"])
        y1 = float(scene["center"][1]) + float(scene["radius"])
    else:
        y0, y1 = -0.5, 0.5  # no scene: treat 0..1 as the height range
    cut = y0 + a * (y1 - y0) if side == "bottom" else y1 - a * (y1 - y0)
    if scene:
        amount = (cut - float(scene["center"][1])) / (2 * float(scene["radius"])) + 0.5
        span = (y1 - y0) / (2 * float(scene["radius"]))
    else:
        amount, span = cut + 0.5, 1.0
    # The generator's balance is not the cut itself: measured on the jet, the cut in
    # position-map units moves about 4x as far as balance does around 0.5 (balance 0.47 cut
    # below every texel, 0.5 at n = 0.503, 0.53 at n = 0.62), so balance = 0.5 + (n - 0.5) / 4.
    amount = float(np.clip(0.5 + (amount - 0.5) / POSITION_BALANCE_GAIN, 0, 1))
    # contrast narrows the ramp to (1 - contrast) of the 0..1 range; the model only spans
    # ``span`` of it, so the ramp is sized to the model (measured: contrast 0.6 on a jet
    # 0.16 tall left 98 % of it in the soft ramp)
    sharp = float(np.clip(spec.get("sharpness", 0.6), 0, 1))
    contrast = float(np.clip(1.0 - max(0.002, (1.0 - sharp) * 0.5 * span), 0, 1))
    return {
        "kind": "generator", "resource": "mg_position", "name": f"height from {side}",
        "parameters": {
            "position_direction_topbottom_opacity": 1.0,
            "position_direction_rightleft_opacity": 0.0,
            "position_direction_frontback_opacity": 0.0,
            "position_invert": 1 if side == "bottom" else 0,
            "position_balance": amount,
            "position_contrast": contrast,
        },
    }


def _gen_effect(gen: str, knobs: dict[str, Any], extra: dict[str, Any] | None,
                invert: bool = False) -> dict[str, Any]:
    resource, names = GENERATORS[gen]
    e: dict[str, Any] = {"kind": "generator", "resource": resource,
                         "knobs": {k: {"names": names[k], "value": v} for k, v in knobs.items()
                                   if k in names and v is not None}}
    if invert and "amount" in e["knobs"]:
        # an inverted generator's balance runs the other way (measured: AO inverted, balance
        # 0.2 covered 55 %, 0.8 covered 21 %), so more amount must mean less balance
        e["knobs"]["amount"]["value"] = round(1.0 - float(e["knobs"]["amount"]["value"]), 4)
    params = dict(extra or {})
    if invert:
        params.setdefault("global_invert", 1)
    if params:
        e["parameters"] = params
    return e


def _fill(preset: dict[str, Any], o: dict[str, Any]) -> dict[str, Any]:
    """The preset's look, with the person's overrides: fill (raw, replaces all), material
    ("pbr:copper" or a substance material from the shelf), color, roughness, metallic, height."""
    if o.get("fill"):
        return copy.deepcopy(o["fill"])
    f = copy.deepcopy(preset["fill"])
    ch = f.get("channels", {})
    m = o.get("material")
    if m:
        if str(m).lower().startswith("pbr:"):
            f["material"] = m
            ch.pop("BaseColor", None)
            ch["Metallic"] = 1.0
        else:  # a substance material from the shelf replaces the flat colours
            f, ch = {"material": m}, {}
    for key, channel in (("color", "BaseColor"), ("roughness", "Roughness"),
                         ("metallic", "Metallic"), ("height_channel", "Height")):
        if o.get(key) is not None:
            ch[channel] = o[key]
    if o.get("color") is not None and str(f.get("material", "")).lower().startswith("pbr:"):
        f.pop("material")  # an explicit colour wins over the metal preset's colour
    if ch:
        f["channels"] = ch
    else:
        f.pop("channels", None)
    return f


#: knob -> parameter names tried inside a smart mask's generators / filters
SMART_MASK_KNOBS = {
    "amount": ["Wear_Level", "dirt_level", "Rust_Spreading", "level", "global_balance", "balance"],
    "sharpness": ["Wear_Contrast", "dirt_contrast", "Rust_Contrast", "contrast", "global_contrast"],
    "breakup": ["Grunge_Amount", "grunge_amount"],
    "seed": ["$randomseed"],
}


def plan(kind: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Preset name + options -> the bridge's ``wear.add`` plan."""
    o = dict(options or {})
    key = kind.strip().lower().replace(" ", "_").replace("-", "_")
    if key not in PRESETS and key != "custom":
        raise ValueError(f"Unknown wear {kind!r}. Presets: {', '.join(PRESETS)} (or 'custom')")
    preset = PRESETS.get(key, {"title": "Wear", "gen": None, "fill": {}, "defaults": {}})
    knobs = {**preset.get("defaults", {}), **{k: o[k] for k in KNOBS if o.get(k) is not None}}
    for k in ("amount", "sharpness", "breakup"):
        if knobs.get(k) is not None and not 0 <= float(knobs[k]) <= 1:
            raise ValueError(f"{k} is 0..1, got {knobs[k]}")
    mask: list[dict[str, Any]] = []
    gen = o.get("generator_kind") or preset.get("gen")
    facing = o.get("facing", preset.get("facing"))
    if gen:
        mask.append(_gen_effect(gen, knobs, o.get("parameters"), invert=bool(preset.get("invert"))))
        if facing:
            mask.append(facing_effect(facing, o.get("facing_amount", 0.6), o.get("facing_sharpness", 0.4)))
    elif facing:
        mask.append(facing_effect(facing, knobs.get("amount", 0.5), knobs.get("sharpness", 0.4)))
        if knobs.get("breakup"):
            # breakup noise: a dirt generator at full level, its grunge doing the breaking
            b = float(knobs["breakup"])
            mask.append(_gen_effect("dirt", {"amount": 1.0, "sharpness": 0.3, "breakup": b,
                                              "scale": knobs.get("scale"), "seed": knobs.get("seed")}, None))
    if o.get("height"):
        mask.append(height_effect(o["height"], o.get("scene")))
    if o.get("smart_mask"):
        mask.append({"kind": "smart_mask", "resource": o["smart_mask"],
                     "knobs": {k: {"names": SMART_MASK_KNOBS[k], "value": v}
                               for k, v in knobs.items() if k in SMART_MASK_KNOBS and k in o}})
    given = [k for k in KNOBS if o.get(k) is not None]
    placed = {k for e in mask for k in e.get("knobs", {})}
    if facing and not gen:
        placed |= {"amount", "sharpness", "breakup"}  # breakup 0 means no noise layer
    stray = [k for k in given if k not in placed]
    if stray:
        takes = sorted(placed) or ["none"]
        raise ValueError(f"{', '.join(stray)} does not apply to {kind} (it takes: {', '.join(takes)}).")
    for extra in o.get("extra_mask") or []:
        mask.append(dict(extra))
    if not mask:
        raise ValueError("Nothing to place the wear with: give a preset, facing, height, smart_mask "
                         "or extra_mask.")
    for i, e in enumerate(mask):
        e.setdefault("blend", "Normal" if i == 0 else "Multiply")
    out: dict[str, Any] = {
        "name": o.get("name") or preset["title"],
        "texture_sets": o.get("texture_sets", "*"),
        "group": o.get("group", "Wear"),
        "fill": _fill(preset, o),
        "mask": mask,
        "replace": o.get("replace", True),
        "describe": o.get("describe", True),
    }
    opacity = o.get("opacity", preset.get("opacity"))
    if opacity is not None:
        out["opacity"] = float(opacity)
    for k in ("parts", "exclude_parts"):
        if o.get(k):
            out[k] = [o[k]] if isinstance(o[k], str) else list(o[k])
    return out


def describe_presets() -> dict[str, str]:
    return {k: v["about"] for k, v in PRESETS.items()}
