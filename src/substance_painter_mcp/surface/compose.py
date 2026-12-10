"""Layer document -> per-texture-set mask PNGs (and optional colour PNGs).

A document is plain JSON the LLM writes. Everything is placed by world coordinates,
part names, mesh features or 3D curves, never by texture pixels:

{
  "resolution": 2048,
  "layers": [
    {"name": "Base grey", "fill": {"basecolor": "#7d8a94", "roughness": 0.55}, "mask": "all"},
    {"name": "Panel lines", "fill": {"basecolor": "#1a1a1a"},
     "mask": {"curves": {"chains": "v4_chains.json", "width": 1.5}}},
    {"name": "Edge wear", "fill": {"basecolor": "#c8ccd0", "metallic": 1, "roughness": 0.3},
     "mask": {"mul": [{"edges": {"kind": "convex", "min_angle": 40, "radius": 3}},
                      {"levels": [{"noise": {"scale": 12, "seed": 3}}, 0.45, 0.6]}]}},
    {"name": "Belly grime", "fill": {"basecolor": "#3b3328"}, "opacity": 0.6,
     "mask": {"mul": [{"facing": {"dir": [0, -1, 0], "lo": 0.2, "hi": 0.9}},
                      {"noise": {"scale": 40, "stretch": [1, 1, 4]}}]}}
  ]
}

Mask operators (each value is the argument):
  "all" | {"all": true}
  {"parts": [names]}               {"not_parts": [names]}
  {"box": {"lo": [x,y,z], "hi": [x,y,z], "feather": 0}}   (null for unbounded)
  {"halfspace": {"origin": [..], "normal": [..], "feather": 0}}
  {"gradient": {"start": [..], "end": [..], "ease": "linear|smooth"}}
  {"facing": {"dir": [..], "lo": 0, "hi": 1}}
  {"noise": {"scale": 20, "octaves": 4, "seed": 0, "stretch": [1,1,1]}}
  {"curves": {"chains": path|list, "width": 1.5}}        list items: {"points":[[x,y,z]..], "closed":bool}
  {"band": {"chains": ..., "radius": 4, "power": 1}}      soft falloff around curves
  {"edges": {"kind": "convex|concave|any", "min_angle": 40, "radius": 2, "power": 1.5, "parts": [..]}}
  {"decal": {"image": path, "center": [..], "right": [..], "up": [..], "size": [w,h], "max_angle": 70}}
  {"disc": {"center": [..], "radius": r, "normal": [..] optional, "max_angle": 60}}  (roundels, rivets)
  {"text": {"text": "XZ123", "center":.., "right":.., "up":.., "height": 20, "font": null}}
  combinators: {"union": [..]} max, {"intersect": [..]} min, {"mul": [..]}, {"add": [..]},
               {"sub": [a, b]}, {"invert": m}, {"levels": [m, lo, hi]}, {"scale": [m, k]},
               {"threshold": [m, t]}
"""
from __future__ import annotations

import json
import os
import time

import numpy as np

from . import edges as E
from . import fields as F
from .atlas import Atlas


class DocError(Exception):
    pass


def _load_chains(spec, base_dir):
    if isinstance(spec, str):
        path = spec if os.path.isabs(spec) else os.path.join(base_dir, spec)
        with open(path) as fh:
            data = json.load(fh)
    else:
        data = spec
    out = []
    for c in data:
        pts = c.get("points", [])
        if pts and isinstance(pts[0], dict):  # exported chain format
            out.append({"points": [p["pos"] for p in pts], "normals": [p.get("n") or p.get("normal") for p in pts],
                        "closed": bool(c.get("closed"))})
        else:
            out.append({"points": pts, "normals": c.get("normals"), "closed": bool(c.get("closed"))})
    return out


def _text_image(text, font=None, px=256):
    from PIL import Image, ImageDraw, ImageFont

    try:
        f = ImageFont.truetype(font or "DejaVuSans-Bold.ttf", px)
    except OSError:
        f = ImageFont.load_default()
    d = ImageDraw.Draw(Image.new("L", (1, 1)))
    l, t, r, b = d.textbbox((0, 0), text, font=f)
    img = Image.new("L", (r - l + px // 4, b - t + px // 4), 0)
    ImageDraw.Draw(img).text((px // 8 - l, px // 8 - t), text, fill=255, font=f)
    return np.asarray(img, np.float32) / 255.0


class Compiler:
    def __init__(self, mesh, atlases: dict[str, Atlas], base_dir=".", mask_cache: dict | None = None):
        self.mask_cache = mask_cache if mask_cache is not None else {}
        self.mesh = mesh
        self.atlases = atlases
        self.base_dir = base_dir
        self._edge_cache = {}
        self.anchors = {}
        self.log = []

    def eval(self, expr, at: Atlas) -> np.ndarray:
        one = at.valid.astype(np.float32)
        if expr == "all" or expr is None:
            return one
        if not isinstance(expr, dict) or len(expr) != 1:
            raise DocError(f"mask expression must be a one-key object, got {str(expr)[:80]}")
        (op, a), = expr.items()
        ev = lambda e: self.eval(e, at)  # noqa: E731
        if op == "all":
            return one
        if op == "parts":
            return F.parts(at, a)
        if op == "not_parts":
            return one - F.parts(at, a)
        if op == "box":
            lo = a.get("lo", [None] * 3)
            hi = a.get("hi", [None] * 3)
            return F.box(at, lo, hi, float(a.get("feather", 0)))
        if op == "halfspace":
            return F.halfspace(at, a["origin"], a["normal"], float(a.get("feather", 0)))
        if op == "gradient":
            return F.gradient(at, a["start"], a["end"], a.get("ease", "linear"))
        if op == "facing":
            return F.facing(at, a["dir"], float(a.get("lo", 0)), float(a.get("hi", 1)))
        if op == "noise":
            key = ("noise", id(at), json.dumps(a, sort_keys=True))
            if key in self._edge_cache:
                return self._edge_cache[key]
            self._edge_cache[key] = F.noise(at, float(a.get("scale", 20)), int(a.get("octaves", 4)), int(a.get("seed", 0)),
                           a.get("stretch", (1, 1, 1)))
            return self._edge_cache[key]
        if op == "curves":
            from . import chains as CH

            w = float(a.get("width", 1.5))
            pl, _ = CH.prune(_load_chains(a["chains"], self.base_dir), float(a.get("min_isolated", 8 * w)),
                             float(a.get("join_tol", 4.0)))
            return F.curves(at, pl, w, float(a.get("gate_cos", 0.0)))
        if op == "rivets":
            from . import chains as CH

            src = _load_chains(a["chains"], self.base_dir)
            src, _ = CH.prune(src, float(a.get("min_isolated", 12.0)))
            pts = CH.rivets(src, float(a.get("pitch", 4.0)), float(a.get("offset", 1.2)), a.get("sides", "both"))
            return F.curves(at, pts, 2 * float(a.get("radius", 0.25)), float(a.get("gate_cos", 0.3)))
        if op == "band":
            return F.band(at, _load_chains(a["chains"], self.base_dir), float(a["radius"]),
                          float(a.get("power", 1.0)))
        if op == "edges":
            key = (a.get("kind", "convex"), float(a.get("min_angle", 40)), json.dumps(a.get("parts")))
            if key not in self._edge_cache:
                self._edge_cache[key] = E.feature_edges(self.mesh, key[1], key[0], a.get("parts"))
            return F.band(at, self._edge_cache[key], float(a.get("radius", 2.0)), float(a.get("power", 1.0)))
        if op == "decal":
            from PIL import Image

            p = a["image"] if os.path.isabs(a["image"]) else os.path.join(self.base_dir, a["image"])
            img = np.asarray(Image.open(p).convert("LA"), np.float32) / 255.0
            cov, _ = F.decal(at, img, a["center"], a["right"], a["up"], a["size"], float(a.get("max_angle", 70)))
            return cov
        if op == "text":
            img = _text_image(a["text"], a.get("font"))
            h = float(a["height"])
            w = h * img.shape[1] / img.shape[0]
            cov, _ = F.decal(at, img, a["center"], a["right"], a["up"], (w, h), float(a.get("max_angle", 70)))
            return cov
        if op == "disc":
            return F.disc(at, a["center"], float(a["radius"]), a.get("normal"), float(a.get("max_angle", 60)))
        if op == "union":
            return np.maximum.reduce([ev(e) for e in a])
        if op == "intersect":
            return np.minimum.reduce([ev(e) for e in a])
        if op == "mul":
            r = one.copy()
            for e in a:
                r *= ev(e)
            return r
        if op == "add":
            return np.clip(sum(ev(e) for e in a), 0, 1)
        if op == "sub":
            return np.clip(ev(a[0]) - ev(a[1]), 0, 1)
        if op == "invert":
            return (one - ev(a)) * one
        if op == "levels":
            m, lo, hi = a
            return np.clip((ev(m) - lo) / max(hi - lo, 1e-6), 0, 1)
        if op == "scale":
            return np.clip(ev(a[0]) * float(a[1]), 0, 1)
        if op == "threshold":
            return (ev(a[0]) >= float(a[1])).astype(np.float32)
        from . import generators as G

        if op in G.OPS:
            return G.OPS[op](self, a, at)
        raise DocError(f"unknown mask operator '{op}'")

    def compile(self, doc: dict, out_dir: str, pad: int = 8) -> dict:
        os.makedirs(out_dir, exist_ok=True)
        res = []
        for li, layer in enumerate(doc.get("layers", [])):
            t = time.time()
            name = layer.get("name", f"layer {li}")
            entry = {"name": name, "fill": layer.get("fill"), "opacity": layer.get("opacity", 1.0),
                     "blend": layer.get("blend"), "masks": {}, "coverage": {}}
            want = layer.get("texture_sets")
            for ts_name, at in self.atlases.items():
                if want and ts_name not in want:
                    continue
                key = json.dumps([ts_name, at.res, pad, layer.get("mask", "all"), layer.get("opacity", 1.0)],
                                 sort_keys=True, default=str)
                hit = None if '"anchor"' in key else self.mask_cache.get(key)
                if hit and os.path.exists(hit[0]):
                    path, cov = hit
                    entry["cached"] = True
                    if layer.get("anchor"):
                        from PIL import Image

                        op_ = max(float(layer.get("opacity", 1.0)), 1e-6)
                        self.anchors[(layer["anchor"], ts_name)] = np.clip(
                            np.asarray(Image.open(path), np.float32) / 255.0 / op_, 0, 1) * at.valid
                else:
                    m = self.eval(layer.get("mask", "all"), at) * at.valid
                    if layer.get("anchor"):
                        self.anchors[(layer["anchor"], ts_name)] = m
                    m = m * float(layer.get("opacity", 1.0))
                    cov = float(m[at.inside].mean()) if at.inside.any() else 0.0
                    safe = "".join(ch if ch.isalnum() else "_" for ch in f"{li:02d}_{name}_{ts_name}")
                    path = os.path.join(out_dir, safe + ".png")
                    if cov > 0 or layer.get("keep_empty"):
                        F.to_png(dilate(m, at, pad), path)
                    self.mask_cache[key] = (path, cov)
                if cov <= 0 and not layer.get("keep_empty"):
                    continue
                entry["masks"][ts_name] = path
                entry["coverage"][ts_name] = round(cov, 5)
            entry["seconds"] = round(time.time() - t, 2)
            res.append(entry)
        return {"layers": res}


def dilate(m: np.ndarray, at: Atlas, pad: int) -> np.ndarray:
    """Copy island-edge values outward so texture filtering and mips never pull in black."""
    if pad <= 0:
        return m
    key = ("_dil", pad)
    cache = at.__dict__.setdefault("_cache", {})
    if key not in cache:
        from scipy import ndimage

        d, (iy, ix) = ndimage.distance_transform_edt(~at.valid, return_indices=True)
        ring = (~at.valid) & (d <= pad)
        ry, rx = np.nonzero(ring)
        cache[key] = (ry, rx, iy[ry, rx], ix[ry, rx])
    ry, rx, sy, sx = cache[key]
    out = m.copy()
    out[ry, rx] = m[sy, sx]
    return out


def flatten(result: dict, atlases: dict[str, Atlas], channel: str = "basecolor") -> dict[str, np.ndarray]:
    """Alpha-over the compiled layers into one preview texture per texture set (RGB float)."""
    from PIL import Image

    out = {}
    for ts_name, at in atlases.items():
        img = np.zeros((at.res, at.res, 3), np.float32)
        for L in result["layers"]:
            fill = (L.get("fill") or {}).get(channel)
            if fill is None or ts_name not in L["masks"]:
                continue
            if isinstance(fill, str):
                h = fill.lstrip("#")
                col = np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], np.float32) / 255
            else:
                col = np.array([float(fill)] * 3, np.float32)
            m = np.asarray(Image.open(L["masks"][ts_name]), np.float32)[..., None] / 255
            img = img * (1 - m) + col * m
        out[ts_name] = img
    return out
