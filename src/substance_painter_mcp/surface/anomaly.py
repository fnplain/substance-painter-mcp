"""Anomaly checks for finished masks and textures: defects the MCP itself could cause.

``inspect(mesh, atlases, images)`` looks at one layer's mask (or one read-back channel) on
every texture set and returns only what is wrong, each finding with world positions to
look at. A mask is judged by what it is: *crisp* (lines, decals, text, rivets: values jump
from 0 to 1 over about a texel) or *soft* (noise, gradients, generators).

| kind | what it means on screen | how it is found |
|---|---|---|
| seam_break | paint changes at a UV seam | both sides of every seam edge, beyond the local slope |
| thin_lines | lines shimmer and bead at this resolution | line width (area / length, coarea) < 2 texels |
| beading | a line's brightness pulses along its length | ridge texels well below their neighbours on the ridge |
| uneven_width | line width follows texel density | per piece world width vs. texel size |
| hard_edges | stair-stepped edges, no anti-aliasing | edge texels with no partial value |
| pinhole | single texels that disagree with all 8 neighbours | 3x3 neighbourhood |
| speck | tiny isolated blobs nobody asked for | small components with no paint near them in 3D |
| subtexel_dots | features one texel across: flicker, vanish at distance | lone bright texels in a crisp mask |
| edge_fringe | outline at UV island borders in mips | copied gutter texel vs. its island texel |
| banding | posterised steps in a smooth gradient | levels used in smooth regions |
| out_of_range | NaN, negative or > 1 values | float input only |

Everything is relative to the texture's own texel size, so it holds at any resolution
and model scale. About 1-3 s per layer for two 2048 sets.
"""
from __future__ import annotations

import numpy as np

from .atlas import Atlas

THRESH = {"crisp": 0.5, "soft": 0.2, "texture": 0.12}


def _as_float(img) -> tuple[np.ndarray, dict]:
    """(H, W) float32 in 0..1 plus facts about the source (bit depth, colour)."""
    info = {}
    if isinstance(img, str):
        from PIL import Image

        im = Image.open(img)
        info["mode"] = im.mode
        a = np.asarray(im)
        scale = 65535.0 if a.dtype == np.uint16 or im.mode.startswith("I;16") else 255.0
        if im.mode == "I":
            scale = 65535.0
        info["bits"] = 16 if scale > 255 else 8
        a = a.astype(np.float32) / scale
    else:
        a = np.asarray(img)
        info["bits"] = 8 if a.dtype == np.uint8 else 16 if a.dtype == np.uint16 else 32
        a = a.astype(np.float32) / (255.0 if a.dtype == np.uint8 else 65535.0 if a.dtype == np.uint16 else 1.0)
    if a.ndim == 3:
        rgb = a[..., :3]
        if rgb.shape[-1] == 3 and np.abs(rgb - rgb[..., :1]).max() > 1.5 / 255:
            info["colour"] = True
        a = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32) if rgb.shape[-1] == 3 else rgb[..., 0]
    return np.ascontiguousarray(a, np.float32), info


def _classify_all(atlases, arrays) -> str:
    """crisp when partial values sit on steep edges (texel-scale ramps), else soft;
    one verdict for the layer, from every texture set together."""
    from scipy import ndimage

    gs = []
    for ts, v in arrays.items():
        ins = atlases[ts].inside_img
        soft = ins & (v > 0.06) & (v < 0.94)
        if soft.any():
            g = np.hypot(ndimage.sobel(v, 0), ndimage.sobel(v, 1)) / 8.0
            g /= np.maximum(ndimage.maximum_filter(v, 5), 0.05)      # faint thin lines are crisp too
            gs.append(g[soft])
    if not gs:
        return "crisp"
    return "crisp" if float(np.percentile(np.concatenate(gs), 75)) > 0.3 else "soft"


class _Out:
    def __init__(self, mesh):
        self.issues: dict[str, dict] = {}
        nd = max(0, 3 - int(np.floor(np.log10(max(mesh.diag, 1e-12)))))
        self.nd = nd

    def add(self, kind, count, note, pts=None, **extra):
        if count <= 0:
            return
        e = self.issues.setdefault(kind, {"count": 0, "note": note, "where": []})
        e["count"] += int(count)
        e.update(extra)
        if pts is not None and len(pts):
            pts = np.asarray(pts, np.float64)
            pick = pts[np.linspace(0, len(pts) - 1, min(6, len(pts))).astype(int)]
            e["where"] = (e["where"] + np.round(pick, self.nd).tolist())[:8]


def _judged(at: Atlas) -> np.ndarray:
    """Island texels that show one 3D point: stacked (overlapping) UV texels are left out,
    since they can only ever show one of their copies (load() reports them)."""
    ov = getattr(at, "_overlap_flat", None)
    if ov is None or not len(ov):
        return at.inside_img
    def mk():
        m = at.inside_img.copy().reshape(-1)
        m[ov] = False
        return m.reshape(at.inside_img.shape)
    return at._lazy("_judged", mk)


class _Win:
    """An atlas cropped to the painted box (plus gutter), so sparse layers cost little."""

    def __init__(self, at: Atlas, y0, y1, x0, x1):
        self.res, self.pad, self.tex_med = at.res, at.pad, at.tex_med
        self.inside_img = _judged(at)[y0:y1, x0:x1]
        self.pos = at.pos[y0:y1, x0:x1]
        self.texel = at.texel[y0:y1, x0:x1]
        self.part = at.part[y0:y1, x0:x1]
        self.W = x1 - x0
        dil = getattr(at, "_dil", None)
        self._dil = None
        if dil is not None and len(dil[0]):
            dst, src, d = dil
            dy, dx = np.divmod(dst, at.res)
            sy, sx = np.divmod(src, at.res)
            k = (dy >= y0) & (dy < y1) & (dx >= x0) & (dx < x1) & (sy >= y0) & (sy < y1) & (sx >= x0) & (sx < x1)
            W = self.W
            self._dil = ((dy[k] - y0) * W + dx[k] - x0, (sy[k] - y0) * W + sx[k] - x0, d[k])


def _window(at: Atlas, v: np.ndarray):
    """(window, cropped v): the box around everything painted, grown by the gutter."""
    ys = np.nonzero(v.max(1) > 1 / 512)[0]
    xs = np.nonzero(v.max(0) > 1 / 512)[0]
    if not len(ys):
        return _Win(at, 0, at.res, 0, at.res), v
    g = at.pad + 12
    y0, y1 = max(0, ys[0] - g), min(at.res, ys[-1] + g + 1)
    x0, x1 = max(0, xs[0] - g), min(at.res, xs[-1] + g + 1)
    if (y1 - y0) * (x1 - x0) > 0.6 * at.res * at.res:
        y0, x0, y1, x1 = 0, 0, at.res, at.res
    return _Win(at, y0, y1, x0, x1), v[y0:y1, x0:x1]


def _pos(at: Atlas, ys, xs):
    p = at.pos[ys, xs]
    return p[np.isfinite(p).all(1)]


def _checks_image(at, v: np.ndarray, kind: str, out: _Out, ts: str, stats: dict, painted_pts: list,
                  nparts: int = 1):
    from scipy import ndimage

    ins = at.inside_img
    R = getattr(at, "W", at.res)
    st = stats.setdefault(ts, {})
    st["kind"] = kind
    if not (ins & (v > 0)).any():
        return

    # -- pinholes: one texel against 8 agreeing neighbours --------------------------------
    fp = np.ones((3, 3), bool)
    fp[1, 1] = False
    nmax = ndimage.maximum_filter(v, footprint=fp, mode="nearest")
    nmin = ndimage.minimum_filter(v, footprint=fp, mode="nearest")
    full = ndimage.minimum_filter(ins.astype(np.uint8), size=3, mode="constant") > 0
    lim = 0.5 if kind == "crisp" else 0.25 if kind == "soft" else THRESH["texture"] * 2
    flat = full & (nmax - nmin < lim / 2)
    hole = flat & (v < nmin - lim)
    dot = flat & (v > nmax + lim)
    ys, xs = np.nonzero(hole)
    out.add("pinhole", len(ys), "single texels that disagree with all 8 neighbours (dots in the result)",
            _pos(at, ys, xs))
    ys, xs = np.nonzero(dot)
    out.add("subtexel_dots", len(ys), "shapes one texel across (e.g. rivets): at this resolution they "
            "flicker, vanish at distance and alias; make them at least 2.5 texels across or raise resolution",
            _pos(at, ys, xs))

    # -- island borders: beyond the evaluated ring the gutter must copy the island --------
    # (inside the ring, texels are evaluated at their extrapolated 3D point by design, and a
    # read-back texture's gutter belongs to Painter, where neighbouring islands meet)
    dil = getattr(at, "_dil", None)
    if kind != "texture" and dil is not None and len(dil[0]):
        dst, src, d = dil
        vf = v.reshape(-1)
        a, b = vf[src], vf[dst]
        fr = (d > at.pad + 0.5) & (d <= at.pad + 4) & (np.abs(a - b) > 0.25)
        sy, sx = np.divmod(src[fr], R)
        out.add("edge_fringe", int(fr.sum()), "the gutter around UV islands does not continue the island: "
                "an outline appears at island borders once the texture is mip-mapped", _pos(at, sy, sx))

    if kind == "texture":
        return

    if kind == "soft":
        # -- banding: a smooth gradient stored in fewer levels than its bit depth allows -----
        soft = ins & (v > 0.02) & (v < 0.98)
        if soft.sum() > 1000:
            g = ndimage.gaussian_filter(v, 2.0)
            gm = np.hypot(ndimage.sobel(g, 0), ndimage.sobel(g, 1)) / 8.0
            smooth = soft & (gm < 0.02)
            st["band_texels_p50"] = round(float(np.median((1 / 255) / np.maximum(gm[soft], 1e-7))), 1)
            if smooth.sum() > 1000:
                lv = np.unique(np.round(v[smooth] * 255))
                gaps = np.diff(lv)
                st["levels_used"] = int(len(lv))
                if len(gaps) > 8 and np.median(gaps) >= 2:
                    ys, xs = np.nonzero(smooth)
                    out.add("banding", int(smooth.sum()), f"a smooth gradient uses only every "
                            f"{int(np.median(gaps))}th level: visible steps (posterised)", _pos(at, ys, xs))
        return

    # ---- crisp masks -------------------------------------------------------------------
    gy, gx = ndimage.sobel(v, 0) / 8.0, ndimage.sobel(v, 1) / 8.0
    grad = np.hypot(gx, gy) * ins
    mass = float(v[ins].sum())
    perim = float(grad.sum())
    B = ins & (v > 0.5)
    st["painted_texels"] = int(B.sum())

    # anti-aliasing: a slanted or curved edge crosses partial texels, about one per texel of
    # edge length; a hard (aliased) edge crosses none. Island borders are excluded (a
    # boundary may lie on a seam), and so are edges on the grid's own axes (exact 0 | 1).
    ang = np.degrees(np.arctan2(np.abs(gy), np.abs(gx)))
    # two texels in from the border: the Sobel window of a texel next to the outermost row
    # sees that row's ramp (a boundary on a UV seam is anti-aliased there) but not its
    # partial values, which read as a hard edge (fox halfspace on its mirror seam: 1,506)
    deep = ndimage.minimum_filter(ins.astype(np.uint8), size=5, mode="constant") > 0
    edge = deep & (grad > 0.05) & (ang > 15) & (ang < 75)
    run = float(grad[edge].sum())
    if run > 50:
        partial = float(((v[edge] > 0.1) & (v[edge] < 0.9)).sum()) / run
        st["edge_partial_per_texel"] = round(partial, 3)
        if partial < 0.15:
            ys, xs = np.nonzero(edge)
            out.add("hard_edges", int(edge.sum()), "edges have no partial values (not anti-aliased): they "
                    "stair-step in the viewport and in renders", _pos(at, ys[:3000], xs[:3000]))

    # how many texels an edge takes to go from 0 to 1 (coarea: soft texels / perimeter);
    # about 1 for anti-aliased crisp shapes, more for bands with a falloff (edge wear)
    ramp = float((ins & (v > 0.06) & (v < 0.94)).sum()) / max(perim, 1e-6)
    st["edge_ramp_texels"] = round(ramp, 2)
    # line pieces: connected at a low threshold, so a beaded thin line stays one piece
    labL, nL = ndimage.label(ins & (v > 0.05), structure=np.ones((3, 3)))
    if not nL:
        return
    idx = np.arange(1, nL + 1)
    tex = np.where(np.isfinite(at.texel), at.texel, 0)
    tex_c = ndimage.mean(tex, labL, idx)
    # width by the coarea formula over each piece grown by 2 texels: its edges rise by
    # 2 * peak per unit length, so length = perimeter / (2 peak) and width = area / length
    lab_d = np.where(labL > 0, labL, ndimage.grey_dilation(labL, size=5)) * ins
    area_d = ndimage.sum(v, lab_d, idx)
    per_d = ndimage.sum(grad, lab_d, idx)
    top = ins & (v >= ndimage.maximum_filter(v, 3) - 1e-6) & (v > 0.05)
    peak = ndimage.sum(v * top, labL, idx) / np.maximum(ndimage.sum(top, labL, idx), 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        length = per_d / np.maximum(2 * peak, 1e-6)
        w_tex = area_d / np.maximum(length, 1e-6)
    line = (length > 4 * np.maximum(w_tex, 1)) & (length > 12)
    st["components"] = int(nL)
    if line.any():
        wt = np.average(w_tex[line], weights=length[line])
        ww = w_tex[line] * tex_c[line]
        st["line_width_texels"] = round(float(wt), 2)
        st["line_width_world"] = round(float(np.average(ww, weights=length[line])), 4)
        # a line too thin for the grid never reaches full value along its centre, and its
        # centre value then depends on where it falls between texels: beading
        # (a band whose peak is merely low, like edge wear, keeps an even centre: not thin)
        ntop = np.maximum(ndimage.sum(top, labL, idx), 1)
        spread = np.sqrt(np.maximum(ndimage.sum(v * v * top, labL, idx) / ntop - peak ** 2, 0))
        # pieces squeezed by a narrow UV island are the island's limit, not a thin line
        rim = ndimage.sum((ins & ~full).astype(np.float32), labL, idx) / np.maximum(
            ndimage.sum(np.ones_like(v), labL, idx), 1)
        thin = line & (peak < 0.93) & ((spread > 0.08) | (w_tex < 1.6)) & (rim < 0.25)
        st["line_peak_p50"] = round(float(np.median(peak[line])), 3)
        if thin.sum() > 0.2 * line.sum():
            cy = ndimage.center_of_mass(np.ones_like(v), labL, idx[thin][:50])
            pts = [at.pos[int(y), int(x)] for y, x in cy]
            need = 2.0 * float(np.median(tex_c[thin]))
            out.add("thin_lines", int(thin.sum()), "lines are too thin for the texel grid (their centre "
                    f"stays at {float(np.median(peak[thin])):.2f}): they bead and shimmer. Make them at least "
                    f"{need:.3g} world units wide or raise the texture set resolution",
                    [p for p in pts if np.isfinite(p).all()], width_texels=round(float(wt), 2))
        if line.sum() >= 4:
            lo, hi = np.percentile(ww, [10, 90])
            st["line_width_spread"] = round(float(hi / max(lo, 1e-12)), 2)
            # the MCP's own failure mode: widths set in texels or UV units, so the width is
            # constant in texels while texel density (and so the world width) varies.
            # Widths that differ for geometric reasons do not stay constant in texels.
            tl = tex_c[line]
            wt_l = w_tex[line]
            t10, t90 = np.percentile(tl, [10, 90])
            cv_tex = float(np.std(wt_l) / max(np.mean(wt_l), 1e-9))
            st["width_cv_in_texels"] = round(cv_tex, 3)
            if hi > 1.4 * lo and t90 > 1.4 * t10 and cv_tex < 0.12:
                big = idx[line][ww > hi * 0.98][:4]
                sml = idx[line][ww < lo * 1.02][:4]
                cm = ndimage.center_of_mass(np.ones_like(v), labL, np.r_[big, sml])
                pts = [at.pos[int(y), int(x)] for y, x in cm]
                out.add("uneven_width", int(line.sum()), f"line pieces in this layer range from {lo:.3g} to "
                        f"{hi:.3g} world units wide (10th-90th percentile) and the width follows texel density: "
                        "it was set in texels or UV units somewhere, not world units",
                        [p for p in pts if np.isfinite(p).all()])

    # beading: a ridge texel far darker than the brightest ridge texels around it
    ridge = top & (v > 0.2) & (np.isin(labL, idx[line]) if line.any() else False)
    if ridge.sum() > 30:
        pk = np.where(ridge, v, 0)
        bead = ridge & (v < 0.6) & (ndimage.maximum_filter(pk, 5) > 0.9)
        st["ridge_dropout_share"] = round(float(bead.sum() / ridge.sum()), 4)
        if bead.sum() > max(5, 0.03 * ridge.sum()):
            ys, xs = np.nonzero(bead)
            out.add("beading", int(bead.sum()), "line brightness pulses along its length (beaded): the line "
                    "is too thin for the texel grid or was rasterised without coverage", _pos(at, ys, xs))

    lab, n = ndimage.label(ins & (v > 0.25), structure=np.ones((3, 3)))
    if not n:
        return
    idx = np.arange(1, n + 1)
    area = ndimage.sum(v * ins, lab, idx)
    count = ndimage.sum(np.ones_like(v), lab, idx)
    # specks: small pieces; judged later against every texture set in 3D
    ref = float(np.median(area)) if n > 3 else float(area.max())
    small = (count <= 12) & (area < 0.15 * ref)
    st["_lab"] = lab
    st["_small"] = idx[small]
    ys, xs = np.nonzero(B)
    if len(ys) > 400_000:
        k = np.linspace(0, len(ys) - 1, 400_000).astype(int)
        ys, xs = ys[k], xs[k]
    painted_pts.append((ts, at.pos[ys, xs], lab[ys, xs]))
    st["_part_painted"] = np.bincount(at.part[B], minlength=nparts)
    st["_part_all"] = np.bincount(at.part[ins & (at.part >= 0)], minlength=nparts)
    st["_at"] = at
    st["_mass"] = mass


def _specks(out: _Out, atlases, stats, painted_pts):
    from scipy.spatial import cKDTree

    if not painted_pts:
        return
    P = np.vstack([p for _, p, _ in painted_pts])
    owner = np.concatenate([np.full(len(p), i) for i, (_, p, _) in enumerate(painted_pts)])
    labs = np.concatenate([lb for _, _, lb in painted_pts])
    ok = np.isfinite(P).all(1)
    P, owner, labs = P[ok], owner[ok], labs[ok]
    if not len(P):
        return
    tree = cKDTree(P)
    pp = sum(st.get("_part_painted", 0) for st in stats.values())
    pa = sum(st.get("_part_all", 0) for st in stats.values())
    share = pp / np.maximum(pa, 1) if np.ndim(pa) else None
    found = []
    for i, (ts, _, _) in enumerate(painted_pts):
        st = stats[ts]
        at = st.pop("_at")
        lab = st.pop("_lab")
        small = st.pop("_small")[:400]
        r = 3.0 * at.tex_med
        from scipy import ndimage

        boxes = ndimage.find_objects(lab) if len(small) else []
        for c in small:
            sl = boxes[c - 1]
            ys, xs = np.nonzero(lab[sl] == c)
            pts = at.pos[sl][ys, xs]
            pts = pts[np.isfinite(pts).all(1)]
            if not len(pts):
                continue
            nb = tree.query_ball_point(pts.mean(0), r + float(np.ptp(pts, 0).max()))
            others = [j for j in nb if not (owner[j] == i and labs[j] == c)]
            if not others:
                part = at.part[sl][ys[0], xs[0]]
                # a small part painted whole (a screw head inside a painted area) is not a speck
                if share is None or part < 0 or share[part] < 0.5:
                    found.append(pts.mean(0))
    out.add("speck", len(found), "tiny isolated blobs with no other paint within 3 texels in 3D", found)
    for ts in stats:
        stats[ts].pop("_lab", None)
        stats[ts].pop("_small", None)
        stats[ts].pop("_mass", None)
        stats[ts].pop("_at", None)
        stats[ts].pop("_part_painted", None)
        stats[ts].pop("_part_all", None)


def inspect(mesh, atlases: dict[str, Atlas], images: dict, kind: str = "auto", seams: bool = True,
            threshold: float | None = None) -> dict:
    """Check one layer (or one read-back channel) over all its texture sets.

    ``images``: {texture set: PNG path or array}. ``kind``: "auto", "crisp", "soft" or
    "texture" (a read-back colour/grey map: only seams, island borders and pinholes are
    judged, since a finished texture legitimately has every other feature)."""
    from . import verify as V

    out = _Out(mesh)
    stats: dict = {}
    painted: list = []
    arrays, infos = {}, {}
    for ts, src in images.items():
        at = atlases.get(ts)
        if at is None:
            continue
        v, info = _as_float(src)
        if v.shape != (at.res, at.res):
            from PIL import Image

            v = np.asarray(Image.fromarray(v).resize((at.res, at.res), Image.BILINEAR), np.float32)
            info["resampled_from"] = list(v.shape)
        bad = ~np.isfinite(v)
        lo, hi = int((v < -1e-6).sum()), int((v > 1 + 1e-6).sum())
        if bad.any() or lo or hi:
            ys, xs = np.nonzero(bad | (v < -1e-6) | (v > 1 + 1e-6))
            out.add("out_of_range", int(bad.sum()) + lo + hi, "NaN, negative or above-1 values: they clip "
                    "or turn black in Painter", _pos(at, ys[:2000], xs[:2000]))
            v = np.clip(np.nan_to_num(v), 0, 1)
        arrays[ts], infos[ts] = v, info
    k = kind
    if k == "auto":
        k = "texture" if any(i.get("colour") for i in infos.values()) else _classify_all(atlases, arrays)
    for ts, v in arrays.items():
        stats.setdefault(ts, {}).update({kk: vv for kk, vv in infos[ts].items() if kk in ("bits", "colour")})
        ins = atlases[ts].inside_img
        stats[ts]["coverage"] = round(float(v[ins].mean()), 5) if ins.any() else 0.0
        win, vc = _window(atlases[ts], v)
        _checks_image(win, vc, k, out, ts, stats, painted, len(mesh.parts))
    _specks(out, atlases, stats, painted)
    if seams and arrays:
        th = threshold or THRESH[k]
        r = V.seams(mesh, arrays, threshold=th, atlases=atlases)
        if r["breaks"]:
            out.add("seam_break", r["breaks"], f"paint changes by more than {th} across a UV seam "
                    "(beyond its own slope)", [w["pos"] for w in r["worst"]])
        for ts in stats:
            stats[ts]["painted_seam_edges"] = r["painted_seam_edges"]
    return {"ok": not out.issues, "kind": k, "issues": out.issues, "stats": stats}
