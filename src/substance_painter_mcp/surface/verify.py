"""Numeric self-checks for compiled layers, so the model does not have to eyeball defects.

seams(): every mesh edge that is a UV seam is sampled from both sides; a painted value
         that differs across the seam is a visible break.
symmetry(): compares each painted texel with the mirror point across a plane.
parts_touched(): which parts a mask lands on (catch overspill such as soot on the fin).
"""
from __future__ import annotations

import numpy as np

from .atlas import Atlas
from .mesh import Mesh


def _load(path):
    from .fields import read_mask

    return read_mask(path)


def _bilinear(img, uv):
    H, W = img.shape
    x = np.clip(uv[:, 0] * W - 0.5, 0, W - 1.001)
    y = np.clip((1 - uv[:, 1]) * H - 0.5, 0, H - 1.001)
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    fx, fy = x - x0, y - y0
    return (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x0 + 1] * fx * (1 - fy) +
            img[y0 + 1, x0] * (1 - fx) * fy + img[y0 + 1, x0 + 1] * fx * fy)


def seam_edges(mesh: Mesh, weld: float | None = None):
    """Arrays for every pair of triangles sharing a 3D edge whose UVs (or texture set) differ:
    f0, f1 (F,), uv0, uv1 (F,2,2) edge endpoints in each triangle's UVs (same 3D order), p (F,2,3)."""
    if getattr(mesh, "_seams", None) is not None:
        return mesh._seams
    weld = mesh.weld_tol(weld)
    key = np.round(mesh.V / weld).astype(np.int64)
    _, wid = np.unique(key, axis=0, return_inverse=True)
    wid = wid.reshape(-1)
    F = wid[mesh.F_v]
    nf = len(F)
    f = np.repeat(np.arange(nf), 3)
    k = np.tile(np.arange(3), nf)
    a = F[f, k]
    b = F[f, (k + 1) % 3]
    lo, hi = np.minimum(a, b), np.maximum(a, b)
    o = np.lexsort((hi, lo))
    lo, hi, f, k, flip = lo[o], hi[o], f[o], k[o], (a > b)[o]
    i = np.nonzero((lo[1:] == lo[:-1]) & (hi[1:] == hi[:-1]))[0]
    f0, k0, r0 = f[i], k[i], flip[i]
    f1, k1, r1 = f[i + 1], k[i + 1], flip[i + 1]
    uv = mesh.tri_uv
    uv0 = np.stack([uv[f0, k0], uv[f0, (k0 + 1) % 3]], 1)
    uv1 = np.stack([uv[f1, k1], uv[f1, (k1 + 1) % 3]], 1)
    sw = r0 != r1
    uv1[sw] = uv1[sw][:, ::-1]
    seam = (mesh.F_mat[f0] != mesh.F_mat[f1]) | (np.abs(uv0 - uv1).max(axis=(1, 2)) > 1e-5)
    tp = mesh.tri_pos
    p = np.stack([tp[f0, k0], tp[f0, (k0 + 1) % 3]], 1)
    mesh._seams = (f0[seam], f1[seam], uv0[seam], uv1[seam], p[seam])
    return mesh._seams


def seams(mesh: Mesh, masks: dict, samples: int = 5, inset: float = 0.25, res: int | None = None,
          threshold: float = 0.5, max_crease: float = 50.0, atlases: dict | None = None,
          per_edge: bool = False):
    """Sample each UV-seam edge from both sides (``inset`` texels inside each triangle).

    Each side is read twice: on the edge itself (bilinear over the island and its gutter,
    what the renderer shows there) and ``inset`` texels in. The inset samples are ``2 * inset`` texels apart on the surface, so a line running along
    or obliquely across a seam differs between them by its own slope. Each side is also
    sampled one texel further in; that within-side change is the allowance, and only the
    difference beyond it counts as a break (``diff``). Without it, crisp thin lines near
    seams read as dozens of breaks that Painter does not show.
    ``masks`` values are file paths or float arrays (H, W) in 0..1.
    Seams on creases sharper than ``max_crease`` degrees are skipped: paint may legitimately
    stop at a hard edge (e.g. a wing's top skin line does not wrap onto the bottom skin).

    With ``atlases``, samples whose texel shows a different 3D point than the seam point
    (UV islands thinner than a texel, very dense meshes) are not judged: the texture cannot
    resolve that spot at this resolution, or thin shells where the sample lands on the other
    skin) are not judged. They are counted as ``unresolved_seam_edges``."""
    from .atlas import face_tiles

    imgs = {k: (_load(v) if isinstance(v, str) else np.asarray(v, np.float32)) for k, v in masks.items()}
    f0, f1, uv0, uv1, p = seam_edges(mesh)
    flat = np.einsum("ij,ij->i", mesh.F_normal[f0], mesh.F_normal[f1]) > np.cos(np.radians(max_crease))
    f0, f1, uv0, uv1, p = f0[flat], f1[flat], uv0[flat], uv1[flat], p[flat]
    t = (np.arange(samples) + 0.5) / samples
    P3 = p[:, None, 0] + (p[:, None, 1] - p[:, None, 0]) * t[None, :, None]           # (E,S,3)
    ftile = face_tiles(mesh)
    # which mask image (and UV shift) serves each face: by material, UDIM tile when keyed so
    targets = []
    for name, img in imgs.items():
        at = (atlases or {}).get(name)
        mat = at.material if at is not None else name.rsplit(".", 1)[0] if name not in mesh.materials else name
        if mat not in mesh.materials:
            continue
        tile = at.tile if at is not None else None
        if tile is None and name != mat:
            u = int(name.rsplit(".", 1)[1]) - 1001
            tile = (u % 10, u // 10)
        targets.append((name, img, mesh.mat_id(mat), tile, at))
    vals, slope, edge, ok = [], [], [], np.ones((len(f0), samples), bool)
    for f, uv in ((f0, uv0), (f1, uv1)):
        pts = uv[:, None, 0] + (uv[:, None, 1] - uv[:, None, 0]) * t[None, :, None]     # (E,S,2)
        c = mesh.tri_uv[f].mean(1)[:, None, :]
        d = c - pts
        d /= np.maximum(np.linalg.norm(d, axis=2, keepdims=True), 1e-12)
        v = np.zeros(pts.shape[:2], np.float32)
        g = np.zeros(pts.shape[:2], np.float32)
        v0 = np.zeros(pts.shape[:2], np.float32)
        mats = mesh.F_mat[f]
        for name, img, mid, tile, at in targets:
            sel = mats == mid
            if tile is not None:
                sel &= (ftile[f, 0] == tile[0]) & (ftile[f, 1] == tile[1])
            if not sel.any():
                continue
            R = img.shape[1]
            q = pts[sel] + d[sel] * (inset / (res or R))
            q = q - np.floor(mesh.tri_uv[f[sel]].mean(1))[:, None, :]           # wrap into the 0..1 tile
            v[sel] = _bilinear(img, q.reshape(-1, 2)).reshape(-1, samples)
            q2 = q + d[sel] * (1.0 / (res or R))
            g[sel] = np.abs(_bilinear(img, q2.reshape(-1, 2)).reshape(-1, samples) - v[sel])
            q0 = pts[sel] - np.floor(mesh.tri_uv[f[sel]].mean(1))[:, None, :]
            v0[sel] = _bilinear(img, q0.reshape(-1, 2)).reshape(-1, samples)
            if at is not None:
                # the atlas has its own resolution: a read-back exported at another size than
                # the atlas is sampled in image texels but looked up in atlas texels
                Ha, Wa = at.pos.shape[:2]
                x = np.clip((q[..., 0] * Wa).astype(int), 0, Wa - 1)
                y = np.clip(((1 - q[..., 1]) * Ha).astype(int), 0, Ha - 1)
                pos = at.pos[y, x]
                tex = at.texel[y, x]
                far = ~(np.linalg.norm(pos - P3[sel], axis=-1) <= 2.0 * np.minimum(tex, 1e30))
                # on thin shells the sample can land on the other skin (within 2 texels but
                # facing the other way): that texel is not this side of the seam
                flip = np.einsum("esc,ec->es", np.nan_to_num(at.nrm[y, x]), mesh.F_normal[f[sel]]) < 0.3
                ok[sel] &= ~(far | flip)
            # a triangle under ~1.5 texels across (bevels, slivers) cannot show a defined
            # value at this resolution: its texels belong to its neighbours as much as to it
            u = mesh.tri_uv[f[sel]] * R
            a2 = np.abs((u[:, 1, 0] - u[:, 0, 0]) * (u[:, 2, 1] - u[:, 0, 1])
                        - (u[:, 1, 1] - u[:, 0, 1]) * (u[:, 2, 0] - u[:, 0, 0]))
            longest = np.linalg.norm(u - np.roll(u, 1, axis=1), axis=2).max(1)
            ok[sel] &= (a2 / np.maximum(longest, 1e-9) >= 1.5)[:, None]
        vals.append(v)
        slope.append(g)
        edge.append(v0)
    # 2 * inset texels apart: allow that much of the steeper side's own slope. A crisp
    # boundary lying on the seam itself passes the inset test badly but reads the same on
    # the edge (where the renderer blends texels and gutter), so a break must show in both.
    allow = 2 * inset * np.maximum(slope[0], slope[1])
    diff = np.minimum(np.maximum(np.abs(vals[0] - vals[1]) - allow, 0), np.abs(edge[0] - edge[1])) * ok
    worst = diff.max(1)
    badi = np.nonzero(worst > threshold)[0]
    badi = badi[np.argsort(-worst[badi])]
    nd = max(0, 3 - int(np.floor(np.log10(max(mesh.diag, 1e-12)))))
    rows = []
    for e in badi[:15]:
        j = int(diff[e].argmax())
        rows.append({"pos": np.round(P3[e, j], nd).tolist(), "diff": round(float(worst[e]), 2),
                     "parts": sorted({mesh.parts[mesh.F_part[f0[e]]], mesh.parts[mesh.F_part[f1[e]]]})})
    painted = (np.maximum(vals[0], vals[1]).max(1) > threshold)
    out = {"seam_edges": int(len(f0)), "painted_seam_edges": int(painted.sum()), "breaks": int(len(badi)),
           "worst": rows}
    if per_edge:   # judged seam edges: their 3D midpoints and the break size of each
        out["edge_mid"], out["edge_diff"] = p.mean(1), worst
    if atlases is not None:
        out["unresolved_seam_edges"] = int((painted & ~ok.all(1)).sum())
    return out


def symmetry(atlases: dict[str, Atlas], masks: dict[str, str], axis: int = 0, threshold: float = 0.5,
             tol: float = 1.5):
    """Fraction of painted texels with no painted texel within ``tol`` of their mirror point."""
    from scipy.spatial import cKDTree

    pts = []
    for k, at in atlases.items():
        if k not in masks:
            continue
        m = _load(masks[k])
        sel = at.inside & (m > threshold)
        pts.append(at.pos[sel])
    if not pts or not sum(len(p) for p in pts):
        return {"painted_texels": 0}
    P = np.vstack(pts).astype(np.float64)
    Q = P.copy()
    Q[:, axis] *= -1
    d, _ = cKDTree(P).query(Q, distance_upper_bound=tol)
    miss = ~np.isfinite(d)
    out = {"painted_texels": int(len(P)), "mirror_missing_fraction": round(float(miss.mean()), 4)}
    if miss.any():
        mp = P[miss]
        out["example_unmirrored_points"] = np.round(mp[np.linspace(0, len(mp) - 1, min(6, len(mp))).astype(int)], 1).tolist()
    return out


def parts_touched(atlases: dict[str, Atlas], masks: dict[str, str], mesh: Mesh, top: int = 8):
    acc = np.zeros(len(mesh.parts))
    for k, at in atlases.items():
        if k not in masks:
            continue
        m = _load(masks[k])
        sel = at.inside
        acc += np.bincount(at.part[sel], weights=m[sel] * at.texel[sel] ** 2, minlength=len(mesh.parts))
    tot = acc.sum()
    if tot <= 0:
        return {}
    order = np.argsort(-acc)[:top]
    return {mesh.parts[i]: round(float(acc[i] / tot), 3) for i in order if acc[i] > 0}


def uv_report(mesh, atlases: dict | None = None) -> dict:
    """UV problems per texture set that hurt a bake or a paint job, with plain-language notes.

    degenerate_faces: zero UV area (bake nothing, smear). overlap: stacked islands (bakes
    and asymmetric paint land on every copy). outside_0_1: faces straddling a tile border.
    density_spread: 95th / 5th percentile of texels per world unit (uneven sharpness)."""
    uv = mesh.UV[mesh.F_t].astype(np.float64)
    p = mesh.V[mesh.F_v].astype(np.float64)
    a_uv = 0.5 * ((uv[:, 1, 0] - uv[:, 0, 0]) * (uv[:, 2, 1] - uv[:, 0, 1])
                  - (uv[:, 1, 1] - uv[:, 0, 1]) * (uv[:, 2, 0] - uv[:, 0, 0]))
    a_3d = 0.5 * np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1)
    tile = np.floor(uv + 1e-9)
    straddle = (tile.max(1) != tile.min(1)).any(1) & ((uv.max(1) - np.floor(uv.min(1))) > 1 + 1e-6).any(1)
    out = {}
    for i, name in enumerate(mesh.materials):
        sel = mesh.F_mat == i
        n = int(sel.sum())
        if not n:
            continue
        real = sel & (a_3d > 1e-12 * max(mesh.diag, 1e-30) ** 2)
        degen = real & (np.abs(a_uv) < 1e-12)
        ok = real & ~degen
        r = {"faces": n, "degenerate_uv_faces": int(degen.sum()), "faces_across_tile_border": int((straddle & sel).sum()),
             "mirrored_uv_share": round(float((a_uv[ok] < 0).sum()) / max(int(ok.sum()), 1), 3)}
        if ok.any():
            dens = np.sqrt(np.abs(a_uv[ok]) / a_3d[ok])
            w = a_3d[ok]
            order = np.argsort(dens)
            cw = np.cumsum(w[order]) / w.sum()
            lo, hi = dens[order][np.searchsorted(cw, 0.05)], dens[order][min(np.searchsorted(cw, 0.95), len(cw) - 1)]
            r["density_spread"] = round(float(hi / max(lo, 1e-30)), 1)
        ats = [a for k, a in (atlases or {}).items() if k == name or k.rsplit(".", 1)[0] == name]
        if ats:
            r["overlap_share"] = round(float(np.mean([a.overlap_fraction for a in ats])), 4)
            r["uv_space_used"] = round(float(np.mean([a.INS.sum() / (a.res * a.res) for a in ats])), 3)
        notes = []
        if r["degenerate_uv_faces"]:
            notes.append(f"{r['degenerate_uv_faces']} faces have no UV area: they bake and paint as smears")
        if r.get("overlap_share", 0) > 0.002:
            notes.append(f"{r['overlap_share']:.1%} of the UV area is stacked: bakes and decals land on every copy")
        if r["faces_across_tile_border"]:
            notes.append(f"{r['faces_across_tile_border']} faces cross a UV tile border")
        if r.get("density_spread", 1) > 4:
            notes.append(f"texel density varies {r['density_spread']}x across the surface: detail will be uneven")
        if r.get("uv_space_used", 1) < 0.35:
            notes.append(f"only {r['uv_space_used']:.0%} of the UV square is used: resolution is wasted")
        r["notes"] = notes
        out[name] = r
    return out
