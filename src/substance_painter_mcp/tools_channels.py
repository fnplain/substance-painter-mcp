"""Channels: which ones layers use, hiding / showing / soloing them per layer, and the viewport's
single-channel view.

Registered on the same FastMCP server as server.py (imported at its end).
"""

from __future__ import annotations

import json
from typing import Any

from .server import _call, _json_arg, mcp


def _list(value: Any, name: str) -> Any:
    """A channel name, "all", a JSON list, a list, or a {channel: mode} object."""
    if value is None or value == "":
        return None
    if isinstance(value, (list, dict)):
        return value
    text = str(value).strip()
    if text.startswith(("[", "{")):
        return _json_arg(text, name)
    if text.startswith('"'):
        return _list(_json_arg(text, name), name)
    return (
        text if text.lower() in ("all", "*") else [t.strip() for t in text.split(",") if t.strip()]
    )


@mcp.tool()
def painter_channels(
    action: str = "usage",
    uids_json: str | list[int] | int | None = None,
    channels_json: str | list[str] | dict | None = None,
    view: str | None = None,
    texture_set: str | None = None,
    method: str = "menu",
) -> str:
    """Channels across layers, and the viewport's channel view.

    action:
      usage   per texture set and channel: format, memory, how many layers use it, where it
              is hidden, and "unused" channels no layer uses (remove them with
              painter_set_channel to save memory and export time). texture_set: one, or all.
      hide    hide channels_json (names, or "all") on layers uids_json: the channel stops
              contributing, its content is kept. Same as choosing "Disable" in the layer
              stack's blending menu; the previous blending is remembered in the project.
      show    show them again with the remembered blending; channels_json may be
              {"Roughness": "Multiply"} to choose the mode.
      solo    keep only channels_json (one channel) on those layers, hide the others
              ("show" with "all" undoes it).
      hidden  every layer with hidden channels.
      view    the 3D viewport shows view: "material" (normal shading), "lighting", a channel
              ("roughness", "base color", "height", ...), "mask" (selected layer's mask), or a
              baked map ("mesh:ao", "mesh:curvature", "mesh:world space normal"). Only the
              display changes. Without view: the current view and the choices. method
              "shortcut" presses Painter's own C / B / M shortcuts instead of using the menu.

    Hide / show / solo are one undo step for all layers. Layers are uids from
    painter_layer_tree or painter_find_layers; works on layers and content effects (filters,
    levels, fill effects), not on mask effects.
    """
    a = (action or "usage").strip().lower()
    try:
        if a == "usage":
            return _call("channels.usage", {"texture_set": texture_set} if texture_set else {})
        if a == "view":
            params: dict[str, Any] = {"method": method}
            if view:
                params["view"] = view
            return _call("display.channel_view", params)
        if a == "hidden":
            return _call("channels.layer", {"texture_set": texture_set} if texture_set else {})
        if a in ("hide", "show", "solo"):
            uids = _json_arg(uids_json, "uids_json") if isinstance(uids_json, str) else uids_json
            if uids is None or uids == []:
                return json.dumps({"error": "uids_json: the layers, e.g. [12, 15]"})
            if not isinstance(uids, list):
                uids = [uids]
            chans = _list(channels_json, "channels_json")
            if chans is None:
                return json.dumps(
                    {"error": 'channels_json: channel names, e.g. ["Roughness"], or "all"'}
                )
            if a == "solo":
                if isinstance(chans, list) and len(chans) == 1:
                    chans = chans[0]
                if not isinstance(chans, str) or chans.lower() in ("all", "*"):
                    return json.dumps(
                        {"error": 'solo keeps exactly one channel, e.g. channels_json="Roughness"'}
                    )
            return _call("channels.layer", {"uids": uids, a: chans})
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps({"error": "action: usage, hide, show, solo, hidden, view"})
