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

from . import anomaly as A
from . import compose as C
from . import fields as F
from . import render as R
from .atlas import Atlas, build_all
from .mesh import load_obj



_SCALAR_MAPS = ("ambient_occlusion", "curvature", "thickness", "height", "opacity")


def _baked_digest(at) -> str:
    import hashlib

    h = hashlib.blake2b(digest_size=12)
    for k in sorted(k for k in at.cache if isinstance(k, tuple) and k[0] == "baked"):
        h.update(repr(k).encode())
        h.update(np.ascontiguousarray(at.cache[k]).tobytes())
    return h.hexdigest()


def dequantize(img: np.ndarray, inside: np.ndarray, lsb: float, sigma: float = 3.0) -> np.ndarray:
    """Undo the terraces of an 8-bit read-back without losing detail: a blur inside the UV
    islands (gutters do not leak in), clipped to half a code step of the stored value, so the
    result still rounds to exactly what Painter exported."""
    from scipy.ndimage import gaussian_filter

    img = np.asarray(img, np.float32)
    if inside.shape != img.shape:                      # exported at another size than the atlas
        iy = np.arange(img.shape[0]) * inside.shape[0] // img.shape[0]
        ix = np.arange(img.shape[1]) * inside.shape[1] // img.shape[1]
        inside = inside[iy][:, ix]
    m = inside.astype(np.float32)
    num, den = gaussian_filter(img * m, sigma), gaussian_filter(m, sigma)
    smooth = np.where(den > 1e-3, num / np.maximum(den, 1e-3), img)
    return np.where(inside, np.clip(smooth, img - 0.49 * lsb, img + 0.49 * lsb), img).astype(np.float32)

class Session:
    def __init__(self):
        self.obj = None
        self.obj_mtime = None
        self.mesh = None
        self.atlases: dict[str, Atlas] = {}
        self.views: dict[str, tuple] = {}     # id -> (cam, gbuffer)
        self.preview: dict | None = None      # flattened basecolor (+ coverage) for "painted" views
        self.baked_health: dict[str, dict] = {}
        self.painter: dict[str, dict] = {}    # map spec -> {texture set: image read back from Painter}
        self.layer_uids: dict[str, dict] = {}  # layer name -> {texture set: uid}
        self.painted: set[tuple[str, str]] = set()  # (layer name, texture set) installed in Painter
        self.n = 0
        self.mask_cache: dict = {}
        self.shared_cache: dict = {}

    # -- geometry ---------------------------------------------------------------
    def load(self, obj: str, resolutions: dict[str, int] | None = None, pad: int = 6,
             material_map: dict[str, str] | None = None,
             unmapped_materials: dict[str, str] | None = None,
             baked_mesh_maps: dict[str, list[str]] | None = None) -> dict:
        """Build the atlases. ``resolutions`` is keyed by Painter texture-set name;
        ``material_map`` renames the OBJ's materials to those names first (the OBJ keeps the
        material a mesh was imported with, e.g. "DefaultMaterial", whatever the set is called
        now), so every later name the engine uses is one Painter knows."""
        mt = os.path.getmtime(obj)
        t = time.time()
        # texture set -> baked mesh maps Painter has (None: the plugin did not say)
        self.baked_mesh_maps = baked_mesh_maps
        if self.mesh is None or obj != self.obj or mt != self.obj_mtime:
            self.mesh = load_obj(obj)
            self.obj, self.obj_mtime = obj, mt
            self._reset_caches()
        if self.mesh.rename_materials(material_map or {}):
            self._reset_caches()           # atlases, views and masks carry the old names
        known = {str(k): int(v) for k, v in (resolutions or {}).items()}
        key = f"{os.path.abspath(obj)}|{mt}|{os.path.getsize(obj)}"
        self.atlases = build_all(self.mesh, {m: known.get(m, 2048) for m in self.mesh.materials},
                                 pad, cache_dir=os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface",
                                                             "atlas_cache"),
                                 mesh_key=key, existing=self.atlases)
        lo, hi = self.mesh.V.min(0), self.mesh.V.max(0)
        # texture_sets: the resolution Painter's set has; atlas_resolution only where the engine
        # had to guess (a material no Painter texture set could be matched to)
        sets = {k: known.get(a.material, a.res) for k, a in self.atlases.items()}
        out = {"obj": obj, "seconds": round(time.time() - t, 2), "parts": self.mesh.parts,
               "texture_sets": sets, "bbox": [lo.round(2).tolist(), hi.round(2).tolist()]}
        guessed = {k: a.res for k, a in self.atlases.items() if a.material not in known or sets[k] != a.res}
        if guessed:
            out["atlas_resolution"] = guessed
        renamed = {m: n for m, n in (material_map or {}).items() if m != n}
        if renamed:
            out["material_map"] = renamed
            out["material_map_note"] = ("the exported mesh names these materials differently from the "
                                        "texture sets holding their meshes; the engine uses the texture-set names")
        stray = {m: why for m, why in (unmapped_materials or {}).items() if m in self.mesh.materials}
        if known:
            for m in self.mesh.materials:
                if m not in known and m not in stray:
                    stray[m] = f"no Painter texture set is called {m!r} (texture sets: {sorted(known)})"
        if stray:
            out["unmatched_materials"] = stray
            out["warning"] = ("some mesh materials match no Painter texture set: painting on them cannot be "
                              "installed and read-back cannot load them; atlases for them assume 2048")
        missing = sorted(set(known) - set(self.mesh.materials))
        if missing:
            out["texture_sets_without_mesh"] = missing
        over = {k: a.overlap_report() for k, a in self.atlases.items() if a.overlap_fraction > 0.002}
        if over:
            out["uv_overlaps"] = over
            out["uv_overlap_note"] = ("these texture sets have stacked/overlapping UV islands: paint on one copy "
                                      "appears on all of them (fine for symmetric paint, wrong for text/decals)")
        return out

    def _reset_caches(self):
        self.atlases = {}
        self.views = {}
        self.mask_cache = {}
        self.shared_cache = {}
        self.painter = {}
        self.preview = None

    def need(self):
        if self.mesh is None:
            raise RuntimeError("surface session not loaded: call painter_surface_load first")

    # -- eyes -------------------------------------------------------------------
    def view(self, name="top", mode="parts", fit=None, hide_parts=(), only_parts=None, px=1100,
             labels=True, grid=True, view_id=None, channel="basecolor"):
        self.need()
        cam = R.Camera.preset(self.mesh, name, px=px, fit=fit)
        gb = R.rasterize(self.mesh, cam, hide_parts=tuple(hide_parts or ()), only_parts=only_parts)
        if mode == "painted":
            if not self.preview:
                raise RuntimeError("nothing painted yet in this session")
            img = R.shade(self.mesh, gb, self.preview, mode="texture")
        elif mode in ("painter", "difference"):
            img = R.shade(self.mesh, gb, self._painter_textures(mode, channel), mode="texture",
                          flat=channel != "basecolor" or mode == "difference")
        else:
            img = R.shade(self.mesh, gb, None, mode=mode)
        img = R.annotate(img, self.mesh, cam, gb, grid=grid, labels=labels)
        self.n += 1
        vid = view_id or f"s{self.n}"
        self.views[vid] = (cam, gb)
        path = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface", f"view_{vid}.jpg")
        R.save(img, path)
        out = {"view_id": vid, "image": path, "camera": cam.describe(),
               "how_to_point": "give pixel coordinates [x, y] measured on this image (top-left origin)"}
        hint = self._baked_detail_hint() if mode in ("clay", "parts") else None
        if hint:
            out["baked_detail"] = hint
        return out

    #: baked maps that carry detail the low-poly mesh does not have
    _DETAIL_MAPS = ("curvature", "normal_base", "ambient_occlusion", "height")

    def _baked_detail_hint(self) -> str | None:
        """clay / parts views render the low-poly mesh only: detail that exists only in the
        baked maps (pockets, holes, parting lines) is invisible, so text placed from them can
        cross a pocket. Point at the view that shows it, when the project has such a bake."""
        lead = ("this view shows the low-poly mesh only: pockets, holes and parting lines that exist only "
                "in the baked maps are invisible here. ")
        if "mesh:curvature" in self.painter:
            return lead + ('Check placements on painter_surface_view(mode="painter", '
                           'channel="mesh:curvature") before painting text or decals.')
        baked = getattr(self, "baked_mesh_maps", None) or {}
        sets = sorted(ts for ts, maps in baked.items() if set(maps or ()) & set(self._DETAIL_MAPS))
        if not sets:
            return None
        if any("curvature" in (baked.get(ts) or ()) for ts in sets):
            how = ('painter_surface_readback(maps_json=["mesh:curvature"]), then painter_surface_view('
                   'mode="painter", channel="mesh:curvature")')
        else:
            how = ("bake curvature (painter_bake), then painter_surface_readback(maps_json=[\"mesh:curvature\"]) "
                   "and painter_surface_view(mode=\"painter\", channel=\"mesh:curvature\")")
        return lead + f"{', '.join(sets)} {'has' if len(sets) == 1 else 'have'} baked maps; to see that detail: {how}."

    # -- what Painter really shows ---------------------------------------------
    def readback(self, maps: list[dict], gone: dict[str, list[str]] | None = None) -> dict:
        """Take in maps exported from Painter (bridge op export.maps): they become viewable
        (view mode "painter"), comparable with the engine's preview (``compare``), and baked
        mesh maps feed the engine: {"baked": "curvature"} masks, and Painter's own ambient
        occlusion / curvature replace the engine's approximations in dirt, cavity, ao, curvature.
        ``gone``: {layer name: [texture sets]} of painted layers no longer in Painter, left out
        of ``compare``."""
        from PIL import Image

        self.need()
        got, baked = {}, False
        unmatched: dict[str, str] = {}
        for e in maps:
            spec = e["map"]
            for tile, path in (e.get("files") or {}).items():
                ts = e["texture_set"]
                key = ts if ts in self.atlases else f"{ts}.{tile or 1001}"
                at = self.atlases.get(key)
                if at is None:
                    unmatched[ts] = (f"the surface engine has no texture set {ts!r} (it has "
                                     f"{sorted(self.atlases)}): call painter_surface_load(refresh=true)")
                    continue
                if not path or not os.path.exists(path):
                    unmatched.setdefault(f"{ts}:{spec}", f"exported file missing: {path}")
                    continue
                raw = np.asarray(Image.open(path))
                img = R._to_float_tex(raw)
                self.painter.setdefault(spec, {})[key] = img
                got.setdefault(spec, []).append(key)
                if spec.startswith("mesh:"):
                    name = spec[5:]
                    src = img
                    if name in _SCALAR_MAPS and raw.dtype == np.uint8:
                        # 8-bit steps become visible bands once cavity/dirt stretch the map
                        src = dequantize(img[..., 0] if img.ndim == 3 else img, at.inside_img, 1 / 255)
                    v = self._texels(at, src)
                    if name in _SCALAR_MAPS and v.ndim == 2:
                        v = v[:, 0]
                    if name == "ambient_occlusion":
                        self.baked_health.setdefault("ambient_occlusion", {})[key] = self._seam_health(key, img)
                    if name == "world_space_normals" and v.ndim == 2:
                        self.baked_health.setdefault("world_space_normals", {})[key] = self._normal_check(at, v)
                    if name == "position" and v.ndim == 2:
                        got.setdefault("_position_check", {})[key] = self._position_check(at, v)
                    if name == "ambient_occlusion" and not self.baked_health["ambient_occlusion"][key]["agrees"]:
                        at.cache.pop(("baked", name), None)   # do not feed a broken bake to the engine
                        at.cache["baked_stamp"] = _baked_digest(at)
                        continue
                    at.cache[("baked", name)] = np.ascontiguousarray(v, np.float32)
                    # what the bakes hold, not how many were read: masks are disk-cached across
                    # sessions, so a counter served masks of an older bake (or an older read-back)
                    at.cache["baked_stamp"] = _baked_digest(at)
                    baked = True
        check = got.pop("_position_check", None)
        if not got:
            # never report an empty read-back as a clean one
            exported = sorted({e.get("texture_set") for e in maps if e.get("files")})
            why = unmatched or {"export": "Painter exported no files for the requested maps"}
            raise RuntimeError("read-back loaded no maps: " + json.dumps(
                {"exported_texture_sets": exported, "engine_texture_sets": sorted(self.atlases),
                 "reasons": why}))
        out = {"maps": got}
        if unmatched:
            out["not_loaded"] = unmatched
        if self.baked_health.get("world_space_normals"):
            out["baked_normals_vs_smooth"] = self.baked_health["world_space_normals"]
        if self.baked_health.get("ambient_occlusion"):
            out["baked_occlusion_seams"] = self.baked_health["ambient_occlusion"]
        if check:
            out["atlas_vs_painter_position"] = check
        if baked:
            out["engine"] = ("baked maps loaded: usable as {\"baked\": \"<name>\"} masks; ambient occlusion and "
                             "curvature from Painter now drive the offline dirt / cavity / ao / curvature previews")
        # what the real textures show that a clean result would not: seam breaks, pinholes
        an = {}
        for spec in got:
            if spec.startswith(("mesh:", "_")) or spec not in self.painter:
                continue
            r = A.inspect(self.mesh, self.atlases, self.painter[spec], kind="texture")
            if r["issues"]:
                an[spec] = {k: {"count": v["count"], "look_at": v["where"][:4]} for k, v in r["issues"].items()}
        out["anomalies"] = an or "none"
        if self.preview and "basecolor" in self.painter:
            out["compare"] = self.compare(gone=gone)
        return out

    def _seam_health(self, key, img) -> dict:
        """Share of smooth UV-seam edges where a baked map jumps. Painter's generators that
        read the map (dirt, ambient occlusion, cavity) carry every jump into the paint."""
        from . import verify as V

        g = img if img.ndim == 2 else img[..., 0]
        r = V.seams(self.mesh, {key: np.asarray(g, np.float32)}, threshold=0.12, atlases=self.atlases, per_edge=True)
        d = np.asarray(r["per_edge"]["edge_diff"]) if isinstance(r.get("per_edge"), dict) else np.asarray(r["edge_diff"])
        share = float((d > 0.12).mean()) if len(d) else 0.0
        out = {"seam_edges": int(len(d)), "breaks": int((d > 0.12).sum()), "share": round(share, 3),
               "agrees": bool(share <= 0.01)}
        if not out["agrees"]:
            out["meaning"] = ("the baked map jumps across UV seams: masks that read it are painted from the "
                              "engine's own seam-continuous occlusion instead of Painter's generator")
        return out

    def _normal_check(self, at, rgb) -> dict:
        """Are Painter's baked world-space normals the smooth normals the engine paints with?
        If the mesh was baked with split or per-face normals they are not, and every Painter
        generator that reads direction (world space normals, light, position gradients by
        normal) shows facets and breaks at UV seams. The colour encoding is fitted, then the
        angle between the two normals is measured per texel."""
        sel = np.nonzero(at.INS)[0]
        if len(sel) > 200_000:
            sel = sel[:: len(sel) // 200_000]
        A = np.concatenate([rgb[sel, :3].astype(np.float64), np.ones((len(sel), 1))], 1)
        N = at.NRM[sel].astype(np.float64)
        M, *_ = np.linalg.lstsq(A, N, rcond=None)
        B = A @ M
        B /= np.maximum(np.linalg.norm(B, axis=1, keepdims=True), 1e-12)
        ang = np.degrees(np.arccos(np.clip((B * N).sum(1), -1, 1)))
        out = {"median_deg": round(float(np.median(ang)), 1), "p90_deg": round(float(np.percentile(ang, 90)), 1),
               "share_off_by_10deg": round(float((ang > 10).mean()), 3)}
        out["agrees"] = bool(out["p90_deg"] < 8.0 and out["share_off_by_10deg"] < 0.05)
        if not out["agrees"]:
            out["meaning"] = ("Painter's baked normals are faceted or split compared with the smooth surface: "
                              "direction masks are painted by the engine instead of Painter's generator")
        return out

    def _position_check(self, at, rgb) -> dict:
        """Does the engine's idea of where each texel is in 3D agree with Painter's baked
        position map? The map is an unknown affine encoding of world position, so fit that
        (least squares) and look at what is left. A large residual means the mesh the engine
        loaded is not the one Painter textures (stale export, different UVs, flipped V)."""
        sel = np.nonzero(at.INS)[0]
        if len(sel) > 200_000:
            sel = sel[:: len(sel) // 200_000]
        A = np.concatenate([rgb[sel, :3].astype(np.float64), np.ones((len(sel), 1))], 1)
        P = at.P[sel].astype(np.float64)
        keep = np.ones(len(sel), bool)
        for _ in range(3):                     # robust refit: drop the worst texels (stacked UVs)
            M, *_ = np.linalg.lstsq(A[keep], P[keep], rcond=None)
            r = np.linalg.norm(A @ M - P, axis=1) / max(self.mesh.diag, 1e-30)
            keep = r <= max(np.percentile(r, 90), 1e-9)
        off = float((r > 0.02).mean())
        out = {"median_error": round(float(np.median(r)), 4), "p95_error": round(float(np.percentile(r, 95)), 4),
               "share_of_texels_off_by_2pct": round(off, 4), "unit": "fraction of the model's diagonal"}
        out["agrees"] = bool(np.median(r) < 0.01 and off < max(0.05, 1.5 * at.overlap_fraction + 0.02))
        if not out["agrees"]:
            out["meaning"] = ("the engine's mesh does not match what Painter textures: reload it with "
                              "painter_surface_load(refresh=true); if it persists the UVs differ")
        return out

    @staticmethod
    def _texels(at, img):
        """Sample an image (any size) at the centre of each valid atlas texel."""
        y, x = np.divmod(at.vflat, at.res)
        return R._bilinear(img, (x + 0.5) / at.res, 1.0 - (y + 0.5) / at.res)

    def compare(self, tol: float = 0.08, min_cover: float = 0.98,
                gone: dict[str, list[str]] | None = None) -> dict:
        """Where does Painter's base colour differ from the engine's preview of the last paint
        document? Only texels fully covered by the document's layers are compared (anything
        below them in Painter's stack is unknown here). Catches masks Painter did not refresh,
        layers hidden or reordered, and layers above ours. Layers in ``gone`` ({name: [texture
        sets]}: deleted in Painter since they were painted) are left out of the preview and
        listed as "deleted_since_painted" instead of showing as differences."""
        self.need()
        if not self.preview or "basecolor" not in self.painter:
            raise RuntimeError("need a paint document (painter_surface_paint) and a read-back of basecolor")
        out = {}
        self._diff = {}
        last = getattr(self, "_last", None) or {"layers": []}
        for key, at in self.atlases.items():
            pv, pt = self.preview.get(key), self.painter["basecolor"].get(key)
            deleted = [L["name"] for L in last["layers"]
                       if key in L.get("masks", {}) and key in (gone or {}).get(L["name"], ())]
            if deleted and pv is not None:
                keep = {"layers": [L for L in last["layers"] if L["name"] not in deleted]}
                pv = C.flatten(keep, {key: at}, alpha=True)[key]
            if pv is None or pt is None or pv.shape[2] < 4 or pt.ndim != 3:
                continue
            # compare at the read-back's resolution, tolerating a one-texel shift, so thin
            # lines and resampling do not count as differences
            from scipy import ndimage as ndi

            S = pt.shape[0]
            if pv.shape[0] != S:
                f = pv.shape[0] / S
                small = (pv.reshape(S, int(f), S, int(f), 4).mean((1, 3)) if f >= 1 and f == int(f)
                         else ndi.zoom(pv, (1 / f, 1 / f, 1), order=1))
            else:
                small = pv
            lo = ndi.minimum_filter(small, size=(3, 3, 1))
            hi = ndi.maximum_filter(small[..., :3], size=(3, 3, 1))
            have = pt[..., :3]
            dimg = np.maximum(np.maximum(lo[..., :3] - have, have - hi), 0).max(-1)
            # and the other way round, or a thin line missing in Painter would hide in the envelope
            want = small[..., :3]
            dimg = np.maximum(dimg, np.maximum(np.maximum(ndi.minimum_filter(have, size=(3, 3, 1)) - want,
                                                          want - ndi.maximum_filter(have, size=(3, 3, 1))), 0).max(-1))
            y, x = np.divmod(at.vflat, at.res)
            yy, xx = (y * S) // at.res, (x * S) // at.res
            sel = (lo[yy, xx, 3] >= min_cover) & at.INS
            d = np.zeros(at.N, np.float32)
            d[sel] = dimg[yy[sel], xx[sel]]
            self._diff[key] = at.image(np.clip(d * 4, 0, 1))
            n = int(sel.sum())
            off = sel & (d > tol)
            r = {"compared_share": round(n / max(int(at.INS.sum()), 1), 4),
                 "mean_abs_diff": round(float(d[sel].mean()), 4) if n else None,
                 "share_off": round(float(off.sum()) / max(n, 1), 5)}
            bad = self._layers_off(key, at, off, sel, skip=deleted)
            if bad:
                r["layers_not_showing_as_planned"] = bad
            if deleted:
                r["deleted_since_painted"] = deleted
            if off.sum() > max(20, 0.0002 * n):
                parts, cnt = np.unique(at.PART[off], return_counts=True)
                top = parts[np.argsort(-cnt)[:3]]
                r["where"] = {"parts": [self.mesh.parts[int(p)] for p in top if p >= 0],
                              "center": [round(float(c), 2) for c in np.median(at.P[off], 0)],
                              "look": 'painter_surface_view(mode="difference") shows it in white'}
            out[key] = r
        return out

    def _layers_off(self, key, at, off, sel, flag: float = 0.25, skip=()):
        """Layers of the last document whose visible texels mostly disagree with Painter."""
        layers = [L for L in (getattr(self, "_last", None) or {}).get("layers", [])
                  if (L.get("fill") or {}).get("basecolor") is not None and key in L.get("masks", {})
                  and L["name"] not in skip]
        above = np.ones(at.N, np.float32)
        out = []
        for L in reversed(layers):
            p = L["masks"][key]
            mv = C.MASKS.get(p)
            if mv is None:
                if not os.path.exists(p):
                    continue
                mv = np.clip(F.read_mask(p).reshape(-1)[at.vflat] * 255 + 0.5, 0, 255).astype(np.uint8)
            m = mv.astype(np.float32) * (1 / 255)
            region = (m * above > 0.5) & sel
            above *= 1 - m
            n = int(region.sum())
            if n >= 20:
                share = float((off & region).sum()) / n
                if share > flag:
                    out.append({"layer": L["name"], "share_of_its_visible_texels_off": round(share, 3)})
        return out[::-1]

    def _painter_textures(self, mode, channel):
        if mode == "difference":
            if not getattr(self, "_diff", None):
                self.compare()
            return {k: np.repeat(v[..., None], 3, 2) for k, v in self._diff.items()}
        tex = self.painter.get(channel)
        if not tex:
            raise RuntimeError(f"'{channel}' has not been read back from Painter: call painter_surface_readback "
                               f"(have: {sorted(self.painter) or 'nothing'})")
        return {k: (v if v.ndim == 3 else np.repeat(v[..., None], 3, 2)) for k, v in tex.items()}

    def pick(self, view_id, points, ref_id=None):
        """3D surface info under points of a view image, or of a registered reference image
        (``ref_id``: points measured on the reference picture itself)."""
        self.need()
        if ref_id:
            cam, gb, pts = self._ref_points(ref_id, points)
            return R.pick_many(self.mesh, cam, gb, pts, annotated=False)
        cam, gb = self.views[view_id]
        return [self._stacked_note(h) for h in R.pick_many(self.mesh, cam, gb, points, annotated=True)]

    def _stacked_note(self, hit):
        """Say when the picked point's texel is owned by another copy of stacked UVs."""
        if not hit:
            return hit
        sets = [at for at in self.atlases.values() if at.material == hit["material"]]
        tile = tuple(int(np.floor(c)) for c in hit["uv"])
        for at in sets:
            if at.shadow is None or (len(sets) > 1 and at.tile != tile):
                continue
            u, v = hit["uv"][0] % 1.0, hit["uv"][1] % 1.0
            x, y = min(int(u * at.res), at.res - 1), min(int((1 - v) * at.res), at.res - 1)
            owner = int(at.tri_img[y, x])
            far = owner >= 0 and np.linalg.norm(at.pos[y, x] - np.asarray(hit["pos"])) > 3.0 * at.texel[y, x]
            if far and np.isin(y * at.res + x, at.shadow.vflat):
                hit["stacked_uv"] = {"texel_shows_also": self.mesh.parts[int(self.mesh.F_part[owner])],
                                     "at": [round(float(c), 3) for c in at.pos[y, x]],
                                     "note": "stacked UVs: this point shares its texels with another copy, "
                                             "so paint here appears on both"}
            break
        return hit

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
        self.last_doc, self.last_base_dir = doc, base_dir     # resolved: what the project keeps
        out_dir = out_dir or os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface",
                                          f"doc_{int(time.time() * 1000)}")
        comp = C.Compiler(self.mesh, self.atlases, base_dir=base_dir, mask_cache=self.mask_cache,
                          shared_cache=self.shared_cache)
        t = time.time()
        res = comp.compile(doc, out_dir)
        res["seconds"] = round(time.time() - t, 2)
        masks_by_name = {L.get("name"): L.get("mask", "all") for L in doc.get("layers", [])}
        for L in res["layers"]:
            L["_mask_expr"] = masks_by_name.get(L["name"], "all")
            # the mask effect in Painter is named after what it holds: "text 'SAFE' (bitmap)"
            L["effect_name"] = C.effect_name(L["_mask_expr"])
        if doc.get("preview", True):
            self.preview = C.flatten(res, self.atlases, alpha=True)
            self._diff = None
            self._last = res
        for L in res["layers"]:
            L["layer_uids"] = self.layer_uids.get(L["name"], {})
        return res

    @staticmethod
    def _digest(path: str) -> str | None:
        import hashlib

        try:
            with open(path, "rb") as fh:
                return hashlib.blake2b(fh.read(), digest_size=16).hexdigest()
        except OSError:
            return None

    def plan_apply(self, res: dict) -> dict:
        """Mark what Painter already has, so re-sending a document does not re-import mask
        images that did not change. Every import adds a resource to the .spp that stays there
        after the layer moves on to a newer one; unchanged masks now cost nothing."""
        installed = getattr(self, "installed", {})
        for L in res["layers"]:
            uids = L.get("layer_uids") or {}
            fill = json.dumps(L.get("fill"), sort_keys=True)
            same, fill_changed = [], False
            update = {}
            for ts_name, png in (L.get("masks") or {}).items():
                prev = installed.get((L["name"], ts_name))
                known = prev is not None and ts_name in uids
                new_fill = known and prev[1] != fill
                if known and prev[0] == self._digest(png):
                    same.append(ts_name)
                    fill_changed |= new_fill
                    update[ts_name] = ("fill updated, mask image unchanged (not re-imported)" if new_fill
                                       else "unchanged (same mask image and fill)")
                elif known:
                    update[ts_name] = "mask image replaced" + (", fill updated" if new_fill else "")
                else:
                    update[ts_name] = "installed"
            if same:
                L["unchanged"] = same
                L["fill_changed"] = fill_changed
            L["update"] = update
        return res

    def layer_changes(self, deleted=(), moved=None) -> list[str]:
        """Layers deleted (uids) or moved ({old uid: new uid}, a move re-creates a layer) in
        Painter by another tool: keep the layer per name current. Returns the names of layers
        that now have no layer left in any texture set."""
        gone, moved = {int(u) for u in deleted}, {int(k): int(v) for k, v in (moved or {}).items()}
        emptied = []
        for name, per in list(self.layer_uids.items()):
            hit = False
            for ts_name, uid in list(per.items()):
                if uid is None:
                    continue
                if int(uid) in moved:
                    per[ts_name] = moved[int(uid)]
                elif int(uid) in gone:
                    del per[ts_name]
                    getattr(self, "installed", {}).pop((name, ts_name), None)
                    hit = True
            if hit and not per:
                del self.layer_uids[name]
                emptied.append(name)
        return emptied

    def remember(self, applied: dict, res: dict | None = None):
        for L in applied.get("layers", []):
            self.layer_uids.setdefault(L["name"], {}).update(L.get("texture_sets", {}))
            self.painted |= {(L["name"], k) for k, v in (L.get("texture_sets") or {}).items() if v is not None}
        if res is not None:
            installed = self.__dict__.setdefault("installed", {})
            for L in res["layers"]:
                fill = json.dumps(L.get("fill"), sort_keys=True)
                for ts_name, png in (L.get("masks") or {}).items():
                    installed[(L["name"], ts_name)] = (self._digest(png), fill)


SESSION = Session()


def layer_report(L: dict, applied: bool, painter: dict | None = None) -> dict:
    """What happened to one document layer, in words that keep the two caches apart: "mask"
    says whether the mask was compiled or reused from the compile cache; "painter" (after an
    install) says what changed in Painter, per texture set when they differ. A re-send that
    changes only the fill reuses the mask and updates the fill: it is not "nothing changed".

    ``painter`` is the plugin's answer for this layer (surface.apply): a layer it had to make
    anew (deleted in Painter, or several of that name) or found under another uid (moved in
    Painter) is reported as such, not as the "unchanged" planned from the session's records."""
    out = {"name": L["name"], "coverage": L["coverage"],
           "mask": "reused (same mask as before, not recompiled)" if L.get("cached") else "compiled"}
    if applied:
        upd = dict(L.get("update") or {})
        p = painter if isinstance(painter, dict) and painter.get("name") == L["name"] else {}
        recreated = p.get("recreated") if isinstance(p.get("recreated"), dict) else {}
        relinked = p.get("relinked") if isinstance(p.get("relinked"), dict) else {}
        kept = set(p.get("mask_image_kept") or ())
        for ts_name in list(upd):
            if ts_name in recreated:
                upd[ts_name] = f"installed anew ({recreated[ts_name]})"
            elif p and ts_name in (L.get("unchanged") or ()) and ts_name not in kept:
                # planned as unchanged, but the plugin found no layer to keep and made one
                upd[ts_name] = "installed anew (the layer was no longer in Painter)"
            if ts_name in relinked:
                r = relinked[ts_name] if isinstance(relinked[ts_name], dict) else {}
                upd[ts_name] += (f"; relinked: layer {r.get('from')} is now layer {r.get('to')} "
                                 "(moved or re-made in Painter)")
        if not upd:
            out["painter"] = "nothing installed (the mask covers nothing)"
        elif len(set(upd.values())) == 1:
            out["painter"] = next(iter(upd.values()))
        else:
            out["painter"] = upd
    return out


def _leaves(expr, ops):
    """(op, args) of every term in a mask expression whose operator is in ops."""
    if isinstance(expr, dict):
        for k, v in expr.items():
            if k in ops and isinstance(v, dict):
                yield k, v
            yield from _leaves(v, ops)
    elif isinstance(expr, list):
        for v in expr:
            yield from _leaves(v, ops)


def warnings(session: Session, result: dict) -> list[str]:
    """Problems that come from resolution or UV layout rather than from the document, said
    in plain words: lines thinner than a texel, text too small to read, text or decals on
    stacked UVs (they would show mirrored on every copy)."""
    out = []
    for L in result["layers"]:
        out += L.get("warnings", [])          # terms (or whole layers) that paint nothing, and why
        for ts_name, h in (L.get("stacked_uvs") or {}).items():
            out.append(f"'{L['name']}' ({ts_name}): {h['texels']} texels of it lie on the hidden copy of stacked UV "
                       f"islands ({', '.join(h['hidden_parts'])} around {h['hidden_center']}); those texels also show "
                       f"{', '.join(h['visible_parts'])} around {h['visible_center']}, so the paint appears on both "
                       f"copies. Only a separate UV island can carry paint on one copy alone.")
        expr = L.get("_mask_expr", "all")
        for ts_name, path in (L.get("masks") or {}).items():
            at = session.atlases.get(ts_name)
            if at is None:
                continue
            mv = C.MASKS.get(path)
            if mv is None and os.path.exists(path):
                mv = np.clip(F.read_mask(path).reshape(-1)[at.vflat] * 255 + 0.5, 0, 255).astype(np.uint8)
            if mv is None:
                continue
            on = (mv > 0) & at.INS                  # any coverage: thin lines never reach 50 %
            if not on.any():
                continue
            tex = float(np.median(at.TEX[on]))
            for op, a in _leaves(expr, {"curves"}):
                w = float(a.get("width", 1.5))
                if w < 1.2 * tex:
                    out.append(f"'{L['name']}' ({ts_name}): lines {w:g} wide are {w / tex:.1f} texels; under about "
                               f"1.2 texels they look broken or faint. Make them wider or raise the resolution.")
            for op, a in _leaves(expr, {"text"}):
                h = float(a.get("height", 0))
                if h and h < 16 * tex:
                    out.append(f"'{L['name']}' ({ts_name}): text {h:g} high is {int(h / tex)} texels; under about "
                               f"16 it is hard to read. Make it bigger or raise the resolution to "
                               f"{min(8192, 1 << int(np.ceil(np.log2(at.res * 16 * tex / h))))}.")
            if any(True for _ in _leaves(expr, {"text", "decal"})) and len(getattr(at, "_overlap_flat", ())):
                stacked = np.isin(at.vflat[on], at._overlap_flat).mean()
                if stacked > 0.02:
                    out.append(f"'{L['name']}' ({ts_name}): {stacked:.0%} of it lies on stacked UVs, so it will "
                               f"also appear (mirrored or repeated) on every other copy of those UV islands.")
    return list(dict.fromkeys(out))


def check(session: Session, result: dict, layers=None, symmetric: bool = True) -> dict:
    from . import verify as V

    out = {}
    w = warnings(session, result)
    if w:
        out["warnings"] = w
    for L in result["layers"]:
        if layers and L["name"] not in layers:
            continue
        if not L["masks"] or all(c >= 0.999 for c in L["coverage"].values()):
            continue
        an = A.inspect(session.mesh, session.atlases, L["masks"])
        r = {"parts_touched (area share)": V.parts_touched(session.atlases, L["masks"], session.mesh),
             # seam breaks, thin/beaded lines, pinholes, specks, sub-texel dots, gutter faults,
             # posterised gradients, out-of-range values: empty when clean
             "anomalies": {k: {"count": v["count"], "note": v["note"], "look_at": v["where"][:4]}
                           for k, v in an["issues"].items()} or "none"}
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
                               "trimmed_hooks": v.get("trimmed_hooks", 0),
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
    # terms Painter could do natively but should not here: asked for in the document
    # ({"bitmap_terms": ["facing"]}) or found unhealthy by a read-back of the baked maps
    avoid = set(doc.get("bitmap_terms") or [])
    notes = []
    bad = {k: v for k, v in session.baked_health.get("world_space_normals", {}).items() if not v["agrees"]}
    if bad and "facing" not in (doc.get("native_terms") or []):
        avoid.add("facing")
        notes.append({"facing": "painted as a bitmap", "why": "Painter's baked world-space normals differ from the "
                      "smooth surface", "measured": bad})
    bad = {k: v for k, v in session.baked_health.get("ambient_occlusion", {}).items() if not v["agrees"]}
    if bad and not set(doc.get("native_terms") or []) & {"cavity", "ao", "dirt"}:
        # Painter's generators carry every seam jump of the bake into the paint. Measured on the
        # F.3: cavity 181 seam breaks from the bake against 13 from the engine's occlusion, dirt
        # 65 against 8. {"native_terms": ["cavity", "ao", "dirt"]} keeps Painter's generators.
        avoid |= {"cavity", "ao", "dirt"}
        notes.append({"cavity, ao, dirt": "painted as bitmaps from the engine's seam-continuous occlusion",
                      "why": "Painter's baked ambient occlusion jumps across UV seams", "measured": bad,
                      "option": 'add "native_terms": ["cavity", "ao", "dirt"] to keep Painter\'s generators, '
                                "or rebake ambient occlusion in Painter"})
    resolved = []
    session.last_native_doc = {**doc, "layers": resolved}     # what the project keeps
    for L in doc.get("layers", []):
        L = dict(L)
        L["mask"] = session._resolve(L.get("mask", "all"))
        resolved.append(dict(L))
        plan, residual = N.plan_layer(L, frame, meshes, avoid)
        if residual is not None:
            sub = {"name": L["name"], "mask": residual}
            if plan.get("texture_sets"):
                sub["texture_sets"] = plan["texture_sets"]
            r = comp.compile({"layers": [sub]}, out_dir)["layers"][0]
            notes += [{"warning": w} for w in r.get("warnings", [])]
            for e in plan["effects"]:
                if e["kind"] == "bitmap":
                    e["png"] = r["masks"]
                    e["coverage"] = r["coverage"]
        plans.append(plan)
    out = {"group": doc.get("group", "Claude stack"), "layers": plans, "seconds": round(time.time() - t, 2)}
    if notes:
        out["notes"] = notes
    if comp.linework:
        out["self_check"] = check(session, {"layers": [], "linework": comp.linework})
    if comp.adjusted:
        out.setdefault("notes", []).append({"adjusted": comp.adjusted})
    return out
