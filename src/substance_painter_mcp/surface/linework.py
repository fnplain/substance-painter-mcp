"""Make traced line work behave like real seams: every line ends on another line or on an
edge of the model, and the same seam seen from two views is one line, not two.

Why it is needed. Lines are traced view by view. Each view sees only part of a seam, and
each view is registered to the model with a small error, so the raw chains have three
systematic defects (not random noise):

  dangling ends   a seam that runs around a body is cut where the view stops seeing it
  near doubles    the next view traces the same seam again, shifted by its own error
  orphans         crumbs left over from tracing and joining

``repair`` fixes the cause instead of the cases:

  1. each chain gets a *section plane* (the plane through the line that contains the
     surface normal); straight seams and seams around a body are both plane sections
  2. chains from different views that lie on (almost) the same section, without
     overlapping each other, are the same seam: they are snapped onto one shared plane
  3. every free end is walked forward over the surface inside its plane until it meets
     another line or a hard edge of the model; if it meets nothing, nothing is added
  4. exact doubles that remain are trimmed, orphans dropped

``audit`` measures the same defects, so a build can be refused before anyone sees it.
All tolerances are relative to the model's size.
"""
from __future__ import annotations

import math

import numpy as np

from . import edges as E
from . import fields as F


# --------------------------------------------------------------------------------------
class Surface:
    """Dense surface samples (every valid texel of every atlas) for snapping and walking."""

    def __init__(self, mesh, atlases):
        from scipy.spatial import cKDTree

        self.mesh = mesh
        self.diag = mesh.diag
        self.P = np.vstack([a.P for a in atlases.values()]).astype(np.float64)
        self.N = np.vstack([a.NRM for a in atlases.values()]).astype(np.float64)
        # 6 M texels on the jet: an unbalanced, non-compacted tree builds in half the time
        self.tree = cKDTree(self.P, balanced_tree=False, compact_nodes=False)
        self.texel = float(np.median([a.tex_med for a in atlases.values()]))
        fe = E.feature_edges(mesh, 40.0, "any", boundary=True, respect_smoothing=True)
        self.edge_pts = F.Samples(fe, max(self.texel, 1e-4 * self.diag)).S
        self.edge_tree = cKDTree(self.edge_pts) if len(self.edge_pts) else None

    def snap(self, q, n_hint, reach):
        """Project q onto the surface near it (height along the local normal only).
        Returns (point, normal) or None when no surface with a compatible normal is near."""
        d, j = self.tree.query(q, k=8, distance_upper_bound=reach)
        ok = np.isfinite(d)
        if not ok.any():
            return None
        j, d = j[ok], d[ok]
        nn = self.N[j]
        if n_hint is not None:
            keep = nn @ n_hint > 0.2
            if not keep.any():
                return None
            j, d, nn = j[keep], d[keep], nn[keep]
        w = 1.0 / (d + 0.25 * self.texel)
        n = (nn * w[:, None]).sum(0)
        n /= max(np.linalg.norm(n), 1e-12)
        h = float((((self.P[j] - q) @ n) * w).sum() / w.sum())
        return q + n * h, n

    def near_edge(self, p, tol, n=None):
        """True at a hard edge or open border of the mesh, and (given the local normal n)
        where another surface cuts through this one: parts that interpenetrate, like a wing
        through a fuselage, have no shared mesh edge but a seam still ends there."""
        if self.edge_tree is not None and self.edge_tree.query(p)[0] < tol:
            return True
        if n is not None:
            js = self.tree.query_ball_point(p, tol)
            if len(js) and (self.N[js] @ n < 0.5).mean() > 0.15:
                return True
        return False


# --------------------------------------------------------------------------------------
def _arr(c):
    P = np.asarray(c["points"], np.float64).reshape(-1, 3)
    N = c.get("normals")
    if N is None or any(n is None for n in N):
        N = None
    else:
        N = np.asarray(N, np.float64).reshape(-1, 3)
    return P, N


def _length(P):
    return float(np.linalg.norm(np.diff(P, axis=0), axis=1).sum()) if len(P) > 1 else 0.0


def _resample(P, N, step):
    """Even arc-length resampling (keeps both ends)."""
    seg = np.linalg.norm(np.diff(P, axis=0), axis=1)
    cum = np.concatenate([[0], np.cumsum(seg)])
    if cum[-1] <= 0:
        return P[:1], (None if N is None else N[:1])
    n = max(2, int(round(cum[-1] / step)) + 1)
    s = np.linspace(0, cum[-1], n)
    out = np.stack([np.interp(s, cum, P[:, k]) for k in range(3)], 1)
    if N is None:
        return out, None
    nn = np.stack([np.interp(s, cum, N[:, k]) for k in range(3)], 1)
    nn /= np.maximum(np.linalg.norm(nn, axis=1, keepdims=True), 1e-12)
    return out, nn


class Line:
    __slots__ = ("P", "N", "closed", "src", "m", "off", "planar", "turn", "L", "meta")

    def __init__(self, P, N, closed, src, meta=None):
        self.P, self.N, self.closed, self.src, self.meta = P, N, closed, src, meta or {}
        self.describe()

    def describe(self):
        """Section plane of the chain: unit normal m, offset, whether the chain is planar,
        and how far the surface normal turns along it.

        A curved chain defines its plane by its own points (least-squares fit). A straight
        chain does not, so its plane is the one that contains the line and the surface
        normal. (tangent x normal alone is wrong on tapered bodies: around a cone it tilts
        the plane by the taper angle and the seam would spiral.)"""
        P, N = self.P, self.N
        self.L = _length(P)
        self.m, self.off, self.planar, self.turn = None, 0.0, False, 0.0
        if N is None or len(P) < 3 or self.L <= 0:
            return
        c0 = P.mean(0)
        _, sv, vt = np.linalg.svd(P - c0, full_matrices=False)
        step = float(np.median(np.linalg.norm(np.diff(P, axis=0), axis=1)))
        sv = sv / np.sqrt(len(P))
        if sv[1] > max(4.0 * sv[2], 0.75 * step):
            m = vt[2]
        else:
            t = P[-1] - P[0]
            t /= max(np.linalg.norm(t), 1e-12)
            m = np.cross(t, N.mean(0))
            if np.linalg.norm(m) < 0.3:
                return
            m /= np.linalg.norm(m)
        dev = (P - c0) @ m
        self.m, self.off = m, float(c0 @ m)
        self.planar = bool(np.abs(dev).max() < max(0.01 * self.L, 1.0 * step))
        self.turn = float(np.degrees(np.arccos(np.clip(N[0] @ N[-1], -1, 1))))


def _lines(chains, step):
    out = []
    for c in chains:
        P, N = _arr(c)
        if len(P) < 2:
            continue
        closed = bool(c.get("closed"))
        if closed and np.linalg.norm(P[0] - P[-1]) > 1e-9:
            P = np.vstack([P, P[:1]])
            N = None if N is None else np.vstack([N, N[:1]])
        P, N = _resample(P, N, step)
        out.append(Line(P, N, closed, c.get("src"), {"id": len(out)}))
    return out


def _to_chains(lines):
    out = []
    for ln in lines:
        P, N = ln.P, ln.N
        if ln.closed and len(P) > 2:
            P, N = P[:-1], (None if N is None else N[:-1])
        c = {"points": P.tolist(), "closed": bool(ln.closed)}
        if N is not None:
            c["normals"] = N.tolist()
        if ln.src is not None:
            c["src"] = ln.src
        if "id" in ln.meta:
            c["from"] = ln.meta["id"]
        out.append(c)
    return out


class _Index:
    """All line samples with owner and arc index, for hit tests."""

    def __init__(self, lines):
        from scipy.spatial import cKDTree

        self.own = np.concatenate([np.full(len(l.P), i) for i, l in enumerate(lines)]) if lines else np.zeros(0, int)
        self.idx = np.concatenate([np.arange(len(l.P)) for l in lines]) if lines else np.zeros(0, int)
        self.pts = np.vstack([l.P for l in lines]) if lines else np.zeros((0, 3))
        # rebuilt after every extension: build speed matters more than query speed here
        self.tree = cKDTree(self.pts, balanced_tree=False, compact_nodes=False) if len(self.pts) else None

    def others(self, p, r, me=None, me_idx=None, guard=0):
        """Samples within r of p that belong to another line, or to this line but more than
        ``guard`` samples away from index me_idx. Returns (distance, sample id) or None."""
        if self.tree is None:
            return None
        js = self.tree.query_ball_point(p, r)
        best = None
        for j in js:
            if self.own[j] == me and (me_idx is None or abs(self.idx[j] - me_idx) <= guard):
                continue
            d = float(np.linalg.norm(self.pts[j] - p))
            if best is None or d < best[0]:
                best = (d, j)
        return best


# --------------------------------------------------------------------------------------
def free_ends(lines, surf: Surface, tol):
    """Ends of open lines that touch neither another line nor a hard edge / border."""
    ix = _Index(lines)
    guard = 6
    out = []
    for i, ln in enumerate(lines):
        if ln.closed:
            continue
        for e in (0, len(ln.P) - 1):
            if ix.others(ln.P[e], tol, i, e, guard) is not None:
                continue
            if surf.near_edge(ln.P[e], tol, None if ln.N is None else ln.N[e]):
                continue
            if ln.N is not None and len(ln.P) > 3 and _surface_stops(surf, ln, e, tol):
                continue
            out.append((i, e))
    return out


def _surface_stops(surf: Surface, ln, e, tol):
    """True when the surface this line lies on does not continue past end e: it dives under
    another part or meets a border that is not a marked feature edge."""
    k = min(3, len(ln.P) - 1)
    t = ln.P[e] - ln.P[k if e == 0 else -1 - k]
    t /= max(np.linalg.norm(t), 1e-12)
    reach = max(0.75 * tol, 3.0 * surf.texel)       # never finer than the sampling
    return all(surf.snap(ln.P[e] + t * d, ln.N[e], reach) is None for d in (tol, 2 * tol, 4 * tol))


def _merge_views(lines, surf, reg_tol, log):
    """Snap chains from different views that lie on nearly the same section plane (and do
    not run side by side) onto one shared plane."""
    cand = [i for i, l in enumerate(lines) if l.planar and l.src is not None and not l.closed]
    used, groups = set(), []
    for a in sorted(cand, key=lambda i: -lines[i].L):
        if a in used:
            continue
        g = [a]
        la = lines[a]
        for b in cand:
            if b in used or b == a:
                continue
            lb = lines[b]
            if lb.src in {lines[k].src for k in g}:
                continue
            s = float(la.m @ lb.m)
            if abs(s) < 0.996:
                continue
            ob = lb.off * np.sign(s)
            goffs = [lines[k].off * np.sign(la.m @ lines[k].m) for k in g]
            if max(goffs + [ob]) - min(goffs + [ob]) > reg_tol:
                continue
            # must be neighbours along the section, not parallel neighbours across it
            gp = np.vstack([lines[k].P for k in g])
            d_end = min(np.linalg.norm(gp - lb.P[0], axis=1).min(), np.linalg.norm(gp - lb.P[-1], axis=1).min())
            if d_end > max(6 * reg_tol, 0.5 * min(la.L, lb.L)):
                continue
            # overlap: share of b's samples that have a group sample beside them (across the plane)
            dm = np.abs((lb.P[:, None, :] - gp[None, ::3, :]) @ la.m)
            dd = np.linalg.norm(lb.P[:, None, :] - gp[None, ::3, :], axis=2)
            side = ((dd < 2.0 * reg_tol) & (dm > 0.5 * dd)).any(1).mean()
            if side > 0.35:
                continue
            g.append(b)
        if len(g) > 1:
            used.update(g)
            groups.append(g)
    for g in groups:
        ref = lines[g[0]]
        w = np.array([lines[k].L for k in g])
        offs = np.array([lines[k].off * np.sign(ref.m @ lines[k].m) for k in g])
        target = float((w * offs).sum() / w.sum())
        for k, o in zip(g, offs):
            ln = lines[k]
            shift = ref.m * (target - o)            # rigid: the chain keeps its own shape
            if np.linalg.norm(shift) > 1e-9:
                Q, Nn, missed = [], [], 0
                for p, n in zip(ln.P, ln.N):
                    s = surf.snap(p + shift, n, 4 * reg_tol)
                    # snap moves along the normal only: over a gap it returns a point in the air,
                    # so also require a real texel under the result
                    if s is not None and surf.tree.query(s[0])[0] > 2.5 * surf.texel:
                        s = None
                    if s is None or np.linalg.norm(s[0] - (p + shift)) > np.linalg.norm(shift) + 2 * surf.texel:
                        # no surface under the shifted point (the shift crosses an edge or a gap):
                        # keep the point where it was, on the surface; a shifted copy would float
                        # in the air and the line would vanish there
                        Q.append(p), Nn.append(n)
                        missed += 1
                    else:
                        Q.append(s[0]), Nn.append(s[1])
                if missed <= 0.3 * len(Q):
                    ln.P, ln.N = np.array(Q), np.array(Nn)
                    ln.describe()
            ln.meta["merged"] = True
        log.append({"merged_views": [int(lines[k].meta.get("id", k)) for k in g],
                    "shift": [round(float(target - o), 2) for o in offs]})
    return len(groups)


def _walk(surf: Surface, ix: _Index, lines, i, e, step, hit_tol, max_len):
    """Walk from end e of line i over the surface inside its section plane. Returns
    (points, normals, reason) with reason in hit | edge | none."""
    ln = lines[i]
    P, N = ln.P, ln.N
    k = min(len(P) - 1, max(2, int(round(8 * surf.texel / step)) + 2))
    if e == 0:
        t = P[0] - P[k]
    else:
        t = P[-1] - P[-1 - k]
    t /= max(np.linalg.norm(t), 1e-12)
    n = N[e].copy()
    if ln.planar:
        m = ln.m.copy()
    else:
        m = np.cross(t, n)
        m /= max(np.linalg.norm(m), 1e-12)
    p0, p = P[e].copy(), P[e].copy()
    t = np.cross(m, n) * np.sign(np.cross(m, n) @ t)
    t /= max(np.linalg.norm(t), 1e-12)
    pts, nrm, walked = [], [], 0.0
    start_part = None
    while walked < max_len:
        q = p + t * step
        q -= m * float((q - p0) @ m)
        s = surf.snap(q, n, 4 * step)
        if s is None:
            return pts, nrm, ("edge" if pts else "none")
        q, n2 = s
        q -= m * float((q - p0) @ m)
        if n2 @ n < 0.75:                       # crease: the seam ends on a hard edge
            return pts, nrm, "edge"
        walked += float(np.linalg.norm(q - p))
        p, n = q, n2
        t = np.cross(m, n) * np.sign(np.cross(m, n) @ t)
        t /= max(np.linalg.norm(t), 1e-12)
        pts.append(p.copy()), nrm.append(n.copy())
        h = ix.others(p, hit_tol, i, e, guard=max(8, int(12 * hit_tol / step)))
        if h is not None:
            pts.append(ix.pts[h[1]].copy()), nrm.append(n.copy())
            return pts, nrm, "hit"
        if walked > 3 * step and surf.near_edge(p, hit_tol, n):
            return pts, nrm, "edge"
    return pts, nrm, "none"


def _extend(lines, surf, step, tol, log):
    """Extend every free end until it meets a line or an edge. Longest lines first, so short
    ones end on long ones. Lines that go around a body may close on themselves."""
    n_ext = 0
    order = sorted(free_ends(lines, surf, tol), key=lambda ie: -lines[ie[0]].L)
    for i, e in order:
        ln = lines[i]
        if ln.N is None:
            continue
        ix = _Index(lines)
        e_now = 0 if e == 0 else len(ln.P) - 1
        if ix.others(ln.P[e_now], tol, i, e_now, 6) is not None:
            continue                               # an earlier extension already reached it
        ring = ln.planar and ln.turn > 30.0
        max_len = min(0.3 * surf.diag, 6.0 * ln.L + 0.02 * surf.diag) if ring else \
            0.05 * surf.diag
        pts, nrm, why = _walk(surf, ix, lines, i, e_now, step, 0.8 * tol, max_len)
        if why == "none" or not pts:
            continue
        add_len = _length(np.vstack([ln.P[e_now][None], np.array(pts)]))
        if why == "edge" and add_len > max(0.5 * ln.L, 0.01 * surf.diag) and not ring:
            continue
        A, B = np.array(pts), np.array(nrm)
        if e_now == 0:
            ln.P, ln.N = np.vstack([A[::-1], ln.P]), np.vstack([B[::-1], ln.N])
        else:
            ln.P, ln.N = np.vstack([ln.P, A]), np.vstack([ln.N, B])
        if np.linalg.norm(ln.P[0] - ln.P[-1]) < tol and len(ln.P) > 8:
            ln.closed = True
            ln.P[-1], ln.N[-1] = ln.P[0], ln.N[0]
        ln.L = _length(ln.P)
        n_ext += 1
        log.append({"extended": int(ln.meta.get("id", i)), "end": int(e != 0), "by": round(add_len, 1), "to": why})
    return n_ext


def _weld_ends(lines, surf, tol, reach, log):
    """A free end that stops just short of a line it runs beside or past is joined to the
    nearest point of that line. Catches the near misses the in-plane walk slides by."""
    n = 0
    for i, e in free_ends(lines, surf, tol):
        ln = lines[i]
        ix = _Index(lines)
        e_now = 0 if e == 0 else len(ln.P) - 1
        if ix.tree is None:
            break
        d, j = ix.tree.query(ln.P[e_now], k=min(64, len(ix.pts)), distance_upper_bound=reach)
        best = None
        for dd, jj in zip(np.atleast_1d(d), np.atleast_1d(j)):
            if not np.isfinite(dd):
                break
            if ix.own[jj] != i:
                best = jj
                break
        if best is None:
            continue
        q = ix.pts[best].copy()
        nq = ln.N[e_now].copy() if ln.N is not None else None
        if e_now == 0:
            ln.P = np.vstack([q[None], ln.P])
            if ln.N is not None:
                ln.N = np.vstack([nq[None], ln.N])
        else:
            ln.P = np.vstack([ln.P, q[None]])
            if ln.N is not None:
                ln.N = np.vstack([ln.N, nq[None]])
        ln.L = _length(ln.P)
        n += 1
        log.append({"welded": int(ln.meta.get("id", i)), "end": int(e != 0), "to": int(lines[ix.own[best]].meta.get("id", ix.own[best]))})
    return n


def _doubles(lines, tol, min_run):
    """For each line: boolean per sample, True where another *longer-or-equal* line runs
    alongside within tol with the same direction."""
    ix = _Index(lines)
    tans = []
    for l in lines:
        t = np.gradient(l.P, axis=0)
        tans.append(t / np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-12))
    T = np.vstack(tans) if tans else np.zeros((0, 3))
    out = []
    for i, l in enumerate(lines):
        flag = np.zeros(len(l.P), bool)
        if ix.tree is not None:
            for a, p in enumerate(l.P):
                for j in ix.tree.query_ball_point(p, tol):
                    o = ix.own[j]
                    if o == i or abs(T[j] @ tans[i][a]) < 0.9:
                        continue
                    if (lines[o].closed, lines[o].L, -o) > (l.closed, l.L, -i):
                        flag[a] = True
                        break
        # ignore the short touches at junctions
        run = np.zeros(len(flag), bool)
        a = 0
        while a < len(flag):
            if flag[a]:
                b = a
                while b < len(flag) and flag[b]:
                    b += 1
                if b - a >= min_run:
                    run[a:b] = True
                a = b
            else:
                a += 1
        out.append(run)
    return out


def _trim_doubles(lines, tol, step, log):
    runs = _doubles(lines, tol, max(4, int(round(6 * tol / 1.6 / step))))   # same run length as audit()
    out, n = [], 0
    for ln, r in zip(lines, runs):
        if not r.any() or ln.closed:
            out.append(ln)
            continue
        n += 1
        keep = ~r
        a = 0
        P, N = ln.P, ln.N
        while a < len(P):
            if keep[a]:
                b = a
                while b < len(P) and keep[b]:
                    b += 1
                lo, hi = max(a - 1, 0), min(b + 1, len(P))      # keep the junction sample
                if hi - lo >= 2:
                    out.append(Line(P[lo:hi], None if N is None else N[lo:hi], False, ln.src, dict(ln.meta)))
                a = b
            else:
                a += 1
    if n:
        log.append({"trimmed_doubles": n})
    return out, n


def _drop_orphans(lines, surf, tol, min_len, log):
    ix = _Index(lines)
    keep, n = [], 0
    for i, ln in enumerate(lines):
        if ln.closed or ln.L >= min_len:
            keep.append(ln)
            continue
        ends = (0, len(ln.P) - 1)
        touch = sum(ix.others(ln.P[e], tol, i, e, 6) is not None
                    or surf.near_edge(ln.P[e], tol, None if ln.N is None else ln.N[e]) for e in ends)
        if touch == 0 or (touch == 1 and ln.L < 0.35 * min_len):
            n += 1
            continue
        keep.append(ln)
    if n:
        log.append({"dropped_orphans": n})
    return keep, n


def _trim_hooks(lines, tol, max_hook, log, min_turn=60.0):
    """A traced line sometimes starts or ends with a few points that jump sideways (the
    tracer caught the wall of a recess or a neighbouring edge). Painted, that is a blob at the
    end of the line. Cut an end piece shorter than max_hook that turns more than min_turn
    away from the line it belongs to, unless it reaches another line."""
    ix = _Index(lines)
    cos_t = math.cos(math.radians(min_turn))
    n = 0
    for i, ln in enumerate(lines):
        if ln.closed or len(ln.P) < 6 or ln.L < 4 * max_hook:
            continue
        for e in (0, 1):
            P = ln.P if e == 0 else ln.P[::-1]
            seg = np.linalg.norm(np.diff(P, axis=0), axis=1)
            arc = np.concatenate([[0.0], np.cumsum(seg)])
            cut = 0
            for k in range(1, len(P) - 2):
                if arc[k] > max_hook:
                    break
                j = int(np.searchsorted(arc, arc[k] + 2 * tol))
                j = min(max(j, k + 1), len(P) - 1)
                a, b = P[k] - P[0], P[j] - P[k]
                la, lb = np.linalg.norm(a), np.linalg.norm(b)
                if la < 1e-9 or lb < 1e-9:
                    continue
                if (a @ b) / (la * lb) < cos_t:
                    cut = k
            if not cut:
                continue
            end_idx = 0 if e == 0 else len(ln.P) - 1
            if ix.others(ln.P[end_idx], tol, i, end_idx, 6) is not None:
                continue
            if e == 0:
                ln.P, ln.N = ln.P[cut:], (None if ln.N is None else ln.N[cut:])
            else:
                ln.P, ln.N = ln.P[:len(ln.P) - cut], (None if ln.N is None else ln.N[:len(ln.N) - cut])
            ln.L = _length(ln.P)
            n += 1
            log.append({"trimmed_hook": int(ln.meta.get("id", i)), "end": e, "points": int(cut)})
    return n


def _trim_stubs(lines, surf, tol, max_stub, log):
    """A free end that found nothing to meet is a stub poking into a panel. Cut it back to
    the last junction on its line when that is close; drop short lines that touch nothing."""
    ix = _Index(lines)
    out, n = [], 0
    by_line = {}
    for i, e in free_ends(lines, surf, tol):
        by_line.setdefault(i, []).append(e)
    for i, ln in enumerate(lines):
        ends = by_line.get(i)
        if not ends:
            out.append(ln)
            continue
        touch = np.zeros(len(ln.P), bool)
        for a_, p in enumerate(ln.P):
            for j in ix.tree.query_ball_point(p, tol):
                if ix.own[j] != i:
                    touch[a_] = True
                    break
        seg = np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff(ln.P, axis=0), axis=1))])
        lo, hi = 0, len(ln.P) - 1
        tj = np.nonzero(touch)[0]
        if not len(tj):
            if ln.L < 1.5 * max_stub:
                n += 1
                continue
            out.append(ln)
            continue
        if 0 in ends and seg[tj[0]] <= max_stub:
            lo = tj[0]
        if (len(ln.P) - 1) in ends and seg[-1] - seg[tj[-1]] <= max_stub:
            hi = tj[-1]
        if (lo, hi) != (0, len(ln.P) - 1):
            n += 1
            if hi - lo < 2:
                continue
            ln = Line(ln.P[lo:hi + 1], ln.N[lo:hi + 1], False, ln.src, dict(ln.meta))
        out.append(ln)
    if n:
        log.append({"trimmed_stubs": n})
    return out, n


# --------------------------------------------------------------------------------------
def audit(chains, surf: Surface, tol: float | None = None) -> dict:
    """Count the defects a person spots at a glance. Passing means: no free ends, no doubles,
    no orphans. Positions of the worst offenders are returned so they can be looked at."""
    tol = tol or 0.0015 * surf.diag
    step = max(surf.texel, 0.0006 * surf.diag)
    lines = _lines(chains, step)
    fe = free_ends(lines, surf, tol)
    runs = _doubles(lines, 1.6 * tol, max(4, int(round(6 * tol / step))))
    dbl = [(i, int(r.sum())) for i, r in enumerate(runs) if r.any()]
    min_len = 0.006 * surf.diag
    fe_set = {}
    for i, e in fe:
        fe_set.setdefault(i, []).append(e)
    orphans = [i for i, es in fe_set.items() if len(es) == 2 and lines[i].L < min_len]
    total = sum(l.L for l in lines)
    # stretches that float off the surface paint nothing: the line silently vanishes there
    off = []
    for i, ln in enumerate(lines):
        d, _ = surf.tree.query(ln.P)
        far = d > 3.0 * surf.texel + 0.5 * tol
        if far.any():
            off.append((i, int(far.sum()), int(np.argmax(d))))
    return {
        "lines": len(lines), "total_length": round(total, 1),
        "free_ends": len(fe), "double_runs": len(dbl), "orphans": len(orphans),
        "off_surface_runs": len(off), "off_surface_length": round(sum(n for _, n, _ in off) * step, 1),
        "off_surface_points": [[round(float(x), 1) for x in lines[i].P[j]] for i, _, j in off[:30]],
        "double_length": round(sum(n for _, n in dbl) * step, 1),
        "free_end_points": [[round(float(x), 1) for x in lines[i].P[e]] for i, e in fe[:60]],
        "double_points": [[round(float(x), 1) for x in lines[i].P[int(np.argmax(runs[i]))]] for i, _ in dbl[:30]],
        "ok": not fe and not dbl and not orphans and not off,
        "tolerance": round(tol, 3),
    }


def repair(chains, surf: Surface, tol: float | None = None, reg_tol: float | None = None) -> tuple[list, dict]:
    """Returns (repaired chains, report). tol: how close counts as touching (default 0.15 %
    of the model size); reg_tol: largest shift between two views of the same seam (1.3 %)."""
    tol = tol or 0.0015 * surf.diag
    reg_tol = reg_tol or 0.013 * surf.diag
    step = max(surf.texel, 0.0006 * surf.diag)
    before = audit(chains, surf, tol)
    lines = _lines(chains, step)
    log: list = []
    lines, _ = _drop_orphans(lines, surf, tol, 0.006 * surf.diag, log)
    merged = _merge_views(lines, surf, reg_tol, log)
    lines, _ = _trim_doubles(lines, 1.6 * tol, step, log)
    hooks = _trim_hooks(lines, tol, 2.5 * tol, log)
    ext = _extend(lines, surf, step, tol, log)
    lines, _ = _trim_doubles(lines, 1.6 * tol, step, log)
    welded = _weld_ends(lines, surf, tol, 2.5 * tol, log)
    stubs = 0
    for _ in range(3):                             # removing a stub can free the end of another
        lines, k = _trim_stubs(lines, surf, tol, 0.02 * surf.diag, log)
        lines, d = _drop_orphans(lines, surf, tol, 0.006 * surf.diag, log)
        stubs += k
        if not k and not d:
            break
    # the audit resamples the result; check doubles on the same sampling it will see
    lines = _lines(_to_chains(lines), step)
    lines, nd = _trim_doubles(lines, 1.6 * tol, step, log)
    if nd:
        lines, _ = _drop_orphans(lines, surf, tol, 0.006 * surf.diag, log)
    out = _to_chains(lines)
    after = audit(out, surf, tol)
    keys = ("lines", "free_ends", "double_runs", "orphans", "off_surface_runs")
    return out, {"before": {k: before[k] for k in keys},
                 "after": {k: after[k] for k in keys},
                 "merged_view_groups": merged, "extended_ends": ext, "welded_ends": welded, "trimmed_stubs": stubs,
                 "trimmed_hooks": hooks, "audit": after, "log": log}
