"""junctions.connect: extend short ends, trim overshoots, bridge end-to-end, on a real surface."""
import sys
from pathlib import Path
import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "painter_plugin"))
pkg = types.ModuleType("smb")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge")]
sys.modules.setdefault("smb", pkg)

import smb.geometry as G  # noqa: E402
import smb.junctions as J  # noqa: E402
import smb.meshindex as M  # noqa: E402


def _plane(tmp_path, n=10, size=100.0):
    L = []
    for j in range(n + 1):
        for i in range(n + 1):
            L.append(f"v {i * size / n} 0 {j * size / n}")
            L.append(f"vt {i / n} {j / n}")
    for j in range(n):
        for i in range(n):
            a = j * (n + 1) + i + 1
            b, c, d = a + 1, a + n + 2, a + n + 1
            L.append(f"f {a}/{a} {d}/{d} {c}/{c}")
            L.append(f"f {a}/{a} {c}/{c} {b}/{b}")
    p = tmp_path / "plane.obj"
    p.write_text("\n".join(L))
    return M.MeshIndex.from_obj(str(p))


def _chain(idx, pts):
    out = []
    for p in pts:
        s = G._snap(idx, p, None, (0, 1, 0))
        out.append(s)
    return {"points": out, "closed": False}


def _line(idx, a, b, n=20):
    return _chain(idx, [tuple(a[k] + (b[k] - a[k]) * i / n for k in range(3)) for i in range(n + 1)])


def test_extend_t_junction(tmp_path):
    idx = _plane(tmp_path)
    main = _line(idx, (10, 0, 50), (90, 0, 50))
    stub = _line(idx, (50, 0, 10), (50, 0, 46))  # stops 4 short of the main line
    r = J.connect(idx, [main, stub], max_gap=8)
    assert r["stats"]["extended"] == 1
    end = stub["points"][-1]["pos"]
    assert abs(end[2] - 50) < 0.3 and abs(end[0] - 50) < 0.3


def test_trim_overshoot(tmp_path):
    idx = _plane(tmp_path)
    main = _line(idx, (10, 0, 50), (90, 0, 50))
    stub = _line(idx, (50, 0, 10), (50, 0, 53), n=86)  # overshoots by 3
    r = J.connect(idx, [main, stub], max_gap=8)
    assert r["stats"]["trimmed"] == 1
    assert abs(stub["points"][-1]["pos"][2] - 50) < 0.8


def test_bridge_corner(tmp_path):
    idx = _plane(tmp_path)
    a = _line(idx, (10, 0, 20), (47, 0, 20))
    b = _line(idx, (50, 0, 23), (50, 0, 80))
    r = J.connect(idx, [a, b], max_gap=8)
    assert r["stats"]["extended"] + r["stats"]["bridged_to_end"] >= 1
    ea, eb = a["points"][-1]["pos"], b["points"][0]["pos"]
    gap = min(sum((ea[k] - eb[k]) ** 2 for k in range(3)) ** 0.5,
              min(sum((ea[k] - p["pos"][k]) ** 2 for k in range(3)) ** 0.5 for p in b["points"]))
    assert gap < 0.5


def test_far_ends_left_open(tmp_path):
    idx = _plane(tmp_path)
    a = _line(idx, (10, 0, 20), (30, 0, 20))
    b = _line(idx, (60, 0, 60), (80, 0, 60))
    r = J.connect(idx, [a, b], max_gap=8)
    assert r["stats"]["extended"] == 0 and r["stats"]["bridged_to_end"] == 0


def test_analyse_reports_gap(tmp_path):
    idx = _plane(tmp_path)
    main = _line(idx, (10, 0, 50), (90, 0, 50))
    stub = _line(idx, (50, 0, 10), (50, 0, 46))
    rep = J.analyse(idx, [main, stub], radius=15)
    g = [r for r in rep if r["chain"] == 1 and r["end"] == -1][0]
    assert 3.5 < g["gap"] < 4.5 and g["target_kind"] == "line"
