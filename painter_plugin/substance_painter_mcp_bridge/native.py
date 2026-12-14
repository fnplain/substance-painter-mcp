"""Native painting: real brush strokes and paths through Painter's own tools.

Painter's Python API cannot paint ("Strokes are not accessible from the Python
API" - layerstack.py). But this plugin runs inside Painter's Qt event loop, so
it can do what a pen tablet does: deliver ``QTabletEvent``s (with pressure)
straight to the 3D viewport widget. Painter's brush engine then paints them
exactly as if a person had drawn them - current brush, alpha, material,
symmetry, undo, everything. The OS cursor is never touched and Painter does
not need to be the focused window.

Precision comes from controlling the camera: for each stroke segment the
camera is made orthographic, looking straight down the surface normal and
centred on the stroke, so the world -> pixel mapping is known exactly
(``meshindex.project_ortho``). UV input is converted to surface points through
an exported copy of the mesh (``meshindex.MeshIndex``).

Everything here must run on Painter's main thread (the bridge guarantees it).
"""

from __future__ import annotations

import math
import os
import tempfile
import time
from typing import Any

import substance_painter.display as display
import substance_painter.export as export
import substance_painter.layerstack as layerstack
import substance_painter.project as project
import substance_painter.textureset as textureset
import substance_painter.ui as spui
from PySide6 import QtCore, QtGui, QtWidgets

from . import meshindex as mi

# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------


class NativeError(Exception):
    def __init__(self, message: str, kind: str = "native_error"):
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------------------
# widgets & event pumping
# ---------------------------------------------------------------------------



def _alive(w) -> bool:
    try:
        import shiboken6
        if not shiboken6.isValid(w):
            return False
        w.objectName()
        return True
    except (RuntimeError, ImportError):
        return False


def _live_widgets():
    """All live widgets of the app (skips wrappers whose C++ widget Painter already deleted)."""
    for w in QtWidgets.QApplication.allWidgets():
        try:
            w.metaObject()
            w.isVisible()
        except RuntimeError:
            continue
        if _alive(w):
            yield w


def _live_child(parent, cls, name):
    """findChild that survives Painter rebuilding its UI: PySide can hand back a wrapper whose C++
    widget was deleted. Try every match under ``parent``, then every live widget of the app."""
    try:
        for w in parent.findChildren(cls, name):
            if _alive(w):
                return w
        dead_parent = False
    except RuntimeError:  # the parent itself was rebuilt (e.g. tool options bar after a tool switch)
        dead_parent = True
    if dead_parent:
        found = [w for w in _live_widgets() if isinstance(w, cls) and w.objectName() == name]
        vis = [w for w in found if w.isVisible()]
        return (vis or found or [None])[0]
    if parent is main_window() or isinstance(parent, QtWidgets.QMainWindow):
        for w in QtWidgets.QApplication.allWidgets():
            if _alive(w) and isinstance(w, cls) and w.objectName() == name:
                return w
    return None


def main_window() -> QtWidgets.QMainWindow:
    return spui.get_main_window()


def viewer() -> QtWidgets.QWidget:
    v = None
    try:
        import shiboken6
        valid = shiboken6.isValid
    except ImportError:  # pragma: no cover
        valid = lambda o: True  # noqa: E731
    # Painter can recreate the viewport (e.g. after reopening a project); PySide may still hand back
    # the dead wrapper first, so pick the first live, visible one
    cands = list(main_window().findChildren(QtWidgets.QWidget, "Viewer3D"))
    # findChildren can return only a stale wrapper after Painter rebuilds its viewport;
    # QApplication.allWidgets() still lists the live one
    cands += [w for w in QtWidgets.QApplication.allWidgets() if valid(w) and w.objectName() == "Viewer3D"]
    for w in cands:
        try:
            if valid(w) and w.isVisible() and w.width() > 0 and w.mapToGlobal(w.rect().topLeft()) is not None:
                v = w
                break
        except RuntimeError:
            continue
    if v is None:
        raise NativeError(
            "The 3D viewport is not visible. Switch Painter to the 3D view (F1/F3) "
            "and make sure the window is not minimised.",
            kind="viewport_unavailable",
        )
    return v


def pump(ms: float) -> None:
    """Run Painter's event loop for ``ms`` milliseconds (lets it render/apply)."""
    end = time.perf_counter() + ms / 1000.0
    app = QtWidgets.QApplication.instance()
    while True:
        app.processEvents(QtCore.QEventLoop.AllEvents, 5)
        if time.perf_counter() >= end:
            break
        time.sleep(0.002)


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------

#: tool name -> (toolbar button objectName, menu action text or None)
TOOLS: dict[str, tuple[str, str | None]] = {
    "paint": ("Paint", None),
    "eraser": ("Eraser", None),
    "projection": ("PaintProjective", None),
    "polygon_fill": ("Geometry", None),
    "smudge": ("Smudge", None),
    "clone": ("Clone", None),
    "path": ("Curve", "Paint along path"),
    "path_fill": ("Curve", "Filled path"),
    "path_ribbon": ("Curve", "Ribbon path"),
    "path_erase": ("Curve", "Erase along path"),
    "path_smudge": ("Curve", "Smudge along path"),
}


def select_tool(name: str) -> dict[str, Any]:
    key = name.lower().replace(" ", "_").replace("-", "_")
    if key not in TOOLS:
        raise NativeError(f"Unknown tool {name!r}. Use one of: {', '.join(TOOLS)}", "bad_params")
    button_name, action_text = TOOLS[key]
    cands = list(main_window().findChildren(QtWidgets.QAbstractButton, button_name))
    cands += [w for w in QtWidgets.QApplication.allWidgets()
              if _alive(w) and isinstance(w, QtWidgets.QAbstractButton) and w.objectName() == button_name]
    button, actions = None, None
    for b in cands:
        try:
            actions = [a for a in b.actions() if a.isCheckable() and a.text()]
            button = b
            break
        except RuntimeError:  # stale wrapper of a widget Painter rebuilt
            continue
    if button is None:
        raise NativeError(f"Tool button {button_name!r} not found in this Painter version.")
    chosen = None
    if action_text:
        chosen = next((a for a in actions if a.text() == action_text), None)
    elif actions:
        # the first checkable action is the tool itself (later ones are variants)
        chosen = actions[0]
    if chosen is not None:
        chosen.trigger()
    else:
        button.click()
    pump(120)
    _close_popup_menus()
    return {"tool": key, "action": chosen.text() if chosen else button_name}


def _close_popup_menus() -> None:
    for w in QtWidgets.QApplication.topLevelWidgets():
        if isinstance(w, QtWidgets.QMenu) and w.isVisible():
            w.close()


# ---------------------------------------------------------------------------
# brush settings
# ---------------------------------------------------------------------------

_TOOLBAR_SLIDERS = {"size": "size", "flow": "flow", "opacity": "opacity", "spacing": "spacing"}


def _slider_value(slider: QtWidgets.QWidget) -> float | None:
    edit = _live_child(slider, QtWidgets.QLineEdit, "value")
    try:
        return float(edit.text()) if edit else None
    except ValueError:
        return None


def _set_slider(slider: QtWidgets.QWidget, value: float) -> float | None:
    QtCore.QMetaObject.invokeMethod(
        slider, "setValue", QtCore.Qt.DirectConnection, QtCore.Q_ARG(float, float(value))
    )
    pump(30)
    return _slider_value(slider)


def _toolbar() -> QtWidgets.QWidget:
    tb = _live_child(main_window(), QtWidgets.QWidget, "paint_editor_toolbar_current_tool")
    if tb is None:
        # Painter builds this toolbar only while a paint layer or a mask is selected AND a
        # painting tool is active: with a fill layer selected there is nothing to set (seen
        # live on 12.2; this was the "brush size has no effect after relaunch" report)
        raise NativeError("The brush toolbar does not exist right now. Painter shows it only while a paint "
                          "layer or a mask is selected and a painting tool is active: pass layer_uid "
                          "(and target 'mask' for a mask), or select a paint layer first.", "no_paint_target")
    return tb


def _labelled_widgets(class_name: str) -> list[tuple[str, QtWidgets.QWidget]]:
    """Visible widgets of ``class_name`` with the nearest human label above them."""
    out = []
    for w in _live_widgets():
        if w.metaObject().className() != class_name or not w.isVisible():
            continue
        label = ""
        p = w
        for _ in range(4):
            p = p.parentWidget()
            if p is None:
                break
            texts = [
                lab.text()
                for lab in p.findChildren(QtWidgets.QLabel)
                if lab.isVisible() and lab.text() and not lab.text().startswith("<html")
            ]
            if texts:
                label = QtGui.QTextDocumentFragment.fromHtml(texts[0]).toPlainText().strip()
                break
        out.append((label, w))
    return out


def _channel_sliders() -> dict[str, QtWidgets.QWidget]:
    """Material sliders in the Properties panel keyed by their title (Roughness, ...)."""
    out = {}
    for s in _live_widgets():
        if s.metaObject().className() != "Alg::Slider" or not s.isVisible():
            continue
        title = _live_child(s, QtWidgets.QLabel, "title")
        if title and title.text():
            out.setdefault(title.text().strip().lower(), s)
    return out


def _color_buttons() -> dict[str, QtWidgets.QWidget]:
    return {label.lower(): w for label, w in _labelled_widgets("Alg::ColorButton")}


def set_color(channel: str, hex_color: str) -> str:
    buttons = _color_buttons()
    key = channel.lower()
    btn = buttons.get(key) or next((w for k, w in buttons.items() if key in k), None)
    if btn is None:
        raise NativeError(
            f"No colour control for channel {channel!r} on the current tool. "
            f"Available: {', '.join(buttons) or 'none'}. Is the channel enabled in the "
            "tool's material?",
            "bad_params",
        )
    zone = _live_child(btn, QtWidgets.QToolButton, "colorZone")
    before = {id(w) for w in QtWidgets.QApplication.topLevelWidgets() if w.isVisible()}
    zone.click()
    pump(150)
    dialog = next(
        (
            w
            for w in QtWidgets.QApplication.topLevelWidgets()
            if w.isVisible() and id(w) not in before and _live_child(w, QtWidgets.QLineEdit, "colorHexa")
        ),
        None,
    )
    if dialog is None:
        raise NativeError("Painter's colour picker did not open.")
    edit = _live_child(dialog, QtWidgets.QLineEdit, "colorHexa")
    edit.setText(hex_color.lstrip("#").upper())
    edit.editingFinished.emit()
    for t in (QtCore.QEvent.KeyPress, QtCore.QEvent.KeyRelease):
        QtWidgets.QApplication.sendEvent(
            edit, QtGui.QKeyEvent(t, QtCore.Qt.Key_Return, QtCore.Qt.NoModifier)
        )
    pump(60)
    result = edit.text()
    dialog.close()
    pump(60)
    return result


def _grayscale_slider():
    for w in _live_widgets():
        if w.metaObject().className() == "Alg::GrayScaleSlider" and w.isVisible():
            return w
    return None


def set_grayscale(value: float) -> str:
    """Brush value when painting a mask (the 'Grayscale' control), 0..1."""
    g = _grayscale_slider()
    if g is None:
        raise NativeError("No grayscale control visible: select a mask (target='mask') first.", "bad_params")
    edit = _live_child(g, QtWidgets.QLineEdit, "value")
    if edit is None:
        raise NativeError("Grayscale control has no value field.")
    edit.setText(f"{float(value):g}")
    edit.editingFinished.emit()
    for t in (QtCore.QEvent.KeyPress, QtCore.QEvent.KeyRelease):
        QtWidgets.QApplication.sendEvent(edit, QtGui.QKeyEvent(t, QtCore.Qt.Key_Return, QtCore.Qt.NoModifier))
    pump(60)
    return edit.text()


def _hex_to_gray(h: str) -> float:
    h = h.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return round(0.2126 * r + 0.7152 * g + 0.0722 * b, 4)


def set_brush(params: dict[str, Any]) -> dict[str, Any]:
    """Apply brush settings. Keys: size, flow, opacity, spacing, color, colors{}, channels{},
    grayscale (mask painting; a ``color`` is converted to grey when a mask is selected)."""
    applied: dict[str, Any] = {}
    if params.get("layer_uid") is not None:
        _select_target(params)                  # the toolbar exists only for a paintable target
        pump(150)
    if params.get("grayscale") is not None:
        applied["grayscale"] = set_grayscale(params["grayscale"])
    elif params.get("color") and not params.get("colors") and _grayscale_slider() is not None \
            and not _color_buttons():
        applied["grayscale"] = set_grayscale(_hex_to_gray(params["color"]))
        params = {k: v for k, v in params.items() if k != "color"}
    tb = None
    for key, obj_name in _TOOLBAR_SLIDERS.items():
        if params.get(key) is None:
            continue
        tb = tb or _toolbar()
        slider = _live_child(tb, QtWidgets.QWidget, obj_name)
        if slider is None:
            raise NativeError(f"The current tool has no {key!r} setting.", "bad_params")
        applied[key] = _set_slider(slider, params[key])
    colors = dict(params.get("colors") or {})
    if params.get("color"):
        colors.setdefault("Base color", params["color"])
    for channel, hex_color in colors.items():
        applied[f"color:{channel}"] = set_color(channel, hex_color)
    channels = params.get("channels") or {}
    if channels:
        sliders = _channel_sliders()
        for name, value in channels.items():
            s = sliders.get(name.lower())
            if s is None:
                raise NativeError(
                    f"No slider titled {name!r}. Available: {', '.join(sorted(sliders))}",
                    "bad_params",
                )
            applied[name] = _set_slider(s, value)
    return {"applied": applied}


def get_brush() -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        tb = _toolbar()
        for key, obj_name in _TOOLBAR_SLIDERS.items():
            s = _live_child(tb, QtWidgets.QWidget, obj_name)
            if s is not None and s.isVisible():
                out[key] = _slider_value(s)
    except NativeError:
        pass
    out["sliders"] = {k: _slider_value(s) for k, s in _channel_sliders().items()}
    out["colors"] = sorted(_color_buttons())
    return out


# ---------------------------------------------------------------------------
# camera
# ---------------------------------------------------------------------------


def camera_state() -> dict[str, Any]:
    c = display.Camera.get_default_camera()
    return {
        "position": list(c.position),
        "rotation": list(c.rotation),
        "projection_type": c.projection_type.name,
        "orthographic_height": c.orthographic_height,
        "world_height": _world_height(c.orthographic_height),
        "field_of_view": c.field_of_view,
    }


def _world_height(oh: float) -> float | None:
    try:
        return round(oh * ortho_unit(), 4)
    except Exception:
        return None


def restore_camera(state: dict[str, Any]) -> None:
    c = display.Camera.get_default_camera()
    c.projection_type = getattr(display.CameraProjectionType, state["projection_type"])
    c.field_of_view = state["field_of_view"]
    c.orthographic_height = state["orthographic_height"]
    c.position = state["position"]
    c.rotation = state["rotation"]


def ortho_unit() -> float:
    """World units per unit of ``Camera.orthographic_height``.

    Measured on Painter 12.2: the orthographic height is normalised by half
    the largest bounding-box dimension of the scene (a mesh 1862 units long
    gives 931 world units per 1.0). Meshes of size ~2 make it look like world
    units, which is why this only shows on real-scale assets.
    """
    try:
        r = float(project.get_scene_bounding_box().radius)
        if r > 0:
            return r
    except Exception:  # noqa: BLE001 - older Painter: fall back to the mesh
        pass
    idx = mesh_index()
    lo, hi = idx.bbox_min, idx.bbox_max
    return max(max(hi[k] - lo[k] for k in range(3)) / 2.0, 1e-9)


def look_at_surface(center: mi.Vec3, normal: mi.Vec3, ortho_height: float, distance: float):
    """Orthographic camera looking straight at ``center`` against ``normal``.

    Returns (right, up) basis vectors for projecting points.
    """
    forward = (-normal[0], -normal[1], -normal[2])
    pitch, yaw = mi.camera_angles_for_direction(forward)
    right, up, fwd = mi.camera_basis(pitch, yaw)
    c = display.Camera.get_default_camera()
    c.projection_type = display.CameraProjectionType.Orthographic
    c.orthographic_height = float(ortho_height) / ortho_unit()
    c.rotation = [pitch, yaw, 0.0]
    c.position = [center[k] - fwd[k] * distance for k in range(3)]
    return right, up


# ---------------------------------------------------------------------------
# mesh cache
# ---------------------------------------------------------------------------

_MESH: dict[str, Any] = {"key": None, "index": None}


def mesh_index(refresh: bool = False) -> mi.MeshIndex:
    if not project.is_open():
        raise NativeError("No project is open.", "no_project")
    key = (project.file_path(), project.last_imported_mesh_path())
    if refresh or _MESH["key"] != key or _MESH["index"] is None:
        path = os.path.join(tempfile.gettempdir(), "substance_painter_mcp_mesh.obj")
        result = export.export_mesh(path, export.MeshExportOption.BaseMesh)
        if "Success" not in str(result.status):
            raise NativeError(f"Mesh export failed: {result.message}")
        _MESH["index"] = mi.MeshIndex.from_obj(path)
        _MESH["key"] = key
    idx = _MESH["index"]
    # the OBJ names materials as imported; texture sets can be renamed at any time since,
    # so the names are matched again on every call (a few API reads, no export)
    sets = texture_set_meshes()
    if sets is not None:
        mapping, unmapped = mi.material_map(idx.groups_by_material(), sets)
        if mapping != idx.material_map:
            idx.apply_material_map(mapping)
        idx.unmapped_materials = unmapped
    return idx


def texture_set_meshes() -> dict[str, list[str]] | None:
    """{texture set name: its mesh names}; None if the API cannot list them."""
    from .ops import _tsname

    try:
        return {_tsname(s): [str(n) for n in (_try_meshes(s) or ())] for s in textureset.all_texture_sets()}
    except Exception:  # noqa: BLE001
        return None


def _try_meshes(s):
    try:
        return list(s.all_mesh_names())
    except Exception:  # noqa: BLE001 - older API: no mesh names, the name match still works
        return []


def invalidate_mesh() -> None:
    _MESH["key"] = None
    _MESH["index"] = None


def _active_texture_set_name() -> str:
    from .ops import _tsname

    return _tsname(textureset.get_active_stack().material())


# ---------------------------------------------------------------------------
# input synthesis
# ---------------------------------------------------------------------------

_PEN = None


def _pen() -> QtGui.QPointingDevice:
    global _PEN
    if _PEN is None:
        ID = QtGui.QInputDevice
        PD = QtGui.QPointingDevice
        _PEN = PD(
            "substance-painter-mcp pen",
            0x5350_4D43,
            ID.DeviceType.Stylus,
            PD.PointerType.Pen,
            ID.Capability.Position | ID.Capability.Pressure,
            1,
            3,
        )
    return _PEN


def _tablet(v, kind, x: float, y: float, pressure: float, pressed: bool) -> None:
    lp = QtCore.QPointF(x, y)
    gp = QtCore.QPointF(v.mapToGlobal(lp.toPoint()))
    button = QtCore.Qt.LeftButton if kind != QtCore.QEvent.TabletMove else QtCore.Qt.NoButton
    buttons = QtCore.Qt.LeftButton if pressed else QtCore.Qt.NoButton
    ev = QtGui.QTabletEvent(
        kind, _pen(), lp, gp, max(0.0, min(1.0, pressure)), 0.0, 0.0, 0.0, 0.0, 0.0,
        QtCore.Qt.NoModifier, button, buttons,
    )
    QtWidgets.QApplication.sendEvent(v, ev)


def _mouse(v, kind, x: float, y: float, pressed: bool) -> None:
    lp = QtCore.QPointF(x, y)
    gp = QtCore.QPointF(v.mapToGlobal(lp.toPoint()))
    button = QtCore.Qt.NoButton if kind == QtCore.QEvent.MouseMove else QtCore.Qt.LeftButton
    buttons = QtCore.Qt.LeftButton if pressed else QtCore.Qt.NoButton
    QtWidgets.QApplication.sendEvent(
        v, QtGui.QMouseEvent(kind, lp, gp, button, buttons, QtCore.Qt.NoModifier)
    )


def draw_screen_stroke(samples: list[tuple[float, float, float]], event_ms: float = 4.0) -> int:
    """Send one pen stroke of (x_px, y_px, pressure) samples to the viewport."""
    v = viewer()
    if not samples:
        return 0
    x, y, p = samples[0]
    _tablet(v, QtCore.QEvent.TabletMove, x, y, 0.0, False)  # hover first, like a real pen
    pump(event_ms)
    _tablet(v, QtCore.QEvent.TabletPress, x, y, p, True)
    for x, y, p in samples[1:]:
        pump(event_ms)
        _tablet(v, QtCore.QEvent.TabletMove, x, y, p, True)
    pump(event_ms)
    x, y, p = samples[-1]
    _tablet(v, QtCore.QEvent.TabletRelease, x, y, 0.0, False)
    pump(40)
    return len(samples)


def click(x: float, y: float) -> None:
    v = viewer()
    _mouse(v, QtCore.QEvent.MouseMove, x, y, False)
    pump(15)
    _mouse(v, QtCore.QEvent.MouseButtonPress, x, y, True)
    pump(15)
    _mouse(v, QtCore.QEvent.MouseButtonRelease, x, y, False)
    pump(40)


def key(qt_key: int) -> None:
    v = viewer()
    for t in (QtCore.QEvent.KeyPress, QtCore.QEvent.KeyRelease):
        QtWidgets.QApplication.sendEvent(v, QtGui.QKeyEvent(t, qt_key, QtCore.Qt.NoModifier))
    pump(40)


# ---------------------------------------------------------------------------
# point resolution
# ---------------------------------------------------------------------------


def _normalise(points: list[Any], space: str) -> list[tuple[float, ...]]:
    """Caller points -> tuples of (coords..., pressure).

    Accepted forms: [a, b], [a, b, pressure], {"uv"/"position"/"xy": [...], "pressure": p}
    (world points have three coordinates).
    """
    dims = 3 if space == "world" else 2
    out = []
    for raw in points:
        if isinstance(raw, dict):
            coords = raw.get("uv") or raw.get("position") or raw.get("xy") or raw.get("p")
            pressure = float(raw.get("pressure", 1.0))
        else:
            coords = list(raw)
            pressure = float(coords[dims]) if len(coords) > dims else 1.0
        if coords is None or len(coords) < dims:
            raise NativeError(f"Each {space} point needs {dims} coordinates.", "bad_params")
        out.append(tuple(float(c) for c in coords[:dims]) + (pressure,))
    return out


def _resolve_points(
    points: list[Any],
    space: str,
    texture_set: str | None,
    resample: float | None = None,
    smooth: bool = True,
):
    """Resample the caller's polyline in its own space, then map it onto the surface.

    Resampling *before* projecting is what keeps long strokes on the surface:
    a straight line between two far UV points is a curve over the mesh, not a
    chord through it.
    Returns (list of {"pos", "normal", "pressure"} or {"xy", "pressure"}, MeshIndex|None).
    """
    space = space.lower()
    if space not in ("uv", "world", "screen"):
        raise NativeError("space must be 'uv', 'world' or 'screen'", "bad_params")
    raw = _normalise(points, space)
    if space == "screen":
        return [{"xy": p[:2], "pressure": p[2]} for p in raw], None
    idx = mesh_index()
    dims = 2 if space == "uv" else 3
    if resample is None:
        resample = 0.003 if space == "uv" else idx.radius * 0.006
    if len(raw) > 1 and resample > 0:
        raw = mi.densify(raw, resample, dims=dims, smooth=smooth)
    material = None
    if space == "uv":
        material = texture_set or _active_texture_set_name()
        if material not in idx.material_names and len(idx.material_names) == 1:
            material = None  # single texture set: names need not match
    out = []
    misses = 0
    for p in raw:
        if space == "uv":
            sp = idx.uv_to_surface(p[0], p[1], material)
        else:
            sp = idx.nearest_surface(p[:3])
        if sp is None:
            misses += 1
            out.append(None)  # gap: off-island UV, the stroke is split here
            continue
        out.append({"pos": sp.position, "normal": sp.normal, "pressure": p[dims]})
    if misses == len(out):
        raise NativeError(
            f"None of the points fall on a UV island of texture set {material!r}.", "bad_params"
        )
    return out, idx


def _segments(pts: list[dict | None], max_angle: float, jump: float) -> list[list[dict]]:
    """Split where the surface turns too far for one camera, at UV seams (jumps),
    and at gaps (points that fell outside the UV islands)."""
    segs: list[list[dict]] = [[]]
    for p in pts:
        seg = segs[-1]
        if p is None:
            if seg:
                segs.append([])
            continue
        if not seg:
            seg.append(p)
            continue
        n = mi.mean_normal(q["normal"] for q in seg)
        far = mi.distance(p["pos"], seg[-1]["pos"]) > jump
        if far or mi.angle_deg(n, p["normal"]) > max_angle:
            # overlap one sample so consecutive segments join
            segs.append([seg[-1]] if not far else [])
        segs[-1].append(p)
    return [s for s in segs if s]


def _frame(seg: list[dict], idx: mi.MeshIndex, margin: float):
    """Camera for a segment: centre, normal, ortho height, and pixel projector."""
    v = viewer()
    W, H = v.width(), v.height()
    n = mi.mean_normal(q["normal"] for q in seg)
    xs = [q["pos"] for q in seg]
    center = tuple(sum(p[k] for p in xs) / len(xs) for k in range(3))
    # extent in the camera plane
    pitch, yaw = mi.camera_angles_for_direction((-n[0], -n[1], -n[2]))
    right, up, _ = mi.camera_basis(pitch, yaw)
    ext_r = max(abs(mi._dot(mi._sub(p, center), right)) for p in xs) * 2
    ext_u = max(abs(mi._dot(mi._sub(p, center), up)) for p in xs) * 2
    min_h = idx.radius * 0.15
    ortho_h = max(ext_u, ext_r * H / W, min_h) * margin
    look_at_surface(center, n, ortho_h, idx.radius * 4)

    def to_px(p):
        return mi.project_ortho(p, center, right, up, ortho_h, W, H)

    return to_px, ortho_h, n


# ---------------------------------------------------------------------------
# public operations
# ---------------------------------------------------------------------------


def _drawn(fn):
    """Painting projects the brush through the drawn viewport: a minimised Painter is
    restored behind the person's windows for the call (capture.behind), then minimised."""
    import functools

    @functools.wraps(fn)
    def run(*a, **k):
        from . import capture

        with capture.behind(viewer(), pump):
            return fn(*a, **k)
    return run


def _select_target(params: dict[str, Any]) -> None:
    uid = params.get("layer_uid")
    if uid is None:
        return
    node = layerstack.get_node_by_uid(int(uid))
    if isinstance(node, list):
        node = node[0]
    layerstack.set_selected_nodes([node])
    target = params.get("target")
    if target:
        st = getattr(layerstack.SelectionType, target.capitalize(), None)
        if st is None:
            raise NativeError("target must be 'content' or 'mask'", "bad_params")
        layerstack.set_selection_type(node, st)
    pump(80)


@_drawn
def paint_stroke(params: dict[str, Any]) -> dict[str, Any]:
    """Paint one or more native brush strokes.

    params:
      strokes: [[point, ...], ...]  (or ``points`` for a single stroke)
      space: "uv" | "world" | "screen"   (default "uv")
      texture_set: texture set for uv lookups (default active)
      tool: tool to use (default: keep current; "paint" if current is not a brush)
      layer_uid / target: paint layer (and "content"/"mask") to paint into
      brush: settings dict passed to set_brush before painting
      pressure: default pressure multiplier
      max_turn_deg: split a stroke when the surface turns more than this (default 50)
      smooth: interpolate a Catmull-Rom curve through the points (default true)
      step_px: max pixel distance between pen events (default 3)
      restore_camera: put the user's camera back afterwards (default true)
    """
    if not project.is_open():
        raise NativeError("No project is open.", "no_project")
    strokes = params.get("strokes")
    if strokes is None and params.get("points") is not None:
        strokes = [params["points"]]
    if not strokes:
        raise NativeError("Give 'strokes' (list of point lists) or 'points'.", "bad_params")
    space = params.get("space", "uv")
    _select_target(params)
    if params.get("tool"):
        select_tool(params["tool"])
    if params.get("brush"):
        set_brush(params["brush"])

    saved = camera_state()
    report = []
    step_px = float(params.get("step_px", 3.0))
    smooth = bool(params.get("smooth", True))
    gain = float(params.get("pressure", 1.0))
    event_ms = float(params.get("event_ms", 4.0))
    try:
        for s_i, raw in enumerate(strokes):
            pts, idx = _resolve_points(
                raw, space, params.get("texture_set"), params.get("resample"), smooth
            )
            if space == "screen":
                v = viewer()
                norm = bool(params.get("normalized", True))
                samples = [
                    (
                        q["xy"][0] * (v.width() if norm else 1),
                        q["xy"][1] * (v.height() if norm else 1),
                        q["pressure"] * gain,
                    )
                    for q in pts
                ]
                if smooth:
                    samples = mi.densify(samples, step_px)
                report.append({"stroke": s_i, "segments": 1, "events": draw_screen_stroke(samples, event_ms)})
                continue
            good = [p for p in pts if p is not None]
            spacing = [mi.distance(a["pos"], b["pos"]) for a, b in zip(good, good[1:])] or [0.0]
            median = sorted(spacing)[len(spacing) // 2]
            jump = max(median * 8, idx.radius * 0.03)
            segs = _segments(pts, float(params.get("max_turn_deg", 50)), jump)
            events = 0
            for seg in segs:
                to_px, ortho_h, n = _frame(seg, idx, float(params.get("margin", 1.6)))
                pump(float(params.get("settle_ms", 180)))
                samples = []
                for q in seg:
                    x, y = to_px(q["pos"])
                    samples.append((x, y, q["pressure"] * gain))
                if len(samples) > 1:
                    samples = mi.densify(samples, step_px, smooth=False)
                events += draw_screen_stroke(samples, event_ms)
            report.append(
                {
                    "stroke": s_i,
                    "samples": len(good),
                    "off_island": len(pts) - len(good),
                    "segments": len(segs),
                    "events": events,
                }
            )
    finally:
        if params.get("restore_camera", True):
            restore_camera(saved)
            pump(60)
    # Painter records one "Add stroke" history entry per pen-down (seen live on 12.2: a stroke
    # split into 3 segments is 3 entries); undoing the whole call takes this many undos
    return {"strokes": report, "undo_steps": int(sum(r.get("segments", 1) for r in report))}


@_drawn
def paint_path(params: dict[str, Any]) -> dict[str, Any]:
    """Create an editable Path-tool path through surface points.

    Each vertex is placed with the camera re-centred straight above it, so any
    point on the mesh is reachable and placement is exact.

    params: points, space ("uv"|"world"), mode ("path", "path_fill", "path_ribbon",
    "path_erase", "path_smudge"), layer_uid/target, brush, close (bool),
    finish (bool, default true: press Enter to end editing).
    """
    if not project.is_open():
        raise NativeError("No project is open.", "no_project")
    space = params.get("space", "uv")
    if space == "screen":
        raise NativeError("paint_path needs 'uv' or 'world' points.", "bad_params")
    pts, idx = _resolve_points(params["points"], space, params.get("texture_set"), resample=0)
    missing = [i for i, p in enumerate(pts) if p is None]
    if missing:
        raise NativeError(
            f"Path vertices {missing} are not on any UV island; move them onto the "
            "texture's islands (painter_surface_lookup checks points).",
            "bad_params",
        )
    if len(pts) < 2:
        raise NativeError("A path needs at least two points.", "bad_params")
    _select_target(params)
    select_tool(params.get("mode", "path"))
    if params.get("brush"):
        set_brush(params["brush"])
    saved = camera_state()
    v = viewer()
    W, H = v.width(), v.height()
    zoom = idx.radius * float(params.get("vertex_view", 0.25))
    try:
        for q in pts:
            look_at_surface(q["pos"], q["normal"], zoom, idx.radius * 4)
            pump(float(params.get("settle_ms", 160)))
            click(W / 2, H / 2)
        if params.get("close"):
            btn = _live_child(main_window(), QtWidgets.QToolButton, "Close path button")
            if btn is not None and btn.isVisible() and btn.isEnabled():
                btn.click()
                pump(80)
        if params.get("finish", True):
            key(QtCore.Qt.Key_Return)
    finally:
        if params.get("restore_camera", True):
            restore_camera(saved)
            pump(60)
    return {"vertices": len(pts), "mode": params.get("mode", "path")}


def lookup_points(points: Any, space: str) -> list[tuple[float, ...]]:
    """Strictly parsed points for surface_lookup: exactly 2 numbers per uv point, 3 per world
    point ([a, b(, c)] or {"uv": [u, v]} / {"position": [x, y, z]}). Strokes accept a trailing
    pressure value; a lookup has none, so a 4th number used to be taken as pressure and
    dropped without a word."""
    space = str(space).lower()
    if space not in ("uv", "world"):
        raise NativeError("space must be 'uv' or 'world'", "bad_params")
    dims, key = (2, "uv") if space == "uv" else (3, "position")
    shape = "[u, v] with u, v in 0..1" if dims == 2 else "[x, y, z] in scene units"
    if not isinstance(points, (list, tuple)) or not points:
        raise NativeError(f"points must be a non-empty list of {space} points, each {shape}", "bad_params")
    if all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in points):
        raise NativeError(f"points must be a list of points: wrap a single point as [{shape.split(' ')[0]}]",
                          "bad_params")
    out = []
    for i, raw in enumerate(points):
        coords = raw.get(key) if isinstance(raw, dict) else raw
        if (not isinstance(coords, (list, tuple)) or len(coords) != dims
                or not all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in coords)):
            got = f"{len(coords)} values" if isinstance(coords, (list, tuple)) else repr(raw)[:60]
            raise NativeError(f"point {i}: a {space} point is exactly {dims} numbers, {shape} "
                              f"(or {{\"{key}\": [...]}}); got {got}", "bad_params")
        out.append(tuple(float(c) for c in coords))
    return out


def surface_lookup(params: dict[str, Any]) -> dict[str, Any]:
    space = str(params.get("space", "uv")).lower()
    raw = lookup_points(params.get("points"), space)
    idx = mesh_index(bool(params.get("refresh")))
    pts, _ = _resolve_points(raw, space, params.get("texture_set"), resample=0)
    rows: list[dict[str, Any] | None] = []
    far = []
    # off the mesh: the nearest surface point is still returned, so say how far it is
    tol = 0.02 * 2 * idx.radius
    for i, (p, q) in enumerate(zip(raw, pts)):
        if q is None:
            rows.append(None)
            continue
        row = {"position": [round(c, 6) for c in q["pos"]], "normal": [round(c, 6) for c in q["normal"]]}
        if space == "world":
            d = mi.distance(p[:3], q["pos"])
            row["distance"] = round(d, 6)
            if d > tol:
                far.append(i)
        rows.append(row)
    out = {"mesh": idx.summary(), "points": rows}
    if far:
        out["warning"] = (f"points {far} lie off the mesh (more than {tol:.3g} from it): each answer is the "
                          "nearest surface point, not a point at that position. Check the units (scene units, "
                          "cm for FBX) and axes against the mesh bounding box.")
    return out


def viewport_info() -> dict[str, Any]:
    v = viewer()
    out = {"width": v.width(), "height": v.height(), "camera": camera_state()}
    try:
        idx = mesh_index()
        out["mesh"] = idx.summary()
        out["mesh"]["groups"] = idx.group_names
    except Exception as exc:  # noqa: BLE001
        out["mesh_error"] = str(exc)
    return out


