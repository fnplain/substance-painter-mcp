"""Conversion of Substance Painter objects into JSON-safe structures.

Everything crossing the socket has to survive ``json.dumps``. Painter's API
returns enums, dataclasses, opaque handles and node wrappers, so each gets an
explicit encoder here rather than relying on ``default=str``, which would erase
the structure the MCP client needs to reason about.
"""

from __future__ import annotations

import enum
from typing import Any

import substance_painter.layerstack as layerstack
import substance_painter.resource as resource


def value(obj: Any) -> Any:
    """Best-effort conversion of an arbitrary API value to JSON-safe data."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, enum.Enum):
        return obj.name
    if isinstance(obj, (list, tuple, set)):
        return [value(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): value(v) for k, v in obj.items()}
    if isinstance(obj, resource.ResourceID):
        return resource_id(obj)
    if isinstance(obj, resource.Resource):
        return resource_obj(obj)
    if hasattr(obj, "__dataclass_fields__"):
        return {
            name: value(getattr(obj, name))
            for name in obj.__dataclass_fields__  # type: ignore[attr-defined]
        }
    return str(obj)


def resource_id(rid: resource.ResourceID) -> dict[str, Any]:
    return {
        "context": rid.context,
        "name": rid.name,
        "version": rid.version,
        "url": rid.url(),
    }


def resource_obj(res: resource.Resource) -> dict[str, Any]:
    rid = res.identifier()
    out = resource_id(rid)
    try:
        out["location"] = value(res.location())
    except Exception:  # noqa: BLE001 - location is informational only
        out["location"] = None
    return out


def prop(name: str, property_obj: Any) -> dict[str, Any]:
    """Encode a :class:`substance_painter.properties.Property`.

    ``label``/``widget_type``/``enum_values`` are what let the MCP client
    present a generator's knobs without hardcoding any material's schema, so
    they are included even though they are only metadata.

    Note that ``value``, ``label``, ``widget_type`` and friends are plain
    *methods* on ``Property``, not attributes — reading them without calling
    serialises a bound method rather than the value.
    """
    out: dict[str, Any] = {"key": name}
    for attr in ("name", "short_name", "label", "widget_type", "value"):
        out[attr] = _safe(getattr(property_obj, attr, None))

    # enum_values only applies to 'Combobox' widgets and raises otherwise.
    enum_values = _safe(getattr(property_obj, "enum_values", None))
    out["enum_values"] = value(enum_values) if enum_values else None

    return {key: value(item) for key, item in out.items()}


def properties(mapping: dict[str, Any]) -> list[dict[str, Any]]:
    return [prop(key, value_obj) for key, value_obj in mapping.items()]


def node(node_obj: Any, *, deep: bool = False) -> dict[str, Any]:
    """Encode a layer or effect node.

    With ``deep`` the sub-layers and the content/mask effect stacks are walked
    recursively, which is how the client gets a picture of the whole stack in
    one round trip.
    """
    out: dict[str, Any] = {
        "uid": node_obj.uid(),
        "name": _safe(node_obj.get_name),
        "type": value(_safe(node_obj.get_type)),
        "visible": _safe(node_obj.is_visible),
    }

    opacity = _safe(node_obj.get_opacity)
    if opacity is not None:
        out["opacity"] = opacity
    blending = _safe(node_obj.get_blending_mode)
    if blending is not None:
        out["blending_mode"] = value(blending)

    has_mask = _safe(getattr(node_obj, "has_mask", None))
    if has_mask is not None:
        out["has_mask"] = has_mask

    if deep:
        if isinstance(node_obj, layerstack.GroupLayerNode):
            out["sub_layers"] = [node(child, deep=True) for child in node_obj.sub_layers()]
        if isinstance(node_obj, layerstack.LayerNode):
            out["content_effects"] = [
                node(effect, deep=True) for effect in _safe_list(node_obj.content_effects)
            ]
            if has_mask:
                out["mask_effects"] = [
                    node(effect, deep=True) for effect in _safe_list(node_obj.mask_effects)
                ]

    return out


def _safe(getter: Any | None) -> Any:
    """Call a zero-arg getter, returning None if it is absent or unsupported.

    Painter raises rather than returning None when a property does not apply to
    a node type (opacity on some effects, for example), so probing is simpler
    than enumerating which node types support what.
    """
    if getter is None:
        return None
    try:
        return getter()
    except Exception:  # noqa: BLE001
        return None


def _safe_list(getter: Any) -> list[Any]:
    result = _safe(getter)
    return result if isinstance(result, list) else []
