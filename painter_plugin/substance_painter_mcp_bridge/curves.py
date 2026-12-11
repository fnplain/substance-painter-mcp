"""Curves through Painter's levels effect.

Painter's Python API has no curves effect, and the shelf has no curve filter. A levels effect
is a curve of a fixed shape; measured live on 12.2, its gamma is an exponent (0.25 with gamma 2
gives 0.0625, so gamma above 1 darkens, unlike Photoshop):

    t = clamp((in - input_min) / (input_max - input_min), 0, 1)
    out = output_min + (output_max - output_min) * t ** gamma

``fit_levels`` finds the levels settings that pass closest to a few (in, out) points, so a
"curve" can be asked for by its shape, and says how far off the result is. S-curves cannot be
reached with one levels effect: stack two, or use the contrast_luminosity filter.
"""

from __future__ import annotations

import math
from typing import Any

#: largest gap (0..1) still called a good fit
GOOD = 0.02
_KEYS = ("input_min", "input_max", "gamma", "output_min", "output_max")


def levels_value(x: float, p: dict[str, float]) -> float:
    span = p["input_max"] - p["input_min"]
    t = (x - p["input_min"]) / span if span > 1e-9 else (1.0 if x >= p["input_max"] else 0.0)
    t = min(1.0, max(0.0, t))
    return p["output_min"] + (p["output_max"] - p["output_min"]) * t ** p["gamma"]


def _points(points: Any) -> list[tuple[float, float]]:
    if isinstance(points, dict):
        points = list(points.items())
    if not isinstance(points, (list, tuple)) or len(points) < 2:
        raise ValueError("curve: at least two [in, out] points, e.g. [[0, 0], [0.5, 0.3], [1, 1]].")
    out = []
    for pt in points:
        try:
            x, y = (float(v) for v in pt)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"curve point {pt!r} is not [in, out].") from exc
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError(f"curve point {pt!r}: in and out go from 0 to 1.")
        out.append((x, y))
    out.sort()
    if len({x for x, _ in out}) < 2:
        raise ValueError("curve: the points need at least two different inputs.")
    return out


def _err(pts: list[tuple[float, float]], p: dict[str, float]) -> float:
    """Squared misses, plus a tiny pull towards gamma 1 and an input range that spans the
    points, so that a curve with few points (two points fit any gamma) gets the plainest
    levels settings rather than one that clamps a point it could pass through."""
    shrink = max(0.0, p["input_min"] - pts[0][0]) ** 2 + max(0.0, pts[-1][0] - p["input_max"]) ** 2
    lean = math.log(p["gamma"]) ** 2 + 100 * shrink
    return sum((levels_value(x, p) - y) ** 2 for x, y in pts) + 1e-6 * lean


def _clamped(p: dict[str, float]) -> dict[str, float] | None:
    q = dict(p)
    for k in ("input_min", "input_max", "output_min", "output_max"):
        q[k] = min(1.0, max(0.0, q[k]))
    q["gamma"] = min(10.0, max(0.1, q["gamma"]))
    if q["input_max"] - q["input_min"] < 0.01:
        return None
    return q


def _descend(pts: list[tuple[float, float]], p: dict[str, float]) -> tuple[dict[str, float], float]:
    best, e = p, _err(pts, p)
    step = 0.1
    while step > 1e-4:
        moved = False
        for k in _KEYS:
            for sign in (1.0, -1.0):
                q = dict(best)
                if k == "gamma":  # gamma moves in log space
                    q[k] = best[k] * math.exp(sign * step * 2)
                else:
                    q[k] = best[k] + sign * step
                q = _clamped(q)
                if q is None:
                    continue
                qe = _err(pts, q)
                if qe < e - 1e-12:
                    best, e, moved = q, qe, True
        if not moved:
            step /= 2
    return best, e


def _best_gamma(pts: list[tuple[float, float]], p: dict[str, float]) -> dict[str, float]:
    """``p`` with the gamma that fits best for its other settings (golden-section search)."""
    lo, hi = math.log(0.1), math.log(10.0)
    k = (math.sqrt(5) - 1) / 2

    def e(lg: float) -> float:
        return _err(pts, {**p, "gamma": math.exp(lg)})

    a, b = hi - k * (hi - lo), lo + k * (hi - lo)
    ea, eb = e(a), e(b)
    for _ in range(60):
        if ea < eb:
            hi, b, eb = b, a, ea
            a = hi - k * (hi - lo)
            ea = e(a)
        else:
            lo, a, ea = a, b, eb
            b = lo + k * (hi - lo)
            eb = e(b)
    return {**p, "gamma": math.exp((lo + hi) / 2)}


def fit_levels(points: Any) -> dict[str, Any]:
    """Levels settings through ``points`` ([[in, out], ...] or {in: out}, 0..1): the parameters,
    the largest gap to a point, and a note when one levels effect cannot follow the curve."""
    pts = _points(points)
    xs, ys = [x for x, _ in pts], [y for _, y in pts]
    best, best_e = None, math.inf
    for i0 in sorted({0.0, xs[0]}):
        for i1 in sorted({1.0, xs[-1]}):
            if i1 - i0 < 0.01:
                continue
            base = {
                "input_min": i0,
                "input_max": i1,
                "gamma": 1.0,
                "output_min": ys[0],
                "output_max": ys[-1],
            }
            for start in (_best_gamma(pts, base), {**base, "gamma": 0.5}, {**base, "gamma": 2.0}):
                p, e = _descend(pts, start)
                if e < best_e:
                    best, best_e = p, e
    assert best is not None
    params = {k: round(best[k], 4) for k in _KEYS}
    gap = max(abs(levels_value(x, params) - y) for x, y in pts)
    out: dict[str, Any] = {"parameters": params, "max_error": round(gap, 4)}
    if params["output_min"] > params["output_max"]:
        out["inverted"] = True  # output_min above output_max: the curve goes down
    if gap > GOOD:
        out["note"] = (
            "One levels effect cannot follow this curve closely (it bends one way only). For an "
            "S-curve, stack two levels effects or use the contrast_luminosity filter."
        )
    return out
