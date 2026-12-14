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
  {"decal": {"image": path, "center": [..], "right": [..], "up": [..], "size": [w,h], "max_angle": 70,
             "depth": null}}       paints the image's alpha if it has transparency, else its
                                   brightness (white paints); see fields.decal_coverage. Projects
                                   along -(right x up) onto the first surface, see fields.Projector
  {"disc": {"center": [..], "radius": r, "normal": [..] optional, "max_angle": 60}}  (roundels, rivets)
  {"text": {"text": "XZ123", "center":.., "right":.., "up":.., "height": 20, "font": null, "depth": null}}
  {"rivets": {"chains": .., "pitch": 4, "offset": 1.2, "radius": 0.25, "sides": "both"}}  rows beside seams
  generator previews (Painter builds these natively, see native.py / generators.py):
  {"edge_wear": {..}} {"dirt": {..}} {"cavity": {..}} {"ao": {}} {"curvature": {..}} {"sphere": {..}}
  {"anchor": "name"}  the mask of an earlier layer that has "anchor": "name"
  combinators: {"union": [..]} max, {"intersect": [..]} min, {"mul": [..]}, {"add": [..]},
               {"sub": [a, b]}, {"invert": m}, {"levels": [m, lo, hi]}, {"scale": [m, k]},
               {"threshold": [m, t]}
"""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import edges as E
from . import fields as F
from .atlas import Atlas


_TS_POOL = ThreadPoolExecutor(4)
_LAYER_POOL = ThreadPoolExecutor(int(os.environ.get("SPMCP_LAYER_THREADS", str(min(8, (os.cpu_count() or 4))))))
_CHAIN_LOCK = threading.RLock()


class _LRU:
    """Byte-bounded LRU of numpy arrays (thread-safe enough for our use)."""

    def __init__(self, budget):
        from collections import OrderedDict
        import threading

        self.d, self.budget, self.size, self.lock = OrderedDict(), budget, 0, threading.Lock()

    def get(self, k):
        with self.lock:
            v = self.d.get(k)
            if v is not None:
                self.d.move_to_end(k)
            return v

    def put(self, k, v):
        nb = sum(x.nbytes for x in v) if isinstance(v, tuple) else v.nbytes
        with self.lock:
            if k in self.d:
                return
            self.d[k] = v
            self.size += nb
            while self.size > self.budget and len(self.d) > 1:
                _, old = self.d.popitem(last=False)
                self.size -= sum(x.nbytes for x in old) if isinstance(old, tuple) else old.nbytes


# results of expensive leaf terms, keyed by (atlas, term, texel subset): an edit that only
# changes cheap terms or levels re-uses the curve distances and noise of the last build
_MEMO = _LRU(int(os.environ.get("SPMCP_MEMO_MB", "768")) << 20)
_MEMO_OPS = {"curves", "band", "edges", "noise", "decal", "text", "project", "rivets"}
# terms evaluated on the hidden copy of stacked UVs (Atlas.shadow) from the texel they share
_HOST_OPS = {"baked", "anchor", "ao", "cavity", "dirt", "curvature"}
# compiled masks as compact uint8 per valid texel, keyed by PNG path (for previews)
MASKS = _LRU(int(os.environ.get("SPMCP_MASKS_MB", "512")) << 20)


def _dom_key(at, dom):
    import hashlib

    if dom is at.ALL:
        return "all"
    return hashlib.blake2b(np.ascontiguousarray(dom).view(np.uint8), digest_size=16).hexdigest()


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
        if c.get("src") is not None:      # which view traced it: lets linework merge views
            out[-1]["src"] = c["src"]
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


# relative per-texel cost of a term, used to order the factors of a product so that cheap,
# selective terms run first and expensive ones (noise, curve distance) only see the texels
# where the product can still be non-zero
_COST = {"all": 0, "parts": 0, "not_parts": 0, "box": 1, "halfspace": 1, "gradient": 1, "facing": 1,
         "disc": 1, "threshold": 1, "decal": 2, "text": 2, "project": 2, "curves": 4, "band": 4, "edges": 4, "noise": 5,
         "rivets": 4, "sphere": 1, "anchor": 1, "baked": 1, "ao": 3, "cavity": 3, "curvature": 4, "edge_wear": 5, "dirt": 6}


def _cost(e) -> int:
    if not isinstance(e, dict) or len(e) != 1:
        return 0
    (op, a), = e.items()
    if op in _COST:
        return _COST[op]
    if op in ("union", "add", "intersect", "mul") and isinstance(a, list):
        return max((_cost(x) for x in a), default=0)
    if op in ("levels", "scale", "threshold", "sub") and isinstance(a, list) and a:
        return max(_cost(x) for x in a if isinstance(x, dict)) if any(isinstance(x, dict) for x in a) else 0
    if op == "invert":
        return _cost(a)
    return 3


_CODE_STAMP = None


def _code_stamp() -> str:
    """Hash of the surface engine's own source: results cached on disk by an older version of
    the engine are never reused after an update."""
    global _CODE_STAMP
    if _CODE_STAMP is None:
        import hashlib

        h = hashlib.blake2b(digest_size=8)
        here = os.path.dirname(os.path.abspath(__file__))
        for f in sorted(os.listdir(here)):
            if f.endswith(".py"):
                with open(os.path.join(here, f), "rb") as fh:
                    h.update(f.encode() + fh.read())
        _CODE_STAMP = h.hexdigest()
    return _CODE_STAMP


def _layer_disk(at, key: str):
    """Where a compiled layer mask lives on disk between sessions (beside the atlas cache)."""
    import hashlib

    cp = getattr(at, "cache_path", None)
    if not cp:
        return None
    h = hashlib.blake2b((cp + "|" + _code_stamp() + "|" + key).encode(), digest_size=16).hexdigest()
    return os.path.join(os.path.dirname(cp), "layers", h)


def _save_layer(disk: str, png: str, compact, cov: float, hidden=None, terms=None) -> None:
    import shutil

    try:
        os.makedirs(os.path.dirname(disk), exist_ok=True)
        shutil.copyfile(png, disk + ".png.tmp")
        os.replace(disk + ".png.tmp", disk + ".png")
        np.save(disk + ".tmp.npy", compact)
        os.replace(disk + ".tmp.npy", disk + ".npy")
        _write_json(disk + ".json", {"coverage": cov, "hidden": hidden, "terms": terms})
    except OSError:
        pass


def _read_json(path):
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    if not path:
        return
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, default=_jsonable)
        os.replace(tmp, path)
    except OSError:
        pass


class Compiler:
    """Evaluates mask expressions per texel. ``shared_cache`` (optional dict) keeps curve
    samples and feature edges between compile calls (the session passes one)."""

    def __init__(self, mesh, atlases: dict[str, Atlas], base_dir=".", mask_cache: dict | None = None,
                 shared_cache: dict | None = None):
        self.mask_cache = mask_cache if mask_cache is not None else {}
        self.shared = shared_cache if shared_cache is not None else {}
        self.mesh = mesh
        self.atlases = atlases
        self.base_dir = base_dir
        self.adjusted: dict = {}
        self.anchors = {}      # (anchor name, texture set) -> mask vector, filled by compile()
        self.linework = {}     # chain source -> audit of its line work (free ends, doubles...)
        self.log = []
        # per thread: (id(node) -> index, stats) of the layer mask being evaluated, so every
        # term that covers nothing can be named (see _term_warnings)
        self._tl = threading.local()

    # -- shared inputs ----------------------------------------------------------
    def _chains(self, spec, split=True, prune=0.0, repair=True):
        """Loaded chains, made seam-like (see linework.repair): chords split, views merged,
        free ends closed onto lines or edges, doubles and orphans removed. The audit of the
        result is kept in ``self.linework`` and returned by compile()."""
        from . import chains as CH
        from . import linework as LW

        if isinstance(spec, str):
            path = spec if os.path.isabs(spec) else os.path.join(self.base_dir, spec)
            key = ("chainlist", path, os.path.getmtime(path), split, prune, repair)
            label = os.path.basename(path)
        else:
            key = ("chainlist", json.dumps(spec, sort_keys=True, default=_jsonable), split, prune, repair)
            label = f"inline chains ({len(spec)})"
        with _CHAIN_LOCK:
            out = self.shared.get(key)
            if out is None:
                # repair does not depend on prune: curves (pruned) and bands (not) over the same
                # chains share one repair instead of running it twice
                rkey = key[:-2] + ("repaired",)
                out = self.shared.get(rkey)
                if out is not None:
                    self.shared[key] = out
                    self.shared[("linework", key)] = self.shared.get(("linework", rkey))
            if out is None:
                out = _load_chains(spec, self.base_dir)
                if split:
                    out = F.split_long_chords(out)
                surf = None
                bare = [c for c in out if c.get("normals") is None or any(n is None for n in c["normals"])]
                if bare:
                    # chains without normals used to be skipped silently by repair and rivets;
                    # take the surface's own normal under each point instead
                    surf = self._surface()
                    for c in bare:
                        P = np.asarray(c["points"], np.float64).reshape(-1, 3)
                        _, j = surf.tree.query(P, k=4)
                        n = surf.N[j].mean(1)
                        c["normals"] = (n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)).tolist()
                    self.log.append(f"{len(bare)} chains had no normals: took them from the surface")
                if repair and out:
                    disk = self._repair_cache_path(out)
                    hit = _read_json(disk)
                    if hit is not None:
                        out, report = hit["chains"], hit["report"]
                    else:
                        surf = surf or self._surface()
                        out, report = LW.repair(out, surf)
                        report.pop("log", None)
                        _write_json(disk, {"chains": out, "report": report})
                    self.shared[("linework", key)] = dict(report, chains=label)
                    self.shared[rkey] = out
                    self.shared[("linework", rkey)] = self.shared[("linework", key)]
                elif prune > 0:
                    out, dropped = CH.prune(out, prune, 0.002 * self.mesh.diag)
                    if dropped:
                        self.log.append(f"pruned {dropped} isolated fragments shorter than {prune:g}")
                self.shared[key] = out
            rpt = self.shared.get(("linework", key))
            if rpt is not None:
                self.linework[label] = rpt
        return out

    def _sample_parts(self, smp):
        """The mesh part under each sample (-1 where no surface with an agreeing normal is
        within a few texels): lets a rivet paint only the part it sits on."""
        surf = self._surface()
        parts = self.shared.get("linework_surface_parts")
        if parts is None:
            parts = self.shared["linework_surface_parts"] = np.concatenate(
                [a.PART for a in self.atlases.values()])
        out = np.full(len(smp.S), -1, np.int32)
        if not len(smp.S):
            return out
        d, j = surf.tree.query(smp.S, k=8, distance_upper_bound=4 * surf.texel, workers=-1)
        ok = np.isfinite(d)
        jj = np.where(ok, j, 0)
        sn = np.nan_to_num(smp.SN)
        ag = np.einsum("mkc,mc->mk", surf.N[jj], sn)
        ok &= (ag > 0.3) | np.isnan(smp.SN[:, :1])
        first = ok.argmax(axis=1)                  # neighbours come nearest first
        has = ok.any(axis=1)
        out[has] = parts[jj[np.nonzero(has)[0], first[has]]]
        return out

    def _repair_cache_path(self, chains):
        """Repaired chains on disk, beside the atlas cache: keyed by the mesh (atlas cache
        names), the input chains and the repair code itself, so any change re-runs it."""
        import hashlib

        paths = sorted(a.cache_path for a in self.atlases.values() if getattr(a, "cache_path", None))
        if not paths:
            return None
        h = hashlib.blake2b(digest_size=16)
        h.update("|".join(paths).encode())
        h.update(_code_stamp().encode())
        h.update(json.dumps(chains, sort_keys=True, default=_jsonable).encode())
        return os.path.join(os.path.dirname(paths[0]), f"repaired_{h.hexdigest()}.json")

    def _surface(self):
        from . import linework as LW

        surf = self.shared.get("linework_surface")
        if surf is None:
            surf = self.shared["linework_surface"] = LW.Surface(self.mesh, self.atlases)
        return surf

    def _local_texel(self, pts, reach):
        """The largest texel size of the surface near each point, over every texture set (both
        sides of a UV seam), so a size chosen from it is the same on both sides."""
        surf = self._surface()
        tx = self.shared.get("linework_surface_texel")
        if tx is None:
            tx = self.shared["linework_surface_texel"] = np.concatenate([a.TEX for a in self.atlases.values()])
        if not len(pts):
            return np.zeros(0)
        _, j = surf.tree.query(np.asarray(pts, np.float64), k=16, distance_upper_bound=reach, workers=-1)
        ok = j < len(tx)
        loc = np.where(ok, tx[np.where(ok, j, 0)], 0).max(axis=1)
        return np.where(ok.any(1), loc, surf.texel)

    def _width_groups(self, chains, w, min_texels, max_grow=4.0):
        """Line pieces grouped by painted width: at least ``min_texels`` texels of the surface
        under them (a line under ~1.5 texels beads into dots: Suzanne's stretched UVs), at
        most ``max_grow`` times the width at a typical texel. Each segment takes the larger
        need of its two ends; runs of segments with the same width become one polyline."""
        surf = self._surface()
        base = max(w, min_texels * surf.texel)
        groups: dict = {}
        short = 0
        for pl in chains:
            P = np.asarray(pl["points"], np.float64).reshape(-1, 3)
            if pl.get("closed") and len(P) > 2:
                P = np.vstack([P, P[:1]])
            nr = pl.get("normals")
            N = None
            if nr is not None and len(nr) == len(pl["points"]) and all(x is not None for x in nr):
                N = np.asarray(nr, np.float64).reshape(-1, 3)
                if len(N) < len(P):
                    N = np.vstack([N, N[:1]])
            if len(P) < 2:
                groups.setdefault(0, []).append(pl)
                continue
            want = np.maximum(w, min_texels * self._local_texel(P, base * 2))
            need = np.minimum(want, base * max_grow)
            short += int((want > need * 1.05).sum())
            b = np.ceil(np.log(np.maximum(need / w, 1.0)) / np.log(1.1) - 1e-9).astype(int)
            seg = np.maximum(b[:-1], b[1:])
            i0 = 0
            for i in range(1, len(seg) + 1):
                if i == len(seg) or seg[i] != seg[i0]:
                    piece = {"points": P[i0:i + 1].tolist()}
                    if N is not None:
                        piece["normals"] = N[i0:i + 1].tolist()
                    groups.setdefault(int(seg[i0]), []).append(piece)
                    i0 = i
        return [(w * 1.1 ** k, v) for k, v in sorted(groups.items())], short

    def _rivet_groups(self, rivets, r, min_texels, max_grow=4.0):
        """Rivets grouped by painted diameter: at least ``min_texels`` texels of the surface
        where each one sits (the largest texel size near it on any texture set, so both
        sides of a UV seam agree). A dot under ~2.5 texels flickers, drops out at distance
        and breaks at seams; a median texel size missed stretched UVs (Suzanne: 72 dots).
        Rivets grow to at most ``max_grow`` times their size at a typical texel; where the UVs are stretched
        further than that the rivets are listed in ``self.adjusted`` instead (the texture
        cannot hold them there: more resolution or better UVs)."""
        surf = self._surface()
        if not rivets:
            return [], None
        C = np.array([np.mean(np.asarray(pl["points"], np.float64).reshape(-1, 3), 0) for pl in rivets])
        loc = self._local_texel(C, max(2 * r, min_texels * surf.texel) * 2)
        want = np.maximum(2 * r, min_texels * loc)
        base = max(2 * r, min_texels * surf.texel)          # the size at a typical texel
        need = np.minimum(want, base * max_grow)
        short = np.nonzero(want > need * 1.05)[0]
        note = None
        if len(short):
            note = ({
                "count": int(len(short)), "texels_across_min": round(float((need[short] / loc[short]).min()), 2),
                "look_at": np.round(C[short[:8]], 4).tolist(),
                "why": "the UVs are stretched there: rivets stay under the minimum even at "
                       f"{max_grow:g}x their typical size; raise resolution or relax the UVs"})
        # 10 % steps: a handful of groups, sizes within 10 % of what each rivet needs
        step = np.ceil(np.log(np.maximum(need / (2 * r), 1.0)) / np.log(1.1) - 1e-9).astype(int)
        groups = []
        for b in np.unique(step):
            idx = np.nonzero(step == b)[0]
            dg = 2 * r * 1.1 ** int(b)
            sm = F.Samples([rivets[i] for i in idx], F.curve_spacing(dg, self.mesh.diag))
            sm.part = self._sample_parts(sm)
            sm.n_rivets = len(idx)
            groups.append((float(dg), sm))
        return groups, note

    def _samples(self, spec, spacing, split=True, prune=0.0, repair=True):
        chains = self._chains(spec, split, prune, repair)
        key = ("chains", id(chains), spacing)
        smp = self.shared.get(key)
        if smp is None:
            smp = self.shared[key] = F.Samples(chains, spacing)
        return smp

    def _edges(self, a, spacing):
        key = ("edges", a.get("kind", "convex"), float(a.get("min_angle", 40)), json.dumps(a.get("parts")),
               bool(a.get("respect_smoothing", True)), spacing, float(a.get("min_chain", 0)))
        smp = self.shared.get(key)
        if smp is None:
            pl = E.feature_edges(self.mesh, key[2], key[1], a.get("parts"),
                                 respect_smoothing=key[4])
            if key[6] > 0:
                pl = E.drop_short_chains(pl, key[6])
            smp = self.shared[key] = F.Samples(pl, spacing)
        return smp

    def _noise(self, a, at, dom):
        key = ("noise", json.dumps(a, sort_keys=True))
        full = at.cache.get(key)
        args = (float(a.get("scale", 20)), int(a.get("octaves", 4)), int(a.get("seed", 0)),
                a.get("stretch", (1, 1, 1)))
        if full is None and len(dom) > 0.5 * at.N:
            full = at.cache[key] = F.noise_v(at, None, *args)
        if full is not None:
            return full if dom is at.ALL else full[dom]
        return F.noise_v(at, dom, *args)

    # -- evaluation -------------------------------------------------------------
    def eval(self, expr, at: Atlas) -> np.ndarray:
        """Full res x res coverage image of a mask expression."""
        return at.image(self.ev(expr, at, at.ALL))

    def ev(self, expr, at: Atlas, dom) -> np.ndarray:
        """Values of a mask expression for the texel subset ``dom`` (sorted index array)."""
        v = self._ev_expr(expr, at, dom)
        track = getattr(self._tl, "track", None)
        if track is not None and len(dom) and isinstance(expr, dict):
            i = track[0].get(id(expr))
            if i is not None:
                st = track[1][i]
                st[0] = True
                st[1] = st[1] or bool(v.max(initial=0.0) > 0)
                st[2] = st[2] or dom is at.ALL
        return v

    def _ev_expr(self, expr, at: Atlas, dom) -> np.ndarray:
        n = len(dom)
        if expr == "all" or expr is None:
            return np.ones(n, np.float32)
        if not isinstance(expr, dict) or len(expr) != 1:
            raise DocError(f"mask expression must be a one-key object, got {str(expr)[:80]}")
        (op, a), = expr.items()
        if n == 0:
            return np.zeros(0, np.float32)
        host = getattr(at, "host_atlas", None)
        if host is not None and op in _HOST_OPS:
            # hidden copy of stacked UVs: values stored per texel (bakes, earlier layers) and
            # occlusion are the texel's own, so they come from the visible copy's texel
            return self.ev(expr, host, at.host[dom])
        if op in _MEMO_OPS:
            mk = (id(at), at.N, at.material, json.dumps(expr, sort_keys=True, default=_jsonable), self.base_dir,
                  self._stamp(a), _dom_key(at, dom))
            v = _MEMO.get(mk)
            if v is None:
                v = self._leaf(op, a, at, dom)
                _MEMO.put(mk, v)
            return v.copy()
        return self._ev(op, a, at, dom, n)

    def _ev(self, op, a, at, dom, n):
        if op == "all":
            return np.ones(n, np.float32)
        if op == "parts":
            return F.parts_v(at, dom, a)
        if op == "not_parts":
            return 1.0 - F.parts_v(at, dom, a)
        if op == "box":
            lo = a.get("lo", [None] * 3)
            hi = a.get("hi", [None] * 3)
            return F.box_v(at, dom, lo, hi, float(a.get("feather", 0)))
        if op == "halfspace":
            return F.halfspace_v(at, dom, a["origin"], a["normal"], float(a.get("feather", 0)))
        if op == "gradient":
            return F.gradient_v(at, dom, a["start"], a["end"], a.get("ease", "linear"))
        if op == "facing":
            return F.facing_v(at, dom, a["dir"], float(a.get("lo", 0)), float(a.get("hi", 1)))
        if op == "disc":
            return F.disc_v(at, dom, a["center"], float(a["radius"]), a.get("normal"), float(a.get("max_angle", 60)))
        if op == "union":
            return np.maximum.reduce([self.ev(e, at, dom) for e in a])
        if op == "add":
            return np.clip(sum(self.ev(e, at, dom) for e in a), 0, 1).astype(np.float32)
        if op in ("mul", "intersect"):
            return self._product(op, a, at, dom)
        if op == "sub":
            va = self.ev(a[0], at, dom)
            nz = np.nonzero(va > 0)[0]
            if len(nz):
                va[nz] = np.clip(va[nz] - self.ev(a[1], at, dom[nz]), 0, 1)
            return va
        if op == "invert":
            return (1.0 - self.ev(a, at, dom)).astype(np.float32)
        if op == "levels":
            m, lo, hi = a
            return np.clip((self.ev(m, at, dom) - lo) / max(hi - lo, 1e-6), 0, 1).astype(np.float32)
        if op == "scale":
            return np.clip(self.ev(a[0], at, dom) * float(a[1]), 0, 1).astype(np.float32)
        if op == "threshold":
            return (self.ev(a[0], at, dom) >= float(a[1])).astype(np.float32)
        if op == "baked":
            spec = {"map": a} if isinstance(a, str) else a
            v = at.cache.get(("baked", spec["map"]))
            if v is None:
                raise DocError(f"baked map '{spec['map']}' has not been read back from Painter "
                               "(painter_surface_readback with \"mesh:" + str(spec["map"]) + "\")")
            v = v[dom] if v.ndim == 1 else v[dom, int(spec.get("channel", 0))]
            return v.astype(np.float32)
        from . import generators as G

        if op in G.OPS:
            return np.asarray(G.OPS[op](self, a, at, dom), np.float32)
        raise DocError(f"unknown mask operator '{op}'")

    def _stamp(self, a):
        """Modification times of files a term reads, so edited files are never served stale."""
        out = []
        if isinstance(a, dict) and "ref" in a:
            ref = self.shared.get("refs", {}).get(a["ref"])
            if ref is not None:
                out.append(hash(np.asarray(ref["A"]).tobytes()) ^ id(ref["image"]))
        for k in ("chains", "image"):
            p = a.get(k) if isinstance(a, dict) else None
            if isinstance(p, str):
                p = self._path(p)
                # size as well as time: a re-save inside the file system's time resolution
                # (or a copy that keeps the old time) must not serve the previous mask
                out.append((os.path.getmtime(p), os.path.getsize(p)) if os.path.exists(p) else 0)
        return tuple(out)

    def _path(self, p: str) -> str:
        return p if os.path.isabs(p) else os.path.join(self.base_dir, p)

    def _tree_stamp(self, expr):
        """File stamps of every term in a mask expression (chains files, decal images, refs)."""
        out = []
        if isinstance(expr, dict):
            for v in expr.values():
                st = self._stamp(v)
                if st:
                    out.append(st)
                out += self._tree_stamp(v)
        elif isinstance(expr, list):
            for v in expr:
                out += self._tree_stamp(v)
        return out

    def _leaf(self, op, a, at, dom):
        if op == "noise":
            return self._noise(a, at, dom)
        if op == "curves":
            w = float(a.get("width", 1.5))
            gate = float(a.get("gate_cos", 0.0))
            mt, grow = float(a.get("min_texels", 1.5)), float(a.get("max_grow", 4.0))
            chains = self._chains(a["chains"], bool(a.get("split_chords", True)), float(a.get("min_isolated", 8 * w)),
                                  bool(a.get("repair", True)))
            key = ("curve_widths", id(chains), w, mt, grow)
            got = self.shared.get(key)
            if got is None:
                groups, short = self._width_groups(chains, w, mt, grow)
                got = self.shared[key] = ([(wg, F.Samples(pl, F.curve_spacing(wg, self.mesh.diag)))
                                           for wg, pl in groups], short)
            groups, short = got
            if len(groups) > 1 or (groups and groups[0][0] > w):
                length = {wg: len(sm) * sm.spacing for wg, sm in groups}
                self.adjusted.setdefault("lines", {})[f"width {w:g}"] = {
                    "painted_width_max": round(max(wg for wg, _ in groups), 4),
                    "widened_share_of_length": round(sum(v for wg, v in length.items() if wg > w * 1.05)
                                                     / max(sum(length.values()), 1e-12), 3),
                    "why": f"thinner than {mt:g} texels where the UVs are sparse (it would bead into dots)"}
            if short:
                self.adjusted.setdefault("lines", {})["too_thin_for_uvs"] = {
                    "points": short, "why": f"UVs stretched beyond {grow:g}x: raise resolution or relax the UVs"}
            return np.maximum.reduce([F.curves_v(at, dom, sm, wg, gate) for wg, sm in groups]
                                     + [np.zeros(len(F._dom(at, dom)), np.float32)])
        if op == "rivets":
            from . import chains as CH

            r = float(a.get("radius", 0.25))
            src = self._chains(a["chains"], bool(a.get("split_chords", True)), float(a.get("min_isolated", 12.0)),
                               bool(a.get("repair", True)))
            mt = float(a.get("min_texels", 2.5))
            key = ("rivets", id(src), float(a.get("pitch", 4.0)), float(a.get("offset", 1.2)), a.get("sides", "both"),
                   r, mt, float(a.get("max_grow", 4.0)))
            got = self.shared.get(key)
            if got is None:
                got = self.shared[key] = self._rivet_groups(CH.rivets(src, key[2], key[3], key[4]), r, mt,
                                                            float(a.get("max_grow", 4.0)))
            groups, note = got
            if note:
                self.adjusted["rivets_too_small_for_uvs"] = note
            if any(dg > 2 * r + 1e-9 for dg, _ in groups):
                # once per layer (all texture sets share the rivets): the size at a typical
                # texel, and how many rivets grew past it because the UVs are sparse there
                # (the largest texture-set median: the size every rivet had on that set before)
                typical = max(2 * r, mt * max(float(x.tex_med) for x in self.atlases.values()))
                self.adjusted["rivets"] = {
                    "asked_diameter": round(2 * r, 4), "typical_diameter": round(typical, 4),
                    "painted_diameter_max": round(max(dg for dg, _ in groups), 4),
                    "rivets": int(sum(sm.n_rivets for _, sm in groups)),
                    "grown_past_typical": int(sum(sm.n_rivets for dg, sm in groups if dg > typical * 1.1 + 1e-12)),
                    "why": f"at least {mt:g} texels across where each rivet sits"}
            gate = float(a.get("gate_cos", 0.3))
            return np.maximum.reduce([F.curves_v(at, dom, sm, dg, gate) for dg, sm in groups]
                                     + [np.zeros(len(F._dom(at, dom)), np.float32)])
        if op == "band":
            r = float(a["radius"])
            smp = self._samples(a["chains"], F.band_spacing(r, self.mesh.diag), bool(a.get("split_chords", True)))
            return F.band_v(at, dom, smp, r, float(a.get("power", 1.0)))
        if op == "edges":
            r = float(a.get("radius", 2.0))
            return F.band_v(at, dom, self._edges(a, F.band_spacing(r, self.mesh.diag)), r, float(a.get("power", 1.0)))
        if op in ("decal", "text"):
            img, size = self._projected_image(op, a)
            cov, _ = F.decal_v(at, dom, img, a["center"], a["right"], a["up"], size, float(a.get("max_angle", 70)),
                               depth=_depth_arg(a))
            return cov
        if op == "project":
            return self._project(a, at, dom)
        raise DocError(f"unknown mask operator '{op}'")

    def _projected_image(self, op, a):
        """(image, size) of a decal or text term: what the projector paints, and its rectangle."""
        if op == "text":
            img = _text_image(a["text"], a.get("font"))
            h = float(a["height"])
            return img, (h * img.shape[1] / img.shape[0], h)
        from PIL import Image

        with Image.open(self._path(a["image"])) as im:
            img, _rule = F.decal_coverage(im)
        return img, tuple(float(x) for x in a["size"])

    def _projector_reason(self, op, a, narrowed: bool) -> str:
        """Why a decal or text term painted nothing, in plain words."""
        from PIL import Image

        rule = "alpha"
        if op == "decal":
            try:
                with Image.open(self._path(a["image"])) as im:
                    img, rule = F.decal_coverage(im)
            except Exception as exc:  # noqa: BLE001 - reported, the term is empty anyway
                return f"the image could not be read: {exc}"
            if img.max(initial=0) <= 0:
                return ("the image has nothing to paint: " + (
                    "its alpha is 0 everywhere" if rule == "alpha" else
                    "it is black everywhere (images without transparency paint their brightness: white "
                    "paints, black does not)"))
            size = tuple(float(x) for x in a["size"])
        else:
            if not str(a.get("text", "")).strip():
                return "the text is empty"
            img, size = self._projected_image(op, a)
        pj = F.projector(self.mesh, a["center"], a["right"], a["up"], size, float(a.get("max_angle", 70)),
                         depth=_depth_arg(a))
        look = np.round(-pj.fwd, 3).tolist()
        dims = f"{size[0]:.3g} x {size[1]:.3g}"
        if pj.d0 is None:
            return (f"it lands on no surface: nothing inside its {dims} rectangle around {a['center']} faces the "
                    f"projector (it looks along {look}, -(right x up), and paints surfaces within "
                    f"{float(a.get('max_angle', 70)):g} degrees of facing it). Check center, right and up "
                    f"against painter_surface_pick (the surface normal there should be about {np.round(pj.fwd, 3).tolist()})")
        if narrowed:
            return ("it reaches the surface, but the rest of the mask removes it (the other factors of its "
                    "mul/intersect, or the first operand of its sub, leave no texel where it paints)")
        snap = np.round(pj.c0 + pj.d0 * pj.fwd, 3).tolist()
        return (f"it reaches the surface at {snap}, but the part of the image that paints ({rule}) falls "
                f"where no surface faces the projector first (holes, edges, or hidden behind nearer "
                f"surfaces within depth {pj.reach:.3g}), or on a texture set this layer leaves out: "
                f"move or resize it")

    def _term_reason(self, op, a, narrowed: bool) -> str:
        if op in ("decal", "text") and isinstance(a, dict):
            try:
                return self._projector_reason(op, a, narrowed)
            except Exception as exc:  # noqa: BLE001 - a diagnosis must never fail the compile
                return f"could not be diagnosed: {exc}"
        if narrowed:
            return ("the rest of the mask removes it (the other factors of its mul/intersect, or the "
                    "first operand of its sub, leave no texel where it paints)")
        if op in ("parts", "not_parts"):
            names = a if isinstance(a, list) else [a]
            unknown = [n for n in names if n not in self.mesh.parts]
            if unknown:
                return f"no part is named {unknown} (parts: {self.mesh.parts[:40]})"
        return "it paints nothing on any texture set: check its coordinates and part names"

    def _term_warnings(self, name, expr, stats, empty: bool) -> list[str]:
        """One warning for every term of a mask that covered nothing (with the likely cause), so a
        text dropped from a union is never silent. ``stats``: per node (walk order) [evaluated,
        painted, evaluated on every texel]. Only the deepest empty terms are named (a product
        that is empty because one factor is says so once, at the factor); the whole mask is named
        only when the layer painted nothing."""
        nodes = _walk(expr)
        if not nodes or not stats or len(stats) != len(nodes):
            return [f"'{name}' paints nothing on any texture set (coverage 0): check the mask's coordinates "
                    f"and part names"] if empty else []
        bad = [i for i, (ev, hit, _full) in enumerate(stats) if ev and not hit]
        bad_set = set(bad)
        out = []
        for i in bad:
            node, label, _ = nodes[i]
            if any(j in bad_set for j in _descendants(nodes, i)):
                continue
            if i == 0 and not empty:
                continue
            (op, a), = node.items()
            narrowed = not stats[i][2]
            where = "its mask" if i == 0 else label
            out.append(f"'{name}': {where} ({describe_mask(node)}) covers nothing: {self._term_reason(op, a, narrowed)}")
        if empty and not out:
            out.append(f"'{name}' paints nothing on any texture set (coverage 0): check the mask's coordinates "
                       f"and part names")
        return out

    def _project(self, a, at, dom):
        """A registered reference image, seen through its view, on the texels that view sees.
        a: {"ref": id, "mode": "color"|"dark_lines"|"luma"|"alpha", "color", "tol", "width_px"}
        (the session fills shared["refs"][id] = {"cam", "depth", "image", "A"})."""
        from . import register as G

        ref = self.shared.get("refs", {}).get(a["ref"])
        if ref is None:
            raise DocError(f"unknown reference '{a['ref']}': register it first (painter_surface_reference)")
        mode = a.get("mode", "color")
        vkey = ("refvals", a["ref"], mode, str(a.get("color")), float(a.get("tol", 0.12)), float(a.get("width_px", 3)))
        vals = self.shared.get(vkey)
        if vals is None:
            img = ref["image"]
            if mode == "color":
                src = G.colour_key(img, a["color"], float(a.get("tol", 0.12)))
            elif mode == "dark_lines":
                src = G.dark_lines(img, float(a.get("width_px", 3)))
            elif mode == "alpha" and img.ndim == 3 and img.shape[2] == 4:
                src = img[..., 3].astype(np.float32) / 255.0
            else:
                im = img.astype(np.float32) / 255.0
                src = im[..., :3] @ np.array([0.299, 0.587, 0.114], np.float32) if im.ndim == 3 else im
            vals = self.shared[vkey] = G.warp_image(src, ref["A"], ref["depth"].shape)[..., 0]
        return G.project_values(at, dom, ref["cam"], ref["depth"], vals, float(a.get("facing_min", 0.15)))

    def _product(self, op, terms, at, dom):
        n = len(dom)
        pos = np.arange(n)
        cur = dom
        acc = None
        for t in sorted(terms, key=_cost):
            v = self.ev(t, at, cur)
            acc = v.astype(np.float32, copy=True) if acc is None else (acc * v if op == "mul" else np.minimum(acc, v))
            nz = acc > 0
            if not nz.all():
                k = np.nonzero(nz)[0]
                pos, cur, acc = pos[k], cur[k], acc[k]
            if not len(cur):
                break
        out = np.zeros(n, np.float32)
        if acc is None:
            out[:] = 1.0
        elif len(pos):
            out[pos] = acc
        return out

    def compile(self, doc: dict, out_dir: str, pad: int = 8) -> dict:
        os.makedirs(out_dir, exist_ok=True)
        res = []
        pending = []
        # anchors make later layers depend on earlier ones: keep those documents in order
        sequential = '"anchor"' in json.dumps(doc.get("layers", []), default=str)
        for li, layer in enumerate(doc.get("layers", [])):
            t = time.time()
            name = layer.get("name", f"layer {li}")
            entry = {"name": name, "fill": layer.get("fill"), "opacity": layer.get("opacity", 1.0),
                     "blend": layer.get("blend"), "masks": {}, "coverage": {}}
            want = layer.get("texture_sets")
            jobs = [(ts_name, at) for ts_name, at in self.atlases.items()
                    if not want or ts_name in want or getattr(at, "material", None) in want]

            def run(job, li=li, layer=layer, name=name):
                ts_name, at = job
                # the files a mask reads are part of its identity: an edited chains file or
                # decal image must never be served from the cache
                key = json.dumps([ts_name, at.res, pad, layer.get("mask", "all"), layer.get("opacity", 1.0),
                                  at.cache.get("baked_stamp", 0), layer.get("mask_bits", doc.get("mask_bits")),
                                  F.MASK_BITS, self.base_dir, self._tree_stamp(layer.get("mask", "all"))],
                                 sort_keys=True, default=str)
                # anchors feed later layers, and anchor refs depend on earlier ones: never cached
                live = bool(layer.get("anchor")) or '"anchor"' in key or '"ref"' in key or '"baked"' in key
                hit = None if live else self.mask_cache.get(key)
                if hit and os.path.exists(hit[0]):
                    return hit[0], hit[1], True, (hit[2] if len(hit) > 2 else None), (hit[3] if len(hit) > 3 else None)
                disk = None if live else _layer_disk(at, key)
                if disk is not None and os.path.exists(disk + ".json"):
                    meta = _read_json(disk + ".json")
                    if meta is not None and os.path.exists(disk + ".png"):
                        safe = "".join(ch if ch.isalnum() else "_" for ch in f"{li:02d}_{name}_{ts_name}")
                        path = os.path.join(out_dir, safe + ".png")
                        import shutil

                        shutil.copyfile(disk + ".png", path)
                        if os.path.exists(disk + ".npy"):
                            MASKS.put(path, np.load(disk + ".npy"))
                        self.mask_cache[key] = (path, meta["coverage"], meta.get("hidden"), meta.get("terms"))
                        return path, meta["coverage"], True, meta.get("hidden"), meta.get("terms")
                mask = layer.get("mask", "all")
                nodes = _walk(mask)
                stats = [[False, False, False] for _ in nodes]
                self._tl.track = ({id(nd): i for i, (nd, _, _) in reversed(list(enumerate(nodes)))}, stats)
                try:
                    v = self.ev(mask, at, at.ALL)
                    hidden = None
                    sh = at.shadow
                    if sh is not None:
                        # stacked UVs: a texel shows every copy; it takes the larger of their values
                        vs = self.ev(mask, sh, sh.ALL)
                        vh = v[sh.host]
                        hidden = at.hidden_report(vs, vh)
                        v[sh.host] = np.maximum(vh, vs)
                finally:
                    self._tl.track = None
                if layer.get("anchor"):
                    self.anchors[(layer["anchor"], ts_name)] = v.copy()
                v = v * float(layer.get("opacity", 1.0))
                cov = float(v[at.INS].mean()) if at.INS.any() else 0.0
                safe = "".join(ch if ch.isalnum() else "_" for ch in f"{li:02d}_{name}_{ts_name}")
                path = os.path.join(out_dir, safe + ".png")
                if cov > 0 or layer.get("keep_empty"):
                    bits = F.mask_bits(v[at.INS], layer.get("mask_bits", doc.get("mask_bits")))
                    F.to_png(dilate(at.image(v), at, pad), path, bits)
                    compact = np.clip(v * 255 + 0.5, 0, 255).astype(np.uint8)
                    MASKS.put(path, compact)
                    if disk is not None:
                        _save_layer(disk, path, compact, cov, hidden, stats)
                self.mask_cache[key] = (path, cov, hidden, stats)
                return path, cov, False, hidden, stats

            def timed(job, run=run):
                t0 = time.time()
                r = run(job)
                return r + (time.time() - t0,)

            res.append(entry)
            if sequential:
                outs = list(_TS_POOL.map(timed, jobs)) if len(jobs) > 1 else [timed(j) for j in jobs]
                pending.append((entry, layer, jobs, outs))
            else:
                # layers are independent: every (layer, texture set) runs at once, so cheap
                # layers no longer wait behind the curve distances of the expensive ones
                pending.append((entry, layer, jobs, [_LAYER_POOL.submit(timed, j) for j in jobs]))
        for entry, layer, jobs, outs in pending:
            outs = [o.result() if hasattr(o, "result") else o for o in outs]
            terms = None
            for (ts_name, _), (path, cov, cached, hidden, stats, sec) in zip(jobs, outs):
                if cached:
                    entry["cached"] = True
                if stats is not None:
                    # a term counts as painting if it paints on any texture set of the layer
                    terms = [list(x) for x in stats] if terms is None else \
                        [[p or q for p, q in zip(t, u)] for t, u in zip(terms, stats)]
                entry["seconds"] = round(entry.get("seconds", 0.0) + sec, 2)
                if cov <= 0 and not layer.get("keep_empty"):
                    continue
                if hidden:
                    entry.setdefault("stacked_uvs", {})[ts_name] = hidden
                entry["masks"][ts_name] = path
                entry["coverage"][ts_name] = round(cov, 5)
            if jobs:
                empty = not entry["masks"] and not layer.get("keep_empty")
                w = self._term_warnings(entry["name"], layer.get("mask", "all"), terms, empty)
                if w:
                    entry["warnings"] = w
        out = {"layers": res}
        if self.linework:
            out["linework"] = self.linework
        if self.adjusted:
            out["adjusted"] = self.adjusted
        return out


# combinators whose arguments hold sub-expressions: op -> which list items are expressions
_SUBEXPR = {"union": None, "intersect": None, "mul": None, "add": None, "sub": (0, 1),
            "levels": (0,), "scale": (0,), "threshold": (0,)}


def _walk(expr):
    """Every expression node of a mask, pre-order: [(node, label, parent index)]. The root is
    index 0; labels say where a term sits, e.g. "union item 3 > mul item 2"."""
    out = []

    def go(node, label, parent):
        if not isinstance(node, dict) or len(node) != 1:
            return
        me = len(out)
        out.append((node, label, parent))
        (op, a), = node.items()
        kids = []
        if op == "invert":
            kids = [(a, "invert")]
        elif op in _SUBEXPR and isinstance(a, list):
            which = _SUBEXPR[op]
            kids = [(x, f"{op} item {k + 1}") for k, x in enumerate(a) if which is None or k in which]
        for x, lab in kids:
            go(x, f"{label} > {lab}" if label else lab, me)

    go(expr, "", -1)
    return out


def _descendants(nodes, i):
    """Indices of every node below node i (nodes from _walk)."""
    out, frontier = [], {i}
    for j in range(i + 1, len(nodes)):
        if nodes[j][2] in frontier:
            frontier.add(j)
            out.append(j)
    return out


def _short(x, n=40) -> str:
    x = str(x)
    return x if len(x) <= n else x[:n - 1] + "\u2026"


def describe_mask(expr) -> str:
    """A short name for a mask expression: "text 'SAFE'", "decal logo.png", "parts [Rail]",
    "union of text 'A', text 'B'". Used in warnings and as the name of the mask effect."""
    if expr == "all" or expr is None:
        return "all"
    if not isinstance(expr, dict) or len(expr) != 1:
        return "mask"
    (op, a), = expr.items()
    if op == "text" and isinstance(a, dict):
        return f"text '{_short(a.get('text', ''), 32)}'"
    if op == "decal" and isinstance(a, dict):
        return f"decal {_short(os.path.basename(str(a.get('image', ''))), 32)}"
    if op in ("parts", "not_parts"):
        names = a if isinstance(a, list) else [a]
        return f"{op} [{_short(', '.join(map(str, names)), 32)}]"
    if op in ("curves", "band", "rivets") and isinstance(a, dict):
        src = a.get("chains", a.get("trace"))
        what = os.path.basename(src) if isinstance(src, str) else f"{len(src or [])} chains"
        return f"{op} ({_short(what, 28)})"
    if op == "edges" and isinstance(a, dict):
        return f"edges ({a.get('kind', 'convex')})"
    if op in ("disc", "sphere") and isinstance(a, dict):
        return f"{op} at {np.round(np.asarray(a.get('center', [0, 0, 0]), float), 3).tolist()}"
    if op in ("anchor",):
        return f"anchor '{a}'"
    if op == "baked":
        return f"baked {a if isinstance(a, str) else (a or {}).get('map')}"
    if op == "invert":
        return f"invert of {describe_mask(a)}"
    if op in _SUBEXPR and isinstance(a, list):
        kids = [x for x in a if isinstance(x, (dict, str))]
        if op in ("levels", "scale", "threshold") and kids:
            return f"{op} of {describe_mask(kids[0])}"
        names = [describe_mask(x) for x in kids]
        joined = ", ".join(names)
        return f"{op} of {_short(joined, 60)}"
    return op


def effect_name(expr) -> str:
    """Name of the mask effect that holds a compiled mask in Painter: what it shows, then
    " (bitmap)" (the plugin recognises the layers it made by that suffix)."""
    return f"{describe_mask(expr)} (bitmap)"


def build_effect_name(expr) -> str:
    """Name of the bitmap effect painter_surface_build installs for the part of a mask that has
    no native effect: what it shows, then " (build bitmap)". The different suffix keeps build
    layers apart from painter_surface_paint's: the plugin never relinks to or overwrites them."""
    return f"{describe_mask(expr)} (build bitmap)"


def _depth_arg(a) -> float | None:
    d = a.get("depth") if isinstance(a, dict) else None
    return None if d is None else float(d)


def _jsonable(o):
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    return str(o)


def dilate(m: np.ndarray, at: Atlas, pad: int) -> np.ndarray:
    """Copy island-edge values outward so texture filtering and mips never pull in black."""
    if pad <= 0:
        return m
    dil = getattr(at, "_dil", None)
    if dil is not None:
        # empty texels beyond the atlas' own padded ring take their nearest inside texel
        key = ("_dil2", pad)
        cache = at.__dict__.setdefault("_cache", {})
        if key not in cache:
            dst, src, d = dil
            sel = (d > at.pad) & (d <= at.pad + pad)
            cache[key] = (dst[sel], src[sel])
        dst, src = cache[key]
        out = m.copy()
        out.reshape(-1)[dst] = m.reshape(-1)[src]
        return out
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


_COLOUR_CHANNELS = {"basecolor", "base_color", "color", "emissive", "specular"}


def srgb_to_linear(x):
    x = np.asarray(x, np.float32)
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4).astype(np.float32)


def linear_to_srgb(x):
    x = np.clip(np.asarray(x, np.float32), 0, None)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055).astype(np.float32)


def flatten(result: dict, atlases: dict[str, Atlas], channel: str = "basecolor",
            alpha: bool = False) -> dict[str, np.ndarray]:
    """Alpha-over the compiled layers into one preview texture per texture set (RGB float).
    ``alpha=True`` adds a 4th channel: how much of each texel the layers cover.

    Colour channels are blended in linear light and returned as sRGB, as Painter does:
    measured on a read-back of the jet, Painter's base colour at anti-aliased panel-line
    edges matches a linear-light blend with the mask used as is (3.5-3.9 levels mean error,
    the residue of estimating the colours either side) and not an sRGB-space blend (11.6-11.8)
    or a mask decoded as sRGB (17-18). Data channels (roughness, metallic...) blend as is."""
    colour = channel in _COLOUR_CHANNELS

    def one(item):
        ts_name, at = item
        img = np.zeros((at.N, 3), np.float32)
        cov = np.zeros(at.N, np.float32)
        for L in result["layers"]:
            fill = (L.get("fill") or {}).get(channel)
            if fill is None or ts_name not in L["masks"]:
                continue
            if isinstance(fill, str):
                h = fill.lstrip("#")
                col = np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], np.float32) / 255
            else:
                col = np.array([float(fill)] * 3, np.float32)
            if colour:
                col = srgb_to_linear(col)
            p = L["masks"][ts_name]
            mv = MASKS.get(p)
            if mv is None:
                mv = np.clip(F.read_mask(p).reshape(-1)[at.vflat] * 255 + 0.5, 0, 255).astype(np.uint8)
            nz = np.nonzero(mv)[0]
            if not len(nz):
                continue
            m = mv[nz].astype(np.float32)[:, None] * (1 / 255)
            img[nz] = img[nz] * (1 - m) + col * m
            cov[nz] = cov[nz] * (1 - m[:, 0]) + m[:, 0]
        if colour:
            img = linear_to_srgb(img)
        if alpha:
            img = np.concatenate([img, cov[:, None]], 1)
        out = np.zeros((at.res * at.res, img.shape[1]), np.float32)
        out[at.vflat] = img
        return ts_name, out.reshape(at.res, at.res, img.shape[1])

    return dict(_TS_POOL.map(one, atlases.items()))
