"""Shader instances per texture set, colour management, Display Settings by label, symmetry and
selection (displayops / uipanel), against the fake Painter API and a fake widget toolkit built
like the panels seen live on Painter 12.2."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import fake_painter as F
import fake_qt as Q
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def P(monkeypatch):
    F.install()
    from substance_painter_mcp_bridge import displayops, registry, uipanel

    Q.install(monkeypatch)
    monkeypatch.setattr(uipanel, "pump", lambda ms: None)

    class Api:
        state = F.STATE
        OpError = registry.OpError
        ops = displayops

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

    return Api


# ---------------------------------------------------------------------------
# panels built like Painter's
# ---------------------------------------------------------------------------


def display_settings():
    """The Display Settings dock, trimmed to the shapes that matter (probe 1, 12.2)."""
    dock = Q.QDockWidget(None, "displaySettings", " Display Settings ")
    root = Q.QWidget(dock, "displaySettings", cls="Alg::ViewerSettings")
    frame = Q.QWidget(root, "viewerModeFrame", cls="QFrame")
    Q.QLabel(frame, "label", "View mode")
    Q.QComboBox(frame, "viewmodebox", ["Lighting", "Material", "Base color", "Roughness"], current=1)
    _, env, _ = Q.group(root, "Environment settings", "bookmarkPageGroup")
    box = Q.QGroupBox(env, "parametersEnvBox")
    Q.Slider(box, "cubemapOpacity", "Environment Opacity", 0)
    Q.Slider(box, "pbrExposure", "Environment Exposure (EV)", 0, lo=-12, hi=12)
    Q.Slider(box, "envRotation", "Environment Rotation", 144, lo=0, hi=360)
    Q.QLabel(box, "envSpaceLabel", "Environment Alignment")
    Q.QComboBox(box, "envSpace", ["World", "Camera"])
    shadows = Q.QGroupBox(env, "parametersShadowBox")
    sh = Q.QCheckBox(shadows, "shadows", "Shadows")
    Q.QLabel(shadows, "shadowmodelabel", "Computation mode")
    mode = Q.QComboBox(shadows, "shadowmode", ["Intensive", "Average", "Lightweight"], current=2, enabled=False)
    sh.toggled.connect(mode.setEnabled)
    env_combo = Q.QGroupBox(env, "override_envmap_colorspace")
    Q.QComboBox(env_combo, "envmap_colorspace_combobox",
                ["Auto", "Linear", "sRGB", "Rec709", "Rec2020", "ACES - ACEScg", "Display P3", "ACES sRGB",
                 "False Color", "Raw"], enabled=False)
    _, post, _ = Q.group(root, "Post effects", "bookmarkPageGroup")
    active = Q.QGroupBox(post, "", "Activate Post Effects", checkable=True, checked=False)
    effects = Q.QWidget(active, "effects", enabled=False)
    active.toggled.connect(effects.setEnabled)
    for title, sliders in (("Bloom", [("level", "Amount", 1)]), ("Vignette", [("level", "Amount", 1),
                                                                               ("radius", "Radius", 0.5)])):
        _, content, _ = Q.group(effects, title, toggle=False)
        for name, label, v in sliders:
            Q.Slider(content, name, label, v)
    _, tm, _ = Q.group(effects, "Tone mapping", toggle=False)
    Q.QLabel(tm, "typeLabel", "Mode")
    Q.QComboBox(tm, "type", ["ACES", "Atan", "Neutral", "AgX", "PBRNeutral"], current=2, cls="Alg::EnumComboBox")
    return dock


def symmetry_popup():
    """The paint symmetry popup (probe 2, 12.2), and its toolbar button."""
    bar = Q.QWidget(None, "paint_editor_toolbar_plugins", cls="Alg::SymmetryToolbar")
    btn = Q.QToolButton(bar, "symmetry", "Enable symmetry", checkable=True, cls="Alg::ToolButtonMenu")
    menu = Q.QWidget(Q.QWidget(bar, "popupMenuFrame", cls="Alg::PopupMenuFrame"), "SymmetryMenu",
                     cls="Alg::SymmetryMenu")
    view = Q.QWidget(menu, "symmetry_view", cls="Alg::SymmetryParametersView")
    Q.QLabel(view, "type_lbl", "Type")
    Q.QComboBox(view, "type", ["Mirror symmetry", "Radial symmetry"], cls="Alg::EnumComboBox")
    Q.QLabel(view, "axis_lbl", "Axis")
    radios = {a: Q.QRadioButton(view, f"axis_{a}", a.upper(), checked=a == "x") for a in "xyz"}
    Q.QCheckBox(view, "flip_copy_u", "U")
    Q.QCheckBox(view, "flip_copy_v", "V")
    _, pos, _ = Q.group(view, "Axis position", "axis_position_group")
    sliders = {a: Q.Slider(pos, f"position_{a}", a.upper(), 0, enabled=a == "x") for a in "xyz"}
    for a in "xyz":
        radios[a].toggled.connect(lambda on, a=a: sliders[a].setEnabled(on))
    _, radial, _ = Q.group(view, "Radial settings", "radial_settings_group")
    Q.Slider(radial, "radial_count", "Count", 2, lo=2, hi=64)
    Q.Slider(radial, "radial_angle_span", "Angle span", 360)
    _, disp, _ = Q.group(menu, "Display", "display")
    Q.QCheckBox(disp, "show_plane", "Show plane")
    Q.QCheckBox(disp, "show_plane_intersection", "Show intersection", checked=True)
    Q.QCheckBox(disp, "show_axis", "Show axis")
    return btn, menu


# ---------------------------------------------------------------------------
# uipanel
# ---------------------------------------------------------------------------


def test_panel_lists_controls_by_label_with_groups(P):
    from substance_painter_mcp_bridge import uipanel

    snap = uipanel.snapshot(display_settings())
    assert snap["View mode"]["value"] == "Material" and "Roughness" in snap["View mode"]["options"]
    assert snap["Environment settings / Environment Exposure (EV)"] == {"value": 0, "kind": "slider"}
    assert snap["Environment settings / Environment Alignment"]["value"] == "World"
    assert snap["Environment settings / Computation mode"]["enabled"] is False
    assert snap["Post effects / Activate Post Effects"]["value"] is False
    assert snap["Post effects / Activate Post Effects / Vignette"]["kind"] == "toggle"
    assert "Post effects / Activate Post Effects / Vignette / Amount" in snap


def test_panel_finds_by_part_of_a_label_and_refuses_ambiguity(P):
    from substance_painter_mcp_bridge import uipanel

    root = display_settings()
    assert uipanel.find(root, "exposure").widget.objectName() == "pbrExposure"
    assert uipanel.find(root, "envRotation").label == "Environment Rotation"
    with pytest.raises(P.OpError, match="ambiguous.*Bloom / Amount.*Vignette / Amount"):
        uipanel.find(root, "Amount")
    assert uipanel.find(root, "Vignette / Amount").path[-1] == "Vignette"
    with pytest.raises(P.OpError, match="No control 'exposre'.*Environment Rotation"):
        uipanel.find(root, "exposre")


def test_panel_sets_switches_first_and_retries_what_they_enable(P):
    from substance_painter_mcp_bridge import uipanel

    root = display_settings()
    out = uipanel.set_many(root, {"Vignette / Amount": 0.6, "Tone mapping / Mode": "agx", "Vignette": True,
                                  "Tone mapping": True, "Activate Post Effects": "on", "exposure": 1.5,
                                  "Computation mode": "Average", "Shadows": True})
    s = out["set"]
    assert s["Post effects / Activate Post Effects / Vignette / Amount"] == 0.6
    assert s["Post effects / Activate Post Effects / Tone mapping / Mode"] == "AgX"
    assert s["Environment settings / Environment Exposure (EV)"] == 1.5
    assert s["Environment settings / Computation mode"] == "Average"
    assert "clamped_or_refused" not in out
    mode = uipanel.find(root, "Tone mapping / Mode").widget
    assert mode.activated.emitted == [(3,)]          # what a person's pick sends
    # turning things off: the slider is set while its effect is still on
    out = uipanel.set_many(root, {"Activate Post Effects": False, "Vignette": False, "Vignette / Amount": 1})
    assert out["set"]["Post effects / Activate Post Effects / Vignette / Amount"] == 1
    assert out["set"]["Post effects / Activate Post Effects"] is False


def test_panel_reports_clamping_and_disabled_controls(P):
    from substance_painter_mcp_bridge import uipanel

    root = display_settings()
    out = uipanel.set_many(root, {"Environment Rotation": 400})
    assert out["clamped_or_refused"]["Environment settings / Environment Rotation"] == {"asked": 400, "now": 360}
    with pytest.raises(P.OpError, match="Computation mode is disabled") as e:
        uipanel.set_many(root, {"Computation mode": "Average"})
    assert e.value.kind == "disabled"
    with pytest.raises(P.OpError, match="no option 'Ultra'.*Intensive, Average, Lightweight"):
        uipanel.set_many(root, {"Shadows": True, "Computation mode": "Ultra"})


def test_widget_lookups_scan_once_until_painter_deletes_the_widget(P, monkeypatch):
    scans = []
    real = Q.App.allWidgets.__func__
    monkeypatch.setattr(Q.App, "allWidgets", classmethod(lambda cls: scans.append(1) or real(cls)))
    first = Q.QWidget(None, "SymmetryMenu", cls="Alg::SymmetryMenu")
    assert P.ops.symmetry_menu() is first and P.ops.symmetry_menu() is first
    assert len(scans) == 1
    first.delete()
    second = Q.QWidget(None, "SymmetryMenu", cls="Alg::SymmetryMenu")
    assert P.ops.symmetry_menu() is second and len(scans) == 2
    second.delete()
    assert P.ops.symmetry_menu() is None


def test_viewport_settings_op_lists_and_sets(P):
    display_settings()
    listed = P.call("viewport.settings")
    assert listed["display"]["Environment settings / Environment Rotation"]["value"] == 144
    out = P.call("viewport.settings", settings={"Environment Rotation": 90})
    assert out["display"]["set"] == {"Environment settings / Environment Rotation": 90}
    with pytest.raises(P.OpError, match="Unknown parameter"):
        P.call("viewport.settings", exposure=1)


# ---------------------------------------------------------------------------
# shaders
# ---------------------------------------------------------------------------


def test_shader_list_shows_instances_sets_and_shelf(P):
    out = P.call("shader.list")
    assert out["instances"] == [{"id": 0, "label": "Main shader", "shader": "pbr-metal-rough",
                                 "texture_sets": ["Body", "Wings"]}]
    assert {"name": "pbr-coated", "shelf": "starter_assets"} in out["available_shaders"]


def test_switch_shader_for_one_texture_set_keeps_the_others(P):
    out = P.call("shader.switch", shader="pbr-metal-rough-with-alpha-blending", texture_set="Wings")
    assert out["switched"][0]["how"] == "new instance"
    assert out["texture_sets"] == {"Body": "Main shader", "Wings": "pbr-metal-rough-with-alpha-blending - Wings"}
    assert "not_applied" not in out
    loaded = F.STATE["shader_loads"][-1]
    new = loaded["shaders"]["pbr-metal-rough-with-alpha-blending - Wings"]
    assert new["shader"] == "pbr-metal-rough-with-alpha-blending" and "parameters" not in new
    assert new["displacementTessellation"] == {"enable": True}      # kept from the old instance
    shaders = {i["label"]: i["shader"] for i in P.call("shader.list")["instances"]}
    assert shaders == {"Main shader": "pbr-metal-rough",
                       "pbr-metal-rough-with-alpha-blending - Wings": "pbr-metal-rough-with-alpha-blending"}


def test_switch_shader_for_every_set_of_an_instance_updates_it_in_place(P):
    out = P.call("shader.switch", shader="pbr-coated", texture_set="*")
    assert out["switched"] == [{"instance": "Main shader", "texture_sets": ["Body", "Wings"],
                                "how": "instance updated"}]
    assert F.STATE["shaders"][0]["shader"] == "pbr-coated" and F.STATE["shader_loads"] == []
    with pytest.raises(P.OpError, match="No shader resource|No shader matching|no shader"):
        P.call("shader.switch", shader="not-a-shader", texture_set="Body")
    with pytest.raises(P.OpError, match="No texture set 'Hull'.*Body, Wings"):
        P.call("shader.switch", shader="pbr-coated", texture_set="Hull")


def test_shader_parameters_by_label_reset_and_unknown(P):
    F.STATE["rich_shader_params"] = True
    out = P.call("shader.parameters", texture_set="Body", values={"Height Force": 2.5})
    assert out["instance"] == "Main shader" and out["set"] == {"height_force": 2.5}
    assert out["parameters"]["height_force"]["value"] == 2.5 and out["parameters"]["height_force"]["default"] == 1.0
    out = P.call("shader.parameters", texture_set="Body", reset=["height force"])
    assert out["parameters"]["height_force"]["value"] == 1.0
    with pytest.raises(P.OpError, match="no parameter.*exposure"):
        P.call("shader.parameters", texture_set="Body", values={"exposure": 1})


def test_shader_file_round_trip(P, tmp_path):
    path = tmp_path / "shaders.json"
    saved = P.call("shader.file", action="save", path=str(path))
    assert saved["texture_sets"] == {"Body": "Main shader", "Wings": "Main shader"}
    obj = json.loads(path.read_text())
    obj["texturesets"]["Body"]["shader"] = "Glass"
    obj["shaders"]["Glass"] = {"shader": "pbr-metal-rough-with-alpha-blending", "shaderInstance": "Glass"}
    path.write_text(json.dumps(obj))
    out = P.call("shader.file", action="load", path=str(path))
    assert out["texture_sets"]["Body"] == "Glass" and "Glass" in out["instances"]
    with pytest.raises(P.OpError, match=r"\.json"):
        P.call("shader.file", action="save", path=str(tmp_path / "x.txt"))


# ---------------------------------------------------------------------------
# colour
# ---------------------------------------------------------------------------


def colour_managed(monkeypatch):
    import substance_painter.display as display

    def refuse():
        raise RuntimeError("The project is color managed. This function doesn't apply in this context.")

    monkeypatch.setattr(display, "get_tone_mapping", refuse)


def viewport_bar(viewer="Viewer3D"):
    v = Q.QWidget(None, viewer, cls="Alg::PaintViewer")
    frame = Q.QWidget(Q.QWidget(v, "viewport_comboboxes"), "color_mgmt_button", cls="QFrame")
    view = Q.QWidget(frame, "", cls="Alg::DisplayTransformsView")
    return Q.QComboBox(view, "", ["Default - sRGB", "Default - ACES sRGB", "Default - Display P3",
                                  "Default - Rec709", "Default - Rec2020", "Default - False Color", "Default - Raw"])


def test_colour_state_names_working_space_and_view(P, monkeypatch):
    colour_managed(monkeypatch)
    display_settings()
    viewport_bar("Viewer3D")
    viewport_bar("TextureViewer")
    out = P.call("color.get")
    assert out["colour_managed"] is True
    assert out["working_space"] == {"name": "Linear sRGB (Rec.709)"}
    assert out["view_transform"] == {"3d": "Default - sRGB", "2d": "Default - sRGB"}
    assert "ACES - ACEScg" in out["colour_spaces"] and "Auto" not in out["colour_spaces"]


def test_colour_profile_sets_both_viewports(P, monkeypatch):
    colour_managed(monkeypatch)
    v3, v2 = viewport_bar("Viewer3D"), viewport_bar("TextureViewer")
    out = P.call("color.set", profile="ACES")
    assert out["set"] == {"view_transform_3d": "Default - ACES sRGB", "view_transform_2d": "Default - ACES sRGB"}
    assert v3.activated.emitted == [(1,)]
    assert P.call("color.set", profile="srgb", viewport="3d")["set"] == {"view_transform_3d": "Default - sRGB"}
    assert v2.currentText() == "Default - ACES sRGB"
    assert P.call("color.set", profile="linear")["set"]["view_transform_2d"] == "Default - Raw"
    with pytest.raises(P.OpError, match="No view transform 'Filmic Blender'"):
        P.call("color.set", profile="Filmic Blender")


def test_legacy_profile_is_tone_mapping(P):
    out = P.call("color.set", profile="ACES")
    assert out["set"] == {"tone_mapping": "ACES"}
    assert P.call("color.get")["tone_mapping"] == "ACES"


def test_colour_conversion_checks_names_against_the_configuration(P, monkeypatch):
    colour_managed(monkeypatch)
    display_settings()
    out = P.call("color.convert", colors="#808080", source="sRGB", target="working")
    assert out["colors"][0]["out"] == pytest.approx([0.21586] * 3, abs=1e-4)
    out = P.call("color.convert", colors=[[0.5, 0.25, 0.75]], target="acescg")
    assert out["target"] == "ACES - ACEScg"
    assert out["colors"][0]["out"] == pytest.approx([0.17252, 0.06791, 0.46583], abs=2e-3)
    back = P.call("color.convert", colors=[0.21404, 0.05088, 0.52252], source="working", target="srgb")
    assert back["colors"][0]["out"] == pytest.approx([0.5, 0.25, 0.75], abs=1e-3)
    assert back["colors"][0]["hex"] in ("#7f40bf", "#8040bf")
    # Painter returns the input unchanged for a name it does not know: refuse instead
    with pytest.raises(P.OpError, match="No colour space 'ACEScc'.*ACES - ACEScg"):
        P.call("color.convert", colors="#ffffff", target="ACEScc")


# ---------------------------------------------------------------------------
# symmetry
# ---------------------------------------------------------------------------


class _Act(Q.Action):
    pass


@pytest.fixture()
def sym(P, monkeypatch):
    btn, menu = symmetry_popup()
    act = _Act("Enable symmetry", "SYMMETRY")
    monkeypatch.setattr(P.ops, "_symmetry_action", lambda: act)
    return btn, menu, act


def test_paint_symmetry_state(P, sym):
    st = P.call("symmetry.get")["paint"]
    assert st["enabled"] is False and st["mode"] == "mirror" and st["axis"] == "X"
    assert st["offset"] == 0 and st["axis_position"] == {"X": 0, "Y": 0, "Z": 0}
    assert st["count"] == 2 and st["angle_span"] == 360
    assert st["display"]["Show intersection"] is True


def test_paint_symmetry_axis_offset_radial_and_enable(P, sym):
    _, menu, act = sym
    out = P.call("symmetry.set", axis="Y", offset=0.25, enabled=True)
    assert out["set"] == {"axis": "Y", "offset": {"Y": 0.25}, "enabled": True}
    assert out["paint"]["axis"] == "Y" and out["paint"]["offset"] == 0.25 and act.isChecked()
    out = P.call("symmetry.set", mode="radial", count=6, angle_span=180, display={"Show plane": True})
    assert out["paint"]["mode"] == "radial" and out["paint"]["count"] == 6 and out["paint"]["angle_span"] == 180
    assert out["paint"]["display"]["Show plane"] is True
    with pytest.raises(P.OpError, match="axis: X, Y or Z"):
        P.call("symmetry.set", axis="W")
    with pytest.raises(P.OpError, match="Nothing to set"):
        P.call("symmetry.set")


def test_paint_symmetry_needs_a_paint_target(P, sym):
    btn, _, _ = sym
    btn.setEnabled(False)
    btn._tip = "Fill layer symmetry options are not available with the current projection method: <b>UV</b>"
    with pytest.raises(P.OpError, match="pass layer_uid of a paint layer.*Fill layer symmetry") as e:
        P.call("symmetry.set", axis="Y")
    assert e.value.kind == "no_paint_target"
    assert P.call("symmetry.get")["paint"]["available"] is False


def test_fill_symmetry_through_the_api(P, sym):
    uid = P.call("layers.insert_fill", name="Decal")["uid"]
    P.call("fill.set", uid=uid, channels={"BaseColor": "#ffffff"}, projection="Triplanar")
    out = P.call("symmetry.set", layer_uid=uid, axis="Z", offset=0.5)
    assert out["fill_symmetry"]["mode"] == "Mirror" and out["fill_symmetry"]["axis"] == "Z"
    assert out["fill_symmetry"]["axis_position"] == [0.0, 0.0, 0.5]
    assert P.call("symmetry.get", layer_uid=uid)["fill_symmetry"]["axis"] == "Z"
    assert P.call("symmetry.set", layer_uid=uid, enabled=False)["fill_symmetry"] is False


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------


def test_selection_get_and_set(P, monkeypatch):
    monkeypatch.setattr(P.ops, "_symmetry_action", lambda: _Act(checked=True))
    uid = P.call("layers.insert_fill", name="Base")["uid"]
    out = P.call("selection.set", uids=[uid])
    assert out["texture_set"] == "Body"
    assert out["selected"][0]["uid"] == uid and out["selected"][0]["name"] == "Base"
    assert out["selected"][0]["selected_part"] == "content" and out["painting_symmetry"] is True
    assert P.call("selection.get")["selected"][0]["uid"] == uid
    with pytest.raises(P.OpError, match="has no mask"):
        P.call("selection.set", uids=[uid], part="mask")
    with pytest.raises(P.OpError, match="part: content, mask"):
        P.call("selection.set", uids=[uid], part="everything")
    assert P.call("selection.set", texture_set="Wings")["texture_set"] == "Wings"
    with pytest.raises(P.OpError, match="Nothing to select"):
        P.call("selection.set")


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


def test_tools_only_send_parameters_the_ops_accept():
    F.install()
    from substance_painter_mcp_bridge import registry

    known = registry._KNOWN
    tree = ast.parse((ROOT / "src" / "substance_painter_mcp" / "tools_display.py").read_text(encoding="utf-8"))
    bad = []
    for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("painter_")]:
        keys = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_put":
                keys.add(node.args[1].value)
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == "params":
                        keys.add(t.slice.value)
            if isinstance(node, ast.Dict):
                keys |= {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        ops = {n.args[0].value for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "_call" and n.args and isinstance(n.args[0], ast.Constant)}
        accepted = set().union(*(known[o] for o in ops))
        for o in ops:
            assert known.get(o) is not None, o
        extra = keys - accepted
        if extra:
            bad.append((fn.name, sorted(extra)))
    assert bad == []


def test_new_tools_are_in_the_profiles():
    import sys

    sys.path.insert(0, str(ROOT / "src"))
    from substance_painter_mcp import profiles, server

    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    new = {"painter_shader", "painter_color_management", "painter_viewport_settings", "painter_symmetry",
           "painter_selection"}
    assert new <= names
    assert new <= set(profiles.TEXTURING) and "painter_selection" in profiles.CORE


# ---------------------------------------------------------------------------
# screenshots
# ---------------------------------------------------------------------------


def test_screenshot_makes_its_folder_and_says_why_a_write_failed(monkeypatch, tmp_path):
    """A screenshot into a folder that does not exist made it, instead of failing with a bare
    "Could not write screenshot"; a write that still fails says why."""
    import contextlib
    import os
    from unittest import mock

    F.install()
    from substance_painter_mcp_bridge import capture, ops, registry

    saved = []

    def save(path, fmt):
        if Path(path).is_dir():
            return False
        Path(path).write_bytes(b"png")
        saved.append(path)
        return True

    pixmap = mock.MagicMock()
    pixmap.save.side_effect = save
    pixmap.width.return_value, pixmap.height.return_value = 800, 600
    monkeypatch.setattr(ops.spui, "get_main_window", lambda: object(), raising=False)
    monkeypatch.setattr(capture, "behind", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(capture, "window_image", lambda w: object())
    monkeypatch.setattr(capture, "looks_blank", lambda img: False)
    import PySide6.QtGui as QtGui
    monkeypatch.setattr(QtGui.QPixmap, "fromImage", lambda img: pixmap)

    target = tmp_path / "shots" / "new" / "a.png"
    got = registry.dispatch("ui.screenshot", {"file_path": str(target), "max_width": 0})
    assert got["file_path"] == str(target) and target.is_file() and saved == [str(target)]

    folder = tmp_path / "is_a_folder.png"
    folder.mkdir()
    with pytest.raises(registry.OpError, match="that path is a folder") as info:
        registry.dispatch("ui.screenshot", {"file_path": str(folder), "max_width": 0})
    assert info.value.kind == "screenshot_failed"

    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(registry.OpError, match="Could not create the folder") as info:
        registry.dispatch("ui.screenshot", {"file_path": str(blocker / "sub" / "a.png"), "max_width": 0})
    assert info.value.kind == "screenshot_failed"
    if os.name != "nt" and os.geteuid() != 0:
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            assert "no permission" in ops._why_unwritable(str(locked / "a.png"))
        finally:
            locked.chmod(0o700)
