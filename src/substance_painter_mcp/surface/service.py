"""Stateful glue for the MCP tools: cached mesh + atlases, remembered views, compiled docs.

Runs in the MCP server process (needs numpy/scipy/pillow). Painter is only asked
to export its mesh once and to install finished masks.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import time

import numpy as np

from . import compose as C
from . import render as R
from .atlas import Atlas, build_all
from .mesh import load_obj


class Session:
    def __init__(self):
        self.obj = None
        self.obj_mtime = None
        self.mesh = None
        self.atlases: dict[str, Atlas] = {}
        self.views: dict[str, tuple] = {}     # id -> (cam, gbuffer)
        self.preview: dict | None = None      # flattened basecolor for "painted" views
        self.layer_uids: dict[str, dict] = {}  # layer name -> {texture set: uid}
        self.n = 0
        self.mask_cache: dict = {}
        self.shared_cache: dict = {}

    # -- geometry ---------------------------------------------------------------
    def load(self, obj: str, resolutions: dict[str, int] | None = None, pad: int = 6) -> dict:
        mt = os.path.getmtime(obj)
        t = time.time()
        if self.mesh is None or obj != self.obj or mt != self.obj_mtime:
            self.mesh = load_obj(obj)
            self.obj, self.obj_mtime = obj, mt
            self.atlases = {}
            self.views = {}
            self.mask_cache = {}
            self.shared_cache = {}
        key = f"{os.path.abspath(obj)}|{mt}|{os.path.getsize(obj)}"
        self.atlases = build_all(self.mesh, {m: int((resolutions or {}).get(m, 2048)) for m in self.mesh.materials},
                                 pad, cache_dir=os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface",
                                                             "atlas_cache"),
                                 mesh_key=key, existing=self.atlases)
        lo, hi = self.mesh.V.min(0), self.mesh.V.max(0)
        out = {"obj": obj, "seconds": round(time.time() - t, 2), "parts": self.mesh.parts,
               "texture_sets": {k: a.res for k, a in self.atlases.items()},
               "bbox": [lo.round(2).tolist(), hi.round(2).tolist()]}
        over = {k: a.overlap_report() for k, a in self.atlases.items() if a.overlap_fraction > 0.002}
        if over:
            out["uv_overlaps"] = over
            out["uv_overlap_note"] = ("these texture sets have stacked/overlapping UV islands: paint on one copy "
                                      "appears on all of them (fine for symmetric paint, wrong for text/decals)")
        return out

    def need(self):
        if self.mesh is None:
            raise RuntimeError("surface session not loaded: call painter_surface_load first")

    # -- eyes -------------------------------------------------------------------
    def view(self, name="top", mode="parts", fit=None, hide_parts=(), only_parts=None, px=1100,
             labels=True, grid=True, view_id=None):
        self.need()
        cam = R.Camera.preset(self.mesh, name, px=px, fit=fit)
        gb = R.rasterize(self.mesh, cam, hide_parts=tuple(hide_parts or ()), only_parts=only_parts)
        if mode == "painted":
            if not self.preview:
                raise RuntimeError("nothing painted yet in this session")
            img = R.shade(self.mesh, gb, self.preview, mode="texture")
        else:
            img = R.shade(self.mesh, gb, None, mode=mode)
        img = R.annotate(img, self.mesh, cam, gb, grid=grid, labels=labels)
        self.n += 1
        vid = view_id or f"s{self.n}"
        self.views[vid] = (cam, gb)
        path = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface", f"view_{vid}.jpg")
        R.save(img, path)
        return {"view_id": vid, "image": path, "camera": cam.describe(),
                "how_to_point": "give pixel coordinates [x, y] measured on this image (top-left origin)"}

    def pick(self, view_id, points, ref_id=None):
        """3D surface info under points of a view image, or of a registered reference image
        (``ref_id``: points measured on the reference picture itself)."""
        self.need()
        if ref_id:
            cam, gb, pts = self._ref_points(ref_id, points)
            return R.pick_many(self.mesh, cam, gb, pts, annotated=False)
        cam, gb = self.views[view_id]
        return R.pick_many(self.mesh, cam, gb, points, annotated=True)

    # -- references ---------------------------------------------------------------
    def reference(self, image, view="top", mode="similarity", fit=None, hide_parts=(), px=1100,
                  ref_id=None, orientations=None):
        """Register a reference picture (blueprint, photo, render) to a view of the model by
        silhouette. Returns the fit quality and an overlay image to check it. Afterwards,
        points measured on the reference can be picked/traced (``ref_id``), and masks can
        take values straight from the reference ({"reference": {...}})."""
        from PIL import Image

        from . import register as G

        self.need()
        im = np.asarray(Image.open(image))
        if im.ndim == 3 and im.shape[2] == 4 and (im[..., 3] > 250).all():
            im = im[..., :3]
        cam = R.Camera.preset(self.mesh, view, px=px, fit=fit)
        gb = R.rasterize(self.mesh, cam, hide_parts=tuple(hide_parts or ()))
        reg = G.register(G.silhouette(im), gb.mask, mode=mode, orientations=orientations)
        self.n += 1
        rid = ref_id or f"r{self.n}"
        self.views[rid] = (cam, gb)
        self.shared_cache.setdefault("refs", {})[rid] = {"cam": cam, "depth": np.where(gb.mask, gb.depth, np.nan),
                                                         "image": im, "A": reg["A"]}
        for k in [k for k in self.shared_cache if isinstance(k, tuple) and k[:2] == ("refvals", rid)]:
            del self.shared_cache[k]
        # overlay: model (clay) and the registered reference half and half, with the grid
        base = R.shade(self.mesh, gb, None, mode="clay")
        base = np.asarray(base, np.float32)
        base = base / 255.0 if base.max() > 1.5 else base
        w = G.warp_image(im[..., :3] if im.ndim == 3 else im, reg["A"], gb.mask.shape)
        if w.shape[2] == 1:
            w = np.repeat(w, 3, 2)
        ok = ~np.isnan(w[..., 0])
        over = base.copy()
        over[ok] = 0.45 * base[ok] + 0.55 * w[ok]
        over = (np.clip(over, 0, 1) * 255 + 0.5).astype(np.uint8)
        img = R.annotate(over, self.mesh, cam, gb, grid=True, labels=False)
        path = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface", f"reference_{rid}.jpg")
        R.save(img, path)
        q = {k: v for k, v in reg.items() if k != "A"}
        q["ref_px_to_view_px"] = np.round(reg["A"][:2], 5).tolist()
        verdict = ("good" if reg["iou"] > 0.9 else "usable, check the overlay" if reg["iou"] > 0.8
                   else "poor: crop the reference to one view, or pass orientations")
        return {"ref_id": rid, "view": view, "fit": q, "verdict": verdict, "overlay": path,
                "how_to_use": ("measure points on the ORIGINAL reference image: pick(ref_id=..), "
                               "trace {'ref_id':..,'points':..}; or paint from it with mask "
                               "{'reference': {'ref_id':.., 'mode': 'color'|'dark_lines'|'luma', 'color': '#rrggbb'}}")}

    def reference_lines(self, ref_id, threshold=0.4, width_px=2.5, min_len_px=12, out=None):
        """Panel lines / outlines of a registered reference as clean 3D chains: dark-line
        strength -> centrelines (thinning, junctions closed, simplified) -> lifted onto the
        surface through the view. Paint them with {"curves": {"chains": <path>, "width": w}}
        at any constant world width, or edit the JSON first."""
        import json as _json

        from PIL import Image, ImageDraw

        from . import register as G

        ref = self.shared_cache.get("refs", {}).get(ref_id)
        if ref is None:
            raise KeyError(f"unknown ref_id {ref_id!r}")
        cam, gb = self.views[ref_id]
        strength = G.warp_image(G.dark_lines(ref["image"], width_px), ref["A"], gb.mask.shape)[..., 0]
        paths = G.line_centrelines(strength, gb.mask, threshold, min_len_px)
        chains = []
        for p in paths:
            for c in self.trace(None, p.tolist(), ref_id=ref_id, raw=True, step_px=1.0):
                P = np.asarray(c["points"])
                # keep the trace light: resample to ~2 px steps (curves densify again anyway)
                step = 2
                idx = np.unique(np.r_[np.arange(0, len(P), step), len(P) - 1])
                chains.append({"points": P[idx].round(4).tolist(),
                               "normals": np.asarray(c["normals"])[idx].round(4).tolist(), "closed": False})
        path = out or os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface", f"lines_{ref_id}.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            _json.dump(chains, fh)
        # preview: centrelines over the reference overlay
        prev = Image.open(os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface",
                                       f"reference_{ref_id}.jpg")).convert("RGB")
        d = ImageDraw.Draw(prev)
        for p in paths:
            d.line([(x + R.ANN_LEFT, y + R.ANN_TOP) for x, y in p], fill=(230, 30, 30), width=2)
        ppath = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface", f"lines_{ref_id}.jpg")
        prev.save(ppath, quality=90)
        length = sum(float(np.linalg.norm(np.diff(np.asarray(c["points"]), axis=0), axis=1).sum()) for c in chains)
        return {"chains": path, "count": len(chains), "total_length_world": round(length, 1),
                "preview": ppath, "use": {"curves": {"chains": path, "width": 1.5}}}

    def _ref_points(self, ref_id, points):
        from . import register as G

        ref = self.shared_cache.get("refs", {}).get(ref_id)
        if ref is None:
            raise KeyError(f"unknown ref_id {ref_id!r}")
        cam, gb = self.views[ref_id]
        return cam, gb, G.apply(ref["A"], points).tolist()

    def trace(self, view_id, points, closed=False, step_px=1.0, ref_id=None, raw=False):
        """Polyline drawn on a view image -> 3D surface polyline (points + normals).
        Splits where the line leaves the model or jumps in depth (crosses onto another part
        far behind)."""
        annotated = not raw
        if ref_id and raw:
            cam, gb = self.views[ref_id]
        elif ref_id:
            cam, gb, points = self._ref_points(ref_id, points)
            annotated = False
        else:
            cam, gb = self.views[view_id]
        P = np.asarray(points, float)
        if closed:
            P = np.vstack([P, P[:1]])
        dense = [P[0]]
        for a, b in zip(P[:-1], P[1:]):
            n = max(1, int(np.ceil(np.linalg.norm(b - a) / step_px)))
            dense += [a + (b - a) * (k / n) for k in range(1, n + 1)]
        hits = R.pick_many(self.mesh, cam, gb, dense, annotated=annotated)
        px_world = 1.0 / cam.scale
        runs, cur, last = [], [], None
        for h in hits:
            if h is None or (last is not None and abs(h["depth"] - last["depth"]) > 6 * px_world + 7e-4 * self.mesh.diag):
                if len(cur) > 1:
                    runs.append(cur)
                cur = [] if h is None else [h]
            else:
                cur.append(h)
            last = h
        if len(cur) > 1:
            runs.append(cur)
        return [{"points": [h["pos"] for h in r], "normals": [h["normal"] for h in r], "closed": False}
                for r in runs]

    # -- painting ---------------------------------------------------------------
    def _resolve(self, expr):
        """Replace {"trace": {...}} (lines drawn on a view) with 3D curve data."""
        if isinstance(expr, list):
            return [self._resolve(e) for e in expr]
        if not isinstance(expr, dict):
            return expr
        out = {}
        for k, v in expr.items():
            if k in ("curves", "band") and isinstance(v, dict) and "trace" in v:
                v = dict(v)
                tr = v.pop("trace")
                chains = []
                for s in (tr if isinstance(tr, list) else [tr]):
                    chains += self.trace(s.get("view_id"), s["points"], bool(s.get("closed")),
                                         ref_id=s.get("ref_id"))
                v["chains"] = chains
                out[k] = v
            elif k == "reference" and isinstance(v, dict):
                v = dict(v)
                out["project"] = {"ref": v.pop("ref_id", v.pop("ref", None)), **v}
            else:
                out[k] = self._resolve(v)
        return out

    def compile(self, doc: dict, out_dir: str | None = None, base_dir: str = "."):
        self.need()
        doc = copy.deepcopy(doc)
        for L in doc.get("layers", []):
            L["mask"] = self._resolve(L.get("mask", "all"))
        out_dir = out_dir or os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface",
                                          f"doc_{int(time.time() * 1000)}")
        comp = C.Compiler(self.mesh, self.atlases, base_dir=base_dir, mask_cache=self.mask_cache,
                          shared_cache=self.shared_cache)
        t = time.time()
        res = comp.compile(doc, out_dir)
        res["seconds"] = round(time.time() - t, 2)
        if doc.get("preview", True):
            self.preview = C.flatten(res, self.atlases)
        for L in res["layers"]:
            L["layer_uids"] = self.layer_uids.get(L["name"], {})
        return res

    def remember(self, applied: dict):
        for L in applied.get("layers", []):
            self.layer_uids.setdefault(L["name"], {}).update(L.get("texture_sets", {}))


SESSION = Session()


def check(session: Session, result: dict, layers=None, symmetric: bool = True) -> dict:
    from . import verify as V

    out = {}
    for L in result["layers"]:
        if layers and L["name"] not in layers:
            continue
        if not L["masks"] or all(c >= 0.999 for c in L["coverage"].values()):
            continue
        r = {"parts_touched (area share)": V.parts_touched(session.atlases, L["masks"], session.mesh),
             "seams": V.seams(session.mesh, L["masks"], atlases=session.atlases)}
        if symmetric:
            r["symmetry_x"] = V.symmetry(session.atlases, L["masks"])
        out[L["name"]] = r
    lw = result.get("linework")
    if lw:
        # the defects a person sees first: seams that stop in mid-air, doubled seams, crumbs
        out["linework"] = {k: {"ok": v["audit"]["ok"], "free_ends": v["audit"]["free_ends"],
                               "double_runs": v["audit"]["double_runs"], "orphans": v["audit"]["orphans"],
                               "before_repair": v["before"], "extended_ends": v["extended_ends"],
                               "merged_view_groups": v["merged_view_groups"],
                               "look_at (free ends, world xyz)": v["audit"]["free_end_points"][:12],
                               "look_at (doubles, world xyz)": v["audit"]["double_points"][:8]}
                           for k, v in lw.items()}
    return out


def compile_native(session: Session, doc: dict, scene: dict, out_dir: str | None = None) -> dict:
    """Plan a native, editable stack; bitmap only the residual terms Painter cannot express."""
    from . import native as N

    session.need()
    frame = N.SceneFrame(scene["center"], scene["radius"])
    meshes = scene["meshes"]
    out_dir = out_dir or os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface",
                                      f"native_{int(time.time() * 1000)}")
    comp = C.Compiler(session.mesh, session.atlases, mask_cache=session.mask_cache,
                      shared_cache=session.shared_cache)
    t = time.time()
    plans = []
    for L in doc.get("layers", []):
        L = dict(L)
        L["mask"] = session._resolve(L.get("mask", "all"))
        plan, residual = N.plan_layer(L, frame, meshes)
        if residual is not None:
            sub = {"name": L["name"], "mask": residual}
            if plan.get("texture_sets"):
                sub["texture_sets"] = plan["texture_sets"]
            r = comp.compile({"layers": [sub]}, out_dir)["layers"][0]
            for e in plan["effects"]:
                if e["kind"] == "bitmap":
                    e["png"] = r["masks"]
                    e["coverage"] = r["coverage"]
        plans.append(plan)
    out = {"group": doc.get("group", "Claude stack"), "layers": plans, "seconds": round(time.time() - t, 2)}
    if comp.linework:
        out["self_check"] = check(session, {"layers": [], "linework": comp.linework})
    return out
