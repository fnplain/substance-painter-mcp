import os
import sys
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from substance_painter_mcp.surface.occlusion import smooth_surface  # noqa: E402


def _sheet(z, nz, x0, x1, val, step=0.1):
    xs, ys = np.meshgrid(np.arange(x0, x1, step), np.arange(0, 2, step))
    P = np.stack([xs.ravel(), ys.ravel(), np.full(xs.size, z)], 1).astype(np.float32)
    N = np.tile(np.array([0, 0, nz], np.float32), (len(P), 1))
    return P, N, np.full(len(P), val, np.float32)


def test_smoothing_keeps_thin_shell_skins_apart_and_joins_texture_sets():
    # top skin (open, 1.0) 0.05 above a bottom skin (occluded, 0.0): the normal gate keeps them apart
    Pt, Nt, Vt = _sheet(0.05, 1, 0, 2, 1.0)
    Pb, Nb, Vb = _sheet(0.0, -1, 0, 2, 0.0)
    # a second texture set continues the top skin with a ramp; the seam at x=2 must stay continuous
    Pr, Nr, _ = _sheet(0.05, 1, 2, 4, 0.0)
    Vr = (1.0 - (Pr[:, 0] - 2) / 4).astype(np.float32)
    A = SimpleNamespace(P=np.concatenate([Pt, Pb]), NRM=np.concatenate([Nt, Nb]), N=len(Pt) + len(Pb))
    B = SimpleNamespace(P=Pr, NRM=Nr, N=len(Pr))
    vals = {"a": np.concatenate([Vt, Vb]), "b": Vr}
    out = smooth_surface({"a": A, "b": B}, vals, radius=0.2)
    top, bot = out["a"][: len(Pt)], out["a"][len(Pt):]
    assert bot.max() < 0.02 and top[Pt[:, 0] < 1.5].min() > 0.98
    # across the texture-set seam: the two sides agree
    ea = top[np.abs(Pt[:, 0] - 1.9) < 0.01].mean()
    eb = out["b"][np.abs(Pr[:, 0] - 2.0) < 0.01].mean()
    assert abs(ea - eb) < 0.06

    # from every 3rd texel only: every texel is still filled, close to the full result
    sub = {"a": np.arange(0, A.N, 3), "b": np.arange(0, B.N, 3)}
    part = smooth_surface({"a": A, "b": B}, {k: v[sub[k]] for k, v in vals.items()}, radius=0.2, sub=sub)
    for k in out:
        assert len(part[k]) == len(out[k])
        assert np.abs(part[k] - out[k]).mean() < 0.02


def test_drop_short_chains_keeps_long_junctions_only():
    from substance_painter_mcp.surface.edges import drop_short_chains

    def e(a, b):
        return {"points": [np.array(a, float), np.array(b, float)], "normals": [np.zeros(3)] * 2}

    long = [e((i, 0, 0), (i + 1, 0, 0)) for i in range(10)]          # 10 units, one chain
    bump = [e((0, 5, 0), (0.5, 5, 0)), e((0.5, 5, 0), (0.5, 5.5, 0))]  # 1 unit rim of a small detail
    kept = drop_short_chains(long + bump, 3.0)
    assert len(kept) == 10 and all(k["points"][0][1] == 0 for k in kept)
