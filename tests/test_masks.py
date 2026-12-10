"""Tests for visibility.py (exterior filter) and uvmask.py item building."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "painter_plugin"))
import types  # noqa: E402

pkg = types.ModuleType("smb")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge")]
sys.modules.setdefault("smb", pkg)

import smb.geometry as G  # noqa: E402
import smb.meshindex as M  # noqa: E402
import smb.uvmask as U  # noqa: E402
import smb.visibility as V  # noqa: E402

JET = "/tmp/jet/jet.obj"


def _box(tmp_path):
    # closed unit cube (outward faces) with a smaller cube inside it
    lines = []
    def cube(o, s):
        base = len([l for l in lines if l.startswith("v ")])
        for x in (0, 1):
            for y in (0, 1):
                for z in (0, 1):
                    lines.append(f"v {o + x * s} {o + y * s} {o + z * s}")
        faces = [(1, 2, 4, 3), (5, 7, 8, 6), (1, 5, 6, 2), (3, 4, 8, 7), (1, 3, 7, 5), (2, 6, 8, 4)]
        for f in faces:
            lines.extend(["vt 0 0", "vt 1 0", "vt 1 1", "vt 0 1"])
            a, b, c, d = (base + i for i in f)
            vb = len([l for l in lines if l.startswith("vt ")]) - 3
            lines.append(f"f {a}/{vb} {b}/{vb + 1} {c}/{vb + 2}")
            lines.append(f"f {a}/{vb} {c}/{vb + 2} {d}/{vb + 3}")
    cube(0, 10)
    cube(3, 4)
    p = tmp_path / "boxes.obj"
    p.write_text("\n".join(lines))
    return M.MeshIndex.from_obj(str(p))


def test_inner_box_is_interior(tmp_path):
    idx = _box(tmp_path)
    sky = V.triangle_sky(idx, range(len(idx.tris)), rays=16)
    outer = [sky[t] for t in range(12)]
    inner = [sky[t] for t in range(12, 24)]
    assert min(outer) > 0.9
    assert max(inner) == 0.0


def test_tri_ratio_positive(tmp_path):
    idx = _box(tmp_path)
    assert U.tri_ratio(idx, 0) > 0


@pytest.mark.skipif(not os.path.exists(JET), reason="test jet not available")
def test_jet_exterior_and_items():
    idx = M.MeshIndex.from_obj(JET)
    ch = G.section_series(idx, axis="z", spacing=80, group="Fuselage", min_length=20)
    ex = V.exterior_chains(idx, ch, 0.3, min_length=10)
    L0 = sum(G.chain_length(c) for c in ch)
    L1 = sum(G.chain_length(c) for c in ex)
    assert 0.4 * L0 < L1 < 0.95 * L0  # interior (cockpit, ducts) removed, skin kept
    items = U.lines_from_chains(idx, ex, width=2.0)
    assert items and all(it["width_uv"] > 0 for it in items)
    dots = U.dots_from_points(idx, G.rivets(idx, ex[0], 5.0, offset=2.0), diameter_px=2)
    assert dots and all(d["kind"] == "dot" for d in dots)
