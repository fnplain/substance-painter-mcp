"""3D junction analysis and repair for surface line chains.

Panel lines are traced per view, so where two lines should meet they often miss
by a few units in 3D: tracing error, different views owning neighbouring
surfaces, a change of part (slat / wing / flap) or a UV seam in between.
Fixing that in 2D cannot work across views, so it is done here, on the surface:

* ``analyse(idx, chains)``   every open end: how far is the nearest other line,
                             is it an endpoint or a T, does the line overshoot
* ``connect(idx, chains)``   extend / bridge each end onto its partner on the
                             surface, trim short overshoots past a crossing line

Chains are the geometry format: {"points": [{"pos","normal","uv","tri","material",...}], "closed"}.
"""
from __future__ import annotations

import math
from typing import Any

from . import geometry as geo
from .meshindex import _dot, _norm


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _mul(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _len(a):
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _closest_on_seg(p, a, b):
    ab = _sub(b, a)
    L2 = _dot(ab, ab)
    if L2 < 1e-12:
        return a, 0.0
    t = max(0.0, min(1.0, _dot(_sub(p, a), ab) / L2))
    return _add(a, _mul(ab, t)), t


class _SegGrid:
    """spatial hash of all chain segments"""

    def __init__(self, chains, cell):
        self.cell = cell
        self.g: dict[tuple, list] = {}
        self.chains = chains
        for ci, c in enumerate(chains):
            P = c["points"]
            n = len(P)
            m = n if c.get("closed") else n - 1
            for i in range(m):
                a, b = P[i]["pos"], P[(i + 1) % n]["pos"]
                lo = [min(a[k], b[k]) for k in range(3)]
                hi = [max(a[k], b[k]) for k in range(3)]
                for x in range(int(math.floor(lo[0] / cell)), int(math.floor(hi[0] / cell)) + 1):
                    for y in range(int(math.floor(lo[1] / cell)), int(math.floor(hi[1] / cell)) + 1):
                        for z in range(int(math.floor(lo[2] / cell)), int(math.floor(hi[2] / cell)) + 1):
                            self.g.setdefault((x, y, z), []).append((ci, i))

    def near(self, p, r):
        c = self.cell
        out = set()
        for x in range(int(math.floor((p[0] - r) / c)), int(math.floor((p[0] + r) / c)) + 1):
            for y in range(int(math.floor((p[1] - r) / c)), int(math.floor((p[1] + r) / c)) + 1):
                for z in range(int(math.floor((p[2] - r) / c)), int(math.floor((p[2] + r) / c)) + 1):
                    out.update(self.g.get((x, y, z), ()))
        return out


def _arc(P):
    s = [0.0]
    for i in range(1, len(P)):
        s.append(s[-1] + _len(_sub(P[i]["pos"], P[i - 1]["pos"])))
    return s


def _end_info(c, end, back=4.0):
    """endpoint, outward tangent, arc positions"""
    P = c["points"]
    E = P[0 if end == 0 else -1]["pos"]
    idxs = range(1, len(P)) if end == 0 else range(len(P) - 2, -1, -1)
    Q = None
    for i in idxs:
        Q = P[i]["pos"]
        if _len(_sub(E, Q)) >= back:
            break
    if Q is None:
        return E, None
    t = _sub(E, Q)
    L = _len(t)
    return E, (_mul(t, 1.0 / L) if L > 1e-9 else None)


def _nearest_other(grid, chains, ci, end, E, radius, own_skip):
    """nearest point on any other line (or on the far part of the same chain)."""
    best = None
    arc = None
    for (cj, i) in grid.near(E, radius):
        if cj == ci:
            if arc is None:
                arc = _arc(chains[ci]["points"])
            s_end = arc[0] if end == 0 else arc[-1]
            if abs(arc[i] - s_end) < own_skip or abs(arc[min(i + 1, len(arc) - 1)] - s_end) < own_skip:
                continue
        P = chains[cj]["points"]
        a, b = P[i]["pos"], P[(i + 1) % len(P)]["pos"]
        q, t = _closest_on_seg(E, a, b)
        d = _len(_sub(E, q))
        if d <= radius and (best is None or d < best[0]):
            best = (d, cj, i, t, q)
    return best


def analyse(idx, chains, radius: float = 15.0) -> list[dict[str, Any]]:
    grid = _SegGrid(chains, max(2.0, radius))
    out = []
    for ci, c in enumerate(chains):
        if c.get("closed") or len(c["points"]) < 2:
            continue
        for end in (0, -1):
            E, tan = _end_info(c, end)
            hit = _nearest_other(grid, chains, ci, end, E, radius, own_skip=3 * radius)
            P = c["points"][0 if end == 0 else -1]
            rec = {"chain": ci, "end": end, "pos": E, "normal": P["normal"], "tri": P.get("tri", -1),
                   "material": P.get("material", ""), "src": c.get("src"), "gap": None}
            if hit:
                d, cj, i, t, q = hit
                Pj = chains[cj]["points"]
                ends = []
                if not chains[cj].get("closed"):
                    ends = [Pj[0]["pos"], Pj[-1]["pos"]]
                to_end = min((_len(_sub(q, e)) for e in ends), default=1e9)
                rec.update({"gap": round(d, 3), "target_chain": cj, "target": q,
                            "target_kind": "end" if to_end < 1.0 else "line",
                            "target_src": chains[cj].get("src"),
                            "aligned": (round(_dot(tan, _norm(_sub(q, E))), 3) if tan and d > 1e-6 else None)})
            out.append(rec)
    return out


def _bridge(idx, A, B, normal, hint_tri, step=0.5):
    n = max(1, int(math.ceil(_len(_sub(B, A)) / step)))
    pts = []
    tri = hint_tri
    for k in range(1, n + 1):
        p = _add(A, _mul(_sub(B, A), k / n))
        s = geo._snap(idx, p, None, normal, hint_tri=tri, fast_tol=0.25)
        if s is None:
            return None
        if _len(_sub(s["pos"], p)) > max(1.0, 0.5 * _len(_sub(B, A))):
            return None  # the straight bridge leaves the surface (e.g. jumps a gap between parts)
        tri = s["tri"]
        pts.append(s)
    return pts


def connect(idx, chains, max_gap: float = 8.0, min_gap: float = 0.15, max_angle: float = 65.0,
            overshoot: float = 4.0, touch: float = 0.6) -> dict[str, Any]:
    """Modifies chains in place. Returns stats and a list of what it did."""
    stats = {"extended": 0, "bridged_to_end": 0, "trimmed": 0, "left_open": 0, "failed": 0}
    log = []
    cos_max = math.cos(math.radians(max_angle))
    grid = _SegGrid(chains, max(2.0, max_gap))
    cuts = []
    # 1) trim overshoots: an end whose last few units run past a crossing line
    for ci, c in enumerate(chains):
        if c.get("closed") or len(c["points"]) < 3:
            continue
        for end in (0, -1):
            P = c["points"]
            order = list(range(len(P))) if end == 0 else list(range(len(P) - 1, -1, -1))
            run = 0.0
            cut = None
            for k in range(1, len(order)):
                run += _len(_sub(P[order[k]]["pos"], P[order[k - 1]]["pos"]))
                if run > overshoot:
                    break
                p = P[order[k]]["pos"]
                h = _nearest_other(grid, chains, ci, end, p, touch, own_skip=1e9)
                if h and run > touch:
                    cut = k
            if cut is not None:
                cuts.append((ci, end, order[cut]))
    # apply after the scan so the segment grid stays valid while scanning
    for ci, end, k in cuts:
        c = chains[ci]
        P = c["points"]
        if end == 0:
            c["_lo"] = max(c.get("_lo", 0), k)
        else:
            c["_hi"] = min(c.get("_hi", len(P) - 1), k)
        stats["trimmed"] += 1
        log.append({"op": "trim", "chain": ci, "end": end, "at": P[k]["pos"]})
    for c in chains:
        if "_lo" in c or "_hi" in c:
            lo, hi = c.pop("_lo", 0), c.pop("_hi", len(c["points"]) - 1)
            if hi - lo >= 1:
                c["points"] = c["points"][lo: hi + 1]
    grid = _SegGrid(chains, max(2.0, max_gap))
    # 2) extend / bridge (collected first, applied after the scan)
    done_pairs = set()
    adds = []
    for ci, c in enumerate(chains):
        if c.get("closed") or len(c["points"]) < 2:
            continue
        for end in (0, -1):
            E, tan = _end_info(c, end)
            hit = _nearest_other(grid, chains, ci, end, E, max_gap, own_skip=3 * max_gap)
            if not hit:
                stats["left_open"] += 1
                continue
            d, cj, i, t, q = hit
            if d < min_gap:
                continue
            Pj = chains[cj]["points"]
            # prefer the partner's endpoint if it is close to the hit
            if not chains[cj].get("closed"):
                for je, e in ((0, Pj[0]["pos"]), (-1, Pj[-1]["pos"])):
                    if _len(_sub(q, e)) < 1.5 and _len(_sub(E, e)) <= max_gap:
                        q = e
                        key = tuple(sorted([(ci, end), (cj, je)]))
                        if key in done_pairs:
                            q = None
                        done_pairs.add(key)
                        break
            if q is None:
                continue
            dirv = _sub(q, E)
            L = _len(dirv)
            if L < min_gap:
                continue
            if tan is not None and L > 1.5 and _dot(tan, _mul(dirv, 1.0 / L)) < cos_max:
                stats["left_open"] += 1
                continue
            P0 = c["points"][0 if end == 0 else -1]
            br = _bridge(idx, E, q, P0["normal"], P0.get("tri", -1))
            if not br:
                stats["failed"] += 1
                log.append({"op": "fail", "chain": ci, "end": end, "gap": round(L, 3), "at": E})
                continue
            # UV seams inside the bridge
            br = geo._fill_seams(idx, [P0] + br, False)[1:]
            for b in br:
                b["bridge"] = True
            adds.append((ci, end, br))
            kind = "bridged_to_end" if any(_len(_sub(q, e["pos"])) < 1e-6 for e in (Pj[0], Pj[-1])) else "extended"
            stats[kind] += 1
            log.append({"op": kind, "chain": ci, "end": end, "gap": round(L, 3), "at": E, "to": q})
    for ci, end, br in adds:
        c = chains[ci]
        if end == 0:
            c["points"] = list(reversed(br)) + c["points"]
        else:
            c["points"] = c["points"] + br
    for c in chains:
        c["length"] = geo.chain_length(c)
    return {"stats": stats, "log": log}
