"""Reference images, registered to the model: trace on the reference, paint from it.

A reference (a blueprint, a top-down photo, a render of the real thing) is aligned to an
offline view of the model by its silhouette, with no hand-picked point pairs:

1. silhouettes: the model's comes from the renderer's id buffer; the reference's from a
   background estimate (border colour, Otsu threshold, largest component, holes filled);
2. coarse: for each of the 8 axis-aligned orientations (4 rotations x mirror), a similarity
   from image moments; the best silhouette IoU wins (so a mirrored or sideways reference is
   found automatically, and the result says so);
3. fine: a robust (soft-L1) least-squares fit of a similarity or affine map on boundary
   distance fields, both directions, so parts that genuinely differ (a wing swept
   differently, a missing pylon) are down-weighted instead of dragging the fit.

The result maps reference pixels to view pixels. With it a caller can pick / trace on the
reference image (points become 3D surface points via the view), get an overlay to check
the fit, or project the reference onto every texel the view sees (``project_values``),
e.g. to pull a colour-keyed roundel or the dark panel lines straight into a mask.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

# 8 axis-aligned orientations: (rotation quarter turns, mirrored)
ORIENTS = [(k, f) for f in (False, True) for k in range(4)]


def _otsu(v: np.ndarray) -> float:
    hist, edges = np.histogram(v, 256)
    p = hist.astype(np.float64) / max(hist.sum(), 1)
    w = np.cumsum(p)
    mu = np.cumsum(p * edges[:-1])
    mt = mu[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        s = (mt * w - mu) ** 2 / (w * (1 - w))
    return float(edges[int(np.nanargmax(s))])


def silhouette(img: np.ndarray, background=None) -> np.ndarray:
    """Foreground mask of a reference picture on a plain background (alpha if it has one)."""
    a = np.asarray(img)
    if a.ndim == 3 and a.shape[2] == 4 and (a[..., 3] < 250).mean() > 0.05:
        m = a[..., 3] > 127
    else:
        rgb = (a[..., :3] if a.ndim == 3 else np.repeat(a[..., None], 3, 2)).astype(np.float32)
        if background is None:
            b = max(2, min(rgb.shape[:2]) // 50)
            border = np.concatenate([rgb[:b].reshape(-1, 3), rgb[-b:].reshape(-1, 3),
                                     rgb[:, :b].reshape(-1, 3), rgb[:, -b:].reshape(-1, 3)])
            background = np.median(border, 0)
        d = np.linalg.norm(rgb - np.asarray(background, np.float32)[:3], axis=2)
        t = max(_otsu(d), 12.0)
        m = d > t * 0.6
    m = ndimage.binary_closing(m, iterations=2)
    lab, n = ndimage.label(m)
    if n > 1:
        sizes = ndimage.sum(m, lab, range(1, n + 1))
        keep = np.nonzero(sizes >= 0.02 * sizes.max())[0] + 1      # main body + big detached parts
        m = np.isin(lab, keep)
    return ndimage.binary_fill_holes(m)


def _orient_matrix(k: int, flip: bool, w: int, h: int) -> np.ndarray:
    """3x3 map from reference pixels to the reoriented reference frame."""
    M = np.eye(3)
    if flip:
        M = np.array([[-1, 0, w], [0, 1, 0], [0, 0, 1.0]]) @ M
    for _ in range(k):                                    # quarter turn: (x, y) -> (h - y, x)
        M = np.array([[0, -1, h], [1, 0, 0], [0, 0, 1.0]]) @ M
        w, h = h, w
    return M


def _moments(m):
    ys, xs = np.nonzero(m)
    c = np.array([xs.mean(), ys.mean()])
    return c, np.sqrt(len(xs)), np.cov(np.vstack([xs, ys]))


def _warp_mask(m, A, shape):
    """Resample mask m (reference) into a target frame with A: ref px -> target px (3x3)."""
    Ai = np.linalg.inv(A)
    # ndimage works in (row, col): target (y, x) -> source (y', x')
    mat = np.array([[Ai[1, 1], Ai[1, 0]], [Ai[0, 1], Ai[0, 0]]])
    off = np.array([Ai[1, 2], Ai[0, 2]])
    return ndimage.affine_transform(m.astype(np.float32), mat, off, output_shape=shape, order=1) > 0.5


def _iou(a, b):
    u = (a | b).sum()
    return float((a & b).sum() / u) if u else 0.0


def _boundary(m, n=2500, seed=0):
    e = m & ~ndimage.binary_erosion(m)
    ys, xs = np.nonzero(e)
    if len(xs) > n:
        i = np.random.default_rng(seed).choice(len(xs), n, replace=False)
        xs, ys = xs[i], ys[i]
    return np.stack([xs, ys], 1).astype(np.float64) + 0.5


def _dist_field(m):
    e = m & ~ndimage.binary_erosion(m)
    return ndimage.distance_transform_edt(~e)


def register(ref_mask: np.ndarray, view_mask: np.ndarray, mode: str = "similarity",
             orientations=None) -> dict:
    """Align a reference silhouette to a view silhouette.
    Returns {"A": 3x3 ref px -> view px, "iou", "orientation", "boundary_error_px", ...}."""
    from scipy.optimize import least_squares

    hR, wR = ref_mask.shape
    cV, sV, covV = _moments(view_mask)
    best = None
    scores = []
    for k, flip in (orientations or ORIENTS):
        O = _orient_matrix(k, flip, wR, hR)
        ys, xs = np.nonzero(ref_mask)
        p = O @ np.vstack([xs + 0.5, ys + 0.5, np.ones(len(xs))])
        cR = p[:2].mean(1)
        s = sV / np.sqrt(len(xs))
        T = np.array([[s, 0, cV[0] - s * cR[0]], [0, s, cV[1] - s * cR[1]], [0, 0, 1.0]]) @ O
        sc = _iou(_warp_mask(ref_mask, T, view_mask.shape), view_mask)
        scores.append((sc, (k, flip)))
        if best is None or sc > best[0]:
            best = (sc, T, (k, flip))
    iou0, A0, (k, flip) = best
    # a left/right symmetric silhouette cannot tell a mirrored reference apart
    alt = [s for s in scores if s[1][1] != flip]
    ambiguous = bool(alt) and max(s[0] for s in alt) > iou0 - 0.01
    O = _orient_matrix(k, flip, wR, hR)
    # refine: parameters of a map applied after the orientation
    G = A0 @ np.linalg.inv(O)                              # oriented ref -> view
    bR = _boundary(ref_mask)
    bRo = (O @ np.vstack([bR.T, np.ones(len(bR))]))[:2].T
    bV = _boundary(view_mask, seed=1)
    dV = _dist_field(view_mask)
    dR = _dist_field(ref_mask)
    Oi = np.linalg.inv(O)

    def unpack(q):
        if mode == "affine":
            return np.array([[q[0], q[1], q[2]], [q[3], q[4], q[5]], [0, 0, 1.0]])
        s, th, tx, ty = q
        c, si = np.cos(th) * s, np.sin(th) * s
        return np.array([[c, -si, tx], [si, c, ty], [0, 0, 1.0]])

    if mode == "affine":
        q0 = G[:2].reshape(-1)
    else:
        q0 = np.array([np.sqrt(abs(np.linalg.det(G[:2, :2]))), np.arctan2(G[1, 0], G[0, 0]), G[0, 2], G[1, 2]])

    def sample(D, pts):
        return ndimage.map_coordinates(D, [pts[:, 1] - 0.5, pts[:, 0] - 0.5], order=1, mode="nearest")

    def resid(q):
        M = unpack(q)
        fwd = (M @ np.vstack([bRo.T, np.ones(len(bRo))]))[:2].T
        Mi = Oi @ np.linalg.inv(M)
        back = (Mi @ np.vstack([bV.T, np.ones(len(bV))]))[:2].T
        scale = np.sqrt(abs(np.linalg.det(M[:2, :2])))
        return np.concatenate([sample(dV, fwd), sample(dR, back) * scale])

    sol = least_squares(resid, q0, loss="soft_l1", f_scale=3.0, max_nfev=200)
    A = unpack(sol.x) @ O
    warped = _warp_mask(ref_mask, A, view_mask.shape)
    r = np.abs(resid(sol.x))
    return {"A": A, "iou": round(_iou(warped, view_mask), 4), "iou_coarse": round(iou0, 4),
            "orientation": {"quarter_turns": k, "mirrored": bool(flip), "mirror_ambiguous": ambiguous},
            "boundary_error_px": {"median": round(float(np.median(r)), 2),
                                  "p90": round(float(np.percentile(r, 90)), 2)},
            "mismatch_fraction": round(float((r > 6).mean()), 3), "mode": mode}


def apply(A: np.ndarray, pts) -> np.ndarray:
    P = np.asarray(pts, np.float64).reshape(-1, 2)
    return (A @ np.vstack([P.T, np.ones(len(P))]))[:2].T


def warp_image(img: np.ndarray, A: np.ndarray, shape) -> np.ndarray:
    """Reference image (H,W[,C]) resampled into the view frame (float32, 0..1, NaN outside)."""
    a = np.asarray(img, np.float32)
    if a.max() > 1.5:
        a = a / 255.0
    if a.ndim == 2:
        a = a[..., None]
    Ai = np.linalg.inv(A)
    mat = np.array([[Ai[1, 1], Ai[1, 0]], [Ai[0, 1], Ai[0, 0]]])
    off = np.array([Ai[1, 2], Ai[0, 2]])
    out = np.stack([ndimage.affine_transform(a[..., c], mat, off, output_shape=shape, order=1, cval=np.nan)
                    for c in range(a.shape[2])], -1)
    return out


def dark_lines(img: np.ndarray, width_px: float = 3.0) -> np.ndarray:
    """Thin dark lines (panel lines, outlines) of a picture as 0..1 strength: black-hat of
    the luminance over a ``width_px`` scale, normalised by its 99th percentile."""
    a = np.asarray(img, np.float32)
    if a.max() > 1.5:
        a = a / 255.0
    lum = a[..., :3] @ np.array([0.299, 0.587, 0.114], np.float32) if a.ndim == 3 else a
    k = max(3, int(round(width_px * 2)) | 1)
    bh = ndimage.grey_closing(lum, size=(k, k)) - lum
    p = float(np.percentile(bh, 99)) or 1.0
    return np.clip(bh / p, 0, 1)


def project_values(at, dom, cam, depth: np.ndarray, values: np.ndarray, facing_min: float = 0.15,
                   tol: float | None = None) -> np.ndarray:
    """Values of a view-frame image (H, W; NaN = no data) on the texels ``dom`` that the view
    actually sees (depth test against the view's own depth buffer, surface facing the camera).
    Everything else gets 0."""
    P = at.P[dom].astype(np.float64)
    x, y, d = cam.project(P)
    H, W = depth.shape
    xi = np.floor(x).astype(np.int64)
    yi = np.floor(y).astype(np.int64)
    ok = (xi >= 0) & (xi < W) & (yi >= 0) & (yi < H)
    out = np.zeros(len(dom), np.float32)
    k = np.nonzero(ok)[0]
    if not len(k):
        return out
    px_world = 1.0 / cam.scale
    tol = tol if tol is not None else 3.0 * px_world + 1e-4 * at.mesh.diag
    dz = depth[yi[k], xi[k]]
    vis = np.isfinite(dz) & (np.abs(d[k] - dz) <= tol + 2.0 * at.TEXC[dom[k]])
    vis &= (at.NRM[dom[k]] @ (-np.asarray(cam.forward, np.float32))) > facing_min
    k = k[vis]
    # bilinear sample of the value image at the projected point
    fx, fy = x[k] - 0.5, y[k] - 0.5
    x0 = np.clip(np.floor(fx).astype(np.int64), 0, W - 1)
    y0 = np.clip(np.floor(fy).astype(np.int64), 0, H - 1)
    x1, y1 = np.minimum(x0 + 1, W - 1), np.minimum(y0 + 1, H - 1)
    tx, ty = np.clip(fx - x0, 0, 1), np.clip(fy - y0, 0, 1)
    v = (values[y0, x0] * (1 - tx) * (1 - ty) + values[y0, x1] * tx * (1 - ty) +
         values[y1, x0] * (1 - tx) * ty + values[y1, x1] * tx * ty)
    out[k] = np.nan_to_num(v, nan=0.0)
    return out


def colour_key(img: np.ndarray, colour, tol: float = 0.12, soft: float = 0.5) -> np.ndarray:
    """0..1 match of each pixel to a colour (Euclidean RGB distance in 0..1 units): 1 within
    ``tol``, fading to 0 at ``tol * (1 + soft)``."""
    a = np.asarray(img, np.float32)
    if a.max() > 1.5:
        a = a / 255.0
    if isinstance(colour, str):
        h = colour.lstrip("#")
        colour = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    d = np.linalg.norm(a[..., :3] - np.asarray(colour, np.float32)[:3], axis=-1)
    return np.clip(1 - (d - tol) / max(tol * soft, 1e-6), 0, 1).astype(np.float32)
