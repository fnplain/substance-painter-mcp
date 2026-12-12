"""Shader instances per texture set, colour management, the viewport's Display Settings, paint
and fill symmetry, and the layer / tool selection.

What comes from where (all checked live on Painter 12.2, see docs/api-findings.md):

* Shader instances: JavaScript ``alg.shaders``. ``shaderInstancesToObject()`` returns
  ``{"shaders": {label: {"shader": name, "parameters": {group: {id: value}}, ...}},
  "texturesets": {name: {"shader": label}}}``; ``updateShaderInstance(id, url)`` points an
  instance at another shader; ``shaderInstancesFromObject(obj)`` loads that structure back.
* Colour: ``colormanagement.Color.convert`` accepts the colour-space names of the project's
  configuration and silently returns the input for any other name, so names are checked
  against the configuration's list (the environment map's colour-space menu) first. The
  viewport's view transform has no API: it is the "Convert the viewport's working space into
  the display color space" menu in each viewport's top bar.
* Display Settings (exposure, rotation, blur, shadows, post effects, camera, render settings)
  and the paint symmetry popup have no API: they are driven through their widgets by label
  (uipanel).
* Symmetry of fill layers and fill effects: the Python API (``set_symmetry_parameters``).
"""
from __future__ import annotations

import copy
import json
import os
import re
from typing import Any

import substance_painter.colormanagement as cm
import substance_painter.layerstack as layerstack
import substance_painter.textureset as textureset

from . import uipanel
from .ops import _node, _require_project, _texture_set, _try, _tsname
from .projectops import _symmetry_action, js_eval
from .registry import OpError, op, require
from .stackops import _norm, resource_id, set_symmetry, symmetry_out

# ---------------------------------------------------------------------------
# shader instances
# ---------------------------------------------------------------------------


def _instances() -> list[dict[str, Any]]:
    return list(js_eval("alg.shaders.instances()") or [])


def _shader_object() -> dict[str, Any]:
    obj = js_eval("alg.shaders.shaderInstancesToObject()")
    if not isinstance(obj, dict):
        raise OpError(f"Painter returned no shader description ({obj!r}).", kind="js_error")
    return obj


def _assignments(obj: dict[str, Any]) -> dict[str, str]:
    """{texture set: shader instance label}."""
    return {name: (v or {}).get("shader") for name, v in (obj.get("texturesets") or {}).items()}


def _instance(spec: Any, insts: list[dict[str, Any]]) -> dict[str, Any]:
    for i in insts:
        if str(i.get("id")) == str(spec) or _norm(i.get("label", "")) == _norm(spec):
            return i
    raise OpError(f"No shader instance {spec!r}. Instances: "
                  + ", ".join(f"{i.get('label')} (id {i.get('id')})" for i in insts), kind="bad_params")


def _instance_of_set(ts_name: str, insts: list[dict[str, Any]], assign: dict[str, str]) -> dict[str, Any]:
    name = _set_name(ts_name, assign)
    return _instance(assign[name], insts)


def _set_name(spec: str, assign: dict[str, str]) -> str:
    if spec in assign:
        return spec
    hit = [n for n in assign if _norm(n) == _norm(spec)]
    if len(hit) == 1:
        return hit[0]
    raise OpError(f"No texture set {spec!r}. Texture sets: {', '.join(assign)}", kind="unknown_texture_set")


def _set_names(spec: Any, assign: dict[str, str]) -> list[str]:
    if spec in ("*", "all"):
        return list(assign)
    if isinstance(spec, str):
        return [_set_name(spec, assign)]
    if isinstance(spec, (list, tuple)) and spec:
        return [_set_name(s, assign) for s in spec]
    raise OpError("texture_set: a name, a list of names or '*'.", kind="bad_params")


def _shader_resource(spec: Any) -> tuple[str, str]:
    """(shader name, resource URL) from a shelf name ("pbr-metal-rough") or a URL."""
    import substance_painter.resource as resource

    rid = resource.ResourceID.from_url(spec) if isinstance(spec, str) and "://" in spec \
        else resource_id(spec, ("SHADER",))
    return rid.name, rid.url()


def _available_shaders() -> list[dict[str, str]]:
    import substance_painter.resource as resource

    out = []
    for r in _try(lambda: resource.search("u:shader")) or []:
        rid = r.identifier()
        out.append({"name": rid.name, "shelf": rid.context})
    return out


def _compact_parameters(sid: Any) -> dict[str, Any]:
    """{identifier: {value, label, group, type, min, max, default}} of a shader instance."""
    raw = js_eval("alg.shaders.parameters(" + json.dumps(sid) + ")") or {}
    out: dict[str, Any] = {}
    for ident, p in raw.items() if isinstance(raw, dict) else []:
        if not isinstance(p, dict):
            out[ident] = {"value": p}
            continue
        d = p.get("description") or {}
        props = d.get("properties") or {}
        rec = {"value": p.get("value"), "label": d.get("label") or props.get("label"),
               "group": d.get("group") or props.get("group"), "type": d.get("dataType")}
        for k in ("min", "max"):
            if d.get(k) is not None:
                rec[k] = d[k]
        if "default" in props:
            rec["default"] = props["default"]
        out[ident] = {k: v for k, v in rec.items() if v is not None}
    return out


def _resolve_param_names(values: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """Accept identifiers or labels ("AO Intensity" -> ao_intensity)."""
    by_norm = {}
    for ident, p in params.items():
        by_norm.setdefault(_norm(ident), ident)
        if p.get("label"):
            by_norm.setdefault(_norm(p["label"]), ident)
    out, unknown = {}, []
    for k, v in values.items():
        ident = k if k in params else by_norm.get(_norm(k))
        if ident is None:
            unknown.append(k)
        else:
            out[ident] = v
    if unknown:
        raise OpError(f"Shader has no parameter(s) {unknown}. Parameters: "
                      + ", ".join(f"{i} ({p.get('label')})" for i, p in sorted(params.items())), kind="bad_params")
    return out


def _set_parameters(sid: Any, values: dict[str, Any]) -> dict[str, Any]:
    js_eval("(function(){var id=" + json.dumps(sid) + ";var v=" + json.dumps(values) + ";"
            "try{alg.shaders.setParameters(id,v);return 'setParameters';}catch(e){"
            "for(var k in v){var p=alg.shaders.parameter(id,k);p.value=v[k];}return 'parameter.value';}})()")
    after = _compact_parameters(sid)
    off = {k: after.get(k, {}).get("value") for k, v in values.items()
           if _differs(after.get(k, {}).get("value"), v)}
    return {"set": values, "not_applied": off or None}


def _differs(have: Any, want: Any) -> bool:
    if isinstance(have, (int, float)) and isinstance(want, (int, float)) and not isinstance(want, bool):
        return abs(float(have) - float(want)) > 1e-4
    if isinstance(have, list) and isinstance(want, (list, tuple)):
        return len(have) != len(want) or any(_differs(a, b) for a, b in zip(have, want, strict=True))
    return have != want


def _target_instance(params: dict[str, Any], insts: list[dict[str, Any]], assign: dict[str, str]) -> dict[str, Any]:
    if params.get("instance") is not None:
        return _instance(params["instance"], insts)
    if params.get("texture_set"):
        return _instance_of_set(params["texture_set"], insts, assign)
    if len(insts) == 1:
        return insts[0]
    raise OpError("Several shader instances: name one with texture_set or instance. "
                  + "; ".join(f"{i.get('label')}: {', '.join(s for s, lab in assign.items() if lab == i.get('label'))}"
                              for i in insts), kind="bad_params")


@op("shader.list")
def shader_list(params: dict[str, Any]) -> dict[str, Any]:
    """Shader instances, the texture sets that use each, the shaders on the shelf, and (with
    ``parameters``: true) every parameter with its label, range and default."""
    _require_project()
    insts = _instances()
    assign = _assignments(_shader_object())
    out = []
    for i in insts:
        rec = {"id": i.get("id"), "label": i.get("label"), "shader": i.get("shader"),
               "texture_sets": [s for s, lab in assign.items() if lab == i.get("label")]}
        if params.get("parameters"):
            rec["parameters"] = _compact_parameters(i.get("id"))
        out.append(rec)
    return {"instances": out, "texture_sets": assign, "available_shaders": _available_shaders()}


@op("shader.switch")
def shader_switch(params: dict[str, Any]) -> dict[str, Any]:
    """Use another shader (``shader``: shelf name or URL) for ``texture_set`` (a name, a list or
    "*"), or for every texture set of one ``instance``. A texture set that shares its instance
    with texture sets not named gets an instance of its own (``name``, default
    "<shader> - <texture set>"), so the others keep their shader."""
    _require_project()
    sname, url = _shader_resource(require(params, "shader"))
    insts = _instances()
    obj = _shader_object()
    assign = _assignments(obj)
    done: list[dict[str, Any]] = []
    if params.get("texture_set") is None:
        inst = _target_instance(params, insts, assign)
        _update_instance(inst["id"], url)
        done.append({"instance": inst["label"], "texture_sets": [s for s, lab in assign.items() if lab == inst["label"]],
                     "how": "instance updated"})
    else:
        wanted = _set_names(params["texture_set"], assign)
        by_label: dict[str, list[str]] = {}
        for s in wanted:
            by_label.setdefault(assign[s], []).append(s)
        for label, sets in by_label.items():
            users = [s for s, lab in assign.items() if lab == label]
            inst = _instance(label, insts)
            if set(users) <= set(sets):
                _update_instance(inst["id"], url)
                done.append({"instance": label, "texture_sets": users, "how": "instance updated"})
            else:
                new_label = _unique_label(params.get("name") or f"{sname} - {sets[0]}", obj)
                _new_instance_for(obj, inst, sets, sname, new_label)
                done.append({"instance": new_label, "texture_sets": sets, "how": "new instance",
                             "kept_on_" + label: [s for s in users if s not in sets]})
                obj = _shader_object()
    insts_after = _instances()
    assign_after = _assignments(_shader_object())
    wrong = []
    for d in done:
        inst = next((i for i in insts_after if i.get("label") == d["instance"]), None)
        if inst is None or inst.get("shader") != sname:
            wrong.append({"instance": d["instance"], "shader_now": inst and inst.get("shader")})
        for s in d["texture_sets"]:
            if assign_after.get(s) != d["instance"]:
                wrong.append({"texture_set": s, "instance_now": assign_after.get(s)})
    out = {"shader": sname, "switched": done, "texture_sets": assign_after}
    if wrong:
        out["not_applied"] = wrong
    return out


def _update_instance(sid: Any, url: str) -> None:
    js_eval("alg.shaders.updateShaderInstance(" + json.dumps(sid) + "," + json.dumps(url) + ")")


def _unique_label(base: str, obj: dict[str, Any]) -> str:
    have = set((obj.get("shaders") or {}).keys())
    label, n = base, 2
    while label in have:
        label = f"{base} {n}"
        n += 1
    return label


def _new_instance_for(obj: dict[str, Any], old: dict[str, Any], sets: list[str], sname: str, label: str) -> None:
    """Give ``sets`` a new instance ``label`` using shader ``sname`` by loading an edited copy
    of the project's shader description (the same file format as Painter's "Export / Import
    shaders parameters")."""
    new = copy.deepcopy(obj)
    shaders = new.setdefault("shaders", {})
    base = copy.deepcopy(shaders.get(old.get("label")) or {})
    base.pop("parameters", None)        # another shader's parameters do not carry over
    base.update({"shader": sname, "shaderInstance": label})
    shaders[label] = base
    for s in sets:
        new.setdefault("texturesets", {}).setdefault(s, {})["shader"] = label
    js_eval("alg.shaders.shaderInstancesFromObject(" + json.dumps(new) + ")")


@op("shader.parameters")
def shader_parameters(params: dict[str, Any]) -> dict[str, Any]:
    """Read, set or reset the parameters of the shader instance of ``texture_set`` (or of
    ``instance``). ``values``: {identifier or label: value}; ``reset``: true for every
    parameter or a list of names, back to the shader file's defaults."""
    _require_project()
    insts = _instances()
    assign = _assignments(_shader_object())
    inst = _target_instance(params, insts, assign)
    sid = inst.get("id")
    current = _compact_parameters(sid)
    out: dict[str, Any] = {"instance": inst.get("label"),
                           "texture_sets": [s for s, lab in assign.items() if lab == inst.get("label")]}
    values: dict[str, Any] = {}
    if params.get("reset"):
        names = list(current) if params["reset"] is True else list(
            _resolve_param_names({k: None for k in params["reset"]}, current))
        values.update({n: current[n]["default"] for n in names if "default" in current[n]})
    if params.get("values"):
        if not isinstance(params["values"], dict):
            raise OpError("values: {parameter: value}.", kind="bad_params")
        values.update(_resolve_param_names(params["values"], current))
    if values:
        out.update(_set_parameters(sid, values))
        current = _compact_parameters(sid)
    out["parameters"] = current
    return out


@op("shader.file")
def shader_file(params: dict[str, Any]) -> dict[str, Any]:
    """action save: write every shader instance, its parameters and the texture-set
    assignments to ``path`` (.json, the format of Painter's Export shaders parameters);
    action load: read such a file (or ``object``) back into the project."""
    _require_project()
    action = _norm(require(params, "action"))
    if action == "save":
        path = _json_path(require(params, "path"))
        obj = _shader_object()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2)
        return {"saved": path, "instances": sorted((obj.get("shaders") or {}).keys()),
                "texture_sets": _assignments(obj)}
    if action == "load":
        if params.get("object") is not None:
            obj = params["object"]
        else:
            path = _json_path(require(params, "path"))
            if not os.path.isfile(path):
                raise OpError(f"No file {path}.", kind="bad_params")
            with open(path, encoding="utf-8") as fh:
                obj = json.load(fh)
        if not isinstance(obj, dict) or not isinstance(obj.get("shaders"), dict):
            raise OpError("Not a shader description: it needs a 'shaders' object (save one with action save).",
                          kind="bad_params")
        js_eval("alg.shaders.shaderInstancesFromObject(" + json.dumps(obj) + ")")
        after = _shader_object()
        return {"loaded": True, "instances": sorted((after.get("shaders") or {}).keys()),
                "texture_sets": _assignments(after)}
    raise OpError("action: save or load.", kind="bad_params")


def _json_path(path: Any) -> str:
    p = os.path.abspath(os.path.expanduser(str(path)))
    if not p.lower().endswith(".json"):
        raise OpError("path must end in .json.", kind="bad_params")
    return p


# ---------------------------------------------------------------------------
# colour management
# ---------------------------------------------------------------------------

# linear sRGB (Rec.709 primaries, D65) -> other linear spaces, to name the working space
_MATRICES = {
    "Linear sRGB (Rec.709)": ((1, 0, 0), (0, 1, 0), (0, 0, 1)),
    "ACEScg": ((0.6130974, 0.3395231, 0.0473795), (0.0701937, 0.9163539, 0.0134524),
               (0.0206156, 0.1095698, 0.8698151)),
    "ACES2065-1": ((0.4397010, 0.3829780, 0.1773350), (0.0897923, 0.8134230, 0.0967616),
                   (0.0175440, 0.1115440, 0.8707040)),
    "Linear Rec.2020": ((0.6274040, 0.3292820, 0.0433136), (0.0690970, 0.9195400, 0.0113612),
                        (0.0163916, 0.0880132, 0.8955950)),
    "Linear Display P3": ((0.8224622, 0.1775378, 0.0), (0.0331942, 0.9668058, 0.0),
                          (0.0170827, 0.0723974, 0.9105199)),
}
_GENERIC = {"srgb": "sRGB", "working": "Working", "raw": "Raw"}


def _srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _working_space() -> dict[str, Any]:
    """Name the working space by converting a known sRGB colour into it."""
    probe = (0.8, 0.4, 0.2)
    got = _try(lambda: cm.Color(*probe, cm.GenericColorSpace.sRGB).working)
    if got is None:
        return {"name": "unknown"}
    lin = [_srgb_to_linear(c) for c in probe]
    for name, m in _MATRICES.items():
        want = [sum(m[r][k] * lin[k] for k in range(3)) for r in range(3)]
        if all(abs(a - b) <= 2e-3 + 1e-2 * abs(b) for a, b in zip(got, want, strict=True)):
            return {"name": name}
    if all(abs(a - b) < 1e-3 for a, b in zip(got, probe, strict=True)):
        return {"name": "sRGB-encoded"}
    return {"name": "unknown", "srgb_0.8_0.4_0.2_in_working": [round(x, 5) for x in got]}


def colour_managed() -> bool:
    import substance_painter.display as display

    try:
        display.get_tone_mapping()
        return False
    except Exception as exc:  # noqa: BLE001
        if "color managed" in str(exc).lower() or "colour managed" in str(exc).lower():
            return True
        raise


def _combos_under(class_name: str) -> list[Any]:
    """QComboBoxes whose ancestor is a widget of ``class_name``."""
    _, QtWidgets = uipanel._qt()

    def match(w: Any) -> bool:
        if not isinstance(w, QtWidgets.QComboBox):
            return False
        p = w.parentWidget()
        for _ in range(3):
            if p is None:
                return False
            if uipanel.cls(p) == class_name:
                return True
            p = p.parentWidget()
        return False

    return uipanel.cached_widgets(f"combos:{class_name}", match)


def _viewer_of(w: Any) -> str:
    p = w.parentWidget()
    while p is not None:
        if uipanel.cls(p) == "Alg::PaintViewer":
            return {"Viewer3D": "3d", "TextureViewer": "2d"}.get(p.objectName(), p.objectName())
        p = p.parentWidget()
    return "?"


def view_transform_combos() -> dict[str, Any]:
    """{"3d": combo, "2d": combo}: each viewport's display transform menu."""
    out = {}
    for c in _combos_under("Alg::DisplayTransformsView"):
        out.setdefault(_viewer_of(c), c)
    return out


def config_spaces() -> list[str] | None:
    """Colour spaces of the project's configuration, from the environment map's colour-space
    menu (Painter fills it from the configuration); None when it is not built."""
    w = uipanel.cached_widget("envmap_colorspace", lambda w: w.objectName() == "envmap_colorspace_combobox")
    if w is None:
        return None
    return [w.itemText(i) for i in range(w.count()) if w.itemText(i) and w.itemText(i) != "Auto"]


def _space(spec: Any, spaces: list[str] | None) -> Any:
    s = str(spec or "").strip()
    if _norm(s) in _GENERIC:
        return getattr(cm.GenericColorSpace, _GENERIC[_norm(s)])
    if spaces is None:
        raise OpError(f"Cannot check colour space {s!r}: the configuration's list is not available "
                      "(open Display Settings once). Generic names work: sRGB, working, raw.", kind="not_available")
    if s in spaces:
        return s
    hit = [x for x in spaces if _norm(x) == _norm(s)] or [x for x in spaces if _norm(s) and _norm(s) in _norm(x)]
    if len(hit) == 1:
        return hit[0]
    raise OpError(f"No colour space {s!r} in this project's configuration. Spaces: "
                  + ", ".join(spaces + ["working", "raw"]), kind="bad_params")


def _rgb(value: Any) -> tuple[float, float, float]:
    if isinstance(value, str):
        h = value.strip().lstrip("#")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
            raise OpError(f"Colour {value!r}: '#rrggbb' or [r, g, b].", kind="bad_params")
        return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]
    if isinstance(value, (int, float)):
        return (float(value),) * 3  # type: ignore[return-value]
    if isinstance(value, (list, tuple)) and len(value) == 3:
        return tuple(float(x) for x in value)  # type: ignore[return-value]
    raise OpError(f"Colour {value!r}: '#rrggbb', [r, g, b] or a number.", kind="bad_params")


def _hex(rgb: Any) -> str:
    return "#" + "".join(f"{max(0, min(255, round(float(c) * 255))):02x}" for c in rgb)


@op("color.get")
def color_get(params: dict[str, Any]) -> dict[str, Any]:
    """Colour management state: colour-managed or legacy, working space, each viewport's
    view transform with its options, the colour-picking space, the configuration's colour
    spaces, and (legacy projects) tone mapping and LUT."""
    _require_project()
    import substance_painter.display as display

    managed = colour_managed()
    out: dict[str, Any] = {"colour_managed": managed, "working_space": _working_space()}
    if managed:
        hint = []
        if os.environ.get("OCIO"):
            hint.append("OCIO variable set when Painter started (new projects use that OCIO config)")
        if os.environ.get("PAINTER_ACE_CONFIG"):
            hint.append("PAINTER_ACE_CONFIG variable set (new projects use that ACE preset)")
        out["engine"] = "; ".join(hint) or "OCIO or ACE, chosen when the project was created"
    else:
        out["tone_mapping"] = _try(lambda: display.get_tone_mapping().name)
        lut = _try(display.get_color_lut_resource)
        out["color_lut"] = _try(lambda: lut.url()) if lut is not None else None
    views = view_transform_combos()
    if views:
        out["view_transform"] = {k: c.currentText() for k, c in views.items()}
        first = next(iter(views.values()))
        out["view_transform_options"] = [first.itemText(i) for i in range(first.count()) if first.itemText(i)]
    pick = _combos_under("Alg::PickingColorSpaceView")
    if pick:
        out["color_picking_space"] = pick[0].currentText()
    spaces = config_spaces()
    if spaces is not None:
        out["colour_spaces"] = spaces
    return out


_PROFILE_WORDS = {"aces": "acessrgb", "srgb": "srgb", "linear": "raw", "raw": "raw", "p3": "displayp3",
                  "displayp3": "displayp3", "rec709": "rec709", "rec2020": "rec2020", "falsecolor": "falsecolor",
                  "filmic": "acessrgb"}


def _view_option(combo: Any, spec: str) -> int:
    opts = [combo.itemText(i) for i in range(combo.count())]
    want = _norm(spec)
    for test in (lambda o: o == spec, lambda o: _norm(o) == want,
                 lambda o: _norm(o).endswith(_PROFILE_WORDS.get(want, want))):
        hit = [i for i, o in enumerate(opts) if o and test(o)]
        if len(hit) == 1:
            return hit[0]
        if len(hit) > 1:
            # "srgb" ends both "Default - sRGB" and "Default - ACES sRGB": prefer the plain one
            plain = [i for i in hit if not _norm(opts[i]).endswith("acessrgb") or want.startswith("aces")]
            if len(plain) == 1:
                return plain[0]
    raise OpError(f"No view transform {spec!r}. Options: {', '.join(o for o in opts if o)}", kind="bad_params")


@op("color.set")
def color_set(params: dict[str, Any]) -> dict[str, Any]:
    """``profile`` / ``view``: the viewport display (colour-managed projects: a view transform
    such as "ACES" -> "Default - ACES sRGB", "sRGB", "Raw", "Display P3", or an exact option;
    legacy projects: tone mapping "ACES" or "Linear"). ``viewport``: 3d, 2d or both (default).
    ``picking``: the colour picker's colour space (colour-managed projects)."""
    _require_project()
    import substance_painter.display as display

    spec = params.get("profile") or params.get("view")
    done: dict[str, Any] = {}
    if spec:
        if colour_managed():
            views = view_transform_combos()
            if not views:
                raise OpError("The viewport's view-transform menu was not found.", kind="not_available")
            which = _norm(params.get("viewport") or "both")
            targets = {k: c for k, c in views.items() if which in ("both", "all", k)}
            if not targets:
                raise OpError(f"viewport: 3d, 2d or both (have {', '.join(views)}).", kind="bad_params")
            for k, c in targets.items():
                i = _view_option(c, str(spec))
                if c.currentIndex() != i:
                    c.setCurrentIndex(i)
                    c.activated.emit(i)
                    uipanel.pump(80)
                done[f"view_transform_{k}"] = c.currentText()
        else:
            tm = "ACES" if "aces" in _norm(spec) or _norm(spec) == "filmic" else "Linear"
            display.set_tone_mapping(getattr(display.ToneMappingFunction, tm))
            done["tone_mapping"] = display.get_tone_mapping().name
    if params.get("picking"):
        pick = _combos_under("Alg::PickingColorSpaceView")
        if not pick:
            raise OpError("The colour-picking space menu was not found (colour-managed projects only).",
                          kind="not_available")
        c = pick[0]
        opts = [c.itemText(i) for i in range(c.count())]
        want = _norm(params["picking"])
        hit = [i for i, o in enumerate(opts) if _norm(o) == want] or \
              [i for i, o in enumerate(opts) if want and want in _norm(o)]
        if len(hit) != 1:
            raise OpError(f"No colour-picking space {params['picking']!r}. Options: {', '.join(opts)}",
                          kind="bad_params")
        if c.currentIndex() != hit[0]:
            c.setCurrentIndex(hit[0])
            c.activated.emit(hit[0])
            uipanel.pump(60)
        done["color_picking_space"] = c.currentText()
    if not done:
        raise OpError("Nothing to set: profile (or view), picking.", kind="bad_params")
    return {"set": done}


@op("color.convert")
def color_convert(params: dict[str, Any]) -> dict[str, Any]:
    """Convert ``colors`` (one or a list of '#rrggbb' / [r, g, b]) from colour space ``source``
    (default sRGB) to ``target`` (default working). Names: sRGB, working, raw, or a colour
    space of the project's configuration (color.get lists them)."""
    _require_project()
    colors = require(params, "colors")
    if isinstance(colors, str) or (isinstance(colors, (list, tuple)) and len(colors) == 3
                                   and all(isinstance(x, (int, float)) for x in colors)):
        colors = [colors]
    spaces = config_spaces()
    src = _space(params.get("source") or "sRGB", spaces)
    dst = _space(params.get("target") or "working", spaces)
    out = []
    for c in colors:
        rgb = _rgb(c)
        got = cm.Color(*rgb, src).convert(dst)
        rec = {"in": c, "out": [round(float(x), 6) for x in got]}
        if dst == cm.GenericColorSpace.sRGB or _norm(dst) == "srgb":
            rec["hex"] = _hex(got)
        out.append(rec)
    return {"source": str(getattr(src, "name", src)), "target": str(getattr(dst, "name", dst)), "colors": out}


# ---------------------------------------------------------------------------
# Display Settings, renderer
# ---------------------------------------------------------------------------


def display_panel() -> Any:
    return uipanel.ensure_dock("displaySettings", "Display Settings")


def _rendering_action() -> Any:
    return uipanel.cached_action("rendering_mode", lambda a: a.objectName() == "rendering_mode")


@op("viewport.settings")
def viewport_settings(params: dict[str, Any]) -> dict[str, Any]:
    """Display Settings by label: with ``settings`` {label: value} set them (effect switches
    first), else list every control with its value. ``renderer``: "iray" or "realtime";
    ``iray_settings`` {label: value} for the Renderer Settings window (samples, time)."""
    _require_project()
    out: dict[str, Any] = {}
    if params.get("renderer"):
        act = _rendering_action()
        if act is None:
            raise OpError("The Iray rendering action was not found.", kind="not_available")
        want = _norm(params["renderer"]) in ("iray", "pathtracing", "raytracing", "on")
        if _norm(params["renderer"]) not in ("iray", "pathtracing", "raytracing", "on", "realtime", "rasterizer",
                                              "viewport", "off"):
            raise OpError("renderer: iray or realtime.", kind="bad_params")
        if act.isChecked() != want:
            act.trigger()
            uipanel.pump(300)
        out["renderer"] = "iray" if act.isChecked() else "realtime"
    if params.get("settings"):
        out["display"] = uipanel.set_many(display_panel(), params["settings"])
    if params.get("iray_settings"):
        out["iray"] = uipanel.set_many(uipanel.ensure_dock("irayParametersView", "Renderer Settings"),
                                       params["iray_settings"])
    if not out:
        act = _rendering_action()
        out["renderer"] = ("iray" if act.isChecked() else "realtime") if act is not None else "unknown"
        out["display"] = uipanel.snapshot(display_panel())
        if params.get("iray"):
            out["iray"] = uipanel.snapshot(uipanel.ensure_dock("irayParametersView", "Renderer Settings"))
    return out


# ---------------------------------------------------------------------------
# symmetry
# ---------------------------------------------------------------------------

_SYM_KEYS = ("enabled", "mode", "axis", "offset", "count", "angle_span", "flip_u", "flip_v")


def symmetry_menu() -> Any:
    return uipanel.cached_widget("symmetry_menu", lambda w: uipanel.cls(w) == "Alg::SymmetryMenu")


def _toolbar_button() -> Any:
    return uipanel.cached_widget(
        "symmetry_button", lambda w: w.objectName() == "symmetry" and uipanel.cls(w) == "Alg::ToolButtonMenu")


def _paint_state() -> dict[str, Any]:
    act = _symmetry_action()
    menu = symmetry_menu()
    out: dict[str, Any] = {"enabled": bool(act.isChecked()) if act is not None else None}
    btn = _toolbar_button()
    if btn is not None and not btn.isEnabled():
        out["available"] = False
        out["why"] = re.sub(r"<[^>]+>", "", btn.toolTip() or "") or "no paint layer or painting tool selected"
    if menu is not None:
        snap = uipanel.snapshot(menu)
        mode = next((v["value"] for k, v in snap.items() if k.endswith("Type")), None)
        out["mode"] = "radial" if mode and "radial" in mode.lower() else "mirror"
        out["axis"] = next((a.upper() for a in "xyz" if _radio(menu, f"axis_{a}")), None)
        pos = {a.upper(): v["value"] for a in "xyz" for k, v in snap.items() if k == f"Axis position / {a.upper()}"}
        out["offset"] = pos.get(out["axis"]) if out["axis"] else None   # the plane's position on its axis
        out["axis_position"] = pos
        out["count"] = next((v["value"] for k, v in snap.items() if k.endswith("Count")), None)
        out["angle_span"] = next((v["value"] for k, v in snap.items() if k.endswith("Angle span")), None)
        out["flip_u"] = _radio(menu, "flip_copy_u")
        out["flip_v"] = _radio(menu, "flip_copy_v")
        out["display"] = {k.split(" / ")[-1]: v["value"] for k, v in snap.items() if k.startswith("Display /")}
    return out


def _radio(menu: Any, name: str) -> bool | None:
    _, QtWidgets = uipanel._qt()
    for b in menu.findChildren(QtWidgets.QAbstractButton):
        if b.objectName() == name:
            return bool(b.isChecked())
    return None


def _by_name(menu: Any, name: str) -> uipanel.Control:
    return uipanel.find(menu, name)


@op("symmetry.get")
def symmetry_get(params: dict[str, Any]) -> dict[str, Any]:
    """Paint-tool symmetry (on / off, mirror or radial, axis, plane offset, radial count, flip
    copy, display options); with ``layer_uid`` of a fill layer or fill effect, its
    projection symmetry instead."""
    _require_project()
    if params.get("layer_uid") is not None:
        node = _node(params["layer_uid"])
        if _is_fill(node):
            return {"layer_uid": int(params["layer_uid"]), "fill_symmetry": symmetry_out(node)}
    return {"paint": _paint_state()}


def _is_fill(node: Any) -> bool:
    return isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode))


def _fill_spec(params: dict[str, Any]) -> Any:
    if params.get("enabled") is False:
        return False
    spec: dict[str, Any] = {}
    if params.get("mode"):
        spec["mode"] = "Radial" if "radial" in _norm(params["mode"]) else "Mirror"
    if params.get("axis"):
        spec["axis"] = str(params["axis"]).upper()
    if params.get("offset") is not None:
        off = params["offset"]
        if isinstance(off, dict):
            off = [float(off.get(k, off.get(k.lower(), 0.0))) for k in ("X", "Y", "Z")]
        elif isinstance(off, (int, float)):
            axis = str(params.get("axis") or "X").upper()
            off = [float(off) if a == axis else 0.0 for a in "XYZ"]
        spec["axis_position"] = list(off)
    extra = {"count": params.get("count"), "angle_span": params.get("angle_span"),
             "flip_u": params.get("flip_u"), "flip_v": params.get("flip_v")}
    spec.update({k: v for k, v in extra.items() if v is not None})
    return spec


@op("symmetry.set")
def symmetry_set(params: dict[str, Any]) -> dict[str, Any]:
    """Set symmetry. Paint tools (default): enabled, mode (mirror | radial), axis (X | Y | Z),
    offset (the mirror plane's position along the axis, or {X, Y, Z}), count and angle_span
    (radial), flip_u / flip_v (flip the mirrored copy's UVs), display {label: value} (show
    plane, show axis, ...). Painter shows these only while a paint layer or mask is selected
    with a painting tool: pass ``layer_uid`` of a paint layer to select it (and the Paint tool).
    ``layer_uid`` of a fill layer / fill effect sets that fill's projection symmetry instead
    (needs a 3D projection such as triplanar)."""
    _require_project()
    given = {"enabled": params.get("enabled"), "mode": params.get("mode"), "axis": params.get("axis"),
             "offset": params.get("offset"), "count": params.get("count"), "angle_span": params.get("angle_span"),
             "flip_u": params.get("flip_u"), "flip_v": params.get("flip_v"), "display": params.get("display")}
    if all(v is None for v in given.values()):
        raise OpError("Nothing to set: " + ", ".join(_SYM_KEYS + ("display",)) + ".", kind="bad_params")
    if params.get("layer_uid") is not None:
        node = _node(params["layer_uid"])
        if _is_fill(node):
            if params.get("display"):
                raise OpError("display options belong to the paint tools' symmetry.", kind="bad_params")
            return {"layer_uid": int(params["layer_uid"]), "fill_symmetry": set_symmetry(node, _fill_spec(params))}
        _select_paint_target(node, params.get("target"))
    menu = symmetry_menu()
    btn = _toolbar_button()
    if menu is None or (btn is not None and not btn.isEnabled()):
        why = re.sub(r"<[^>]+>", "", btn.toolTip() or "") if btn is not None else ""
        raise OpError("Paint symmetry is available while a paint layer or mask is selected and a painting tool "
                      "is active: pass layer_uid of a paint layer." + (f" Painter says: {why}" if why else ""),
                      kind="no_paint_target")
    done: dict[str, Any] = {}
    if params.get("mode"):
        mode = "Radial symmetry" if "radial" in _norm(params["mode"]) else "Mirror symmetry"
        done["mode"] = uipanel.write(_by_name(menu, "type"), mode)
    if params.get("axis"):
        a = str(params["axis"]).strip().lower().lstrip("+-")
        if a not in ("x", "y", "z"):
            raise OpError("axis: X, Y or Z.", kind="bad_params")
        uipanel.write(_by_name(menu, f"axis_{a}"), True)
        done["axis"] = a.upper()
    if params.get("offset") is not None:
        off = params["offset"]
        if isinstance(off, (int, float)):
            axis = (done.get("axis") or next((x for x in "xyz" if _radio(menu, f"axis_{x}")), "x")).lower()
            off = {axis: off}
        if not isinstance(off, dict):
            raise OpError("offset: a number (along the current axis) or {X, Y, Z}.", kind="bad_params")
        done["offset"] = {k.upper(): uipanel.write(_by_name(menu, f"position_{k.lower()}"), v) for k, v in off.items()}
    for key, name in (("count", "radial_count"), ("angle_span", "radial_angle_span"),
                      ("flip_u", "flip_copy_u"), ("flip_v", "flip_copy_v")):
        if given[key] is not None:
            done[key] = uipanel.write(_by_name(menu, name), given[key])
    if params.get("display"):
        disp = {f"Display / {k}" if "/" not in k else k: v for k, v in params["display"].items()}
        done["display"] = uipanel.set_many(menu, disp)["set"]
    if params.get("enabled") is not None:
        act = _symmetry_action()
        if act is None:
            raise OpError("Painting symmetry action not found in this Painter build.", kind="not_available")
        if act.isChecked() != bool(params["enabled"]):
            act.trigger()
            uipanel.pump(60)
        done["enabled"] = act.isChecked()
    return {"set": done, "paint": _paint_state()}


def _select_paint_target(node: Any, target: Any = None) -> None:
    """Select a paint layer (content or mask) and a painting tool so Painter shows the paint
    symmetry settings."""
    from . import native

    if not isinstance(node, (layerstack.PaintLayerNode, layerstack.LayerNode)):
        raise OpError("layer_uid must be a paint layer (or a layer whose mask you paint) or a fill.",
                      kind="bad_node_type")
    layerstack.set_selected_nodes([node])
    if target:
        layerstack.set_selection_type(node, getattr(layerstack.SelectionType, str(target).capitalize()))
    uipanel.pump(60)
    if not _try(lambda: native._toolbar()):
        try:
            native.select_tool("paint")
        except native.NativeError as exc:
            raise OpError(str(exc), kind=exc.kind) from exc


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------


def _path_of(node: Any) -> list[str]:
    names = []
    p = _try(node.get_parent)
    while p is not None:
        names.insert(0, str(_try(p.get_name) or "?"))
        p = _try(p.get_parent)
    return names


def _active_tool() -> str | None:
    """The checked painting tool (Paint, Eraser, Projection, ...), or None."""
    try:
        _, QtWidgets = uipanel._qt()
        from . import native
    except Exception:  # noqa: BLE001
        return None
    names = {button_name for button_name, _ in native.TOOLS.values()}
    buttons = uipanel.cached_widgets(
        "tool_buttons", lambda w: isinstance(w, QtWidgets.QAbstractButton) and w.objectName() in names)
    for key, (button_name, action_text) in native.TOOLS.items():
        for b in buttons:
            if b.objectName() != button_name:
                continue
            try:
                if not (b.isCheckable() and b.isChecked()):
                    continue
                if action_text:
                    act = next((a for a in b.actions() if a.text() == action_text), None)
                    if act is None or not act.isChecked():
                        continue
                return key
            except RuntimeError:
                continue
    return None


def selection_state() -> dict[str, Any]:
    stack = textureset.get_active_stack()
    ts = _try(lambda: stack.material())
    out: dict[str, Any] = {"texture_set": _try(lambda: _tsname(ts)) if ts is not None else None}
    stack_name = _try(lambda: stack.name())
    if stack_name:
        out["stack"] = stack_name
    nodes = []
    for n in layerstack.get_selected_nodes(stack) or []:
        rec: dict[str, Any] = {"uid": n.uid(), "name": _try(n.get_name), "type": _try(lambda n=n: n.get_type().name)}
        if isinstance(n, layerstack.LayerNode):
            st = _try(lambda n=n: layerstack.get_selection_type(n))
            rec["selected_part"] = {"Content": "content", "Mask": "mask", "GeometryMask": "geometry_mask",
                                    "Properties": "properties"}.get(getattr(st, "name", ""), getattr(st, "name", None))
        path = _path_of(n)
        if path:
            rec["inside"] = path
        nodes.append(rec)
    out["selected"] = nodes
    tool = _try(_active_tool)
    if tool:
        out["tool"] = tool
    act = _try(_symmetry_action)
    if act is not None:
        out["painting_symmetry"] = bool(act.isChecked())
    return out


@op("selection.get")
def selection_get(params: dict[str, Any]) -> dict[str, Any]:
    """Active texture set, selected layers / effects (uid, name, type, whether the content,
    mask, geometry mask or properties are selected, parent groups), the active painting tool
    and whether painting symmetry is on."""
    _require_project()
    return selection_state()


@op("selection.set")
def selection_set(params: dict[str, Any]) -> dict[str, Any]:
    """Select: ``texture_set`` (make it active), ``uids`` (layers / effects of one texture set;
    switches to it), ``part`` (content | mask | geometry_mask | properties, for layers),
    ``tool`` (paint, eraser, projection, ...)."""
    _require_project()
    if not (params.get("texture_set") or params.get("uids") is not None or params.get("part") or params.get("tool")):
        raise OpError("Nothing to select: texture_set, uids, part, tool.", kind="bad_params")
    if params.get("texture_set"):
        textureset.set_active_stack(_texture_set(params["texture_set"]).get_stack())
    nodes = []
    if params.get("uids") is not None:
        uids = params["uids"] if isinstance(params["uids"], (list, tuple)) else [params["uids"]]
        nodes = [_node(u) for u in uids]
        sets = {str(_try(lambda n=n: _tsname(n.get_texture_set()))) for n in nodes}
        if len(sets) > 1:
            raise OpError(f"Select nodes of one texture set at a time (got {sorted(sets)}).", kind="bad_params")
        stack = _try(lambda: nodes[0].get_stack())
        if stack is not None:
            textureset.set_active_stack(stack)
        layerstack.set_selected_nodes(nodes)
    if params.get("part"):
        st_name = {"content": "Content", "mask": "Mask", "geometrymask": "GeometryMask",
                   "properties": "Properties"}.get(_norm(params["part"]))
        if st_name is None:
            raise OpError("part: content, mask, geometry_mask or properties.", kind="bad_params")
        targets = nodes or list(layerstack.get_selected_nodes(textureset.get_active_stack()) or [])
        layers = [n for n in targets if isinstance(n, layerstack.LayerNode)]
        if not layers:
            raise OpError("part applies to layers: select a layer (uids) first.", kind="bad_params")
        for n in layers:
            if st_name == "Mask" and not _try(n.has_mask):
                raise OpError(f"Layer {n.uid()} has no mask.", kind="bad_params")
            layerstack.set_selection_type(n, getattr(layerstack.SelectionType, st_name))
    if params.get("tool"):
        from . import native

        try:
            native.select_tool(params["tool"])
        except native.NativeError as exc:
            raise OpError(str(exc), kind=exc.kind) from exc
    if _qt_available():
        uipanel.pump(40)
    return selection_state()


def _qt_available() -> bool:
    try:
        _, QtWidgets = uipanel._qt()
        return QtWidgets.QApplication.instance() is not None
    except Exception:  # noqa: BLE001
        return False
