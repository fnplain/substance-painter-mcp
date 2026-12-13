"""Seeing the model: labelled multi-view captures and image-to-surface picking.

A *view* is an orthographic camera (centre, direction, visible world height,
pixel size). Views are rendered either from Painter's own viewport (the real
look, with textures and lighting) or by a built-in software renderer that
works even when Painter is hidden behind other windows (shaded, by part or by
texture set, with part labels). Every view is stored under an id, so a point
the model points at in the image, as normalised [x, y] (0..1 from the
top-left), can be turned back into the exact surface point, part, texture set
and UV.
"""
from __future__ import annotations

import math
import os
import tempfile
import time
import zlib
from typing import Any

from . import meshindex as mi
from . import capture as wincap
from . import native, pixels
from . import visibility as vis

try:  # keep views across module reloads
    VIEWS  # type: ignore[used-before-def]  # noqa: B018
except NameError:
    VIEWS: dict[str, dict[str, Any]] = {}
    _COUNTER = [0]


def _store_path() -> str:
    return os.path.join(tempfile.gettempdir(), "substance_painter_mcp_views", "views.json")


def _save_views() -> None:
    import json

    try:
        os.makedirs(os.path.dirname(_store_path()), exist_ok=True)
        with open(_store_path(), "w", encoding="utf-8") as f:
            json.dump({"counter": _COUNTER[0], "views": VIEWS}, f)
    except OSError:
        pass


def get_view(view_id: str) -> dict:
    v = VIEWS.get(view_id)
    if v is None:
        import json

        try:
            with open(_store_path(), encoding="utf-8") as f:
                data = json.load(f)
            VIEWS.update({k: _fix(v) for k, v in data["views"].items()})
            _COUNTER[0] = max(_COUNTER[0], int(data.get("counter", 0)))
        except (OSError, ValueError, KeyError):
            pass
        v = VIEWS.get(view_id)
    if v is None:
        raise ViewError(f"unknown view id '{view_id}' (capture views first)")
    return v


def _fix(v: dict) -> dict:
    for k in ("dir", "center", "right", "up", "fwd"):
        v[k] = tuple(v[k])
    return v

# direction from the object towards the camera. Painter axes: +Y up, +Z front, +X right
# (Painter's own "right" in its world-space generators). "right" puts the camera on +X looking
# along -X (screen right = -Z, up = +Y); "top" looks down -Y with screen right = +X and the
# front (+Z) at the bottom. The surface engine's views (render.Camera.PRESETS) are the same.
NAMED = {
    "front": (0, 0, 1), "back": (0, 0, -1),
    "right": (1, 0, 0), "left": (-1, 0, 0),
    "top": (0, 1, 0), "bottom": (0, -1, 0),
    "front_right": (1, 0.55, 1), "front_left": (-1, 0.55, 1),
    "back_right": (1, 0.55, -1), "back_left": (-1, 0.55, -1),
    "below_front_right": (1, -0.6, 1), "below_back_left": (-1, -0.6, -1),
}


class ViewError(Exception):
    pass


def _out_dir() -> str:
    d = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_views")
    os.makedirs(d, exist_ok=True)
    return d


def _norm(v):
    return mi._norm(tuple(float(x) for x in v))


def _match(spec):
    if spec is None:
        return None
    import fnmatch

    pats = [spec] if isinstance(spec, str) else list(spec)
    return lambda name: any(fnmatch.fnmatchcase(name, p) for p in pats)


def _selected_tris(idx, parts=None, materials=None, hide=None) -> list[int]:
    pm, mm, hm = _match(parts), _match(materials), _match(hide)
    out = []
    for t in range(len(idx.tris)):
        g = idx.groups[t]
        if pm and not pm(g):
            continue
        if hm and hm(g):
            continue
        if mm and not mm(idx.materials[t]):
            continue
        out.append(t)
    return out


# ---------------------------------------------------------------------------
# view definition
# ---------------------------------------------------------------------------


def view_basis(d):
    """(pitch, yaw, right, up, forward) of a camera on the ``d`` side of the model (``d``
    points from the model towards the camera), kept upright: of the two rotations that look
    the same way, the one whose screen up does not point down (the back views were upside
    down)."""
    n = _norm(d)
    pitch, yaw = mi.camera_angles_for_direction((-n[0], -n[1], -n[2]))
    if math.cos(math.radians(pitch)) < -1e-9:
        pitch = pitch - 180.0 if pitch > 0 else pitch + 180.0
        yaw = 180.0 - yaw if yaw >= 0 else -180.0 - yaw
    right, up, fwd = mi.camera_basis(pitch, yaw)
    return pitch, yaw, right, up, fwd


def frame_height(W: int, H: int, world_height: float | None = None, world_width: float | None = None,
                 extent: tuple[float, float] | None = None, margin: float = 1.08) -> float:
    """The visible world height of a W x H view that shows the requested area whole.

    The area is ``world_width`` (along screen right) by ``world_height`` (along screen up);
    a side not given is taken equal to the other, so a height alone asks for that much in
    both directions. Whichever side the image's aspect limits decides the zoom: a landscape
    view shows ``world_height`` exactly (and more width), a portrait one (Painter's viewport
    can be 840 x 1281) zooms out until the width fits too. With neither given, the area is
    ``extent`` (width, height) times ``margin``."""
    if world_height or world_width:
        area_h = float(world_height or world_width)
        area_w = float(world_width or world_height)
    else:
        area_w, area_h = (float(e) * margin for e in extent)
    return max(area_h, area_w * H / W)


def define_view(spec: dict, idx, W: int, H: int) -> dict:
    """spec: {name | dir, center?, world_height?, world_width?, parts?, materials?, hide?, margin?}"""
    name = spec.get("name") or "custom"
    d = spec.get("dir")
    if d is None:
        if name not in NAMED:
            raise ViewError(f"unknown view '{name}'. Named views: {', '.join(NAMED)}; or give dir [x,y,z]")
        d = NAMED[name]
    n = _norm(d)  # towards camera
    pitch, yaw, right, up, fwd = view_basis(n)
    tris = _selected_tris(idx, spec.get("parts"), spec.get("materials"), spec.get("hide"))
    if not tris:
        raise ViewError("no triangles match parts/materials")
    P = idx.positions
    vids = {v for t in tris for v in idx.tris[t][0]}
    pr = [mi._dot(P[v], right) for v in vids]
    pu = [mi._dot(P[v], up) for v in vids]
    pf = [mi._dot(P[v], fwd) for v in vids]
    if spec.get("center") is not None:
        c = tuple(float(x) for x in spec["center"])
    else:
        rc = (min(pr) + max(pr)) / 2
        uc = (min(pu) + max(pu)) / 2
        fc = (min(pf) + max(pf)) / 2
        c = tuple(right[k] * rc + up[k] * uc + fwd[k] * fc for k in range(3))
    for k in ("world_height", "world_width"):
        if spec.get(k) is not None and not float(spec[k]) > 0:
            raise ViewError(f"{k} must be a positive size in scene units, got {spec[k]!r}")
    wh = frame_height(W, H, spec.get("world_height"), spec.get("world_width"),
                      (max(pr) - min(pr), max(pu) - min(pu)), float(spec.get("margin", 1.08)))
    _COUNTER[0] += 1
    vid = spec.get("id") or f"v{_COUNTER[0]}"
    view = {
        "id": vid, "name": name, "dir": n, "center": c, "right": right, "up": up, "fwd": fwd,
        "pitch": pitch, "yaw": yaw, "world_height": wh, "W": int(W), "H": int(H),
        "parts": spec.get("parts"), "materials": spec.get("materials"), "hide": spec.get("hide"),
        "depth": idx.radius * 4,
    }
    VIEWS[vid] = view
    _save_views()
    return view


def project(view: dict, p) -> tuple[float, float, float]:
    """World point -> (px, py, depth) in the view's pixel frame."""
    s = view["H"] / view["world_height"]
    c = view["center"]
    d = (p[0] - c[0], p[1] - c[1], p[2] - c[2])
    x = view["W"] / 2 + mi._dot(d, view["right"]) * s
    y = view["H"] / 2 - mi._dot(d, view["up"]) * s
    return x, y, mi._dot(d, view["fwd"])


def ray(view: dict, x: float, y: float):
    """Normalised image point -> (origin, direction) of the camera ray."""
    W, H = view["W"], view["H"]
    s = view["world_height"] / H
    a = (x - 0.5) * W * s
    b = (0.5 - y) * H * s
    c, r, u, f = view["center"], view["right"], view["up"], view["fwd"]
    o = tuple(c[k] + r[k] * a + u[k] * b - f[k] * view["depth"] for k in range(3))
    return o, f


# ---------------------------------------------------------------------------
# picking
# ---------------------------------------------------------------------------


def pick(view_id: str, points, include_hidden: bool = False) -> list[dict | None]:
    view = get_view(view_id)
    idx = native.mesh_index()
    accept = None
    if not include_hidden and (view.get("parts") or view.get("materials") or view.get("hide")):
        ok = set(_selected_tris(idx, view.get("parts"), view.get("materials"), view.get("hide")))
        accept = ok.__contains__
    out = []
    for pt in points:
        x, y = float(pt[0]), float(pt[1])
        o, d = ray(view, x, y)
        hit = vis.first_hit(idx, o, d, accept)
        if hit is None:
            out.append(None)
            continue
        t, tri, w = hit
        pos = tuple(o[k] + d[k] * t for k in range(3))
        ti = idx.tris[tri][1]
        uv = None
        if min(ti) >= 0:
            uv = (sum(idx.uvs[ti[k]][0] * w[k] for k in range(3)), sum(idx.uvs[ti[k]][1] * w[k] for k in range(3)))
        out.append({
            "pos": pos, "normal": idx._normal_at(tri, w), "uv": uv, "tri": tri,
            "material": idx.materials[tri], "part": idx.groups[tri],
        })
    return out


def pick_json(view_id: str, points) -> list[dict | None]:
    res = []
    for h in pick(view_id, points):
        if h is None:
            res.append(None)
            continue
        res.append({
            "position": [round(c, 4) for c in h["pos"]],
            "normal": [round(c, 4) for c in h["normal"]],
            "uv": [round(c, 6) for c in h["uv"]] if h["uv"] else None,
            "texture_set": h["material"], "part": h["part"], "triangle": h["tri"],
        })
    return res


# ---------------------------------------------------------------------------
# software renderer
# ---------------------------------------------------------------------------


def _part_color(name: str):
    h = zlib.crc32(name.encode("utf-8"))
    hue = (h % 360)
    from PySide6 import QtGui

    return QtGui.QColor.fromHsv(hue, 110 + (h >> 9) % 80, 225)


def render_mesh(view: dict, mode: str = "shaded", idx=None):
    """Software render of the view. Returns (QImage rgb, QImage id-buffer)."""
    from PySide6 import QtCore, QtGui

    idx = idx or native.mesh_index()
    W, H = view["W"], view["H"]
    img = QtGui.QImage(W, H, QtGui.QImage.Format_RGB32)
    img.fill(QtGui.QColor(38, 40, 44))
    ids = QtGui.QImage(W, H, QtGui.QImage.Format_RGB32)
    ids.fill(QtGui.QColor(255, 255, 255))
    tris = _selected_tris(idx, view.get("parts"), view.get("materials"), view.get("hide"))
    P = idx.positions
    proj = {}
    for t in tris:
        for v in idx.tris[t][0]:
            if v not in proj:
                proj[v] = project(view, P[v])
    order = sorted(tris, key=lambda t: -sum(proj[v][2] for v in idx.tris[t][0]))
    fwd = view["fwd"]
    light = mi._norm((-fwd[0] + view["up"][0] * 0.5 + view["right"][0] * 0.3,
                      -fwd[1] + view["up"][1] * 0.5 + view["right"][1] * 0.3,
                      -fwd[2] + view["up"][2] * 0.5 + view["right"][2] * 0.3))
    base_cache: dict[str, Any] = {}
    p1 = QtGui.QPainter(img)
    p2 = QtGui.QPainter(ids)
    p1.setRenderHint(QtGui.QPainter.Antialiasing, False)
    p2.setRenderHint(QtGui.QPainter.Antialiasing, False)
    for t in order:
        a, b, c = (proj[v] for v in idx.tris[t][0])
        poly = QtGui.QPolygonF([QtCore.QPointF(a[0], a[1]), QtCore.QPointF(b[0], b[1]), QtCore.QPointF(c[0], c[1])])
        n = idx.face_normals[t]
        facing = -mi._dot(n, fwd)
        lam = abs(mi._dot(n, light))
        k = 0.30 + 0.70 * lam
        if facing < 0:
            k *= 0.55
        if mode == "parts":
            key = idx.groups[t]
        elif mode == "texture_sets":
            key = idx.materials[t]
        else:
            key = None
        if key is None:
            r = g = bl = 205
        else:
            col = base_cache.get(key)
            if col is None:
                col = base_cache[key] = _part_color(key)
            r, g, bl = col.red(), col.green(), col.blue()
        q = QtGui.QColor(int(r * k), int(g * k), int(bl * k))
        p1.setPen(q)
        p1.setBrush(q)
        p1.drawPolygon(poly)
        idc = QtGui.QColor((t >> 16) & 255, (t >> 8) & 255, t & 255)
        p2.setPen(idc)
        p2.setBrush(idc)
        p2.drawPolygon(poly)
    p1.end()
    p2.end()
    return img, ids


def _visible_parts(view: dict, ids, idx, step: int = 3, min_px: int = 60) -> list[dict]:
    """Per part: visible pixel count and a label anchor (from the id buffer)."""
    W, H = ids.width(), ids.height()
    buf, bpl = pixels.rgb_bytes(ids)
    acc: dict[str, list] = {}
    for y in range(0, H, step):
        row = y * bpl
        for x in range(0, W, step):
            o = row + x * 3
            rr, gg, bb = buf[o], buf[o + 1], buf[o + 2]
            if rr == 255 and gg == 255 and bb == 255:
                continue
            t = (rr << 16) | (gg << 8) | bb
            if t >= len(idx.tris):
                continue
            g = idx.groups[t]
            a = acc.get(g)
            if a is None:
                a = acc[g] = [0, 0.0, 0.0, []]
            a[0] += 1
            a[1] += x
            a[2] += y
            if len(a[3]) < 4000:
                a[3].append((x, y))
    out = []
    for g, (n, sx, sy, pts) in acc.items():
        if n * step * step < min_px:
            continue
        cx, cy = sx / n, sy / n
        ax, ay = min(pts, key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)
        out.append({"part": g, "pixels": n * step * step, "anchor": (ax, ay)})
    out.sort(key=lambda d: -d["pixels"])
    return out


# ---------------------------------------------------------------------------
# viewport capture (the real render)
# ---------------------------------------------------------------------------


def _top_hwnd(widget):
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    u.GetAncestor.restype = wintypes.HWND
    u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    return u, u.GetAncestor(wintypes.HWND(int(widget.window().winId())), 2)


def _minimised(widget) -> bool:
    try:
        u, hwnd = _top_hwnd(widget)
        return bool(u.IsIconic(hwnd))
    except Exception:  # noqa: BLE001 - non-Windows
        return bool(widget.window().isMinimized())


def _covered(widget, n: int = 9) -> float:
    """Share of a grid of points in the widget whose topmost window is not Painter's
    (Windows only; 0.0 where it cannot be asked). Works when the model fills the view,
    where the background-colour test in occlusion() has nothing to look at."""
    try:
        import ctypes
        from ctypes import wintypes

        u, top = _top_hwnd(widget)
        u.WindowFromPoint.restype = wintypes.HWND
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        ratio = widget.devicePixelRatioF()
        g = widget.mapToGlobal(widget.rect().topLeft())
        bad = total = 0
        for iy in range(n):
            for ix in range(n):
                x = (g.x() + (ix + 0.5) * widget.width() / n) * ratio
                y = (g.y() + (iy + 0.5) * widget.height() / n) * ratio
                h = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
                total += 1
                bad += int(not h or u.GetAncestor(h, 2) != top)
        return bad / max(total, 1)
    except Exception:  # noqa: BLE001
        return 0.0


def _wait_idle(max_s: float = 20.0) -> None:
    """Let Painter finish computing textures, so a grab right after a build shows them."""
    import substance_painter.project as project

    end = time.time() + max_s
    while time.time() < end:
        try:
            if not project.is_busy():
                return
        except Exception:  # noqa: BLE001
            return
        native.pump(150)


def occlusion(img, ids, step: int = 4) -> float:
    """Share of 'empty' pixels (no mesh in the id buffer) that are not
    viewport background: high means another window covered the viewport."""
    W, H = min(ids.width(), img.width()), min(ids.height(), img.height())
    bi, bpl_i = pixels.rgb_bytes(ids)
    bc, bpl_c = pixels.rgb_bytes(img)
    empty = []
    for y in range(int(H * 0.06), int(H * 0.94), step):
        for x in range(int(W * 0.03), int(W * 0.97), step):
            o = y * bpl_i + x * 3
            if bi[o] == 255 and bi[o + 1] == 255 and bi[o + 2] == 255:
                q = y * bpl_c + x * 3
                empty.append((bc[q + 2], bc[q + 1], bc[q]))
    if not empty:
        return 0.0
    # background is the most common colour among empty pixels
    from collections import Counter

    ref = Counter((b // 8, g // 8, r // 8) for b, g, r in empty).most_common(1)[0][0]
    off = sum(1 for b, g, r in empty
              if abs(b // 8 - ref[0]) + abs(g // 8 - ref[1]) + abs(r // 8 - ref[2]) > 3)
    return off / len(empty)


LAST_GRAB: dict = {}


def sync_view(view: dict, rotation, position, world_height: float | None) -> list[str]:
    """Make ``view`` describe the camera Painter actually applied (it may turn, move or zoom
    the camera differently from what was set, e.g. limit the pitch of a straight top view or
    the zoom), so the id buffer, picks and drawings match the viewport image. Turns that look
    the same way are not changes. Returns what was changed."""
    notes = []
    right, up, fwd = mi.camera_basis(float(rotation[0]), float(rotation[1]))
    if mi._dot(fwd, view["fwd"]) < 1 - 1e-10 or mi._dot(up, view["up"]) < 1 - 1e-10:
        notes.append(f"Painter turned the camera to pitch {float(rotation[0]):.4f}, yaw {float(rotation[1]):.4f} "
                     f"(asked {view['pitch']:.4f}, {view['yaw']:.4f})")
        view.update(pitch=float(rotation[0]), yaw=float(rotation[1]), right=right, up=up, fwd=fwd)
    if len(rotation) > 2 and abs(float(rotation[2])) > 1e-3:
        notes.append(f"Painter reports a camera roll of {float(rotation[2]):.4f} degrees (not modelled)")
    # in an orthographic view the image centre is the camera's axis: the point of that line
    # nearest the requested centre
    c, f = view["center"], view["fwd"]
    d = mi._dot(tuple(c[k] - position[k] for k in range(3)), f)
    seen = tuple(float(position[k]) + f[k] * d for k in range(3))
    px = view["world_height"] / view["H"]
    if math.dist(seen, c) > 0.01 * px:
        notes.append(f"the image centre is {math.dist(seen, c):.4g} units from the requested centre: "
                     "the view uses the real one")
        view["center"] = seen
    if world_height and abs(world_height - view["world_height"]) > 1e-4 * view["world_height"]:
        notes.append(f"Painter zoomed to a visible height of {world_height:.5g} (asked {view['world_height']:.5g})")
        view["world_height"] = float(world_height)
    return notes


def aim_camera(view: dict) -> list[str]:
    """Put Painter's camera on the view, then read back what Painter applied and make the
    view match it (sync_view). Returns the differences, also kept in view["camera_notes"]."""
    import substance_painter.display as display

    unit = native.ortho_unit()
    cam = display.Camera.get_default_camera()
    cam.projection_type = display.CameraProjectionType.Orthographic
    cam.orthographic_height = view["world_height"] / unit
    cam.rotation = [view["pitch"], view["yaw"], 0.0]
    c = view["center"]
    rot = list(cam.rotation)
    f = mi.camera_basis(float(rot[0]), float(rot[1]))[2]
    cam.position = [c[k] - f[k] * view["depth"] for k in range(3)]   # along the applied direction
    notes = sync_view(view, rot, list(cam.position), float(cam.orthographic_height) * unit)
    if notes:
        view["camera_notes"] = notes
        _save_views()
    return notes


def grab_viewport(view: dict, settle_ms: float = 700):
    """Put Painter's camera on the view and grab the viewport pixels."""
    from PySide6 import QtGui

    v = native.viewer()
    if (v.width(), v.height()) != (view["W"], view["H"]):
        raise ViewError("viewport size changed since the view was defined")
    aim_camera(view)
    # Painter may be covered or minimised while the person works in other apps: the window
    # renders itself into our bitmap (wincap.widget_image); a minimised one is restored
    # behind every other window for the grab. The screen is read only when nothing covers
    # the viewport, so another application's pixels are never returned.
    with wincap.behind(v, native.pump), wincap.hud_hidden(v) as hud:
        LAST_GRAB["hud_hidden"] = hud            # Painter's overlay dropdowns are not the model (P17)
        v.update()
        native.pump(settle_ms)
        _wait_idle()
        v.update()
        native.pump(120)
        img = wincap.widget_image(v)
        if img is not None:
            return img.convertToFormat(QtGui.QImage.Format_RGB32)
        if _minimised(v):
            raise ViewError("Painter's window is minimised, so the viewport is not drawn")
        covered = _covered(v)
        if covered:
            raise ViewError(f"another window covers {covered:.0%} of Painter's viewport")
        s = v.screen()
        g = v.mapToGlobal(v.rect().topLeft())
        sg = s.geometry()
        pm = s.grabWindow(0, g.x() - sg.x(), g.y() - sg.y(), v.width(), v.height())
    return pm.toImage().convertToFormat(QtGui.QImage.Format_RGB32)


# ---------------------------------------------------------------------------
# annotation + sheets
# ---------------------------------------------------------------------------

_AX = {(1, 0, 0): "+X", (-1, 0, 0): "-X", (0, 1, 0): "+Y", (0, -1, 0): "-Y", (0, 0, 1): "+Z", (0, 0, -1): "-Z"}


def _axis_name(v) -> str:
    best = max(_AX, key=lambda a: mi._dot(a, v))
    if mi._dot(best, v) > 0.97:
        return _AX[best]
    return "[" + ", ".join(f"{c:.2f}" for c in v) + "]"


def annotate(img, view: dict, labels: list[dict] | None = None, grid: int = 10, scale: float = 1.0):
    """Margins with 0..1 ticks, faint grid, title, axis legend and part labels."""
    from PySide6 import QtCore, QtGui

    W0, H0 = img.width(), img.height()
    if scale != 1.0:
        img = img.scaled(int(W0 * scale), int(H0 * scale), QtCore.Qt.IgnoreAspectRatio,
                         QtCore.Qt.SmoothTransformation)
    W, H = img.width(), img.height()
    L, T, R, B = 44, 56, 12, 30
    out = QtGui.QImage(W + L + R, H + T + B, QtGui.QImage.Format_RGB32)
    out.fill(QtGui.QColor(18, 18, 20))
    p = QtGui.QPainter(out)
    p.setRenderHint(QtGui.QPainter.Antialiasing, True)
    p.setRenderHint(QtGui.QPainter.TextAntialiasing, True)
    p.drawImage(L, T, img)
    f = QtGui.QFont("Segoe UI", 9)
    p.setFont(f)
    for i in range(grid + 1):
        x = L + W * i / grid
        y = T + H * i / grid
        pen = QtGui.QPen(QtGui.QColor(255, 220, 0, 70 if 0 < i < grid else 140))
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.drawLine(QtCore.QPointF(x, T), QtCore.QPointF(x, T + H))
        p.drawLine(QtCore.QPointF(L, y), QtCore.QPointF(L + W, y))
        p.setPen(QtGui.QColor(255, 220, 0))
        lab = f"{i / grid:.1f}"
        p.drawText(QtCore.QRectF(x - 20, T - 16, 40, 14), QtCore.Qt.AlignCenter, lab)
        p.drawText(QtCore.QRectF(2, y - 7, L - 6, 14), QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter, lab)
    fb = QtGui.QFont("Segoe UI", 11)
    fb.setBold(True)
    p.setFont(fb)
    p.setPen(QtGui.QColor(255, 255, 255))
    units_px = view["world_height"] / view["H"]
    p.drawText(QtCore.QPointF(L, 20), f"view {view['id']}: {view['name']}   (1 px = {units_px:.3g} units)")
    p.setFont(f)
    p.setPen(QtGui.QColor(190, 190, 200))
    p.drawText(QtCore.QPointF(L, T + H + 20),
               f"screen right = {_axis_name(view['right'])}   screen up = {_axis_name(view['up'])}   "
               f"looking along {_axis_name(view['fwd'])}")
    if labels:
        fl = QtGui.QFont("Segoe UI", 8)
        p.setFont(fl)
        fm = QtGui.QFontMetrics(fl)
        sx, sy = W / W0, H / H0
        for lab in labels:
            ax, ay = lab["anchor"]
            x, y = L + ax * sx, T + ay * sy
            text = lab["part"]
            w = fm.horizontalAdvance(text) + 6
            p.setPen(QtCore.Qt.NoPen)
            p.setBrush(QtGui.QColor(0, 0, 0, 165))
            p.drawRoundedRect(QtCore.QRectF(x - w / 2, y - 8, w, 15), 3, 3)
            p.setPen(QtGui.QColor(255, 255, 255))
            p.drawText(QtCore.QRectF(x - w / 2, y - 8, w, 15), QtCore.Qt.AlignCenter, text)
    p.end()
    return out


def sheet(images: list, cols: int = 3):
    from PySide6 import QtGui

    if len(images) == 1:
        return images[0]
    cols = max(1, min(cols, len(images)))
    rows = math.ceil(len(images) / cols)
    cw = max(i.width() for i in images)
    ch = max(i.height() for i in images)
    out = QtGui.QImage(cw * cols, ch * rows, QtGui.QImage.Format_RGB32)
    out.fill(QtGui.QColor(10, 10, 12))
    p = QtGui.QPainter(out)
    for k, im in enumerate(images):
        p.drawImage((k % cols) * cw, (k // cols) * ch, im)
    p.end()
    return out


# ---------------------------------------------------------------------------
# public op
# ---------------------------------------------------------------------------


def capture(params: dict[str, Any]) -> dict[str, Any]:
    """Capture labelled views. See the server tool for the parameters."""
    t0 = time.time()
    idx = native.mesh_index()
    specs = params.get("views") or ["front_right", "right", "top", "front"]
    source = params.get("source", "auto")  # viewport | mesh | auto
    mode = params.get("mode", "shaded")  # mesh render colouring
    want_labels = params.get("labels", True)
    max_px = int(params.get("max_size", 900))
    saved_cam = native.camera_state()
    v = native.viewer()
    out_imgs = []
    meta = []
    try:
        for spec in specs:
            if isinstance(spec, str):
                spec = {"name": spec}
            spec = dict(spec)
            for k in ("parts", "materials", "hide"):
                if k not in spec and params.get(k) is not None:
                    spec[k] = params[k]
            src = spec.get("source", source)
            use_vp = src == "viewport" or (src == "auto" and not (spec.get("parts") or spec.get("hide")
                                                                 or spec.get("materials")))
            if use_vp:
                v = native.viewer()
                W, H = v.width(), v.height()
            else:
                W = H = int(spec.get("size", params.get("size", 1000)))
            view = define_view(spec, idx, W, H)
            warn = None
            if use_vp:
                try:   # first, so the id buffer is rendered with the camera Painter really uses
                    aim_camera(view)
                except Exception as exc:  # noqa: BLE001 - reported as a warning
                    warn = f"could not set Painter's camera ({exc}); used the mesh render"
            _img, ids = render_mesh(view, mode, idx)
            img = _img
            got = "mesh"
            if use_vp and warn is None:
                try:
                    grabbed = grab_viewport(view)
                    occ = occlusion(grabbed, ids)
                    if occ > 0.04:
                        warn = (f"Painter's viewport was covered by another window ({occ:.0%} of the "
                                "background wrong); used the mesh render instead")
                    else:
                        img, got = grabbed, "viewport"
                except Exception as exc:  # noqa: BLE001
                    warn = f"viewport grab failed ({exc}); used the mesh render"
            # from the id buffer of the same camera, so also for viewport images and without labels
            seen = _visible_parts(view, ids, idx)
            scale = min(1.0, max_px / max(W, H))
            ann = annotate(img, view, seen if want_labels else None, scale=scale)
            path = os.path.join(_out_dir(), f"view_{view['id']}_{int(time.time() * 1000)}.png")
            ann.save(path, "PNG")
            out_imgs.append(ann)
            meta.append({
                "view_id": view["id"], "name": view["name"], "source": got, "image": path,
                **({"warning": warn} if warn else {}),
                **({"hud_hidden": LAST_GRAB.get("hud_hidden")} if got == "viewport" else {}),
                **({"camera_adjusted": view["camera_notes"]} if view.get("camera_notes") else {}),
                "pixel_size_world": round(view["world_height"] / H, 5),
                "visible_world": {"width": round(view["world_height"] * W / H, 4),
                                  "height": round(view["world_height"], 4),
                                  "center": [round(c, 4) for c in view["center"]]},
                "screen_right": [round(c, 4) for c in view["right"]],
                "screen_up": [round(c, 4) for c in view["up"]],
                "looking_along": [round(c, 4) for c in view["fwd"]],
                "visible_parts": [{"part": d["part"], "share": round(d["pixels"] / (W * H), 4)}
                                  for d in seen[:25]],
            })
    finally:
        native.restore_camera(saved_cam)
        native.pump(30)
    sh = sheet(out_imgs, int(params.get("columns", 2 if len(out_imgs) <= 4 else 3)))
    spath = os.path.join(_out_dir(), f"views_{int(time.time() * 1000)}.png")
    sh.save(spath, "PNG")
    from PySide6 import QtCore

    small = sh if max(sh.width(), sh.height()) <= 1800 else sh.scaled(
        1800, 1800, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)
    jpath = spath[:-4] + ".jpg"
    small.save(jpath, "JPG", 88)
    return {"sheet": spath, "sheet_jpg": jpath, "views": meta, "seconds": round(time.time() - t0, 2),
            "how_to_point": "give view_id and [x, y] in 0..1 of that view (the yellow ticks), "
                            "x to the right, y down from the top-left"}


# ---------------------------------------------------------------------------
# drawing on a view
# ---------------------------------------------------------------------------


def _densify_px(view: dict, pts, closed: bool, step_px: float):
    W, H = view["W"], view["H"]
    P = [(float(p[0]) * W, float(p[1]) * H) for p in pts]
    if closed and P and P[0] != P[-1]:
        P = P + [P[0]]
    out = []
    for a, b in zip(P, P[1:]):
        n = max(1, int(math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / step_px)))
        for i in range(n):
            t = i / n
            out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    if P:
        out.append(P[-1])
    return [(x / W, y / H) for x, y in out]


def chains_from_view(view_id: str, points, closed: bool = False, step_px: float = 1.5,
                     own_dirs=None, own_margin: float = 0.0, skip_parts=None) -> list[dict]:
    """A polyline drawn on a view image -> surface chains (geometry format).

    Each sample is ray-cast from the view; the line breaks where it leaves the
    model or jumps between surfaces at different depths (e.g. from the fuselage
    to a wing behind it)."""
    from . import geometry as geo

    view = get_view(view_id)
    idx = native.mesh_index()
    samples = _densify_px(view, points, closed, step_px)
    # "ownership": with several views drawing on one jet, each surface point is
    # drawn only by the view that faces it most squarely (no doubled or
    # grazing-angle stretched lines where views overlap)
    others = [_norm(d) for d in (own_dirs or [])]
    mine = view["dir"]
    hits = pick(view_id, samples)
    px_world = view["world_height"] / view["H"]
    limit = px_world * step_px * 6
    runs: list[list[dict]] = []
    cur: list[dict] = []
    prev = None
    for h in hits:
        if h is not None and skip_parts and h.get("part") in skip_parts:
            h = None  # the ray hit a part this line must not paint (e.g. a wing in front of the fuselage)
        if h is not None and others:
            nrm = h["normal"]
            me = mi._dot(nrm, mine)
            if me < max(mi._dot(nrm, o) for o in others) - own_margin:
                h = None
        if h is None:
            if len(cur) > 1:
                runs.append(cur)
            cur, prev = [], None
            continue
        if prev is not None and geo._dist(prev["pos"], h["pos"]) > limit:
            if len(cur) > 1:
                runs.append(cur)
            cur = []
        s = {"pos": h["pos"], "normal": h["normal"], "uv": h["uv"], "tri": h["tri"], "material": h["material"]}
        cur.append(s)
        prev = h
    if len(cur) > 1:
        runs.append(cur)
    whole = closed and len(runs) == 1 and len(runs[0]) == len(hits)
    out = []
    for r in runs:
        pts = geo._fill_seams(idx, r, whole)
        # the seam filler snaps to the NEAREST surface; across a gap (wing/slat/flap slots) that can be
        # a hidden face (e.g. the wing underside seen through the slot). Keep only camera-facing points.
        pieces, cur = [], []
        for q in pts:
            if mi._dot(q["normal"], mine) < 0.05:
                if len(cur) > 1:
                    pieces.append(cur)
                cur = []
                whole = False
                continue
            cur.append(q)
        if len(cur) > 1:
            pieces.append(cur)
        for pc in pieces:
            c = {"points": pc, "closed": whole and len(pieces) == 1, "kind": "view", "uv_exact": True}
            c["length"] = geo.chain_length(c)
            out.append(c)
    return out


def draw_brush(view_id: str, shapes: list[dict], params: dict) -> dict:
    """Native brush strokes drawn as seen in the view.

    For a viewport-sized view the camera is put on the view and the strokes
    are sent in screen space, so the brush lands on exactly what the view
    image shows. Other views go through surface picking (world space)."""
    view = get_view(view_id)
    v = native.viewer()
    strokes = []
    for sh in shapes:
        pts = [list(p) for p in sh["points"]]
        if sh.get("closed") and pts and pts[0][:2] != pts[-1][:2]:
            pts.append(pts[0])
        strokes.append(pts)
    p = {k: params[k] for k in ("layer_uid", "target", "brush", "tool", "pressure", "smooth") if k in params}
    if (v.width(), v.height()) == (view["W"], view["H"]):
        saved = native.camera_state()
        aim_camera(view)
        native.pump(250)
        try:
            p.update({"space": "screen", "normalized": True, "strokes": strokes, "restore_camera": False})
            r = native.paint_stroke(p)
        finally:
            native.restore_camera(saved)
            native.pump(30)
        r["method"] = "screen strokes in the view's camera"
        return r
    world = []
    for sh in shapes:
        for ch in chains_from_view(view_id, sh["points"], bool(sh.get("closed"))):
            world.append([list(q["pos"]) for q in ch["points"]])
    p.update({"space": "world", "strokes": world})
    r = native.paint_stroke(p)
    r["method"] = "picked surface points, world-space strokes"
    return r


# ---------------------------------------------------------------------------
# reference images (blueprints, panel diagrams, photos) aligned to a view
# ---------------------------------------------------------------------------

try:
    REFS  # type: ignore[used-before-def]  # noqa: B018
except NameError:
    REFS: dict[str, dict[str, Any]] = {}


def _fit_transform(src, dst):
    """Pixel-space transform from point pairs: 2 pairs -> similarity
    (scale, rotation, shift), 3+ -> least-squares affine. Returns 2x3 matrix."""
    n = len(src)
    if n < 2:
        raise ViewError("need at least 2 point pairs")
    if n == 2:
        (x0, y0), (x1, y1) = src
        (u0, v0), (u1, v1) = dst
        a = complex(x1 - x0, y1 - y0)
        b = complex(u1 - u0, v1 - v0)
        if abs(a) < 1e-9:
            raise ViewError("reference points coincide")
        m = b / a
        t = complex(u0, v0) - m * complex(x0, y0)
        return [[m.real, -m.imag, t.real], [m.imag, m.real, t.imag]]
    # affine least squares via normal equations (3x3)
    import itertools  # noqa: F401

    def solve(A, b):
        M = [row[:] + [bb] for row, bb in zip(A, b)]
        for i in range(3):
            piv = max(range(i, 3), key=lambda r: abs(M[r][i]))
            M[i], M[piv] = M[piv], M[i]
            if abs(M[i][i]) < 1e-12:
                raise ViewError("reference points are collinear")
            for r in range(3):
                if r != i:
                    f = M[r][i] / M[i][i]
                    M[r] = [M[r][k] - f * M[i][k] for k in range(4)]
        return [M[i][3] / M[i][i] for i in range(3)]

    AtA = [[0.0] * 3 for _ in range(3)]
    Atu = [0.0] * 3
    Atv = [0.0] * 3
    for (x, y), (u, v) in zip(src, dst):
        r = (x, y, 1.0)
        for i in range(3):
            Atu[i] += r[i] * u
            Atv[i] += r[i] * v
            for j in range(3):
                AtA[i][j] += r[i] * r[j]
    return [solve(AtA, Atu), solve(AtA, Atv)]


def add_reference(params: dict) -> dict:
    """Register a reference image aligned to a view.

    params: image (path), view_id, pairs [[[rx, ry], [vx, vy]], ...] with
    normalised coords (reference image, view image), id?, opacity?"""
    from PySide6 import QtCore, QtGui

    view = get_view(params["view_id"])
    ref = QtGui.QImage(params["image"])
    if ref.isNull():
        raise ViewError(f"cannot read image {params['image']}")
    RW, RH = ref.width(), ref.height()
    VW, VH = view["W"], view["H"]
    pairs = params["pairs"]
    src = [(float(a[0]) * RW, float(a[1]) * RH) for a, _b in pairs]
    dst = [(float(b[0]) * VW, float(b[1]) * VH) for _a, b in pairs]
    M = _fit_transform(src, dst)
    resid = []
    for (x, y), (u, v) in zip(src, dst):
        px = M[0][0] * x + M[0][1] * y + M[0][2]
        py = M[1][0] * x + M[1][1] * y + M[1][2]
        resid.append(math.hypot(px - u, py - v))
    rid = params.get("id") or f"ref{len(REFS) + 1}"
    REFS[rid] = {"id": rid, "image": params["image"], "view_id": view["id"], "M": M, "RW": RW, "RH": RH}
    out = overlay(rid, float(params.get("opacity", 0.5)), params.get("base"))
    out.update({"ref_id": rid, "fit_error_px": [round(r, 2) for r in resid]})
    return out


def ref_to_view(ref_id: str, pts) -> list[list[float]]:
    r = REFS.get(ref_id)
    if r is None:
        raise ViewError(f"unknown reference '{ref_id}'")
    view = get_view(r["view_id"])
    M = r["M"]
    out = []
    for p in pts:
        x, y = float(p[0]) * r["RW"], float(p[1]) * r["RH"]
        u = M[0][0] * x + M[0][1] * y + M[0][2]
        v = M[1][0] * x + M[1][1] * y + M[1][2]
        out.append([u / view["W"], v / view["H"]] + [float(c) for c in p[2:]])
    return out


def overlay(ref_id: str, opacity: float = 0.5, base: str | None = None) -> dict:
    """Composite: the view (mesh render, or 'viewport') with the reference
    image warped on top, annotated like a capture."""
    from PySide6 import QtCore, QtGui

    r = REFS[ref_id]
    view = get_view(r["view_id"])
    idx = native.mesh_index()
    img, _ids = render_mesh(view, "shaded", idx)
    if base == "viewport":
        try:
            img = grab_viewport(view)
        except Exception:  # noqa: BLE001
            pass
    ref = QtGui.QImage(r["image"])
    M = r["M"]
    tr = QtGui.QTransform(M[0][0], M[1][0], M[0][1], M[1][1], M[0][2], M[1][2])
    p = QtGui.QPainter(img)
    p.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
    p.setOpacity(max(0.0, min(1.0, opacity)))
    p.setTransform(tr)
    p.drawImage(0, 0, ref)
    p.end()
    scale = min(1.0, 900 / max(view["W"], view["H"]))
    ann = annotate(img, view, None, scale=scale)
    path = os.path.join(_out_dir(), f"overlay_{ref_id}_{int(time.time() * 1000)}.png")
    ann.save(path, "PNG")
    return {"image": path, "view_id": view["id"]}


# ---------------------------------------------------------------------------
# filled regions drawn on a view -> UV polygons
# ---------------------------------------------------------------------------

try:
    _IDCACHE  # type: ignore[used-before-def]  # noqa: B018
except NameError:
    _IDCACHE: dict[str, Any] = {}


def _visible_tris(view: dict, idx) -> tuple[Any, set]:
    key = view["id"]
    if key not in _IDCACHE:
        _img, ids = render_mesh(view, "shaded", idx)
        buf, bpl = pixels.rgb_bytes(ids)
        _IDCACHE.clear()
        _IDCACHE[key] = (ids, buf, bpl)
    return _IDCACHE[key]


def fills_from_view(view_id: str, polygons: list, value: float = 1.0, feather_px: float = 0.0) -> list[dict]:
    """Closed shapes on a view -> filled UV polygons on the surfaces the view
    shows (front-most surface only). Each visible triangle is clipped against
    the shape in view space and the pieces are mapped to UV exactly."""
    from PySide6 import QtCore, QtGui

    view = get_view(view_id)
    idx = native.mesh_index()
    ids, buf, bpl = _visible_tris(view, idx)
    W, H = view["W"], view["H"]
    items = []
    P = idx.positions
    for poly_pts in polygons:
        qpoly = QtGui.QPolygonF([QtCore.QPointF(float(x) * W, float(y) * H) for x, y in poly_pts])
        shape = QtGui.QPainterPath()
        shape.addPolygon(qpoly)
        shape.closeSubpath()
        br = shape.boundingRect().toAlignedRect().intersected(QtCore.QRect(0, 0, W, H))
        # candidate triangles: those visible inside the shape's box
        cand = set()
        for y in range(br.top(), br.bottom() + 1):
            row = y * bpl
            for x in range(br.left(), br.right() + 1):
                o = row + x * 3
                r, g, b = buf[o], buf[o + 1], buf[o + 2]
                if r == 255 and g == 255 and b == 255:
                    continue
                cand.add((r << 16) | (g << 8) | b)
        for t in cand:
            if t >= len(idx.tris):
                continue
            pi, ti, _ni = idx.tris[t]
            if min(ti) < 0:
                continue
            s = [project(view, P[i]) for i in pi]
            tri2 = QtGui.QPolygonF([QtCore.QPointF(a[0], a[1]) for a in s])
            tp = QtGui.QPainterPath()
            tp.addPolygon(tri2)
            tp.closeSubpath()
            inter = tp.intersected(shape)
            if inter.isEmpty():
                continue
            # affine map view-2D -> UV for this triangle
            (x0, y0, _), (x1, y1, _), (x2, y2, _) = s
            det = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
            if abs(det) < 1e-9:
                continue
            uv0, uv1, uv2 = (idx.uvs[i] for i in ti)

            def to_uv(px, py):
                l1 = ((px - x0) * (y2 - y0) - (x2 - x0) * (py - y0)) / det
                l2 = ((x1 - x0) * (py - y0) - (px - x0) * (y1 - y0)) / det
                l0 = 1 - l1 - l2
                return (uv0[0] * l0 + uv1[0] * l1 + uv2[0] * l2, uv0[1] * l0 + uv1[1] * l1 + uv2[1] * l2)

            for qp in inter.toFillPolygons():
                pts = [to_uv(qp.at(k).x(), qp.at(k).y()) for k in range(qp.count())]
                if len(pts) >= 3:
                    items.append({"kind": "poly", "material": idx.materials[t], "uv": pts, "tri": t,
                                  "value": value, "width_uv": 0.0})
    return items
