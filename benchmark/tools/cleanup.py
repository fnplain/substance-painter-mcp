"""Turn hand-traced panel lines into clean drawing primitives.

usage: python3 -I cleanup.py VIEW in1.json[,in2.json...] out.json [--debug out.png] [--no-ridge]

VIEW: top | bottom | side. Uses img/ref_VIEW.png and img/model_VIEW.png for ridge snapping.

Steps
 1. closed shapes -> true ellipse, rounded rectangle, or filleted polygon (best fit wins)
 2. open shapes   -> straight segments (least-squares per segment, exact corners) or smooth curves
 3. near-parallel segments snapped to shared dominant directions (frames, longerons, spars)
 4. straight segments snapped onto the darkest nearby seam in the model relief / reference
 5. endpoints extended or trimmed to meet the nearest line exactly (T-joins, corners)
 6. lines clipped where they run through a hatch; a hatch that only grazes a line is nudged off it
 7. duplicates and crumbs removed
"""
import json, math, os, sys
import numpy as np
import cv2

D = os.path.dirname(os.path.abspath(__file__))
IMG = os.path.join(D, "..", "img")

# ---------------------------------------------------------------- helpers

def resample(P, step=1.0, closed=False):
    P = np.asarray(P, float)
    if closed:
        P = np.vstack([P, P[:1]])
    seg = np.linalg.norm(np.diff(P, axis=0), axis=1)
    L = np.r_[0, np.cumsum(seg)]
    if L[-1] < 1e-9:
        return P[:1]
    n = max(2, int(math.ceil(L[-1] / step)) + 1)
    t = np.linspace(0, L[-1], n)
    out = np.c_[np.interp(t, L, P[:, 0]), np.interp(t, L, P[:, 1])]
    return out[:-1] if closed else out


def polylen(P):
    P = np.asarray(P, float)
    return float(np.linalg.norm(np.diff(P, axis=0), axis=1).sum()) if len(P) > 1 else 0.0


def fit_line(P):
    P = np.asarray(P, float)
    c = P.mean(0)
    _, _, vt = np.linalg.svd(P - c)
    d = vt[0]
    return c, d / np.linalg.norm(d)


def line_isect(c1, d1, c2, d2):
    A = np.array([d1, -d2]).T
    if abs(np.linalg.det(A)) < 1e-9:
        return None
    t = np.linalg.solve(A, c2 - c1)
    return c1 + d1 * t[0]


def proj(c, d, p):
    return c + d * np.dot(p - c, d)


def angle_deg(d):
    a = math.degrees(math.atan2(d[1], d[0])) % 180.0
    return a

# ---------------------------------------------------------------- closed shapes

def ellipse_pts(e, step=1.0):
    (cx, cy), (w, h), ang = e
    a, b = w / 2, h / 2
    per = math.pi * (3 * (a + b) - math.sqrt((3 * a + b) * (a + 3 * b)))
    n = max(24, int(per / step))
    t = np.linspace(0, 2 * math.pi, n, endpoint=False)
    ca, sa = math.cos(math.radians(ang)), math.sin(math.radians(ang))
    x, y = a * np.cos(t), b * np.sin(t)
    return np.c_[cx + x * ca - y * sa, cy + x * sa + y * ca]


def ellipse_err(e, P):
    (cx, cy), (w, h), ang = e
    a, b = max(w / 2, 1e-3), max(h / 2, 1e-3)
    ca, sa = math.cos(math.radians(ang)), math.sin(math.radians(ang))
    q = P - [cx, cy]
    x = q[:, 0] * ca + q[:, 1] * sa
    y = -q[:, 0] * sa + q[:, 1] * ca
    r = np.sqrt((x / a) ** 2 + (y / b) ** 2)
    return float(np.sqrt(np.mean(((r - 1) * np.sqrt(a * b)) ** 2)))


def rrect_pts(rect, r, step=1.0):
    (cx, cy), (w, h), ang = rect
    r = max(0.0, min(r, w / 2 - 0.01, h / 2 - 0.01))
    hw, hh = w / 2 - r, h / 2 - r
    pts = []
    for (sx, sy, a0) in ((1, 1, 0), (-1, 1, 90), (-1, -1, 180), (1, -1, 270)):
        ox, oy = sx * hw, sy * hh
        n = max(2, int(r * math.pi / 2 / step)) if r > 0.3 else 1
        for k in range(n):
            t = math.radians(a0 + 90 * k / max(1, n - 1)) if n > 1 else math.radians(a0 + 45)
            pts.append((ox + r * math.cos(t), oy + r * math.sin(t)))
    pts = np.array(pts)
    ca, sa = math.cos(math.radians(ang)), math.sin(math.radians(ang))
    return np.c_[cx + pts[:, 0] * ca - pts[:, 1] * sa, cy + pts[:, 0] * sa + pts[:, 1] * ca]


def dist_to_poly(P, Q):
    """rms distance of points P to closed polyline Q"""
    Q2 = resample(Q, 0.5, closed=True)
    d = np.sqrt(((P[:, None, :] - Q2[None, :, :]) ** 2).sum(-1)).min(1)
    return float(np.sqrt(np.mean(d ** 2)))


def fillet_polygon(V, r=2.0, step=1.0):
    V = np.asarray(V, float)
    n = len(V)
    out = []
    for i in range(n):
        p0, p1, p2 = V[i - 1], V[i], V[(i + 1) % n]
        a, b = p0 - p1, p2 - p1
        la, lb = np.linalg.norm(a), np.linalg.norm(b)
        if la < 1e-6 or lb < 1e-6:
            continue
        a, b = a / la, b / lb
        cosang = float(np.clip(np.dot(a, b), -1, 1))
        ang = math.acos(cosang)
        if ang > math.radians(165):
            out.append(p1)
            continue
        rr = min(r, 0.35 * la * math.tan(ang / 2), 0.35 * lb * math.tan(ang / 2))
        t = rr / math.tan(ang / 2)
        s, e = p1 + a * t, p1 + b * t
        bis = (a + b) / np.linalg.norm(a + b)
        c = p1 + bis * (rr / math.sin(ang / 2))
        a0 = math.atan2(*(s - c)[::-1])
        a1 = math.atan2(*(e - c)[::-1])
        da = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
        k = max(2, int(abs(da) * rr / step) + 1)
        for j in range(k):
            tt = a0 + da * j / (k - 1)
            out.append(c + rr * np.array([math.cos(tt), math.sin(tt)]))
    return np.array(out)


def clean_closed(P):
    P = np.asarray(P, float)
    Pd = resample(P, 1.0, closed=True)
    cands = []
    if len(Pd) >= 6:
        e = cv2.fitEllipse(Pd.astype(np.float32))
        if min(e[1]) > 1.0:
            err = ellipse_err(e, Pd)
            cands.append((err, "ellipse", ellipse_pts(e), {"ellipse": [list(e[0]), list(e[1]), e[2]]}))
    rect = cv2.minAreaRect(Pd.astype(np.float32))
    (w, h) = rect[1]
    if w > 1 and h > 1:
        A = abs(cv2.contourArea(Pd.astype(np.float32)))
        r = math.sqrt(max(0.0, (w * h - A) / (4 - math.pi)))
        Q = rrect_pts(rect, r)
        cands.append((dist_to_poly(Pd, Q), "rrect", Q, {"radius": round(r, 2)}))
    V = cv2.approxPolyDP(Pd.astype(np.float32), 1.0, True)[:, 0, :]
    if len(V) >= 3:
        Q = fillet_polygon(V, 1.5)
        cands.append((dist_to_poly(Pd, Q) + 0.15, "poly", Q, {"vertices": len(V)}))  # small bias to primitives
    cands.sort(key=lambda c: c[0])
    # prefer a primitive when it is nearly as good
    best = cands[0]
    for c in cands:
        if c[1] in ("ellipse", "rrect") and c[0] <= max(0.75, best[0] * 1.35):
            best = c
            break
    return best

# ---------------------------------------------------------------- open shapes

def clean_open(P):
    """returns ('lines', [ (c,d,t0,t1) ...]) or ('curve', pts)"""
    Pd = resample(P, 0.5)
    if len(Pd) < 3:
        return "lines", [segment_from(Pd)]
    V = cv2.approxPolyDP(Pd.astype(np.float32), 0.9, False)[:, 0, :]
    # map vertices back to indices
    idx = [int(np.argmin(((Pd - v) ** 2).sum(1))) for v in V]
    idx = sorted(set(idx))
    if idx[0] != 0:
        idx = [0] + idx
    if idx[-1] != len(Pd) - 1:
        idx.append(len(Pd) - 1)
    nseg = len(idx) - 1
    seglen = [polylen(Pd[idx[i]:idx[i + 1] + 1]) for i in range(nseg)]
    if nseg > 5 and np.median(seglen) < 12:
        # a genuine curve: smooth it
        sm = Pd.copy()
        k = 7
        for _ in range(2):
            pad = np.r_[np.repeat(sm[:1], k, 0), sm, np.repeat(sm[-1:], k, 0)]
            ker = np.ones(2 * k + 1) / (2 * k + 1)
            sm = np.c_[np.convolve(pad[:, 0], ker, "valid"), np.convolve(pad[:, 1], ker, "valid")]
            sm[0], sm[-1] = Pd[0], Pd[-1]
        return "curve", resample(sm, 2.0)
    segs = []
    for i in range(nseg):
        part = Pd[idx[i]:idx[i + 1] + 1]
        segs.append(segment_from(part))
    return "lines", segs


def segment_from(part):
    c, d = fit_line(part)
    if np.dot(part[-1] - part[0], d) < 0:
        d = -d
    t0 = float(np.dot(part[0] - c, d))
    t1 = float(np.dot(part[-1] - c, d))
    return [c, d, t0, t1]


def rebuild_vertices(segs):
    """consecutive fitted lines -> polyline vertices with exact corners"""
    pts = [segs[0][0] + segs[0][1] * segs[0][2]]
    for i in range(len(segs) - 1):
        c1, d1, _, t1 = segs[i]
        c2, d2, t2, _ = segs[i + 1]
        e1, s2 = c1 + d1 * t1, c2 + d2 * t2
        ang = math.degrees(math.acos(min(1, abs(float(np.dot(d1, d2))))))
        X = line_isect(c1, d1, c2, d2) if ang > 8 else None
        if X is None or np.linalg.norm(X - e1) > 6 or np.linalg.norm(X - s2) > 6:
            X = (e1 + s2) / 2
        pts.append(X)
    c, d, _, t1 = segs[-1]
    pts.append(c + d * t1)
    return np.array(pts)

# ---------------------------------------------------------------- ridge map

def ridge_maps(view):
    out = {}
    for name in ("model", "ref"):
        p = os.path.join(IMG, f"{name}_{view}.png")
        if not os.path.exists(p):
            continue
        g = cv2.cvtColor(cv2.imread(p), cv2.COLOR_BGR2GRAY)
        g = cv2.createCLAHE(3.0, (8, 8)).apply(g)
        bh = cv2.morphologyEx(g, cv2.MORPH_BLACKHAT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))).astype(np.float32)
        bh = cv2.GaussianBlur(bh, (0, 0), 0.7)
        out[name] = np.clip(bh / (np.percentile(bh, 99.5) + 1e-3), 0, 1)
    return out


def ridge_map(view):
    maps = []
    for name, wgt in (("model", 1.0), ("ref", 0.8)):
        p = os.path.join(IMG, f"{name}_{view}.png")
        if not os.path.exists(p):
            continue
        g = cv2.cvtColor(cv2.imread(p), cv2.COLOR_BGR2GRAY)
        g = cv2.createCLAHE(3.0, (8, 8)).apply(g)
        bh = cv2.morphologyEx(g, cv2.MORPH_BLACKHAT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))).astype(np.float32)
        bh = cv2.GaussianBlur(bh, (0, 0), 0.7)
        s = np.percentile(bh, 99.5) + 1e-3
        maps.append(np.clip(bh / s, 0, 1) * wgt)
    if not maps:
        return None
    return np.maximum.reduce(maps)


def sample(M, pts):
    return cv2.remap(M, pts[:, 0].astype(np.float32).reshape(-1, 1) - 0.5,
                     pts[:, 1].astype(np.float32).reshape(-1, 1) - 0.5,
                     cv2.INTER_LINEAR, borderValue=0).ravel()


def ridge_snap(seg, maps, mode="auto", max_end=1.5):
    """move a straight segment onto the darkest nearby seam. Each END moves at most max_end px.
    mode: auto (model seam if the model shows one here, else reference), model, none"""
    if mode == "none" or not maps:
        return seg, 0.0
    c, d, t0, t1 = seg
    L = t1 - t0
    if L < 8:
        return seg, 0.0
    M = None
    if "model" in maps:
        mm = maps["model"]
        n0 = np.array([-d[1], d[0]])
        ts0 = np.linspace(t0 + 1.5, t1 - 1.5, max(4, int(L)))
        best_m = max(sample(mm, c[None, :] + n0[None, :] * o + d[None, :] * ts0[:, None]).mean()
                     for o in np.arange(-max_end, max_end + 0.01, 0.25))
        if best_m > 0.22 or mode == "model":
            M = mm
    if M is None:
        if mode == "model" or "ref" not in maps:
            return seg, 0.0
        M = maps["ref"] * 0.8
    max_off = max_end
    n = np.array([-d[1], d[0]])
    ts = np.linspace(t0 + 1.5, t1 - 1.5, max(4, int(L)))
    base = c[None, :] + d[None, :] * ts[:, None]
    best = (sample(M, base).mean(), 0.0, 0.0)
    cur = best[0]
    rmax = math.degrees(math.atan2(max_end, L / 2))
    for rot in np.linspace(-rmax, rmax, 7):
        rr = math.radians(rot)
        dd = np.array([d[0] * math.cos(rr) - d[1] * math.sin(rr), d[0] * math.sin(rr) + d[1] * math.cos(rr)])
        for off in np.arange(-max_off, max_off + 0.01, 0.25):
            pts = c[None, :] + n[None, :] * off + dd[None, :] * (ts - (t0 + t1) / 2)[:, None] + d[None, :] * (t0 + t1) / 2
            s = sample(M, pts).mean() - 0.01 * abs(off)
            if abs(off) + abs(math.sin(rr)) * L / 2 > max_end + 1e-6:
                continue
            if s > best[0]:
                best = (s, off, rot)
    if best[0] > max(0.12, cur * 1.25):
        s, off, rot = best
        rr = math.radians(rot)
        dd = np.array([d[0] * math.cos(rr) - d[1] * math.sin(rr), d[0] * math.sin(rr) + d[1] * math.cos(rr)])
        mid = c + d * (t0 + t1) / 2 + n * off
        return [mid, dd, -(L / 2), L / 2], off
    return seg, 0.0

# ---------------------------------------------------------------- direction snapping

def snap_directions(all_segs, tol=1.5, max_end=1.0):
    long = [(angle_deg(s[1]), s[3] - s[2]) for s in all_segs if s[3] - s[2] > 15]
    if not long:
        return 0
    hist = np.zeros(1800)
    for a, L in long:
        hist[int(a * 10) % 1800] += L
    hist = np.convolve(np.r_[hist[-30:], hist, hist[:30]], np.ones(15), "same")[30:-30]
    centres = []
    h = hist.copy()
    while True:
        i = int(np.argmax(h))
        if h[i] < 60:
            break
        centres.append(i / 10.0)
        for j in range(i - 40, i + 41):
            h[j % 1800] = 0
    centres += [0.0, 90.0]
    n = 0
    for s in all_segs:
        a = angle_deg(s[1])
        best = None
        for cA in centres:
            diff = (a - cA + 90) % 180 - 90
            L = s[3] - s[2]
            if abs(diff) <= tol and abs(math.sin(math.radians(diff))) * L / 2 <= max_end and (best is None or abs(diff) < abs(best[1])):
                best = (cA, diff)
        if best and abs(best[1]) > 1e-3:
            c, d, t0, t1 = s
            mid = c + d * (t0 + t1) / 2
            r = math.radians(best[0])
            nd = np.array([math.cos(r), math.sin(r)])
            if np.dot(nd, d) < 0:
                nd = -nd
            L = t1 - t0
            s[0], s[1], s[2], s[3] = mid, nd, -L / 2, L / 2
            n += 1
    return n

def unify_collinear(line_groups, orig, ang_tol=0.6, off_tol=1.0):
    """pieces of one straight seam (same original line) end up on exactly one line"""
    items = []
    for sh in line_groups:
        for i, seg in enumerate(sh["segs"]):
            o = orig[id(sh)][i]
            if o[3] - o[2] < 4:
                continue
            items.append((sh, i, o))
    used = set(); groups = 0
    for a in range(len(items)):
        if a in used:
            continue
        sha, ia, oa = items[a]
        ca, da = np.asarray(oa[0]), np.asarray(oa[1])
        grp = [a]
        for b in range(a + 1, len(items)):
            if b in used:
                continue
            shb, ib, ob = items[b]
            cb, db = np.asarray(ob[0]), np.asarray(ob[1])
            if math.degrees(math.acos(min(1, abs(float(np.dot(da, db)))))) > ang_tol:
                continue
            nrm = np.array([-da[1], da[0]])
            if abs(float(np.dot(cb - ca, nrm))) > off_tol:
                continue
            grp.append(b)
        if len(grp) < 2:
            continue
        groups += 1
        # length-weighted average of the snapped lines
        segs = [items[g][0]["segs"][items[g][1]] for g in grp]
        W = np.array([s_[3] - s_[2] for s_ in segs])
        D0 = np.asarray(segs[0][1])
        Ds = np.array([np.asarray(s_[1]) * (1 if np.dot(s_[1], D0) >= 0 else -1) for s_ in segs])
        Dm = (Ds * W[:, None]).sum(0); Dm /= np.linalg.norm(Dm)
        Cm = (np.array([np.asarray(s_[0]) + np.asarray(s_[1]) * (s_[2] + s_[3]) / 2 for s_ in segs]) * W[:, None]).sum(0) / W.sum()
        for g in grp:
            sh, i, _ = items[g]
            c, d, t0, t1 = sh["segs"][i]
            p0, p1 = np.asarray(c) + np.asarray(d) * t0, np.asarray(c) + np.asarray(d) * t1
            q0, q1 = proj(Cm, Dm, p0), proj(Cm, Dm, p1)
            dd = q1 - q0; L = np.linalg.norm(dd)
            if L < 1e-6:
                continue
            dd /= L
            sh["segs"][i] = [q0, dd, 0.0, L]
            used.add(g)
    return groups

# ---------------------------------------------------------------- joins

def seg_list(shapes, skip=None):
    out = []
    for k, sh in enumerate(shapes):
        if k == skip:
            continue
        P = sh["pts"]
        rng = range(len(P)) if sh["closed"] else range(len(P) - 1)
        for i in rng:
            a, b = P[i], P[(i + 1) % len(P)]
            out.append((k, i, a, b))
    return out


def ray_hit(E, D, segs, back=4.0, fwd=6.0):
    best = None
    for (k, i, a, b) in segs:
        v = b - a
        A = np.array([D, -v]).T
        det = np.linalg.det(A)
        if abs(det) < 1e-9:
            continue
        t, u = np.linalg.solve(A, a - E)
        L = np.linalg.norm(v)
        if -0.02 <= u <= 1.02 and -back <= t <= fwd:
            ang = abs(float(np.dot(D, v / L)))
            if ang > 0.97:  # nearly parallel: not a join target
                continue
            if best is None or abs(t) < abs(best[0]):
                best = (t, E + D * t, k)
    return best


def join_endpoints(shapes, tol_fwd=6.0, tol_back=4.0):
    n_ext = n_trim = n_ep = 0
    for k, sh in enumerate(shapes):
        if sh["closed"] or len(sh["pts"]) < 2:
            continue
        for end in (0, -1):
            P = sh["pts"]
            E = P[end]
            Q = P[1] if end == 0 else P[-2]
            # direction from the last ~4 px
            j = 1
            while j < len(P) - 1 and np.linalg.norm(P[(j if end == 0 else -1 - j)] - E) < 4:
                j += 1
            Q = P[j] if end == 0 else P[-1 - j]
            D = E - Q
            if np.linalg.norm(D) < 1e-6:
                continue
            D = D / np.linalg.norm(D)
            others = seg_list(shapes, skip=k)
            # same shape, far segments (e.g. a line closing on itself)
            hit = ray_hit(E, D, others, tol_back, tol_fwd)
            if hit:
                t, X, kk = hit
                if abs(t) > 0.15:
                    if t > 0:
                        n_ext += 1
                    else:
                        n_trim += 1
                    if end == 0:
                        sh["pts"] = np.vstack([X, P[1:]]) if t < 0 or len(P) > 2 else np.vstack([X, P[1:]])
                    else:
                        sh["pts"] = np.vstack([P[:-1], X])
                continue
            # endpoint to endpoint
            bestE = None
            for kk, o in enumerate(shapes):
                if kk == k or o["closed"]:
                    continue
                for oe in (0, -1):
                    dd = np.linalg.norm(o["pts"][oe] - E)
                    if dd < 4.0 and (bestE is None or dd < bestE[0]):
                        bestE = (dd, kk, oe)
            if bestE and bestE[0] > 0.1:
                _, kk, oe = bestE
                X = (E + shapes[kk]["pts"][oe]) / 2
                if end == 0:
                    sh["pts"][0] = X
                else:
                    sh["pts"][-1] = X
                shapes[kk]["pts"][oe] = X
                n_ep += 1
    return n_ext, n_trim, n_ep

# ---------------------------------------------------------------- hatch vs line conflicts

def resolve_hatches(shapes, max_area=6000):
    moved = clipped = 0
    hatches = [k for k, s in enumerate(shapes) if s["closed"] and (s.get("kind") == "keepout" or abs(cv2.contourArea(s["pts"].astype(np.float32))) < max_area)]
    for h in hatches:
        H = shapes[h]["pts"].astype(np.float32)
        rect = cv2.minAreaRect(H)
        half_minor = min(rect[1]) / 2
        for k, s in enumerate(shapes):
            if s["closed"] or k == h:
                continue
            P = resample(s["pts"], 0.5)
            inside = np.array([cv2.pointPolygonTest(H, (float(x), float(y)), True) for x, y in P])
            if not (inside > 0.3).any():
                continue
            depth = inside.max()
            if depth < 0.45 * half_minor and shapes[h].get("kind") != "keepout" and shapes[h].get("prim") in ("ellipse", "rrect", "poly"):
                # nudge the hatch off the line: along the line normal, away from it
                i = int(np.argmax(inside))
                c, d = fit_line(P[max(0, i - 6): i + 7])
                n = np.array([-d[1], d[0]])
                cen = np.array(rect[0])
                side = np.sign(np.dot(cen - P[i], n)) or 1.0
                shapes[h]["pts"] = shapes[h]["pts"] + n * side * (depth + 1.2)
                H = shapes[h]["pts"].astype(np.float32)
                moved += 1
            else:
                # clip the line where it runs through the hatch
                keep = inside <= 0.0
                pieces, cur = [], []
                for p, kp in zip(P, keep):
                    if kp:
                        cur.append(p)
                    elif cur:
                        pieces.append(np.array(cur)); cur = []
                if cur:
                    pieces.append(np.array(cur))
                pieces = [pc for pc in pieces if polylen(pc) > 3]
                s["pts"] = pieces[0] if pieces else np.zeros((0, 2))
                for pc in pieces[1:]:
                    shapes.append({**{kk: vv for kk, vv in s.items() if kk != "pts"}, "pts": pc})
                clipped += 1
    return moved, clipped

# ---------------------------------------------------------------- dedupe

def dedupe(shapes, dist=1.4):
    removed = 0
    opens = [k for k, s in enumerate(shapes) if not s["closed"] and len(s["pts"]) >= 2]
    dead = set()
    for a in opens:
        if a in dead:
            continue
        Pa = resample(shapes[a]["pts"], 1.0)
        for b in opens:
            if b == a or b in dead:
                continue
            Pb = resample(shapes[b]["pts"], 1.0)
            if polylen(Pb) > polylen(Pa):
                continue
            d = np.sqrt(((Pb[:, None, :] - Pa[None, :, :]) ** 2).sum(-1)).min(1)
            if (d < dist).mean() > 0.8:
                dead.add(b)
                removed += 1
    return [s for k, s in enumerate(shapes) if k not in dead], removed

# ---------------------------------------------------------------- main

def main():
    a = sys.argv[1:]
    dbg = None
    use_ridge = "--no-ridge" not in a
    a = [x for x in a if x != "--no-ridge"]
    if "--debug" in a:
        i = a.index("--debug"); dbg = a[i + 1]; del a[i:i + 2]
    view, ins, out = a[0], a[1].split(","), a[2]
    raw = []
    for f in ins:
        d = json.load(open(f))
        raw += d["shapes"]
    M = ridge_maps(view) if use_ridge else {}
    stats = {"in": len(raw), "ellipse": 0, "rrect": 0, "poly": 0, "lines": 0, "curve": 0,
             "snapped": 0, "dir_snapped": 0}
    shapes = []
    line_groups = []
    for s in raw:
        P = np.asarray(s["points"], float)
        if len(P) < 2:
            continue
        if s.get("closed"):
            if len(P) < 3:
                continue
            if s.get("fit") == "poly":
                V = cv2.approxPolyDP(resample(P, 1.0, closed=True).astype(np.float32), 0.8, True)[:, 0, :]
                err, prim, Q, info = 0.0, "poly", fillet_polygon(V, float(s.get("fillet", 1.0))), {"vertices": len(V)}
            elif s.get("fit") == "raw":
                err, prim, Q, info = 0.0, "poly", resample(P, 1.0, closed=True), {}
            else:
                err, prim, Q, info = clean_closed(P)
            stats[prim] += 1
            shapes.append({"pts": Q, "closed": True, "prim": prim, "kind": s.get("kind"), "note": s.get("note", ""),
                           "side": s.get("side", "both"), "fit_err": round(err, 2), **info})
        else:
            typ, val = clean_open(P)
            stats[typ] += 1
            if typ == "curve":
                shapes.append({"pts": val, "closed": False, "prim": "curve", "kind": s.get("kind"), "note": s.get("note", ""), "side": s.get("side", "both")})
            else:
                sh = {"segs": val, "closed": False, "prim": "lines", "kind": s.get("kind"), "note": s.get("note", ""),
                      "snap": s.get("snap", "auto") if s.get("snap") is not False else "none", "side": s.get("side", "both")}
                shapes.append(sh)
                line_groups.append(sh)
    # ridge snap then shared directions
    orig = {id(sh): [list(x) for x in sh["segs"]] for sh in line_groups}
    for sh in line_groups:
        new = []
        for seg in sh["segs"]:
            s2, off = ridge_snap(seg, M, sh.get("snap", "auto"))
            if off:
                stats["snapped"] += 1
            new.append(s2)
        sh["segs"] = new
    stats["dir_snapped"] = snap_directions([s for sh in line_groups for s in sh["segs"]])
    stats["collinear_groups"] = unify_collinear(line_groups, orig)
    for sh in line_groups:
        sh["pts"] = rebuild_vertices(sh["segs"])
        del sh["segs"]
    shapes = [s for s in shapes if len(s["pts"]) >= 2 and (s["closed"] or polylen(s["pts"]) > 3)]
    stats["hatch_moved"], stats["hatch_clipped"] = resolve_hatches(shapes)
    shapes = [s for s in shapes if len(s["pts"]) >= 2]
    stats["extended"], stats["trimmed"], stats["ends_merged"] = join_endpoints(shapes)
    shapes, stats["duplicates_removed"] = dedupe(shapes)
    shapes = [s for s in shapes if (s["closed"] or polylen(s["pts"]) > 3) and s.get("kind") != "keepout"]
    stats["out"] = len(shapes)
    res = {"view": view, "shapes": [{"points": [[round(float(x), 2), round(float(y), 2)] for x, y in s["pts"]],
                                     "closed": s["closed"], "prim": s["prim"], "kind": s.get("kind"), "side": s.get("side", "both"),
                                     "note": s.get("note", "")} for s in shapes], "stats": stats}
    json.dump(res, open(out, "w"))
    print(json.dumps(stats))
    if dbg:
        base = cv2.imread(os.path.join(IMG, f"ref_{view}.png"))
        z = 3
        big = cv2.resize(base, None, fx=z, fy=z, interpolation=cv2.INTER_CUBIC)
        for s in raw:
            p = (np.asarray(s["points"]) * z).astype(np.int32)
            cv2.polylines(big, [p], bool(s.get("closed")), (0, 0, 255), 1, cv2.LINE_AA)
        for s in shapes:
            p = (s["pts"] * z).astype(np.int32)
            cv2.polylines(big, [p], s["closed"], (0, 200, 0), 1, cv2.LINE_AA)
        cv2.imwrite(dbg, big)


if __name__ == "__main__":
    main()
