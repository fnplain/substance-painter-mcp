"""Self-test and introspection tools: what this Painter build and this server can do, a
non-destructive smoke test, an undo check and a look-up of Painter's Python API.

The Painter side is ``selftest.py`` in the plugin; these tools add what only the MCP server
knows (its safety settings, tool profile, optional Python packages).
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
from typing import Any

from . import safety
from .server import _bridge, _call, _call_raw, mcp


def _server_report() -> dict[str, Any]:
    tools = sorted(t.name for t in mcp._tool_manager.list_tools())
    extras = {name: importlib.util.find_spec(name) is not None
              for name in ("numpy", "scipy", "PIL")}
    return {
        "python": platform.python_version(),
        "platform": platform.system(),
        "profile": (os.environ.get("PAINTER_MCP_PROFILE") or "full").strip().lower() or "full",
        "tools": len(tools),
        "painter_exec": "painter_exec" in tools,
        "surface_engine": all(extras.values()),
        "optional_packages": extras,
        "safety": safety.describe(_bridge),
    }


def _painter_side(op: str, params: dict[str, Any] | None = None,
                  timeout: float = 60) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(result, error): an op the plugin may not have yet reports how to get it."""
    got, err = _call_raw(op, params or {}, timeout=timeout)
    if got is not None:
        return got, None
    try:
        e = json.loads(err)
    except (TypeError, ValueError):
        e = {"error": str(err)}
    if e.get("kind") == "unknown_op":
        e = {"error": f"The Painter plugin is older than this server and has no {op}. "
                      "Reinstall it (scripts/install_plugin.py) and reload it in Painter.",
             "kind": "plugin_outdated"}
    return None, e


@mcp.tool()
def painter_capabilities() -> str:
    """What works here, before relying on it: this Painter build's optional API features
    (one-step undo scoping, undo stack, JavaScript bridge, events, async bake, mesh reload and
    export, smart material export, UDIM, geometry masks, display settings), what Painter's API
    does not offer at all, versions (Painter, Python, Qt), the safety settings (exec mode,
    allowed folders, whether the plugin enforces them) and the server's tool profile.
    Read-only. Use it when a tool reports kind "unsupported", or at the start of a session
    on an unfamiliar machine."""
    env, err = _painter_side("bridge.environment", timeout=30)
    if err is not None:
        painter: dict[str, Any] = err
    else:
        caps, err = _painter_side("bridge.capabilities", timeout=60)
        painter = {"environment": env, **(caps if caps is not None else {"capabilities": err})}
    # the server part last: connecting is what tells whether the plugin enforces the settings
    return json.dumps({"server": _server_report(), "painter": painter}, indent=2, default=str)


@mcp.tool()
def painter_run_smoke_tests(mutate: bool = True, checks_json: str | list[str] | None = None,
                            discard_redo: bool = False) -> str:
    """Non-destructive end-to-end check that this server can drive this Painter: reads the
    project, texture sets, layer stacks, shelves, history, display and bake settings, checks
    the safety settings are enforced, and (``mutate``, default true) makes a small edit (fill
    layer, colour, mask, rename, levels) as ONE undo step, then undoes it and confirms the
    layer stacks and history are exactly as before. Each check: pass / fail / skip with detail.

    Args:
        mutate: false runs only the read checks.
        checks_json: run only these checks (names as reported, e.g. ["history", "edits"]).
        discard_redo: the edit check refuses when there are undone steps you could still redo
            (the edit would discard them); true allows it.
    """
    params: dict[str, Any] = {"mutate": mutate, "discard_redo": discard_redo}
    if checks_json:
        try:
            checks = json.loads(checks_json) if isinstance(checks_json, str) else checks_json
        except ValueError as exc:
            return json.dumps({"error": f"checks_json is not valid JSON: {exc}"})
        params["checks"] = checks if isinstance(checks, list) else [checks]
    got, err = _painter_side("bridge.smoke_test", params, timeout=600)
    if err is not None:
        return json.dumps(err, indent=2)
    got["server"] = {"safety": safety.describe(_bridge)}
    return json.dumps(got, indent=2, default=str)


@mcp.tool()
def painter_verify_undo(discard_redo: bool = False) -> str:
    """Check that undo really reverts this server's edits in this Painter: insert one fill
    layer (one history step), undo it, and confirm the layer stacks and the history position
    match the start exactly. If they don't, the test layer is removed and the result says what
    is left. Needs an open, idle project. ``discard_redo``: see painter_run_smoke_tests."""
    return _call("bridge.verify_undo", {"discard_redo": discard_redo}, timeout=300)


@mcp.tool()
def painter_probe_api(path: str = "substance_painter", members: bool = False,
                      limit: int = 200) -> str:
    """Look up a name in this Painter build's Python API without calling it, e.g.
    "substance_painter.layerstack.ScopedModification" or "substance_painter.baking":
    exists, kind, signature, first docstring line; ``members`` also lists what it contains.
    A missing name answers with the nearest existing parent and close names. Use it before
    painter_exec, to check an API exists in this Painter version."""
    return _call("bridge.probe_api", {"path": path, "members": members, "limit": limit},
                 timeout=60)
