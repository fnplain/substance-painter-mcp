"""painter_capture_views framing (views.py): the requested area fits portrait and landscape
viewports, the view follows the camera Painter really applied, and visible_parts is reported
for viewport captures and without labels. Runs against the fake Painter (no Qt)."""
from __future__ import annotations

import math
import types

import fake_painter as F
import pytest


@pytest.fixture()
def V():
    F.install()
    from substance_painter_mcp_bridge import meshindex as mi
    from substance_painter_mcp_bridge import views

    views.VIEWS.clear()
    views._save_views = lambda: None
    views.mi_ = mi
    return views


def _plate(mi, w=200.0, h=100.0, z=0.0):
    """A w x h rectangle in the XY plane facing +Z, centred on the origin."""
    pos = [(-w / 2, -h / 2, z), (w / 2, -h / 2, z), (w / 2, h / 2, z), (-w / 2, h / 2, z)]
    tris = [((0, 1, 2), (-1, -1, -1), (-1, -1, -1)), ((0, 2, 3), (-1, -1, -1), (-1, -1, -1))]
    return mi.MeshIndex(pos, [], [], tris, materials=["M", "M"], groups=["Plate", "Plate"])


def test_the_requested_area_fits_portrait_and_landscape(V):
    # landscape: world_height is the visible height, exactly as before
    assert V.frame_height(1600, 900, world_height=400) == 400
    # portrait (Painter's viewport was 840 x 1281): the width limits, so zoom out until the
    # requested 400 fits across it too (it was cropped to 262)
    wh = V.frame_height(840, 1281, world_height=400)
    assert wh == pytest.approx(400 * 1281 / 840) and wh * 840 / 1281 == pytest.approx(400)
    # both sides given: whichever the aspect limits decides
    assert V.frame_height(1600, 900, world_height=100, world_width=600) == pytest.approx(600 * 900 / 1600)
    assert V.frame_height(840, 1281, world_height=400, world_width=100) == 400
    assert V.frame_height(840, 1281, world_width=300) == pytest.approx(300 * 1281 / 840)
    # automatic framing: the parts' extent with a margin, also in portrait
    assert V.frame_height(840, 1281, extent=(200, 100), margin=1.0) == pytest.approx(200 * 1281 / 840)
    assert V.frame_height(1600, 900, extent=(100, 200), margin=1.0) == 200


def test_define_view_shows_the_whole_area_in_a_portrait_viewport(V):
    idx = _plate(V.mi_)
    view = V.define_view({"name": "front", "center": [0, 0, 0], "world_height": 150}, idx, 840, 1281)
    # the plate's corners at x = +-75 (inside the 150 asked for) are inside the image
    for x in (-75, 75):
        px, py, _ = V.project(view, (x, 0, 0))
        assert 0 <= px <= 840 and py == pytest.approx(1281 / 2)
    land = V.define_view({"name": "front", "center": [0, 0, 0], "world_height": 150}, idx, 1600, 900)
    assert land["world_height"] == 150
    auto = V.define_view({"name": "front"}, idx, 840, 1281)
    for x in (-100, 100):                    # the whole plate, with the margin
        assert 0 < V.project(auto, (x, 0, 0))[0] < 840
    with pytest.raises(V.ViewError, match="world_width"):
        V.define_view({"name": "front", "world_width": -5}, idx, 840, 1281)


class _Camera:
    """Painter's default camera, limiting the pitch and the zoom like a real viewer might."""

    def __init__(self, max_pitch=89.5, min_ortho=None):
        self.max_pitch, self.min_ortho = max_pitch, min_ortho
        self._rot, self._oh = [0.0, 0.0, 0.0], 1.0
        self.position = [0.0, 0.0, 0.0]
        self.projection_type = None

    @property
    def rotation(self):
        return list(self._rot)

    @rotation.setter
    def rotation(self, r):
        self._rot = [max(-self.max_pitch, min(self.max_pitch, float(r[0]))), float(r[1]), float(r[2])]

    @property
    def orthographic_height(self):
        return self._oh

    @orthographic_height.setter
    def orthographic_height(self, v):
        self._oh = max(float(v), self.min_ortho or 0.0)


def _install_camera(V, monkeypatch, cam):
    import substance_painter.display as display

    monkeypatch.setattr(display, "Camera", types.SimpleNamespace(get_default_camera=lambda: cam), raising=False)
    monkeypatch.setattr(display, "CameraProjectionType", types.SimpleNamespace(Orthographic="ortho"),
                        raising=False)
    monkeypatch.setattr(V.native, "ortho_unit", lambda: 50.0)


def _visible_centre(cam, view, mi):
    """Where Painter's camera axis meets the plane through the requested centre."""
    f = mi.camera_basis(*cam.rotation[:2])[2]
    c, p = view["center"], cam.position
    d = mi._dot(tuple(c[k] - p[k] for k in range(3)), f)
    return tuple(p[k] + f[k] * d for k in range(3))


def test_the_view_follows_the_camera_painter_applied(V, monkeypatch):
    """A straight top view asks for pitch -90; a viewer that limits the pitch turns the camera
    a little, and with the camera placed along the asked direction the image centre moved by
    depth x sin(angle) (about 1 unit along Z for a top view). The camera is now placed along
    the applied direction and the view takes Painter's angles, so picks match the image."""
    mi = V.mi_
    idx = _plate(mi, 200, 200)
    cam = _Camera(max_pitch=89.5)
    _install_camera(V, monkeypatch, cam)
    view = V.define_view({"name": "top", "center": [10, 0, -20], "world_height": 100}, idx, 840, 1281)
    asked_fwd = view["fwd"]
    notes = V.aim_camera(view)
    assert cam.rotation[0] == -89.5 and any("turned the camera" in n for n in notes)
    applied_fwd = mi.camera_basis(*cam.rotation[:2])[2]
    assert view["fwd"] == pytest.approx(applied_fwd) and view["pitch"] == -89.5
    assert _visible_centre(cam, view, mi) == pytest.approx((10, 0, -20), abs=1e-9)
    assert V.project(view, (10, 0, -20))[:2] == pytest.approx((420, 640.5))
    # what the old placement (along the asked direction) showed: off by depth x sin(0.5 deg)
    old_pos = [view["center"][k] - asked_fwd[k] * view["depth"] for k in range(3)]
    d = mi._dot(tuple(view["center"][k] - old_pos[k] for k in range(3)), applied_fwd)
    old_seen = [old_pos[k] + applied_fwd[k] * d for k in range(3)]
    assert math.dist(old_seen, (10, 0, -20)) == pytest.approx(view["depth"] * math.sin(math.radians(0.5)), rel=1e-3)
    assert view["camera_notes"] == notes and V.aim_camera(view) == []     # aiming again changes nothing


def test_a_camera_painter_takes_as_asked_changes_nothing(V, monkeypatch):
    idx = _plate(V.mi_)
    cam = _Camera(max_pitch=90.0)
    _install_camera(V, monkeypatch, cam)
    for name in ("front", "top", "back_left", "right"):
        view = V.define_view({"name": name, "center": [1, 2, 3], "world_height": 80}, idx, 1600, 900)
        before = dict(view)
        assert V.aim_camera(view) == [] and "camera_notes" not in view
        assert view == before and cam.orthographic_height == pytest.approx(80 / 50.0)


def test_a_zoom_painter_limits_is_reported_and_used(V, monkeypatch):
    idx = _plate(V.mi_)
    cam = _Camera(max_pitch=90.0, min_ortho=1.0)          # at most 50 units visible ... at least
    _install_camera(V, monkeypatch, cam)
    view = V.define_view({"name": "front", "center": [0, 0, 0], "world_height": 20}, idx, 1600, 900)
    notes = V.aim_camera(view)
    assert view["world_height"] == pytest.approx(50.0) and any("zoomed" in n for n in notes)


def test_viewport_captures_report_visible_parts_without_labels(V, monkeypatch):
    """visible_parts came only from the label pass, so labels=false gave [] (and the id buffer
    was rendered before the camera was set). It is now always measured, from the id buffer of
    the camera Painter used."""
    idx = _plate(V.mi_)
    order, annotated = [], []
    viewer = types.SimpleNamespace(width=lambda: 840, height=lambda: 1281)
    image = types.SimpleNamespace(save=lambda *a, **k: True, width=lambda: 840, height=lambda: 1281)
    monkeypatch.setattr(V.native, "mesh_index", lambda: idx)
    monkeypatch.setattr(V.native, "viewer", lambda: viewer)
    monkeypatch.setattr(V.native, "camera_state", lambda: {})
    monkeypatch.setattr(V.native, "restore_camera", lambda s: None)
    monkeypatch.setattr(V.native, "pump", lambda ms: None)
    monkeypatch.setattr(V, "aim_camera", lambda view: order.append("aim") or [])
    monkeypatch.setattr(V, "render_mesh", lambda view, mode, idx: order.append("render") or (image, "ids"))
    monkeypatch.setattr(V, "grab_viewport", lambda view: order.append("grab") or image)
    monkeypatch.setattr(V, "occlusion", lambda img, ids: 0.0)
    monkeypatch.setattr(V, "_visible_parts", lambda view, ids, idx: [
        {"part": "Plate", "pixels": 840 * 1281 // 4, "anchor": (420, 640)}])
    monkeypatch.setattr(V, "annotate", lambda img, view, labels, scale=1.0: annotated.append(labels) or image)
    monkeypatch.setattr(V, "sheet", lambda imgs, cols=3: image)
    monkeypatch.setitem(__import__("sys").modules, "PySide6.QtCore",
                        types.SimpleNamespace(Qt=types.SimpleNamespace(KeepAspectRatio=1, SmoothTransformation=1)))
    got = V.capture({"views": [{"name": "front", "world_height": 150}], "source": "viewport",
                     "labels": False})
    meta = got["views"][0]
    assert meta["source"] == "viewport" and order == ["aim", "render", "grab"]
    assert meta["visible_parts"] == [{"part": "Plate", "share": 0.25}] and annotated == [None]
    assert meta["visible_world"]["width"] == pytest.approx(150)
    assert meta["visible_world"]["height"] == pytest.approx(150 * 1281 / 840, abs=1e-3)
