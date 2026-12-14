"""High-level mask builders: panel lines, rivets and other line work.

One call turns a list of *sources* (plane sections, mesh edges, polylines in
world or UV space) into a crisp black/white mask at texture-set resolution
and wires it into a fill layer (black mask + fill effect with the bitmap).
Lines are white, everything else is exactly black.

Runs inside Painter (needs QPainter for rasterizing and the layerstack API).
"""
from __future__ import annotations

import time
from typing import Any

import substance_painter.layerstack as ls
import substance_painter.resource as rs
import substance_painter.textureset as ts

from . import geometry as geo
from . import native
from . import uvmask as um
from . import visibility as vis


class PanelError(Exception):
    pass


# ---------------------------------------------------------------------------
# sources -> chains
# ---------------------------------------------------------------------------


def _chains_for(idx, src: dict) -> list[dict]:
    kind = src.get("type", "sections")
    common = {k: src[k] for k in ("material", "group") if src.get(k) is not None}
    min_len = float(src.get("min_length", 0.0))
    if kind == "sections":
        return geo.section_series(
            idx, axis=src.get("axis", "z"), spacing=src.get("spacing"), count=src.get("count"),
            start=src.get("start"), end=src.get("end"), min_length=min_len, **common)
    if kind == "plane":
        return geo.plane_section(idx, src["origin"], src["normal"], min_length=min_len, **common)
    if kind == "edges":
        return geo.edge_chains(idx, src.get("kind", "group_boundary"), angle_deg=float(src.get("angle_deg", 30)),
                               min_length=min_len, **common)
    if kind == "polyline":
        space = src.get("space", "world")
        pts = src["points"]
        if space == "uv":
            mat = src.get("material") or native._active_texture_set_name()
            world = []
            for u, v in pts:
                sp = idx.uv_to_surface(float(u), float(v), mat)
                if sp is None:
                    raise PanelError(f"UV point ({u}, {v}) is not on any island of '{mat}'")
                world.append(sp.position)
            pts = world
        return [geo.surface_polyline(idx, pts, spacing=src.get("spacing"), closed=bool(src.get("closed", False)),
                                     material=src.get("material"))]
    if kind == "chains":
        return list(src["chains"])
    if kind == "view":
        from . import views

        out = []
        if src.get("lines") is False:
            return out
        for sh in src.get("shapes") or [{"points": src["points"], "closed": src.get("closed", False)}]:
            out += views.chains_from_view(src["view_id"], sh["points"], bool(sh.get("closed", False)),
                                          own_dirs=src.get("own_dirs"), own_margin=float(src.get("own_margin", 0.0)),
                                          skip_parts=set(src.get("skip_parts") or []))
        return out
    raise PanelError(f"unknown source type '{kind}' (sections, plane, edges, polyline, view)")


def src_is_fill_only(c) -> bool:
    return False


def _offsets(v) -> list[float]:
    if v is None:
        return [0.0]
    if isinstance(v, (int, float)):
        return [float(v)]
    return [float(x) for x in v]


# ---------------------------------------------------------------------------
# layer plumbing
# ---------------------------------------------------------------------------


def _srgb_to_linear(v: float) -> float:
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def _hex(c: str):
    """'#rrggbb' -> Painter colour. Painter's layerstack Color takes the sRGB values directly
    (checked in the viewport: converting to linear first made every fill far too dark)."""
    c = c.lstrip("#")
    return ls.Color(*[int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)])


_CHANNELS = {
    "basecolor": "BaseColor", "base_color": "BaseColor", "color": "BaseColor",
    "roughness": "Roughness", "metallic": "Metallic", "height": "Height",
    "normal": "Normal", "opacity": "Opacity", "emissive": "Emissive", "specular": "Specular",
    "ao": "AO",
}


def _apply_fill(fill, spec: dict | None) -> list[str]:
    """Set the fill layer's channel values. Only the given channels are active.

    Order matters: changing ``active_channels`` resets the channel sources,
    so channels are activated first and coloured afterwards.
    """
    if not spec:
        spec = {"basecolor": "#050505"}
    todo = []
    for k, v in spec.items():
        name = _CHANNELS.get(k.lower())
        if name is None:
            raise PanelError(f"unknown channel '{k}'")
        ch = getattr(ls.ChannelType, name)
        if isinstance(v, str):
            col = _hex(v)
        else:
            f = float(v)
            col = ls.Color(f, f, f)
        todo.append((name, ch, col))
    try:
        fill.active_channels = {ch for _n, ch, _c in todo}
    except Exception:
        pass
    for _n, ch, col in todo:
        fill.set_source(ch, col)
    return [n for n, _c, _col in todo]


def _find_mask_fill(layer):
    for e in layer.mask_effects() if hasattr(layer, "mask_effects") else []:
        if e.get_type() == ls.NodeType.FillEffect:
            return e
    return None


def _texture_set(name: str):
    """The texture set called ``name``, or an error that names the sets the project has."""
    try:
        return ts.TextureSet.from_name(name)
    except ValueError as exc:
        from .ops import _tsname

        have = sorted(_tsname(s) for s in ts.all_texture_sets())
        raise ValueError(f"Texture Set {name!r} not found (this project has {have}). If the mesh's "
                         "material is named differently or the set was renamed, call "
                         "painter_surface_load(refresh=true) and paint again.") from exc


def _install_mask(texture_set: str, png: str, name: str, layer_uid=None, fill_spec=None,
                  group=None, effect_name: str | None = None) -> dict:
    """Fill layer ``name`` whose black mask holds ``png`` in a fill effect named
    ``effect_name`` (what it shows, ending in " (bitmap)"; "lines (bitmap)" for line work).
    With ``layer_uid`` the existing layer's mask image is swapped instead."""
    node = None
    if layer_uid is not None:
        from .surfacelayers import _existing

        node = _existing(layer_uid)    # checked first: a failed update imports nothing
        if node is None:
            raise PanelError(f"layer {layer_uid} no longer exists (deleted, moved or undone): "
                             "leave its uid out to make a new layer")
    # unique, plain resource name: re-importing under an existing name leaves
    # the layer waiting on the old resource (thumbnail spinner, no update)
    safe = "".join(ch if ch.isalnum() else "_" for ch in f"{name}_{texture_set}").strip("_")
    res = rs.import_project_resource(png, rs.Usage.TEXTURE, name=f"claude_{safe}_{int(time.time() * 1000)}",
                                     group="claude_masks")
    rid = res.identifier()
    if node is not None:
        if not node.has_mask():
            node.add_mask(ls.MaskBackground.Black)
        eff = _find_mask_fill(node)
        if eff is None:
            eff = ls.insert_fill(ls.InsertPosition.inside_node(node, ls.NodeStack.Mask))
        eff.set_source(None, rid)
        if effect_name:
            try:
                eff.set_name(effect_name)
            except Exception:  # noqa: BLE001 - the name is cosmetic
                pass
        if fill_spec:
            _apply_fill(node, fill_spec)
        return {"layer_uid": node.uid(), "mask_effect_uid": eff.uid(), "resource": str(rid.url()) if hasattr(rid, "url") else str(rid), "updated": True}
    stack = _texture_set(texture_set).get_stack()
    pos = ls.InsertPosition.from_textureset_stack(stack)
    if group is not None:
        g = ls.get_node_by_uid(int(group))
        pos = ls.InsertPosition.inside_node(g, ls.NodeStack.Substack)
    fill = ls.insert_fill(pos)
    fill.set_name(name)
    channels = _apply_fill(fill, fill_spec)
    fill.add_mask(ls.MaskBackground.Black)
    eff = ls.insert_fill(ls.InsertPosition.inside_node(fill, ls.NodeStack.Mask))
    eff.set_source(None, rid)
    try:
        eff.set_name(effect_name or "lines (bitmap)")
    except Exception:  # noqa: BLE001 - the name is cosmetic
        pass
    return {"layer_uid": fill.uid(), "mask_effect_uid": eff.uid(), "channels": channels, "created": True}


# ---------------------------------------------------------------------------
# public op
# ---------------------------------------------------------------------------


def kind_of(src: dict) -> str:
    return src.get("type", "sections")


def build_line_mask(params: dict[str, Any]) -> dict[str, Any]:
    """Line work -> black/white mask -> fill layer. See server docstring."""
    T: dict[str, float] = {}
    t0 = time.time()
    idx = native.mesh_index()
    T["mesh"] = time.time() - t0

    sources = params.get("sources") or []
    if not sources:
        raise PanelError("give 'sources': a list of {type: sections|plane|edges|polyline, ...}")
    d_width = params.get("width")
    d_width_px = params.get("width_px", 2.0 if d_width is None else None)
    exterior = params.get("exterior_only", True)
    min_sky = float(params.get("min_sky", 0.3))

    items: list[dict] = []
    stats = []
    t = time.time()
    t_ext = 0.0
    t_riv = 0.0
    per_src = []
    for i, src in enumerate(sources):
        chains = _chains_for(idx, src)
        n_raw = len(chains)
        if src.get("exterior_only", exterior and kind_of(src) != "view"):
            te = time.time()
            chains = vis.exterior_chains(idx, chains, float(src.get("min_sky", min_sky)),
                                         min_length=float(src.get("min_length", 0.0)))
            t_ext += time.time() - te
        for c in chains:
            c["src"] = i
        per_src.append((chains, n_raw))
    junction_info = None
    if params.get("connect"):
        from . import junctions

        tj = time.time()
        cp = params["connect"] if isinstance(params["connect"], dict) else {}
        allc = [c for chains, _ in per_src for c in chains if not src_is_fill_only(c)]
        jr = junctions.connect(idx, allc, **{k: float(v) for k, v in cp.items()})
        junction_info = {"stats": jr["stats"], "seconds": round(time.time() - tj, 2)}
        T["connect"] = time.time() - tj
    if params.get("junction_report"):
        import json as _json
        from . import junctions

        rep = junctions.analyse(idx, [c for chains, _ in per_src for c in chains],
                                float(params.get("junction_radius", 15.0)))
        with open(params["junction_report"], "w") as fh:
            _json.dump(rep, fh)
        gaps = [r["gap"] for r in rep if r["gap"] is not None]
        junction_info = dict(junction_info or {})
        junction_info["report"] = {"open_ends": len(rep), "touching(<0.3)": sum(g < 0.3 for g in gaps),
                                   "near_miss(0.3-8)": sum(0.3 <= g < 8 for g in gaps),
                                   "far(>=8 or none)": len(rep) - sum(g < 8 for g in gaps)}
    if params.get("export_chains"):
        import json as _json

        with open(params["export_chains"], "w") as fh:
            _json.dump([{"src": c.get("src"), "closed": bool(c.get("closed")),
                         "points": [{"pos": [round(x, 3) for x in p["pos"]], "uv": p.get("uv"), "uv_in": p.get("uv_in"),
                                     "material": p.get("material"), "material_in": p.get("material_in"),
                                     "tri": p.get("tri", -1), "part": idx.groups[p["tri"]] if p.get("tri", -1) >= 0 else "",
                                     "n": [round(x, 3) for x in p["normal"]], "bridge": bool(p.get("bridge"))}
                                    for p in c["points"]]}
                        for chains, _ in per_src for c in chains], fh)
    for i, src in enumerate(sources):
        chains, n_raw = per_src[i]
        st = {"source": i, "type": src.get("type", "sections"), "chains": len(chains), "chains_before_filter": n_raw,
              "length": round(sum(c.get("length") or geo.chain_length(c) for c in chains), 2)}
        if src.get("fills"):
            from . import views as _views

            fi = _views.fills_from_view(src["view_id"], src["fills"], float(src.get("value", 1.0)))
            items += fi
            st["fill_pieces"] = len(fi)
        if src.get("lines", True) and chains:
            w = src.get("width", d_width)
            wpx = src.get("width_px", d_width_px if w is None else None)
            li = um.lines_from_chains(idx, chains, width=float(w or 0.0), width_px=wpx,
                                      value=float(src.get("value", 1.0)), side=src.get("side", "both"))
            items += li
            st["line_pieces"] = len(li)
        rv = src.get("rivets")
        if rv:
            tr = time.time()
            dots = []
            for off in _offsets(rv.get("offset", 0.0)):
                for c in chains:
                    pts = geo.rivets(idx, c, float(rv.get("spacing", 5.0)), offset=off,
                                     start_offset=rv.get("start_offset"), end_offset=rv.get("end_offset"))
                    if src.get("exterior_only", exterior) and pts:
                        sky = vis.triangle_sky(idx, [p["tri"] for p in pts if p.get("tri", -1) >= 0])
                        pts = [p for p in pts if sky.get(p.get("tri", -1), 1.0) >= min_sky]
                    dots += pts
            d = rv.get("diameter")
            dpx = rv.get("diameter_px", 2.0 if d is None else None)
            items += um.dots_from_points(idx, dots, diameter=float(d or 0.0), diameter_px=dpx,
                                         value=float(rv.get("value", 1.0)), shape=rv.get("shape", "circle"))
            st["rivets"] = len(dots)
            t_riv += time.time() - tr
        stats.append(st)
    T["geometry"] = time.time() - t - t_ext - t_riv - T.get("connect", 0.0)
    T["exterior_filter"] = t_ext
    T["rivets"] = t_riv

    mats = sorted({it["material"] for it in items})
    want = params.get("texture_set")
    if want:
        want = [want] if isinstance(want, str) else list(want)
        mats = [m for m in mats if m in want]
    name = params.get("layer_name", "Panel lines")
    out_dir = params.get("output_dir")
    results = []
    if params.get("dry_run"):
        T["total"] = time.time() - t0
        return {"dry_run": True, "texture_sets": mats, "items": len(items), "sources": stats,
                "timings": {k: round(v, 3) for k, v in T.items()}}
    t = time.time()
    t_ins = 0.0
    layer_uids = params.get("layer_uids") or {}
    for m in mats:
        res = params.get("resolution") or ts.TextureSet.from_name(m).get_resolution().width
        img, n = um.rasterize(idx, items, int(res), m, clip_islands=params.get("clip_islands", True),
                              pad_px=float(params.get("pad_px", 2.0)),
                              supersample=int(params.get("supersample", 1)),
                              min_width_px=float(params.get("min_width_px", 1.0)))
        png = um.save(img, f"{name}_{m}", out_dir)
        entry = {"texture_set": m, "png": png, "resolution": int(res), "items": n}
        try:
            ov = um.overlap_report(idx, items, m)
            if ov:
                entry["uv_overlap_warning"] = (
                    "these parts share UV space with the drawn lines, so the lines also show on them: "
                    + ", ".join(f"{k} ({v} samples)" for k, v in list(ov.items())[:8]))
        except Exception as exc:  # noqa: BLE001
            entry["uv_overlap_check_error"] = str(exc)
        if not params.get("image_only"):
            ti = time.time()
            entry.update(_install_mask(m, png, name, layer_uids.get(m), params.get("fill"), params.get("group_uid")))
            t_ins += time.time() - ti
        results.append(entry)
    T["rasterize"] = time.time() - t - t_ins
    T["layers"] = t_ins
    T["total"] = time.time() - t0
    out = {"texture_sets": results, "sources": stats, "timings": {k: round(v, 3) for k, v in T.items()}}
    if junction_info:
        out["junctions"] = junction_info
    return out
