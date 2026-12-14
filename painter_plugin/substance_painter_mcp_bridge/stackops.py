"""Layer-stack ops shaped for an LLM: few calls, every parameter in one place.

* ``layers.edit``      every per-node setting (name, visibility, opacity and blending per
                       channel, mask, geometry mask, active channels, selection, move, copy)
* ``fill.set``         a fill layer or fill effect in one call: per-channel values, colours,
                       bitmaps, procedurals or anchors, a material, projection, symmetry
* ``effects.insert``   any effect in a content or mask stack (generator, filter, levels,
                       compare mask, colour selection, anchor point, fill, paint, smart mask)
* ``layers.instance``  instance layer of another layer
* ``layers.find``      search all texture sets by name / type / blending / resource
* ``layers.inspect``   everything about one node, in a form ``stack.apply`` accepts back
* ``stack.capture`` / ``stack.apply``  a layer stack as an editable JSON recipe, re-created
                       anywhere (other texture sets, other projects): copy, move, "the same
                       look on every texture set"

Names follow Painter's UI; channel names accept the legacy and OpenPBR spellings
(Roughness / SpecularRoughness, Metallic / BaseMetalness, Emissive / EmissionColor).
"""

from __future__ import annotations

import re
from typing import Any

import substance_painter.colormanagement as colormanagement
import substance_painter.layerstack as layerstack
import substance_painter.resource as resource
import substance_painter.textureset as textureset

from . import marshal, scope, stackwatch
from .ops import (
    _enum_member,
    _node,
    _require_project,
    _resource_from_params,
    _texture_set,
    _try,
    _tsname,
    import_name,
)
from .registry import OpError, op, require

# ---------------------------------------------------------------------------
# names
# ---------------------------------------------------------------------------

#: friendly name -> ChannelType members to try, in order. The first one the stack has wins.
CHANNEL_ALIASES = {
    "basecolor": ["BaseColor"],
    "albedo": ["BaseColor"],
    "color": ["BaseColor"],
    "diffuse": ["BaseColor", "Diffuse"],
    "roughness": ["Roughness", "SpecularRoughness"],
    "specularroughness": ["SpecularRoughness", "Roughness"],
    "metallic": ["Metallic", "BaseMetalness"],
    "metalness": ["Metallic", "BaseMetalness"],
    "basemetalness": ["BaseMetalness", "Metallic"],
    "emissive": ["Emissive", "EmissionColor"],
    "emission": ["Emissive", "EmissionColor"],
    "emissioncolor": ["EmissionColor", "Emissive"],
    "height": ["Height"],
    "normal": ["Normal"],
    "opacity": ["Opacity"],
    "ao": ["AO"],
    "ambientocclusion": ["AO"],
    "specularlevel": ["Specularlevel"],
    "specular": ["Specular", "Specularlevel"],
    "displacement": ["Displacement"],
    "glossiness": ["Glossiness"],
}

#: Colour spaces Painter 12.2 accepts for a bitmap in a fill channel (seen live: "Raw" is
#: refused with "Invalid colorspace"). An OCIO / ACE project may offer its config's spaces
#: too, so any other name is still tried and only Painter's refusal is reported.
BITMAP_COLOR_SPACES = ("sRGB", "Data")
#: other spellings (normalised by _norm) -> the Painter name, tried after the name as given
COLOR_SPACE_ALIASES = {
    "srgb": "sRGB",
    "data": "Data",
    "raw": "Data",
    "linear": "Data",
    "noncolor": "Data",
    "noncolour": "Data",
    "utilityraw": "Data",
}


def set_color_space(src: Any, name: Any) -> list[str]:
    """Set a bitmap source's colour space: the name as given, else its alias ("Raw",
    "linear", "Non-Color" -> "Data"). Returns warnings; an unknown name raises with the list."""
    if not isinstance(name, str) or not name.strip():
        raise OpError(f"color_space must be a name such as {list(BITMAP_COLOR_SPACES)}, "
                      f"got {name!r}.", kind="bad_params")
    name = name.strip()
    alias = COLOR_SPACE_ALIASES.get(_norm(name))
    tries = [name] + ([alias] if alias and alias != name else [])
    refusal = None
    for cs in tries:
        try:
            src.set_color_space(cs)
        except Exception as exc:  # noqa: BLE001 - Painter raises ValueError for an unknown name
            refusal = refusal or exc
            continue
        return [] if cs == name else [f"color space {name!r} is not a Painter name; used {cs!r}"]
    raise OpError(
        f"Invalid colour space {name!r} (Painter: {refusal}). Use one of "
        f"{list(BITMAP_COLOR_SPACES)}: sRGB for colour images (base colour, emissive), Data for "
        "maps read as numbers (roughness, metallic, height, masks); an OCIO "
        "project also accepts its config's colour spaces.",
        kind="bad_params",
    )


PROJECTION_CLASSES = {
    "UV": "UVProjectionParams",
    "Triplanar": "TriplanarProjectionParams",
    "Planar": "PlanarProjectionParams",
    "Spherical": "SphericalProjectionParams",
    "Cylindrical": "CylindricalProjectionParams",
    "Warp": "WarpProjectionParams",
    "UVSetToUVSet": "UVSetToUVSetProjectionParams",
}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def channel_type(name: str, stack: Any = None) -> Any:
    """Resolve a channel name to a ChannelType, preferring a channel the stack has."""
    if not isinstance(name, str) or not name:
        raise OpError(f"Channel name expected, got {name!r}.", kind="bad_params")
    members = {_norm(m): m for m in dir(textureset.ChannelType) if m[:1].isupper()}
    candidates = list(CHANNEL_ALIASES.get(_norm(name), []))
    if _norm(name) in members and members[_norm(name)] not in candidates:
        candidates.insert(0, members[_norm(name)])
    if not candidates:
        raise OpError(
            f"Unknown channel {name!r}. Valid: {', '.join(sorted(members.values()))}",
            kind="bad_params",
        )
    resolved = [
        getattr(textureset.ChannelType, c) for c in candidates if hasattr(textureset.ChannelType, c)
    ]
    if stack is not None:
        for ct in resolved:
            if _try(lambda ct=ct: stack.has_channel(ct)):
                return ct
        have = sorted(_cname(c) for c in (_try(lambda: list(stack.all_channels())) or []))
        raise OpError(
            f"The texture set has no {name!r} channel (has: {', '.join(have)}). "
            "Add it with painter_set_channel.",
            kind="no_channel",
        )
    return resolved[0]


def _cname(ct: Any) -> Any:
    """An enum member's name (Painter's enums are pybind types or enum.Enum); None stays None."""
    if ct is None:
        return None
    return getattr(ct, "name", None) or str(ct).split(".")[-1]


def _ls_enum(type_name: str, member: str) -> Any:
    enum_type = getattr(layerstack, type_name, None)
    if enum_type is None:
        import substance_painter.source as source

        enum_type = getattr(source, type_name)
    want = _norm(member)
    for m in dir(enum_type):
        if m[:1].isupper() and _norm(m) == want:
            return getattr(enum_type, m)
    return _enum_member(enum_type, member, type_name)


def blending(name: str) -> Any:
    return _ls_enum("BlendingMode", name)


# ---------------------------------------------------------------------------
# colours and resources
# ---------------------------------------------------------------------------


def parse_rgb(value: Any) -> tuple[float, float, float]:
    """'#rrggbb', '#rgb', [r, g, b] in 0..1 (or 0..255 when any component is > 1), or a grey
    level. Returned in 0..1."""
    if isinstance(value, bool):
        raise OpError("A colour cannot be a boolean.", kind="bad_params")
    if isinstance(value, (int, float)):
        v = float(value)
        return (v, v, v)
    if isinstance(value, str):
        s = value.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) == 6 and re.fullmatch(r"[0-9a-fA-F]{6}", s):
            return tuple(int(s[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]
        raise OpError(f"Colour {value!r} is not '#rrggbb'.", kind="bad_params")
    if (
        isinstance(value, (list, tuple))
        and len(value) == 3
        and all(isinstance(c, (int, float)) for c in value)
    ):
        comps = [float(c) for c in value]
        if any(c > 1.0 for c in comps):
            comps = [c / 255.0 for c in comps]
        return (comps[0], comps[1], comps[2])
    raise OpError(
        f"Colour {value!r}: use '#rrggbb', [r, g, b] (0..1) or a number.", kind="bad_params"
    )


def make_color(value: Any, srgb: bool = True) -> Any:
    """A Color from what a person would type. Colours are sRGB (what a colour picker shows);
    scalar data (roughness 0.4) keeps its value as is."""
    r, g, b = parse_rgb(value)
    if srgb:
        return colormanagement.Color(r, g, b, colormanagement.GenericColorSpace.sRGB)
    return colormanagement.Color(r, g, b)


def color_out(c: Any) -> Any:
    """A Color as '#rrggbb' (sRGB) when the space is known, else the raw triple."""
    if c is None:
        return None
    rgb = _try(lambda: c.sRGB)
    if rgb is None:
        raw = _try(lambda: c.value_raw) or _try(lambda: c.value)
        if not raw:
            return str(c)
        vals = [round(float(x), 4) for x in raw]
        return vals[0] if vals[0] == vals[1] == vals[2] else vals
    return "#" + "".join(f"{max(0, min(255, round(float(x) * 255))):02x}" for x in rgb)


def resource_id(spec: Any, usages: tuple[str, ...]) -> Any:
    """A ResourceID from a URL, a resource name (searched among the given usages) or a file
    path (imported into the project with the first usage)."""
    if isinstance(spec, dict):
        if spec.get("url"):
            return resource.ResourceID.from_url(spec["url"])
        spec = spec.get("name") or spec.get("resource")
    if not isinstance(spec, str) or not spec.strip():
        raise OpError(
            f"Resource expected (name, URL or file path), got {spec!r}.", kind="bad_params"
        )
    if "://" in spec:
        return resource.ResourceID.from_url(spec)
    import os

    if os.path.isfile(spec):
        imported = resource.import_project_resource(
            spec, _enum_member(resource.Usage, usages[0], "usage"), import_name(spec)
        )
        return imported.identifier()
    last: Exception | None = None
    for usage in usages:
        try:
            return _resource_from_params({"r_name": spec, "r_usage": usage}, "r")
        except OpError as exc:
            last = exc
    raise OpError(
        f"No {'/'.join(u.lower() for u in usages)} resource matching {spec!r}. {last}",
        kind="unknown_resource",
    )


def _rid_out(rid: Any) -> Any:
    if rid is None:
        return None
    try:
        return rid.url()
    except Exception:  # noqa: BLE001
        return str(rid)


# ---------------------------------------------------------------------------
# substance parameters (generators, filters, procedural fills) - JSON round trip
# ---------------------------------------------------------------------------


def _value_out(v: Any) -> Any:
    if isinstance(v, (bool, int, float, str)) or v is None:
        return v
    if isinstance(v, tuple) and len(v) == 2 and type(v[0]).__name__ == "Color":
        return {"color": color_out(v[0]), "alpha": v[1]}
    if type(v).__name__ == "Color":
        return {"color": color_out(v)}
    if isinstance(v, (list, tuple)):
        return [_value_out(x) for x in v]
    return marshal.value(v)


def _value_in(v: Any, current: Any) -> Any:
    if isinstance(v, dict) and "color" in v:
        c = make_color(v["color"])
        return (c, float(v.get("alpha", 1.0))) if "alpha" in v else c
    if isinstance(v, list):
        return tuple(_value_in(x, None) for x in v)
    if isinstance(current, bool) or isinstance(v, bool):
        return v
    if isinstance(current, int) and isinstance(v, (int, float)):
        return int(round(v))
    if isinstance(current, float) and isinstance(v, (int, float)):
        return float(v)
    return v


def substance_values(source: Any) -> dict[str, Any]:
    out = {}
    for key, prop in (_try(source.get_properties) or {}).items():
        out[key] = _value_out(_try(prop.value))
    return out


def set_substance(
    source: Any,
    values: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    anchors: dict[str, Any] | None = None,
) -> list[str]:
    """Set parameters (by key, short name or label) and image inputs of a SourceSubstance.
    Returns warnings."""
    warnings: list[str] = []
    if values:
        if not isinstance(values, dict):
            raise OpError("'parameters' must be an object.", kind="bad_params")
        props = source.get_properties()
        by_any: dict[str, str] = {}
        for key, prop in props.items():
            for alias in (key, _try(prop.short_name), _try(prop.label)):
                if alias:
                    by_any.setdefault(_norm(alias), key)
        resolved: dict[str, Any] = {}
        unknown = []
        for k, v in values.items():
            key = k if k in props else by_any.get(_norm(k))
            if key is None:
                unknown.append(k)
                continue
            prop = props[key]
            if _try(prop.widget_type) == "Combobox" and isinstance(v, str):
                enum_values = _try(prop.enum_values) or {}
                match = [lab for lab in enum_values if _norm(lab) == _norm(v)]
                if not match:
                    raise OpError(
                        f"{k!r}: {v!r} is not one of {sorted(enum_values)}", kind="bad_params"
                    )
                v = enum_values[match[0]]
            resolved[key] = _value_in(v, _try(prop.value))
        if unknown:
            raise OpError(
                f"Unknown parameter(s) {unknown}. Valid: "
                + ", ".join(f"{k} ({_try(p.label)})" for k, p in props.items()),
                kind="bad_params",
            )
        source.set_parameters(resolved)
    for ident, spec in (inputs or {}).items():
        if isinstance(spec, dict) and ("anchor" in spec or "anchor_uid" in spec):
            target = _anchor(spec, anchors)
        elif spec is None:
            warnings.append(f"input {ident}: null ignored (reset is done in Painter's UI)")
            continue
        else:
            target = resource_id(spec, ("TEXTURE", "PROCEDURAL"))
        source.set_source(ident, target)
    return warnings


def _anchor(spec: dict[str, Any], anchors: dict[str, Any] | None) -> Any:
    if "anchor_uid" in spec:
        node = _node(spec["anchor_uid"])
        if not isinstance(node, layerstack.AnchorPointEffectNode):
            raise OpError(
                f"Node {spec['anchor_uid']} is not an anchor point.", kind="bad_node_type"
            )
        return node
    name = spec["anchor"]
    if anchors and name in anchors:
        return anchors[name]
    found = [
        a
        for a in _all_nodes()
        if isinstance(a, layerstack.AnchorPointEffectNode) and _try(a.get_name) == name
    ]
    if not found:
        raise OpError(f"No anchor point named {name!r}.", kind="unknown_anchor")
    return found[0]


# ---------------------------------------------------------------------------
# walking the stacks
# ---------------------------------------------------------------------------


def _stacks(texture_set: Any = None) -> list[Any]:
    _require_project()
    if texture_set in (None, "*", "all"):
        sets = textureset.all_texture_sets()
    elif isinstance(texture_set, list):
        sets = [_texture_set(n) for n in texture_set]
    else:
        sets = [_texture_set(texture_set)]
    return [st for ts in sets for st in ts.all_stacks()]


def _children(node: Any) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(node, layerstack.GroupLayerNode):
        out += [("layer", c) for c in (_try(node.sub_layers) or [])]
    if isinstance(node, layerstack.LayerNode):
        out += [("content", e) for e in (_try(node.content_effects) or [])]
        if _try(node.has_mask):
            out += [("mask", e) for e in (_try(node.mask_effects) or [])]
    return out


def _walk(stack: Any):
    """(node, path names, where) for every node, depth first, top of the stack first."""

    def rec(node, path, where):
        yield node, path, where
        for w, child in _children(node):
            yield from rec(child, path + [str(_try(child.get_name))], w)

    for root in layerstack.get_root_layer_nodes(stack):
        yield from rec(root, [str(_try(root.get_name))], "layer")


def _all_nodes(texture_set: Any = None) -> list[Any]:
    return [n for st in _stacks(texture_set) for n, _, _ in _walk(st)]


tsn = _tsname  # a texture set's name: a property on Painter 11+, a method before


def _ts_name(node: Any) -> str:
    ts = _try(node.get_texture_set)
    return tsn(ts) if ts is not None else ""


def _path(node: Any) -> list[str]:
    out = [str(_try(node.get_name))]
    parent = _try(node.get_parent)
    while parent is not None:
        out.insert(0, str(_try(parent.get_name)))
        parent = _try(parent.get_parent)
    return out


def _uids(params: dict[str, Any]) -> list[int]:
    uids = params.get("uids")
    if uids is None:
        uids = [require(params, "uid")]
    if not isinstance(uids, list) or not uids:
        raise OpError("'uids' must be a non-empty list of node ids.", kind="bad_params")
    return [int(u) for u in uids]


# ---------------------------------------------------------------------------
# layers.edit
# ---------------------------------------------------------------------------


def _per_channel(node: Any, value: Any, setter: str, convert) -> list[str]:
    """Apply opacity / blending: a plain value goes to the mask (in mask stacks) or to every
    channel the stack has; {"Roughness": 0.5, ...} goes to those channels."""
    stack = node.get_stack()
    done = []
    if _try(node.is_in_mask_stack):
        if isinstance(value, dict):
            raise OpError(
                "Effects in a mask stack have one opacity / blending mode, not per channel.",
                kind="bad_params",
            )
        getattr(node, setter)(convert(value))
        return ["mask"]
    targets: dict[Any, Any]
    if isinstance(value, dict):
        targets = {channel_type(k, stack): v for k, v in value.items()}
    else:
        targets = {ct: value for ct in stack.all_channels()}
    for ct, v in targets.items():
        try:
            getattr(node, setter)(convert(v), ct)
            done.append(_cname(ct))
        except Exception as exc:  # noqa: BLE001 - e.g. a channel the node does not blend
            done.append(f"{_cname(ct)}: {exc}")
    return done


def _mesh_names(node: Any) -> list[str]:
    ts = node.get_texture_set()
    return list(_try(ts.all_mesh_names) or [])


def _match_meshes(node: Any, wanted: list[str]) -> list[str]:
    have = _mesh_names(node)
    out, missing = [], []
    for w in wanted:
        exact = [m for m in have if m == w] or [m for m in have if _norm(m) == _norm(w)]
        if not exact:
            pattern = (
                re.compile(w[1:-1], re.I)
                if len(w) > 2 and w.startswith("/") and w.endswith("/")
                else None
            )
            exact = [m for m in have if (pattern.search(m) if pattern else _norm(w) in _norm(m))]
        if exact:
            out += [m for m in exact if m not in out]
        else:
            missing.append(w)
    if missing:
        raise OpError(
            f"No mesh part matching {missing} in this texture set. Parts: {have}",
            kind="unknown_mesh",
        )
    return out


def set_geometry_mask(node: Any, spec: Any) -> dict[str, Any]:
    """{"meshes": [...]} / {"exclude_meshes": [...]} / {"uv_tiles": [[u, v], ...]} /
    {"exclude_uv_tiles": [...]} / null (everything)."""
    if spec in (None, False, "off", "none", "all"):
        params = layerstack.GeometryMaskMeshParams(inclusion_list=False, meshes=[])
    elif isinstance(spec, dict):
        keys = set(spec) - {"meshes", "exclude_meshes", "uv_tiles", "exclude_uv_tiles"}
        if keys or len(spec) != 1:
            raise OpError(
                "geometry_mask takes exactly one of meshes, exclude_meshes, uv_tiles, "
                "exclude_uv_tiles (or null for no geometry mask).",
                kind="bad_params",
            )
        key, values = next(iter(spec.items()))
        if not isinstance(values, list):
            raise OpError(f"geometry_mask.{key} must be a list.", kind="bad_params")
        include = not key.startswith("exclude")
        if key.endswith("meshes"):
            params = layerstack.GeometryMaskMeshParams(
                inclusion_list=include, meshes=_match_meshes(node, values)
            )
        else:
            ts = node.get_texture_set()
            if not _try(ts.has_uv_tiles):
                raise OpError("This texture set has no UV tiles.", kind="no_uv_tiles")
            tiles = []
            for t in values:
                if isinstance(t, int) and t >= 1001:  # UDIM number
                    t = [(t - 1001) % 10, (t - 1001) // 10]
                tiles.append(ts.uv_tile(int(t[0]), int(t[1])))
            params = layerstack.GeometryMaskUVTilesParams(inclusion_list=include, uv_tiles=tiles)
    else:
        raise OpError("geometry_mask must be an object or null.", kind="bad_params")
    node.set_geometry_mask(params)
    return geometry_mask_out(node)


def geometry_mask_out(node: Any) -> Any:
    gm = _try(node.get_geometry_mask)
    if gm is None:
        return None
    include = bool(getattr(gm, "inclusion_list", False))
    if hasattr(gm, "meshes"):
        items = list(gm.meshes or [])
        if not include and not items:
            return None
        return {("meshes" if include else "exclude_meshes"): items}
    tiles = [[int(_try(lambda t=t: t.u)), int(_try(lambda t=t: t.v))] for t in (gm.uv_tiles or [])]
    return {("uv_tiles" if include else "exclude_uv_tiles"): tiles}


@op("layers.edit")
def layers_edit(params: dict[str, Any]) -> dict[str, Any]:
    """Edit one or more nodes (``uid`` or ``uids``) in one undo step. Any of: name, visible,
    opacity, blending_mode (a value, or {channel: value}), mask ("black" | "white" | "remove" |
    "enable" | "disable" | "invert"), geometry_mask, active_channels, collapsed, select,
    move ({"above"|"below": uid} / {"inside": group uid} / {"top": texture set}), copy
    (same forms: re-creates the node there and keeps the original)."""
    uids = _uids(params)
    out = []
    with scope.modification(params.get("undo_name") or "Claude: edit layers"):
        for uid in uids:
            node = _node(uid)
            changed: dict[str, Any] = {}
            if "name" in params:
                node.set_name(str(params["name"]))
                changed["name"] = params["name"]
            if "visible" in params:
                node.set_visible(bool(params["visible"]))
                changed["visible"] = bool(params["visible"])
            if "opacity" in params:
                changed["opacity"] = _per_channel(node, params["opacity"], "set_opacity", float)
            if "blending_mode" in params:
                changed["blending_mode"] = _per_channel(
                    node, params["blending_mode"], "set_blending_mode", blending
                )
            if "mask" in params:
                changed["mask"] = _edit_mask(node, params["mask"])
            if "geometry_mask" in params:
                changed["geometry_mask"] = set_geometry_mask(node, params["geometry_mask"])
            if "active_channels" in params:
                changed["active_channels"] = _set_active(node, params["active_channels"])
            if "collapsed" in params:
                if not isinstance(node, layerstack.GroupLayerNode):
                    raise OpError("'collapsed' applies to groups only.", kind="bad_node_type")
                node.set_collapsed(bool(params["collapsed"]))
                changed["collapsed"] = bool(params["collapsed"])
            out.append({"uid": uid, "changed": changed})
    # selection, copies and moves run after the scope: selection cannot change inside one
    if params.get("move") or params.get("copy"):
        if params.get("move") and params.get("copy"):
            raise OpError("Use either move or copy.", kind="bad_params")
        relocated = relocate(
            uids, params.get("move") or params.get("copy"), keep=bool(params.get("copy"))
        )
        for item, r in zip(out, relocated, strict=False):
            item.update(r)
    if "blending_mode" in params or params.get("move") or params.get("copy"):
        notes = [w for i in out
                 for w in isolation_warnings(_node(i.get("new_uid") or i["uid"]))]
        if notes:
            for i in out:
                i.setdefault("warnings", [])
            out[0]["warnings"] += notes
    if params.get("select"):
        nodes = [_node(i.get("new_uid", i["uid"])) for i in out]
        layerstack.set_selected_nodes(nodes)
        sel = params["select"]
        if isinstance(sel, str):
            for n in nodes:
                if isinstance(n, layerstack.LayerNode):
                    layerstack.set_selection_type(n, _ls_enum("SelectionType", sel))
        for i in out:
            i["changed"]["selected"] = True
    return {"edited": out}


#: modes that blend a layer with what lies under it (Normal, Replace, Disable and
#: PassThrough do not need anything below)
_SELF_CONTAINED = {"normal", "replace", "disable", "passthrough"}


def isolation_warnings(node: Any) -> list[str]:
    """A group with Normal blending blends its layers on their own first (in isolation), then
    lays the result over what is under the group. So a Multiply / Overlay / ... layer inside
    it only blends with the layers below it in the same group: as the group's lowest layer it
    multiplies against nothing. Say so, per channel, and how to fix it (PassThrough)."""
    group = _try(node.get_parent)
    if not isinstance(node, layerstack.LayerNode):
        return []
    if not isinstance(group, layerstack.GroupLayerNode):
        return []
    if _try(node.is_in_mask_stack):
        return []
    stack = node.get_stack()
    hits: dict[str, list[str]] = {}
    for ct in _try(stack.all_channels) or []:
        mode = _cname(_try(lambda ct=ct: node.get_blending_mode(ct)))
        if not mode or _norm(mode) in _SELF_CONTAINED:
            continue
        gmode = _cname(_try(lambda ct=ct: group.get_blending_mode(ct)))
        if _norm(gmode or "") == "normal":
            hits.setdefault(mode, []).append(_cname(ct))
    if not hits:
        return []
    subs = list(_try(group.sub_layers) or [])
    me = next((i for i, n in enumerate(subs) if n.uid() == node.uid()), len(subs) - 1)
    below = len(subs) - 1 - me
    under = "nothing" if below == 0 else f"only the {below} layer(s) below it in the group"
    modes = "; ".join(f"{m} in {', '.join(chs)}" for m, chs in hits.items())
    return [
        f"{_try(node.get_name)!r} blends {modes} inside group {_try(group.get_name)!r}, whose "
        f"blending there is Normal: a Normal group blends its layers on their own, so this "
        f"layer blends with {under}, not with the layers under the group. Set the group to "
        f"PassThrough (painter_set_layer uid={group.uid()} blending_mode='PassThrough') to blend "
        "with the whole stack."
    ]


def _edit_mask(node: Any, action: Any) -> Any:
    if not isinstance(node, layerstack.LayerNode):
        raise OpError("Masks belong to layers, not effects.", kind="bad_node_type")
    a = _norm(action)
    has = bool(_try(node.has_mask))
    if a in ("black", "white"):
        bg = _ls_enum("MaskBackground", a)
        if has:
            node.set_mask_background(bg)
        else:
            node.add_mask(bg)
    elif a == "remove":
        if has:
            for eff in _try(node.mask_effects) or []:
                stackwatch.expect(eff)  # removing a mask removes its effects: on purpose
            node.remove_mask()
    elif a in ("enable", "disable"):
        if not has:
            raise OpError("The layer has no mask.", kind="no_mask")
        node.enable_mask(a == "enable")
    elif a == "invert":
        if not has:
            raise OpError("The layer has no mask.", kind="no_mask")
        cur = _cname(node.get_mask_background()).lower()
        node.set_mask_background(_ls_enum("MaskBackground", "white" if cur == "black" else "black"))
    else:
        raise OpError("mask: black, white, remove, enable, disable or invert.", kind="bad_params")
    return mask_out(node)


def mask_out(node: Any) -> Any:
    if not _try(node.has_mask):
        return None
    return {
        "background": _cname(_try(node.get_mask_background)),
        "enabled": _try(node.is_mask_enabled),
    }


def _set_active(node: Any, channels: Any) -> list[str]:
    if not hasattr(node, "active_channels"):
        raise OpError(f"{_cname(node.get_type())} has no active channels.", kind="bad_node_type")
    stack = node.get_stack()
    if channels in ("all", "*"):
        wanted = set(stack.all_channels())
    else:
        if not isinstance(channels, list):
            raise OpError("active_channels: a list of channel names, or 'all'.", kind="bad_params")
        wanted = {channel_type(c, stack) for c in channels}
    node.active_channels = wanted
    return sorted(_cname(c) for c in node.active_channels)


# ---------------------------------------------------------------------------
# fill.set
# ---------------------------------------------------------------------------


def _is_color_channel(stack: Any, ct: Any) -> bool:
    ch = _try(lambda: stack.get_channel(ct))
    if ch is not None:
        v = _try(ch.is_color)
        if v is not None:
            return bool(v)
    return _cname(ct) in (
        "BaseColor",
        "Emissive",
        "EmissionColor",
        "SpecularColor",
        "Diffuse",
        "SpecularEdgeColor",
        "ScatteringColor",
        "SheenColor",
        "CoatColor",
    )


def _source_value(node: Any, ct: Any, spec: Any, stack: Any, anchors: dict[str, Any] | None) -> Any:
    """Build what set_source takes for a channel (ct None: the mono value of a mask fill)."""
    if isinstance(spec, dict):
        if "anchor" in spec or "anchor_uid" in spec:
            return _anchor(spec, anchors)
        if "resource" in spec or "url" in spec or "file" in spec:
            return resource_id(spec.get("file") or spec, ("TEXTURE", "PROCEDURAL"))
        if "color" in spec:
            spec = spec["color"]
        else:
            raise OpError(
                f"Channel source {spec!r}: use a number, a colour, {{'resource': ...}}, "
                "{'file': path} or {'anchor': name}.",
                kind="bad_params",
            )
    srgb = ct is not None and _is_color_channel(stack, ct) and not isinstance(spec, (int, float))
    return make_color(spec, srgb=srgb)


#: measured metal reflectance (linear RGB F0, Real-Time Rendering 4th ed. / Hoffman 2015);
#: base colour of a metal = its F0. Roughness is a starting point, override it in channels.
PBR_METALS = {
    "iron": (0.560, 0.570, 0.580),
    "steel": (0.560, 0.570, 0.580),
    "silver": (0.972, 0.960, 0.915),
    "aluminium": (0.913, 0.922, 0.924),
    "aluminum": (0.913, 0.922, 0.924),
    "gold": (1.000, 0.766, 0.336),
    "copper": (0.955, 0.638, 0.538),
    "chromium": (0.550, 0.556, 0.554),
    "chrome": (0.550, 0.556, 0.554),
    "nickel": (0.660, 0.609, 0.526),
    "titanium": (0.542, 0.497, 0.449),
    "cobalt": (0.662, 0.655, 0.634),
    "platinum": (0.672, 0.637, 0.585),
    "zinc": (0.664, 0.824, 0.850),
    "brass": (0.910, 0.778, 0.423),
}


def _linear_to_srgb_hex(rgb: tuple[float, float, float]) -> str:
    def enc(c: float) -> float:
        return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055

    return "#" + "".join(f"{round(max(0.0, min(1.0, enc(c))) * 255):02x}" for c in rgb)


def pbr_channels(name: str) -> dict[str, Any]:
    """A physically based metal: measured base colour, metallic 1, a roughness to start from."""
    key = _norm(name.split(":", 1)[1])
    if key not in PBR_METALS:
        raise OpError(
            f"No PBR preset {name!r}. Presets: " + ", ".join("pbr:" + k for k in PBR_METALS),
            kind="bad_params",
        )
    return {"BaseColor": _linear_to_srgb_hex(PBR_METALS[key]), "Metallic": 1.0, "Roughness": 0.3}


def _material_candidates(name: str) -> list[Any]:
    """Shelf substances usable as a fill material, best name match first."""
    want = _norm(name)
    seen, ranked = set(), []
    for usage in ("basematerial", "material", "procedural"):
        for res in _try(lambda usage=usage: resource.search(f"u:{usage}")) or []:
            rid = res.identifier()
            if rid.url() in seen:
                continue
            names = {_norm(rid.name), _norm(rid.name.split("/")[-1]), _norm(_try(res.gui_name) or "")}
            if want in names:
                rank = 0
            elif any(want in n for n in names if n):
                rank = 1
            else:
                continue
            kind = _cname(_try(res.type)) or ""
            if kind and kind.upper() not in ("SUBSTANCE", "SUBSTANCE_PACKAGE"):
                continue
            seen.add(rid.url())
            ranked.append((rank, usage != "basematerial", rid))
    return [rid for *_k, rid in sorted(ranked, key=lambda t: (t[0], t[1]))]


def set_material(node: Any, m: Any) -> None:
    """A substance material as the fill's material. Painter accepts only substance materials,
    so name matches are tried in order until one is accepted."""
    if isinstance(m, dict) or (isinstance(m, str) and "://" in m):
        node.set_material_source(resource_id(m, ("BASE_MATERIAL",)))
        return
    tried = []
    for rid in _material_candidates(str(m))[:6]:
        try:
            node.set_material_source(rid)
            return
        except ValueError as exc:
            tried.append(f"{rid.name}: {exc}")
    hint = ""
    smart = [r for r in (_try(lambda: resource.search("u:smartmaterial")) or [])
             if _norm(str(m)) in _norm(r.identifier().name)]
    if smart:
        hint += (f" {smart[0].identifier().name!r} is a smart material: apply it with "
                 "painter_insert_smart_material instead.")
    words = [w for w in re.split(r"\W+", str(m).lower()) if len(w) > 2]
    near = sorted({r.identifier().name.split("/")[-1]
                   for r in (_try(lambda: resource.search("u:basematerial")) or [])
                   if any(w in r.identifier().name.lower() for w in words)})[:12]
    if near:
        hint += f" Substance materials with a similar name: {', '.join(near)}."
    raise OpError(
        f"No substance material matching {m!r} that Painter accepts as a fill material"
        + (f" (refused: {'; '.join(tried)})" if tried else "")
        + "." + hint + " painter_search_resources(usage='base_material') lists them all; or use "
        "'pbr:<metal>'.",
        kind="unknown_resource",
    )


def apply_fill(
    node: Any, spec: dict[str, Any], anchors: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Apply a fill description to a FillLayerNode / FillEffectNode. Order matters: active
    channels first (setting them after the sources resets the sources), then material,
    channel sources, parameters, projection, symmetry."""
    if not isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode)):
        raise OpError(
            f"Node {node.uid()} is a {_cname(node.get_type())}, not a fill.", kind="bad_node_type"
        )
    stack = node.get_stack()
    warnings: list[str] = []
    channels = spec.get("channels") or {}
    if isinstance(spec.get("material"), str) and spec["material"].lower().startswith("pbr:"):
        spec = dict(spec)
        given = channels if isinstance(channels, dict) else {}
        channels = {**pbr_channels(spec.pop("material")), **given}
    if not isinstance(channels, dict):
        raise OpError("'channels' must be an object {channel: value}.", kind="bad_params")
    mono = _try(lambda: node.source_mode) is None and _try(node.is_in_mask_stack)

    active = spec.get("active_channels", "given" if channels and not mono else None)
    if active is not None and not mono:
        if active == "given":
            wanted = {channel_type(c, stack) for c in channels}
            if spec.get("material"):
                wanted |= set(node.active_channels or [])
            node.active_channels = wanted
        elif active != "keep":
            _set_active(node, active)

    if spec.get("material") is not None:
        m = spec["material"]
        if isinstance(m, dict) and ("anchor" in m or "anchor_uid" in m):
            node.set_material_source(_anchor(m, anchors))
        else:
            set_material(node, m)
    for name, value in channels.items():
        ct = channel_type(name, stack)
        node.set_source(ct, _source_value(node, ct, value, stack, anchors))
        if isinstance(value, dict) and value.get("color_space"):
            src = node.get_source(ct)
            if hasattr(src, "set_color_space"):
                warnings += set_color_space(src, value["color_space"])
        if isinstance(value, dict) and (value.get("parameters") or value.get("inputs")):
            src = node.get_source(ct)
            if hasattr(src, "set_parameters"):
                warnings += set_substance(
                    src, value.get("parameters") or {}, value.get("inputs"), anchors
                )
    if "value" in spec:
        v = spec["value"]
        node.set_source(None, _source_value(node, None, v, stack, anchors))
        if isinstance(v, dict) and (v.get("parameters") or v.get("inputs")):
            src = node.get_source(None)
            if hasattr(src, "set_parameters"):
                warnings += set_substance(src, v.get("parameters") or {}, v.get("inputs"), anchors)
    if spec.get("parameters") or spec.get("inputs"):
        src = _try(node.get_material_source)
        if src is None or not hasattr(src, "set_parameters"):
            raise OpError(
                "'parameters' needs a substance material (set 'material'); for a procedural "
                "in one channel give {'resource': ..., 'parameters': {...}} in channels.",
                kind="no_source",
            )
        warnings += set_substance(src, spec.get("parameters") or {}, spec.get("inputs"), anchors)
    if spec.get("preset"):
        src = _try(node.get_material_source)
        if src is None or not hasattr(src, "apply_preset"):
            raise OpError("'preset' needs a substance material.", kind="no_source")
        src.apply_preset(spec["preset"])
    if spec.get("projection") is not None:
        set_projection(node, spec["projection"])
    if spec.get("symmetry") is not None:
        set_symmetry(node, spec["symmetry"])
    out = fill_out(node)
    if warnings:
        out["warnings"] = warnings
    return out


_PROJ_FRIENDLY = {
    "scale": ("uv_transformation", "scale"),
    "rotation": ("uv_transformation", "rotation"),
    "offset": ("uv_transformation", "offset"),
    "scale_mode": ("uv_transformation", "scale_mode"),
    "filtering": ("filtering_mode",),
    "wrap": ("uv_wrapping_mode",),
    "crop": ("shape_crop_mode",),
    "position_3d": ("projection_3d", "offset"),
    "rotation_3d": ("projection_3d", "rotation"),
    "scale_3d": ("projection_3d", "scale"),
}
_PROJ_ENUMS = {
    "filtering_mode": "FilteringMode",
    "uv_wrapping_mode": "UVWrapMode",
    "shape_crop_mode": "ShapeCropMode",
    "scale_mode": "ScaleMode",
}


def _fields(obj: Any) -> list[str]:
    """Field names of Painter's parameter dataclasses (empty for anything else)."""
    f = getattr(obj, "__dataclass_fields__", None)
    return list(f) if f and not isinstance(obj, type) else []


def _plain(v: Any) -> Any:
    """JSON-safe value of a parameter field: enums by name, dataclasses as dicts."""
    if _fields(v):
        return {f: _plain(getattr(v, f, None)) for f in _fields(v)}
    if (
        v is not None
        and not isinstance(v, (bool, int, float, str, list, tuple, dict))
        and hasattr(v, "name")
    ):
        return _cname(v)
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return marshal.value(v)


def set_projection(node: Any, spec: Any) -> dict[str, Any]:
    """{"mode": "Triplanar", "scale": 2, "rotation": 45, "hardness": 0.6, ...} or a mode name.
    Friendly keys: scale, rotation, offset, scale_mode, filtering, wrap, crop, position_3d,
    rotation_3d, scale_3d; any field of Painter's projection parameter class also works."""
    if isinstance(spec, str):
        spec = {"mode": spec}
    if not isinstance(spec, dict):
        raise OpError("projection must be a mode name or an object.", kind="bad_params")
    spec = dict(spec)
    mode_name = spec.pop("mode", None)
    current_mode = _cname(_try(node.get_projection_mode))
    if mode_name is None:
        mode_name = current_mode
    mode = _ls_enum("ProjectionMode", mode_name)
    mode_name = _cname(mode)
    if mode_name == "Fill":
        if spec:
            raise OpError("Fill (UV tile) projection has no parameters.", kind="bad_params")
        node.set_projection_mode(mode)
        return projection_out(node)
    cls = getattr(layerstack, PROJECTION_CLASSES[mode_name])
    params = _try(node.get_projection_parameters) if mode_name == current_mode else None
    if params is None or type(params) is not cls:
        params = cls()
    for key, value in spec.items():
        path = _PROJ_FRIENDLY.get(key, (key,))
        target = params
        for part in path[:-1]:
            sub = getattr(target, part, None)
            if sub is None:
                raise OpError(f"{mode_name} projection has no {part}.", kind="bad_params")
            target = sub
        field = path[-1]
        if field not in _fields(target) and not hasattr(target, field):
            raise OpError(
                f"{mode_name} projection has no {key!r}. Fields: {_fields(params)} "
                f"(friendly: {sorted(_PROJ_FRIENDLY)})",
                kind="bad_params",
            )
        if field in _PROJ_ENUMS and isinstance(value, str):
            value = _ls_enum(_PROJ_ENUMS[field], value)
        elif field in ("depth_culling", "backface_culling") and isinstance(value, (dict, bool)):
            value = layerstack.ProjectionCullingParams(
                **({"enabled": value} if isinstance(value, bool) else value)
            )
        elif field == "scale" and isinstance(value, (int, float)):
            value = [float(value)] * (3 if path[0] == "projection_3d" else 2)
        elif isinstance(value, list):
            value = [float(v) for v in value]
        setattr(target, field, value)
    node.set_projection_parameters(params)
    return projection_out(node)


def projection_out(node: Any) -> Any:
    mode = _try(node.get_projection_mode)
    if mode is None:
        return None
    out: dict[str, Any] = {"mode": _cname(mode)}
    p = _try(node.get_projection_parameters)
    if p is not None:
        for f in _fields(p):
            out[f] = _plain(getattr(p, f, None))
    return out


def set_symmetry(node: Any, spec: Any) -> Any:
    """false to disable, or {"mode": "Mirror"|"Radial", "axis": "X", "flip_u": .., "flip_v": ..,
    "axis_position": [x, y, z], "count": n, "angle_span": deg}. 3D projections only."""
    if spec is False or spec is None:
        node.set_symmetry_enabled(False)
        return symmetry_out(node)
    if spec is True:
        spec = {}
    if not isinstance(spec, dict):
        raise OpError("symmetry must be false or an object.", kind="bad_params")
    if not layerstack.is_3d_projection_mode(node.get_projection_mode()):
        raise OpError(
            "Fill symmetry needs a 3D projection (Triplanar, Planar, Spherical, Cylindrical, "
            "Warp). Set projection first.",
            kind="bad_params",
        )
    spec = dict(spec)
    mode = _norm(spec.pop("mode", "mirror"))
    cls = layerstack.RadialSymmetryParams if mode == "radial" else layerstack.MirrorSymmetryParams
    cur = _try(node.get_symmetry_parameters)
    params = cur if type(cur) is cls else cls()
    for k, v in spec.items():
        if k not in _fields(params) and not hasattr(params, k):
            raise OpError(f"symmetry has no {k!r}. Fields: {_fields(params)}", kind="bad_params")
        if k == "axis":
            v = _ls_enum("SymmetryAxis", v)
        setattr(params, k, v)
    node.set_symmetry_parameters(params)
    node.set_symmetry_enabled(True)
    return symmetry_out(node)


def symmetry_out(node: Any) -> Any:
    enabled = _try(node.is_symmetry_enabled)
    if not enabled:
        return None if enabled is None else False
    p = _try(node.get_symmetry_parameters)
    out = {"mode": "Radial" if type(p).__name__.startswith("Radial") else "Mirror"}
    for f in _fields(p) if p is not None else []:
        out[f] = _plain(getattr(p, f, None))
    return out


def _scalar(c: Any) -> Any:
    raw = _try(lambda: c.value_raw) or _try(lambda: c.value)
    return round(float(raw[0]), 4) if raw else None


def _source_out(src: Any, scalar: bool = False) -> Any:
    """A channel source as JSON. Uniform values of greyscale channels (roughness, metallic,
    height, mask values) are numbers; colours are '#rrggbb' sRGB."""
    if src is None:
        return None
    kind = type(src).__name__
    if kind == "SourceUniformColor":
        if scalar:
            return {"value": _scalar(_try(src.get_color))}
        return {"color": color_out(_try(src.get_color))}
    out: dict[str, Any] = {"type": kind.replace("Source", "").lower()}
    rid = _try(lambda: src.resource_id)
    if rid is not None:
        out["resource"] = _rid_out(rid)
    if kind == "SourceSubstance":
        out["parameters"] = substance_values(src)
    if kind == "SourceBitmap":
        out["color_space"] = marshal.value(_try(src.get_color_space))
    if kind == "SourceReference":
        anchor = _try(lambda: src.anchor)
        if anchor is not None and _try(anchor.uid) is not None:
            out = {"anchor": _try(anchor.get_name), "anchor_uid": _try(anchor.uid)}
        else:
            out = {"anchor": None, "broken": True}
    return out


def fill_out(node: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"uid": node.uid(), "name": _try(node.get_name)}
    mode = _try(lambda: node.source_mode)
    out["source_mode"] = _cname(mode) if mode is not None else "mono"
    if mode is None:
        out["value"] = _source_out(_try(lambda: node.get_source(None)), scalar=True)
    else:
        active = sorted(_try(lambda: node.active_channels) or [], key=_cname)
        out["active_channels"] = [_cname(c) for c in active]
        if _cname(mode) == "Material":
            out["material"] = _source_out(_try(node.get_material_source))
        else:
            stack = node.get_stack()
            out["channels"] = {
                _cname(c): _source_out(
                    _try(lambda c=c: node.get_source(c)), scalar=not _is_color_channel(stack, c)
                )
                for c in active
            }
    out["projection"] = projection_out(node)
    sym = symmetry_out(node)
    if sym:
        out["symmetry"] = sym
    return out


@op("fill.set")
def fill_set(params: dict[str, Any]) -> dict[str, Any]:
    """Set up a fill layer or fill effect (``uid``) in one call; see apply_fill / set_projection."""
    node = _node(require(params, "uid"))
    given = {
        "channels": params.get("channels"),
        "value": params.get("value"),
        "material": params.get("material"),
        "parameters": params.get("parameters"),
        "inputs": params.get("inputs"),
        "preset": params.get("preset"),
        "active_channels": params.get("active_channels"),
        "projection": params.get("projection"),
        "symmetry": params.get("symmetry"),
    }
    spec = {k: v for k, v in given.items() if v is not None}
    if "symmetry" in params and params["symmetry"] is False:
        spec["symmetry"] = False
    with scope.modification("Claude: fill"):
        return apply_fill(node, spec)


# ---------------------------------------------------------------------------
# effects.insert / layers.instance
# ---------------------------------------------------------------------------

EFFECT_KINDS = (
    "generator",
    "filter",
    "levels",
    "compare_mask",
    "color_selection",
    "anchor",
    "fill",
    "paint",
    "smart_mask",
)


def _effect_position(params: dict[str, Any]) -> tuple[Any, Any, bool]:
    """(InsertPosition, owning layer, in mask). One of: uid (a layer) + stack ("mask" |
    "content"), above (an effect uid), below (an effect uid)."""
    if params.get("above") is not None or params.get("below") is not None:
        ref = _node(params.get("above") if params.get("above") is not None else params.get("below"))
        if isinstance(ref, layerstack.LayerNode):
            raise OpError(
                "'above' / 'below' take an effect uid; to add to a layer use uid + stack.",
                kind="bad_params",
            )
        pos = (
            layerstack.InsertPosition.above_node(ref)
            if params.get("above") is not None
            else layerstack.InsertPosition.below_node(ref)
        )
        return pos, ref.get_parent(), bool(_try(ref.is_in_mask_stack))
    layer = _node(require(params, "uid"))
    if (
        not isinstance(layer, layerstack.LayerNode)
        or isinstance(layer, layerstack.GroupLayerNode)
        and _norm(params.get("stack", "mask")) == "content"
    ):
        raise OpError(
            "Effects go into a layer's mask stack, or the content stack of a fill/paint layer.",
            kind="bad_node_type",
        )
    where = _norm(params.get("stack", "mask"))
    if where == "mask":
        if not _try(layer.has_mask):
            layer.add_mask(_ls_enum("MaskBackground", params.get("mask_background", "black")))
        return layerstack.InsertPosition.inside_node(layer, layerstack.NodeStack.Mask), layer, True
    if where == "content":
        return (
            layerstack.InsertPosition.inside_node(layer, layerstack.NodeStack.Content),
            layer,
            False,
        )
    raise OpError("stack: 'mask' or 'content'.", kind="bad_params")


def _levels(node: Any, values: dict[str, Any], channel: Any = None) -> dict[str, Any] | None:
    """Set a levels effect's channel and values; ``curve`` ([[in, out], ...]) is fitted to
    levels settings (curves.fit_levels), and the fit is returned."""
    if channel is not None:
        node.affected_channel = channel
    if not values:
        return None
    fit = None
    if "curve" in values:
        from .curves import fit_levels

        values = dict(values)
        try:
            fit = fit_levels(values.pop("curve"))
        except ValueError as exc:
            raise OpError(str(exc), kind="bad_params") from exc
        values = {**fit["parameters"], **values}  # explicit values win over the fit
    current = node.get_parameters()
    rgb = isinstance(getattr(current, "input_min", None), (tuple, list))
    for key, val in values.items():
        if key == "clamp":
            current.clamp = bool(val)
            continue
        if key not in ("input_min", "input_max", "gamma", "output_min", "output_max"):
            raise OpError(
                f"levels has no {key!r} (input_min, input_max, gamma, output_min, output_max, "
                "clamp, curve).",
                kind="bad_params",
            )
        if rgb:
            val = tuple(float(v) for v in val) if isinstance(val, list) else (float(val),) * 3
        else:
            val = float(val[0]) if isinstance(val, list) else float(val)
        setattr(current, key, val)
    node.set_parameters(current)
    return fit


def _compare(node: Any, values: dict[str, Any], stack: Any) -> None:
    p = node.get_parameters()
    for key, val in (values or {}).items():
        if key == "channel":
            val = channel_type(val, stack)
        elif key in ("left_operand", "right_operand"):
            val = _ls_enum("CompareMaskEffectOperand", val)
        elif key == "operation":
            val = _ls_enum("CompareMaskEffectOperation", val)
        elif key in ("constant", "tolerance", "hardness"):
            val = float(val)
        else:
            raise OpError(
                f"compare_mask has no {key!r} (channel, left_operand, right_operand, operation, "
                "constant, tolerance, hardness).",
                kind="bad_params",
            )
        setattr(p, key, val)
    node.set_parameters(p)


def id_map_resource(texture_set: Any) -> Any:
    usage = getattr(textureset.MeshMapUsage, "ID", None)
    rid = _try(lambda: texture_set.get_mesh_map_resource(usage))
    if rid is None:
        raise OpError(
            f"Texture set {tsn(texture_set)!r} has no baked ID map. Bake one (painter_bake with the "
            "ID baker, colour source 'Mesh ID / Polygroup' or 'Material color'), or pass "
            "id_map (a texture resource).",
            kind="no_id_map",
        )
    return rid


def _color_selection(node: Any, values: dict[str, Any], layer: Any) -> None:
    p = node.get_parameters()
    values = dict(values or {})
    if "colors" not in values and not list(getattr(p, "colors", []) or []):
        raise OpError(
            "color_selection needs 'colors': the ID-map colours to select, e.g. ['#ff0000']. "
            "painter_id_map_colors lists them.",
            kind="bad_params",
        )
    id_map = values.pop("id_map", None)
    p.id_mask = (
        resource_id(id_map, ("TEXTURE",))
        if id_map
        else (getattr(p, "id_mask", None) or id_map_resource(layer.get_texture_set()))
    )
    for key, val in values.items():
        if key == "colors":
            if not isinstance(val, list) or not val:
                raise OpError("colors: a non-empty list of colours.", kind="bad_params")
            val = [make_color(c, srgb=True) for c in val]
        elif key == "background":
            key, val = "background_color", _ls_enum("ColorSelectionBackgroundColor", val)
        elif key in ("tolerance", "hardness", "output_value"):
            val = float(val)
        else:
            raise OpError(
                f"color_selection has no {key!r} (colors, tolerance, hardness, output_value, "
                "background, id_map).",
                kind="bad_params",
            )
        setattr(p, key, val)
    node.set_parameters(p)


def insert_effect(params: dict[str, Any], anchors: dict[str, Any] | None = None) -> list[Any]:
    kind = _norm(require(params, "kind"))
    kinds = {_norm(k): k for k in EFFECT_KINDS}
    kinds.update(
        {
            "colorselect": "color_selection",
            "idmask": "color_selection",
            "compare": "compare_mask",
            "anchorpoint": "anchor",
            "smartmask": "smart_mask",
        }
    )
    if kind not in kinds:
        raise OpError(
            f"Unknown effect kind {params['kind']!r}. Kinds: {', '.join(EFFECT_KINDS)}",
            kind="bad_params",
        )
    kind = kinds[kind]
    pos, layer, in_mask = _effect_position(params)
    if kind in ("compare_mask", "color_selection", "smart_mask") and not in_mask:
        raise OpError(f"{kind} goes in a mask stack (stack='mask').", kind="bad_params")
    stack = layer.get_stack()
    res = params.get("resource")
    if kind == "generator":
        nodes = [
            layerstack.insert_generator_effect(
                pos, resource_id(res, ("GENERATOR",)) if res else None
            )
        ]
    elif kind == "filter":
        nodes = [
            layerstack.insert_filter_effect(pos, resource_id(res, ("FILTER",)) if res else None)
        ]
    elif kind == "levels":
        nodes = [layerstack.insert_levels_effect(pos)]
        ch = params.get("channel")
        _levels(nodes[0], params.get("parameters") or {}, channel_type(ch, stack) if ch else None)
    elif kind == "compare_mask":
        nodes = [layerstack.insert_compare_mask_effect(pos)]
        _compare(nodes[0], params.get("parameters") or {}, stack)
    elif kind == "color_selection":
        nodes = [layerstack.insert_color_selection_effect(pos)]
        _color_selection(nodes[0], params.get("parameters") or {}, layer)
    elif kind == "anchor":
        nodes = [layerstack.insert_anchor_point_effect(pos, str(params.get("name") or "Anchor"))]
    elif kind == "fill":
        nodes = [layerstack.insert_fill(pos)]
        apply_fill(nodes[0], params.get("fill") or {}, anchors)
    elif kind == "paint":
        nodes = [layerstack.insert_paint(pos)]
    else:
        nodes = list(
            layerstack.insert_smart_mask(
                pos, resource_id(require(params, "resource"), ("SMART_MASK",))
            )
        )
    first = nodes[0]
    if kind in ("generator", "filter"):
        src = _try(first.get_source)
        if (params.get("parameters") or params.get("inputs")) and src is None:
            raise OpError(f"The {kind} has no substance: give 'resource'.", kind="no_source")
        if src is not None:
            set_substance(src, params.get("parameters") or {}, params.get("inputs"), anchors)
        if params.get("active_channels") and not in_mask:
            _set_active(first, params["active_channels"])
    elif params.get("parameters") and kind in ("anchor", "paint", "fill", "smart_mask"):
        raise OpError(
            f"{kind} takes no 'parameters'" + (" (use 'fill')" if kind == "fill" else ""),
            kind="bad_params",
        )
    if params.get("name") and kind != "anchor":
        first.set_name(str(params["name"]))
    if "blending_mode" in params:
        _per_channel(first, params["blending_mode"], "set_blending_mode", blending)
    if "opacity" in params:
        _per_channel(first, params["opacity"], "set_opacity", float)
    if "visible" in params:
        first.set_visible(bool(params["visible"]))
    return nodes


@op("effects.insert")
def effects_insert(params: dict[str, Any]) -> dict[str, Any]:
    """Insert one effect (see insert_effect for the parameters), as one undo step."""
    with scope.modification(f"Claude: {params.get('kind', 'effect')}"):
        nodes = insert_effect(params)
    out: dict[str, Any] = {"inserted": [inspect_node(n) for n in nodes]}
    curve = (params.get("parameters") or {}).get("curve")
    if params.get("kind") == "levels" and curve is not None:  # how close the levels settings came to the asked-for curve
        from .curves import fit_levels

        fit = fit_levels(curve)
        out["curve_fit"] = {k: v for k, v in fit.items() if k != "parameters"}
    return out


@op("layers.instance")
def layers_instance(params: dict[str, Any]) -> dict[str, Any]:
    """An instance of layer ``uid`` (it follows every edit of the original), placed at ``at``
    (default: the top of ``texture_set``, else above the original). Instances may live in
    other texture sets: the same look on several sets, edited once."""
    from .ops import _insert_position

    source = _node(require(params, "uid"))
    if not isinstance(source, layerstack.LayerNode):
        raise OpError("Only layers can be instanced.", kind="bad_node_type")
    if params.get("texture_set"):
        pos = layerstack.InsertPosition.from_textureset_stack(
            _texture_set(params["texture_set"]).get_stack()
        )
    elif params.get("at"):
        pos = _insert_position(params["at"])
    else:
        pos = layerstack.InsertPosition.above_node(source)
    with scope.modification("Claude: instance"):
        inst = layerstack.instantiate(pos, source)
        if params.get("name"):
            inst.set_name(str(params["name"]))
    return inspect_node(inst)


# ---------------------------------------------------------------------------
# find / inspect
# ---------------------------------------------------------------------------


def _node_resources(node: Any) -> list[str]:
    out = []
    srcs = []
    for getter in ("get_material_source", "get_source"):
        fn = getattr(node, getter, None)
        if fn is None:
            continue
        if getter == "get_source" and isinstance(
            node, (layerstack.FillLayerNode, layerstack.FillEffectNode)
        ):
            mode = _try(lambda: node.source_mode)
            channels = [None] if mode is None else list(_try(lambda: node.active_channels) or [])
            srcs += [_try(lambda c=c: fn(c)) for c in channels]
        else:
            srcs.append(_try(fn))
    for s in srcs:
        rid = _try(lambda s=s: s.resource_id) if s is not None else None
        if rid is not None:
            out.append(f"{rid.name} ({rid.url()})")
    return out


@op("layers.find")
def layers_find(params: dict[str, Any]) -> dict[str, Any]:
    """Search every texture set (or ``texture_set``). Filters (all optional, combined): name
    (substring, or /regex/), type (FillLayer, GeneratorEffect, ... or fill, generator, ...),
    blending_mode, visible, has_mask, resource (substring of a used resource's name or URL),
    where (layer | content | mask)."""
    name = params.get("name")
    pattern = None
    if isinstance(name, str) and len(name) > 2 and name.startswith("/") and name.endswith("/"):
        pattern = re.compile(name[1:-1], re.I)
    want_type = _norm(params.get("type", "")).replace("layer", "").replace("effect", "")
    blend = _cname(blending(params["blending_mode"])) if params.get("blending_mode") else None
    res = str(params.get("resource", "")).lower()
    where = params.get("where")
    limit = int(params.get("limit", 200))
    hits = []
    for st in _stacks(params.get("texture_set")):
        for node, path, w in _walk(st):
            n = str(_try(node.get_name))
            if name and not (pattern.search(n) if pattern else str(name).lower() in n.lower()):
                continue
            t = _cname(_try(node.get_type))
            if want_type and _norm(t).replace("layer", "").replace("effect", "") != want_type:
                continue
            if where and w != where:
                continue
            if "visible" in params and bool(_try(node.is_visible)) != bool(params["visible"]):
                continue
            if "has_mask" in params and bool(
                _try(getattr(node, "has_mask", lambda: False))
            ) != bool(params["has_mask"]):
                continue
            if blend:
                modes = set()
                if _try(node.is_in_mask_stack):
                    modes.add(_cname(_try(node.get_blending_mode)))
                else:
                    for ct in st.all_channels():
                        modes.add(_cname(_try(lambda ct=ct: node.get_blending_mode(ct))))
                if blend not in modes:
                    continue
            used = _node_resources(node) if (res or params.get("with_resources")) else None
            if res and not any(res in u.lower() for u in used or []):
                continue
            hit = {
                "uid": node.uid(),
                "name": n,
                "type": t,
                "where": w,
                "path": " > ".join(path),
                "texture_set": _ts_name(node),
                "visible": _try(node.is_visible),
            }
            if used:
                hit["resources"] = used
            hits.append(hit)
            if len(hits) >= limit:
                return {"count": len(hits), "truncated": True, "nodes": hits}
    return {"count": len(hits), "nodes": hits}


def _blend_out(node: Any) -> dict[str, Any]:
    if _try(node.is_in_mask_stack):
        return {
            "opacity": _try(node.get_opacity),
            "blending_mode": _cname(_try(node.get_blending_mode)),
        }
    if not _try(node.has_blending):
        return {}
    stack = node.get_stack()
    channels = list(_try(lambda: node.active_channels) or []) or list(
        _try(stack.all_channels) or []
    )
    op_, bl = {}, {}
    for ct in channels:
        o = _try(lambda ct=ct: node.get_opacity(ct))
        b = _try(lambda ct=ct: node.get_blending_mode(ct))
        if o is not None:
            op_[_cname(ct)] = round(float(o), 4)
        if b is not None:
            bl[_cname(ct)] = _cname(b)
    vals = set(op_.values())
    modes = set(bl.values())
    return {
        "opacity": vals.pop() if len(vals) == 1 else op_,
        "blending_mode": modes.pop() if len(modes) == 1 else bl,
    }


def inspect_node(node: Any, deep: bool = False) -> dict[str, Any]:
    t = _cname(_try(node.get_type))
    out: dict[str, Any] = {
        "uid": node.uid(),
        "name": _try(node.get_name),
        "type": t,
        "visible": _try(node.is_visible),
        "texture_set": _ts_name(node),
        "path": " > ".join(_path(node)),
    }
    out.update(_blend_out(node))
    if isinstance(node, layerstack.LayerNode):
        out["mask"] = mask_out(node)
        if out["mask"]:
            out["mask"].update(mask_paint(node) or {})
        gm = geometry_mask_out(node)
        if gm:
            out["geometry_mask"] = gm
        inst = _try(node.instances) or []
        if inst:
            out["instances"] = [i.uid() for i in inst]
    if isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode)):
        out["fill"] = {k: v for k, v in fill_out(node).items() if k not in ("uid", "name")}
    elif isinstance(node, (layerstack.GeneratorEffectNode, layerstack.FilterEffectNode)):
        out.update(
            {k: v for k, v in (_source_out(_try(node.get_source)) or {}).items() if k != "type"}
        )
        if not _try(node.is_in_mask_stack):
            out["active_channels"] = sorted(
                _cname(c) for c in (_try(lambda: node.active_channels) or [])
            )
    elif isinstance(node, layerstack.PaintLayerNode):
        out["active_channels"] = sorted(
            _cname(c) for c in (_try(lambda: node.active_channels) or [])
        )
    elif isinstance(node, layerstack.LevelsEffectNode):
        out["channel"] = _cname(_try(lambda: node.affected_channel))
        out["parameters"] = marshal.value(_try(node.get_parameters))
    elif isinstance(node, layerstack.CompareMaskEffectNode):
        p = _try(node.get_parameters)
        out["parameters"] = (
            {
                f: (
                    _cname(getattr(p, f))
                    if f in ("channel", "left_operand", "right_operand", "operation")
                    else getattr(p, f)
                )
                for f in _fields(p)
            }
            if p is not None
            else None
        )
    elif isinstance(node, layerstack.ColorSelectionEffectNode):
        p = _try(node.get_parameters)
        if p is not None:
            out["parameters"] = {
                "colors": [color_out(c) for c in (p.colors or [])],
                "tolerance": p.tolerance,
                "hardness": p.hardness,
                "output_value": p.output_value,
                "background": _cname(p.background_color),
                "id_map": _rid_out(p.id_mask),
            }
    elif isinstance(node, layerstack.InstanceLayerNode):
        src = _try(node.instance_source)
        out["instance_of"] = src.uid() if src is not None else None
    elif isinstance(node, layerstack.GroupLayerNode):
        out["collapsed"] = _try(node.is_collapsed)
    if deep:
        kids = _children(node)
        for where, key in (
            ("layer", "sub_layers"),
            ("content", "content_effects"),
            ("mask", "mask_effects"),
        ):
            items = [inspect_node(c, deep=True) for w, c in kids if w == where]
            if items:
                out[key] = items
    return out


@op("layers.inspect")
def layers_inspect(params: dict[str, Any]) -> dict[str, Any]:
    """Everything about a node: per-channel opacity / blending, mask, geometry mask, fill
    sources and projection, generator parameters, effect settings. ``deep``: its children too."""
    out = inspect_node(_node(require(params, "uid")), deep=bool(params.get("deep", False)))
    if any_may_hold_paint([out]):
        out["mask_note"] = MASK_PAINT_NOTE
    return out


def any_may_hold_paint(nodes: list[dict[str, Any]]) -> bool:
    """Whether a mask in these node dicts (or their children) has may_hold_paint."""
    for n in nodes:
        if (n.get("mask") or {}).get("may_hold_paint"):
            return True
        kids = [c for k in ("sub_layers", "content_effects", "mask_effects")
                for c in n.get(k) or []]
        if kids and any_may_hold_paint(kids):
            return True
    return False


# ---------------------------------------------------------------------------
# recipes: capture a stack as JSON, re-create it anywhere
# ---------------------------------------------------------------------------

_LAYER_KINDS = {
    "FillLayer": "fill",
    "PaintLayer": "paint",
    "GroupLayer": "group",
    "InstanceLayer": "instance",
}
_EFFECT_KINDS = {
    "GeneratorEffect": "generator",
    "FilterEffect": "filter",
    "LevelsEffect": "levels",
    "CompareMaskEffect": "compare_mask",
    "ColorSelectionEffect": "color_selection",
    "AnchorPointEffect": "anchor",
    "FillEffect": "fill",
    "PaintEffect": "paint",
}


def _default_uv(proj: dict[str, Any]) -> bool:
    """UV projection with Painter's default settings: nothing worth recording."""
    t = proj.get("uv_transformation") or {}
    return (
        proj.get("mode") == "UV"
        and proj.get("filtering_mode") in (None, "BilinearHQ")
        and proj.get("uv_wrapping_mode") in (None, "Repeat")
        and t.get("scale") in (None, [1.0, 1.0])
        and t.get("rotation") in (None, 0.0)
        and t.get("offset") in (None, [0.0, 0.0])
        and t.get("scale_mode") in (None, "Factors")
    )


def _fill_recipe(node: Any, warnings: list[str] | None = None) -> dict[str, Any]:
    f = fill_out(node)
    out: dict[str, Any] = {}
    if f["source_mode"] == "mono":
        out["value"] = _recipe_source(f.get("value"))
    elif f["source_mode"] == "Material":
        m = f.get("material") or {}
        if "anchor" in m:
            out["material"] = {"anchor": m["anchor"]}
        else:
            out["material"] = m.get("resource")
            if m.get("parameters"):
                out["parameters"] = m["parameters"]
        out["active_channels"] = f["active_channels"]
    else:
        out["channels"] = {}
        for k, v in (f.get("channels") or {}).items():
            r = _recipe_source(v)
            if r is None:
                if warnings is not None:
                    warnings.append(
                        f"{f.get('name')!r} {k}: references a deleted anchor point; left out"
                    )
                continue
            out["channels"][k] = r
        out["active_channels"] = f["active_channels"]
    proj = f.get("projection")
    if proj and proj.get("mode") != "Fill" and not _default_uv(proj):
        out["projection"] = _projection_recipe(proj)
    if f.get("symmetry"):
        out["symmetry"] = f["symmetry"]
    return out


def _projection_recipe(proj: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"mode": proj["mode"]}
    for k, v in proj.items():
        if k == "mode" or v is None:
            continue
        if isinstance(v, dict):
            if k in ("depth_culling", "backface_culling"):
                out[k] = {kk: vv for kk, vv in v.items() if vv is not None}
                continue
            for kk, vv in v.items():
                if vv is None:
                    continue
                friendly = {
                    ("uv_transformation", "scale"): "scale",
                    ("uv_transformation", "rotation"): "rotation",
                    ("uv_transformation", "offset"): "offset",
                    ("uv_transformation", "scale_mode"): "scale_mode",
                    ("projection_3d", "offset"): "position_3d",
                    ("projection_3d", "rotation"): "rotation_3d",
                    ("projection_3d", "scale"): "scale_3d",
                }.get((k, kk))
                if friendly:
                    out[friendly] = vv
        else:
            out[k] = v
    return out


def _recipe_source(s: Any) -> Any:
    if not s or s.get("broken"):
        return None
    if "color" in s and len(s) == 1:
        return s["color"]
    if "value" in s and len(s) == 1:
        return s["value"]
    if "anchor" in s:
        return {"anchor": s["anchor"]}
    out = {"resource": s.get("resource")}
    if s.get("parameters"):
        out["parameters"] = s["parameters"]
    if s.get("color_space"):
        out["color_space"] = s["color_space"]
    return out


def _paint_warning(node: Any) -> str:
    """Paint strokes are not readable through Painter's API: say whose strokes are lost."""
    name = _try(node.get_name)
    if isinstance(node, layerstack.LayerNode):
        return (f"{name!r}: paint strokes cannot be read through Painter's API; "
                "an empty paint layer is re-created")
    owner = _try(node.get_parent)
    owner_name = _try(owner.get_name) if owner is not None else None
    where = "mask of" if _try(node.is_in_mask_stack) else "content of"
    return (f"{where} {owner_name!r} has paint strokes (paint effect {name!r}) that cannot be "
            "captured: Painter's API cannot read them; an empty paint effect is re-created")


def _bare_mask_likelihood(background: str) -> str:
    """How likely a mask with no effects holds strokes painted straight onto it (the mask
    selected, no paint effect): those are not an effect, and Painter's API cannot read them.
    A black one with nothing in it would hide the whole layer, so it almost certainly does."""
    if background == "black":
        return ("a black mask with no effects hides the whole layer, so it almost certainly "
                "holds")
    return "it may hold"


def _bare_mask_warning(node: Any, background: str) -> str:
    """A mask with no effects comes back as its plain background (see _bare_mask_likelihood)."""
    name = _try(node.get_name)
    return (f"mask of {name!r} has no effects: {_bare_mask_likelihood(background)} paint "
            "strokes painted directly on the mask, which cannot be captured (Painter's API "
            f"cannot read them); it is re-created as a plain {background} mask")


#: said once per answer next to "may_hold_paint"
MASK_PAINT_NOTE = (
    "may_hold_paint is a guess: Painter's API cannot read mask pixels, so a mask holding brush "
    "strokes or a Polygon Fill looks like an empty one. Painted masks are stored on this "
    "mesh's UVs: they land wrong on another mesh and a recipe cannot carry them. "
    "painter_inspect_layer(probe_mask=true) renders the mask to check."
)


def mask_paint(node: Any) -> dict[str, Any] | None:
    """For a layer's mask, whether it may hold paint that no effect explains (the heuristic
    stack recipes use): {"may_hold_paint": bool, "paint_hint": why}. None without a mask."""
    if not isinstance(node, layerstack.LayerNode) or not _try(node.has_mask):
        return None
    effects = [c for w, c in _children(node) if w == "mask"]
    painters = [str(_try(e.get_name)) for e in effects
                if _cname(_try(e.get_type)) == "PaintEffect"]
    if painters:
        return {"may_hold_paint": True,
                "paint_hint": f"paint effect {', '.join(repr(n) for n in painters)} holds strokes"}
    if not effects:
        bg = str(_cname(_try(node.get_mask_background)) or "").lower()
        return {"may_hold_paint": True,
                "paint_hint": f"no effects: {_bare_mask_likelihood(bg)} strokes painted on "
                              "the mask"}
    return {"may_hold_paint": False, "paint_hint": "its effects make it"}


def capture(node: Any, warnings: list[str], uids: bool = False) -> dict[str, Any]:
    """A node as a recipe entry (children included). ``uids``: also record each node's uid
    (summary captures; stack.apply refuses entries that carry one)."""
    t = _cname(_try(node.get_type))
    kind = _LAYER_KINDS.get(t) or _EFFECT_KINDS.get(t) or t
    r: dict[str, Any] = {"kind": kind, "name": _try(node.get_name)}
    if uids:
        r = {"uid": node.uid(), **r}
    if not _try(node.is_visible):
        r["visible"] = False
    b = _blend_out(node)
    if b.get("opacity") not in (None, 1.0, 1):
        r["opacity"] = b["opacity"]
    if b.get("blending_mode") not in (None, "Normal"):
        r["blending_mode"] = b["blending_mode"]
    if kind == "fill":
        r.update(_fill_recipe(node, warnings))
    elif kind in ("generator", "filter"):
        s = _source_out(_try(node.get_source)) or {}
        r["resource"] = s.get("resource")
        r["parameters"] = s.get("parameters") or {}
        if not _try(node.is_in_mask_stack):
            r["active_channels"] = sorted(
                _cname(c) for c in (_try(lambda: node.active_channels) or [])
            )
    elif kind in ("levels", "compare_mask", "color_selection"):
        info = inspect_node(node)
        r["parameters"] = dict(info.get("parameters") or {})
        if kind == "levels" and info.get("channel"):
            r["channel"] = info["channel"]
        if kind == "color_selection":
            r["parameters"].pop("id_map", None)  # the target texture set's own ID map is used
    elif kind == "paint":
        r["active_channels"] = sorted(_cname(c) for c in (_try(lambda: node.active_channels) or []))
        warnings.append(_paint_warning(node))
    elif kind == "instance":
        src = _try(node.instance_source)
        r["instance_of"] = src.uid() if src is not None else None
    kids = _children(node)
    if isinstance(node, layerstack.LayerNode):
        m = mask_out(node)
        if m:
            r["mask"] = m["background"].lower()
            if m.get("enabled") is False:
                r["mask_enabled"] = False
            if not any(w == "mask" for w, _c in kids):
                warnings.append(_bare_mask_warning(node, r["mask"]))
        gm = geometry_mask_out(node)
        if gm:
            r["geometry_mask"] = gm
    for where, key in (("layer", "layers"), ("content", "content"), ("mask", "mask_effects")):
        items = [capture(c, warnings, uids) for w, c in kids if w == where]
        if items:
            r[key] = items
    return r


# ---------------------------------------------------------------------------
# smaller recipes: "compact" (lossless) and "summary" (structure only)
# ---------------------------------------------------------------------------

def _f32(v: float) -> float:
    """The shortest decimal that reads back as the same 32-bit float. Painter keeps substance
    and projection parameters as float32, so 0.30000001192092896 and 0.3 are the same value
    there; a number that is not a float32 is returned unchanged."""
    import struct

    try:
        packed = struct.pack("<f", v)
    except (OverflowError, struct.error):
        return v
    if struct.unpack("<f", packed)[0] != v:
        return v
    for digits in range(1, 10):
        short = float(f"{v:.{digits}g}")
        if struct.pack("<f", short) == packed:
            return short
    return v


def _shorten(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (float, list, dict)):
        return value
    if isinstance(value, float):
        return _f32(value)
    if isinstance(value, list):
        return [_shorten(v) for v in value]
    return {k: _shorten(v) for k, v in value.items()}


def _holders(node: dict[str, Any]):
    """Every dict in a recipe node (itself, its channel sources, its value) whose "parameters"
    belong to a named substance: (dict, resource url)."""
    for d in [node, *(node.get("channels") or {}).values(), node.get("value")]:
        if not isinstance(d, dict) or not isinstance(d.get("parameters"), dict):
            continue
        material = d.get("material") if isinstance(d.get("material"), str) else None
        res = d.get("resource") or material
        if isinstance(res, str) and res:
            yield d, res
    for key in ("layers", "content", "mask_effects"):
        for child in node.get(key) or []:
            yield from _holders(child)


def compact_recipe(recipe: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Lossless and smaller: numbers at float32 precision, and the parameters that every use
    of the same substance shares stored once under "shared" (each use keeps what differs and
    names the shared set in "parameters_from"). stack.apply merges them back."""
    recipe = _shorten(json_copy(recipe))
    uses: dict[str, list[dict[str, Any]]] = {}
    for nd in recipe:
        for d, res in _holders(nd):
            uses.setdefault(res, []).append(d)
    shared: dict[str, Any] = {}
    for res, ds in uses.items():
        if len(ds) < 2:
            continue
        keys = set.intersection(*(set(d["parameters"]) for d in ds))
        base = {}
        for k in sorted(keys):
            votes: dict[str, list[Any]] = {}
            for d in ds:
                votes.setdefault(repr(d["parameters"][k]), []).append(d["parameters"][k])
            best = max(votes.values(), key=len)
            if len(best) > 1:
                base[k] = best[0]
        if not base:
            continue
        name = res.rsplit("/", 1)[-1].split("?")[0] or res
        while name in shared:
            name += "+"
        shared[name] = base
        for d in ds:
            d["parameters"] = {k: v for k, v in d["parameters"].items()
                               if k not in base or v != base[k]}
            d["parameters_from"] = name
    return recipe, shared


def expand_recipe(
    recipe: list[dict[str, Any]], shared: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Undo compact_recipe's sharing: every "parameters_from" gets its shared set back."""
    recipe = json_copy(recipe)

    def walk(nd: dict[str, Any]) -> None:
        for d in [nd, *(nd.get("channels") or {}).values(), nd.get("value")]:
            if isinstance(d, dict) and "parameters_from" in d:
                ref = d.pop("parameters_from")
                if not shared or ref not in shared:
                    raise OpError(
                        f"The recipe refers to shared parameters {ref!r} but has no such entry "
                        "under 'shared': pass the whole capture ({'recipe': ..., 'shared': ...}).",
                        kind="bad_params",
                    )
                d["parameters"] = {**shared[ref], **(d.get("parameters") or {})}
        for key in ("layers", "content", "mask_effects"):
            for child in nd.get(key) or []:
                walk(child)

    for nd in recipe:
        walk(nd)
    return recipe


def _short_source(v: Any) -> Any:
    """A channel source in a few characters: a colour or number as is (float32-short), a
    resource by its name, an anchor as "anchor:<name>"."""
    if isinstance(v, dict):
        if "anchor" in v:
            return f"anchor:{v['anchor']}"
        res = v.get("resource")
        if isinstance(res, str):
            return res.rsplit("/", 1)[-1].split("?")[0] or res
        return "?"
    if isinstance(v, str) and v.startswith("resource://"):
        return v.rsplit("/", 1)[-1].split("?")[0] or v
    return _shorten(v)


#: what a summary keeps of a recipe entry as is; everything else is dropped or shortened
_SUMMARY_KEEP = ("uid", "kind", "name", "visible", "opacity", "blending_mode", "mask",
                 "mask_enabled", "geometry_mask", "channel", "instance_of")


def summary_recipe(recipe: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Structure only, compact: per node its uid, kind, name, non-default visibility /
    opacity / blending, sources (colours and numbers as is, resources by name, anchors),
    projection mode when not plain UV, masks and children. Parameters are replaced by their
    count; projection parameters and active channels are left out. stack.apply refuses it."""
    def walk(nd: dict[str, Any]) -> dict[str, Any]:
        out = {k: _shorten(nd[k]) for k in _SUMMARY_KEEP if k in nd}
        if "value" in nd:
            out["source"] = _short_source(nd["value"])
        if "material" in nd:
            out["material"] = _short_source(nd["material"])
        if isinstance(nd.get("channels"), dict) and nd["channels"]:
            srcs = {k: _short_source(v) for k, v in nd["channels"].items()}
            same = {repr(v) for v in srcs.values()}
            # five channels of one value read as one ("all")
            out["sources"] = {"all": next(iter(srcs.values()))} if len(same) == 1 and len(srcs) > 1 \
                else srcs
        if "resource" in nd:
            out["resource"] = _short_source({"resource": nd["resource"]})
        if isinstance(nd.get("parameters"), dict):
            out["parameters"] = f"omitted ({len(nd['parameters'])})"
        proj = nd.get("projection")
        if isinstance(proj, dict) and proj.get("mode"):
            out["projection"] = proj["mode"]
        if nd.get("symmetry"):
            out["symmetry"] = True
        for key in ("layers", "content", "mask_effects"):
            if nd.get(key):
                out[key] = [walk(c) for c in nd[key]]
        return out

    return [walk(nd) for nd in recipe]


def summary_warnings(warnings: list[str]) -> list[str]:
    """Each distinct warning once, in order, with how often it came up."""
    seen: dict[str, int] = {}
    for w in warnings:
        seen[w] = seen.get(w, 0) + 1
    return [w if n == 1 else f"{w} ({n} times)" for w, n in seen.items()]


def json_copy(v: Any) -> Any:
    import json

    return json.loads(json.dumps(v))


def _has_omitted(nd: Any) -> bool:
    """A summary capture's entries: parameters replaced by a count, or a uid recorded."""
    if isinstance(nd, dict):
        if "uid" in nd and "kind" in nd:
            return True
        return any(
            (k == "parameters" and isinstance(v, str)) or _has_omitted(v) for k, v in nd.items()
        )
    if isinstance(nd, list):
        return any(_has_omitted(v) for v in nd)
    return False


@op("stack.capture")
def stack_capture(params: dict[str, Any]) -> dict[str, Any]:
    """A layer stack (``texture_set``) or nodes (``uids``) as a JSON recipe that stack.apply
    re-creates: fills with their sources, projection and parameters, generators and filters
    with all parameters, levels, compare / colour-selection masks, anchors, masks, geometry
    masks, groups. Readable and editable: change a colour or a parameter and apply.

    ``detail``: "full" (default), "compact" (lossless: float32 precision, parameters shared by
    every use of a substance stored once under "shared") or "summary" (structure only: uids,
    names, kinds, sources by name, masks, parameter counts, warnings once each; projection
    parameters and active channels left out; not for stack.apply)."""
    detail = str(params.get("detail") or "full").lower()
    if detail not in ("full", "compact", "summary"):
        raise OpError("detail: full, compact or summary.", kind="bad_params")
    warnings: list[str] = []
    if params.get("uids") or params.get("uid") is not None:
        nodes = [_node(u) for u in _uids(params)]
    else:
        st = _stacks(params.get("texture_set") or None)[0]
        nodes = layerstack.get_root_layer_nodes(st)
    recipe = [capture(n, warnings, uids=detail == "summary") for n in nodes]
    if detail == "full":
        return {"recipe": recipe, "warnings": warnings}
    if detail == "summary":
        return {"recipe": summary_recipe(recipe), "warnings": summary_warnings(warnings),
                "detail": "summary"}
    small, shared = compact_recipe(recipe)
    out: dict[str, Any] = {"recipe": small, "warnings": warnings, "detail": "compact"}
    if shared:
        out["shared"] = shared
    return out


def _create(
    r: dict[str, Any],
    pos: Any,
    anchors: dict[str, Any],
    made: list[Any],
    warnings: list[str],
    pending: list,
) -> Any:
    kind = r.get("kind")
    if kind == "fill":
        node = layerstack.insert_fill(pos)
    elif kind == "paint":
        node = layerstack.insert_paint(pos)
    elif kind == "group":
        node = layerstack.insert_group(pos)
    elif kind == "instance":
        try:
            node = layerstack.instantiate(pos, _node(require(r, "instance_of")))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"instance {r.get('name')!r} skipped: {exc}")
            return None
    else:
        raise OpError(
            f"Unknown layer kind {kind!r} in recipe (fill, paint, group, instance).",
            kind="bad_params",
        )
    _finish(node, r, anchors, made, warnings, pending)
    return node


def _finish(
    node: Any,
    r: dict[str, Any],
    anchors: dict[str, Any],
    made: list[Any],
    warnings: list[str],
    pending: list,
) -> None:
    made.append(node)
    if r.get("name"):
        node.set_name(str(r["name"]))
    if r.get("mask"):
        node.add_mask(_ls_enum("MaskBackground", r["mask"]))
        if r.get("mask_enabled") is False:
            node.enable_mask(False)
    if r.get("geometry_mask"):
        try:
            set_geometry_mask(node, r["geometry_mask"])
        except OpError as exc:
            warnings.append(f"{r.get('name')!r}: geometry mask not applied: {exc}")
    for child in reversed(r.get("layers") or []):
        _create(
            child,
            layerstack.InsertPosition.inside_node(node, layerstack.NodeStack.Substack),
            anchors,
            made,
            warnings,
            pending,
        )
    # children were inserted at the top of the substack one by one: reverse to keep the order
    for where, key in (
        (layerstack.NodeStack.Content, "content"),
        (layerstack.NodeStack.Mask, "mask_effects"),
    ):
        for eff in reversed(r.get(key) or []):
            _effect_from_recipe(node, where, eff, anchors, made, warnings, pending)
    fill_spec = {
        k: r[k]
        for k in (
            "channels",
            "value",
            "material",
            "parameters",
            "active_channels",
            "projection",
            "symmetry",
        )
        if k in r
    }
    if r.get("kind") in ("paint",) and r.get("active_channels"):
        _set_active(node, r["active_channels"])
    if r.get("kind") == "fill":
        pending.append((node, fill_spec))
    if "opacity" in r:
        pending.append((node, {"_opacity": r["opacity"]}))
    if "blending_mode" in r:
        pending.append((node, {"_blending": r["blending_mode"]}))
    if r.get("visible") is False:
        node.set_visible(False)


def _effect_from_recipe(
    layer: Any,
    where: Any,
    eff: dict[str, Any],
    anchors: dict[str, Any],
    made: list[Any],
    warnings: list[str],
    pending: list,
) -> None:
    kind = eff.get("kind")
    pos = layerstack.InsertPosition.inside_node(layer, where)
    if kind == "anchor":
        node = layerstack.insert_anchor_point_effect(pos, str(eff.get("name") or "Anchor"))
        anchors[str(eff.get("name"))] = node
    elif kind == "fill":
        node = layerstack.insert_fill(pos)
        pending.append(
            (
                node,
                {
                    k: eff[k]
                    for k in (
                        "channels",
                        "value",
                        "material",
                        "parameters",
                        "active_channels",
                        "projection",
                        "symmetry",
                    )
                    if k in eff
                },
            )
        )
    elif kind == "paint":
        node = layerstack.insert_paint(pos)
    elif kind in ("generator", "filter"):
        res = eff.get("resource")
        ins = (
            layerstack.insert_generator_effect
            if kind == "generator"
            else layerstack.insert_filter_effect
        )
        node = ins(pos, resource.ResourceID.from_url(res) if res else None)
        if eff.get("active_channels") and where == layerstack.NodeStack.Content:
            _set_active(node, eff["active_channels"])
        pending.append(
            (node, {"_substance": eff.get("parameters") or {}, "_inputs": eff.get("inputs")})
        )
    elif kind == "levels":
        node = layerstack.insert_levels_effect(pos)
        ch = eff.get("channel")
        _levels(
            node, eff.get("parameters") or {}, channel_type(ch, layer.get_stack()) if ch else None
        )
    elif kind == "compare_mask":
        node = layerstack.insert_compare_mask_effect(pos)
        _compare(node, eff.get("parameters") or {}, layer.get_stack())
    elif kind == "color_selection":
        node = layerstack.insert_color_selection_effect(pos)
        try:
            _color_selection(node, eff.get("parameters") or {}, layer)
        except OpError as exc:
            warnings.append(f"colour selection {eff.get('name')!r}: {exc}")
    else:
        raise OpError(f"Unknown effect kind {kind!r} in recipe.", kind="bad_params")
    made.append(node)
    if eff.get("name") and kind != "anchor":
        node.set_name(str(eff["name"]))
    if eff.get("visible") is False:
        node.set_visible(False)
    if "opacity" in eff:
        pending.append((node, {"_opacity": eff["opacity"]}))
    if "blending_mode" in eff:
        pending.append((node, {"_blending": eff["blending_mode"]}))


def _apply_pending(pending: list, anchors: dict[str, Any], warnings: list[str]) -> None:
    """Sources last, so anchors defined anywhere in the recipe can be referenced."""
    for node, spec in pending:
        try:
            if "_opacity" in spec:
                _per_channel(node, spec["_opacity"], "set_opacity", float)
            elif "_blending" in spec:
                _per_channel(node, spec["_blending"], "set_blending_mode", blending)
            elif "_substance" in spec:
                src = _try(node.get_source)
                if src is not None:
                    warnings += set_substance(src, spec["_substance"], spec.get("_inputs"), anchors)
            else:
                apply_fill(node, spec, anchors)
        except OpError as exc:
            warnings.append(f"{_try(node.get_name)!r}: {exc}")


def apply_recipe(
    recipe: list[dict[str, Any]], pos_for_set, sets: list[Any], name: str
) -> dict[str, Any]:
    out = []
    for ts in sets:
        anchors: dict[str, Any] = {}
        made: list[Any] = []
        warnings: list[str] = []
        pending: list = []
        pos = pos_for_set(ts)
        tops = []
        # inserting each at the same position stacks them in reverse: walk bottom-up
        for r in reversed(recipe):
            node = _create(r, pos, anchors, made, warnings, pending)
            if node is not None:
                tops.append(node)
            pos = layerstack.InsertPosition.above_node(node) if node is not None else pos
        _apply_pending(pending, anchors, warnings)
        out.append(
            {
                "texture_set": tsn(ts),
                "created": [n.uid() for n in reversed(tops)],
                "nodes": len(made),
                "warnings": warnings,
            }
        )
    return {"applied": out}


@op("stack.apply")
def stack_apply(params: dict[str, Any]) -> dict[str, Any]:
    """Re-create a recipe (from stack.capture, edited or written by hand) as one undo step.
    ``texture_sets``: names, or "*" for every texture set (default: the first);
    ``above`` / ``below`` / ``inside``: a node uid to place it next to (one texture set)."""
    recipe = require(params, "recipe")
    shared = None
    if isinstance(recipe, dict):
        shared = recipe.get("shared") if "recipe" in recipe else None
        if recipe.get("detail") == "summary":
            raise OpError("A summary capture has no parameters to re-create: capture with "
                          "detail 'full' or 'compact' to apply it.", kind="bad_params")
        recipe = recipe.get("recipe", [recipe])
    if params.get("shared") is not None:
        shared = params["shared"]
    if not isinstance(recipe, list) or not recipe:
        raise OpError("recipe: a non-empty list of layer descriptions.", kind="bad_params")
    for r in recipe:
        if not isinstance(r, dict) or r.get("kind") not in ("fill", "paint", "group", "instance"):
            raise OpError(
                "Each top-level recipe entry needs kind fill, paint, group or instance.",
                kind="bad_params",
            )
    if _has_omitted(recipe):
        raise OpError("This recipe comes from a summary capture (parameters omitted): capture "
                      "with detail 'full' or 'compact' to apply it.", kind="bad_params")
    recipe = expand_recipe(recipe, shared)
    anchor_pos = None
    for key, value in (
        ("above", params.get("above")),
        ("below", params.get("below")),
        ("inside", params.get("inside")),
    ):
        if value is not None:
            anchor_pos = (key, _node(value))
    if anchor_pos is not None:
        key, ref = anchor_pos
        sets = [ref.get_texture_set()]

        def pos_for_set(_ts):
            if key == "inside":
                return layerstack.InsertPosition.inside_node(ref, layerstack.NodeStack.Substack)
            return getattr(layerstack.InsertPosition, f"{key}_node")(ref)
    else:
        names = params.get("texture_sets")
        if names in ("*", "all"):
            sets = list(textureset.all_texture_sets())
        elif names:
            sets = [_texture_set(n) for n in (names if isinstance(names, list) else [names])]
        else:
            sets = [_texture_set(None)]

        def pos_for_set(ts):
            return layerstack.InsertPosition.from_textureset_stack(ts.get_stack())

    with scope.modification(params.get("undo_name") or "Claude: apply recipe"):
        return apply_recipe(recipe, pos_for_set, sets, "")


def _placement(key: str, target: Any, uid: int):
    """(texture sets, position factory) for a move / copy target."""
    if key == "top":
        ts = _texture_set(target)

        def top(_ts):
            return layerstack.InsertPosition.from_textureset_stack(ts.get_stack())

        return [ts], top
    if key not in ("above", "below", "inside"):
        raise OpError(f"Unknown placement {key!r}.", kind="bad_params")
    ref = _node(target)
    if int(target) == uid:
        raise OpError("A layer cannot be placed relative to itself.", kind="bad_params")

    def near(_ts):
        if key == "inside":
            return layerstack.InsertPosition.inside_node(ref, layerstack.NodeStack.Substack)
        return getattr(layerstack.InsertPosition, f"{key}_node")(ref)

    return [ref.get_texture_set()], near


def _subtree(node: Any) -> list[Any]:
    out = [node]
    for _w, child in _children(node):
        out += _subtree(child)
    return out


def _anchor_refs(anchor_uids: set[int], skip: set[int]) -> list[tuple[Any, str, Any, str]]:
    """Every place outside ``skip`` that reads one of these anchors:
    (node, "channel" | "material" | "input", channel or input name, anchor name)."""
    found = []

    def check(src, node, where, key):
        if src is not None and type(src).__name__ == "SourceReference":
            a = _try(lambda: src.anchor)
            if a is not None and _try(a.uid) in anchor_uids:
                found.append((node, where, key, _try(a.get_name)))

    for node in _all_nodes():
        if node.uid() in skip:
            continue
        if isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode)):
            mode = _try(lambda node=node: node.source_mode)
            if mode is None:
                check(_try(lambda node=node: node.get_source(None)), node, "channel", None)
            else:
                check(_try(node.get_material_source), node, "material", None)
                for c in _try(lambda node=node: node.active_channels) or []:
                    check(_try(lambda node=node, c=c: node.get_source(c)), node, "channel", c)
        sub = None
        if isinstance(node, (layerstack.GeneratorEffectNode, layerstack.FilterEffectNode)):
            sub = _try(node.get_source)
        elif isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode)):
            sub = _try(node.get_material_source)
        for ident in (
            (_try(lambda sub=sub: list(sub.image_inputs)) or []) if sub is not None else []
        ):
            check(_try(lambda sub=sub, ident=ident: sub.get_source(ident)), sub, "input", ident)
    return found


def _repoint(refs: list[tuple[Any, str, Any, str]], new_root: Any, warnings: list[str]) -> None:
    by_name = {
        _try(n.get_name): n
        for n in _subtree(new_root)
        if isinstance(n, layerstack.AnchorPointEffectNode)
    }
    for node, where, key, name in refs:
        anchor = by_name.get(name)
        if anchor is None:
            warnings.append(
                f"anchor {name!r} not found after the move; a reference was not restored"
            )
            continue
        if where == "material":
            node.set_material_source(anchor)
        else:
            node.set_source(key, anchor)


def relocate(uids: list[int], where: Any, keep: bool) -> list[dict[str, Any]]:
    """Copy (keep=True) or move nodes by re-creating them from a captured recipe. Painter's
    API has no move or duplicate; paint strokes cannot be read, so paint layers (and groups
    holding them) are refused for a move."""
    if not isinstance(where, dict) or len(where) != 1:
        raise OpError(
            "move / copy: {'above': uid} | {'below': uid} | {'inside': group uid} | "
            "{'top': texture set name}.",
            kind="bad_params",
        )
    key, target = next(iter(where.items()))
    out = []
    with scope.modification("Claude: " + ("copy" if keep else "move")):
        # placed one by one at the same spot: go bottom-up so the given order is kept
        for uid in reversed(uids):
            node = _node(uid)
            if not isinstance(node, layerstack.LayerNode):
                raise OpError(
                    "Only layers can be moved or copied (effects: re-insert with effects.insert).",
                    kind="bad_node_type",
                )
            warnings: list[str] = []
            recipe = capture(node, warnings)
            strokes = [w for w in warnings if "paint strokes" in w]
            if not keep and strokes:
                raise OpError(
                    f"{_try(node.get_name)!r} contains paint strokes, which Painter's API cannot "
                    f"read; moving it would lose them ({strokes[0]}). Move it in the Layers panel.",
                    kind="has_strokes",
                )
            if not keep and _try(node.instances):
                raise OpError(
                    f"{_try(node.get_name)!r} has instances; moving it would detach them.",
                    kind="has_instances",
                )
            sets, pos_for_set = _placement(key, target, uid)
            refs = []
            if not keep:
                inside = _subtree(node)
                anchors = {
                    n.uid() for n in inside if isinstance(n, layerstack.AnchorPointEffectNode)
                }
                if anchors:
                    refs = _anchor_refs(anchors, {n.uid() for n in inside})
            res = apply_recipe([recipe], pos_for_set, sets, "")["applied"][0]
            if not keep:
                if refs and res["created"]:
                    try:
                        _repoint(refs, _node(res["created"][0]), warnings)
                    except ValueError as exc:
                        for made in res["created"]:
                            stackwatch.delete(_node(made))
                        raise OpError(
                            f"Not moved: layers that read anchor points inside {_try(node.get_name)!r} "
                            "would end up below it, and Painter only reads anchors from layers "
                            f"below the reader ({exc}). Move the reading layers first, or copy "
                            "instead.",
                            kind="anchor_order",
                        ) from exc
                stackwatch.delete(node)
                if res["created"]:
                    stackwatch.moved(uid, res["created"][0])
            out.append(
                {
                    "new_uid": res["created"][0] if res["created"] else None,
                    "warnings": warnings + res["warnings"],
                }
            )
    out.reverse()
    return out
