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

    def pick(self, view_id, points):
        self.need()
        cam, gb = self.views[view_id]
        return R.pick_many(self.mesh, cam, gb, points, annotated=True)

    def trace(self, view_id, points, closed=False, step_px=1.0):
        """Polyline drawn on a view image -> 3D surface polyline (points + normals).
        Splits where the line leaves the model or jumps in depth (crosses onto another part
        far behind)."""
        cam, gb = self.views[view_id]
        P = np.asarray(points, float)
        if closed:
            P = np.vstack([P, P[:1]])
        dense = [P[0]]
        for a, b in zip(P[:-1], P[1:]):
            n = max(1, int(np.ceil(np.linalg.norm(b - a) / step_px)))
            dense += [a + (b - a) * (k / n) for k in range(1, n + 1)]
        hits = R.pick_many(self.mesh, cam, gb, dense, annotated=True)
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
                    chains += self.trace(s["view_id"], s["points"], bool(s.get("closed")))
                v["chains"] = chains
                out[k] = v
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
    return {"group": doc.get("group", "Claude stack"), "layers": plans, "seconds": round(time.time() - t, 2)}
