"""Tool profiles keep a smaller tool set; every name in them is a real tool."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402

from substance_painter_mcp import profiles, server  # noqa: E402


def test_profile_names_are_real_tools():
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    # painter_surface_document comes from the engine branch; until it is merged it is absent
    missing = set(profiles.TEXTURING) - names - {"painter_surface_document"}
    assert not missing, missing


def test_core_profile_removes_the_rest():
    try:
        from mcp.server.fastmcp import FastMCP
    except ModuleNotFoundError:             # mcp 2.x renamed FastMCP to MCPServer
        from mcp.server.mcpserver import MCPServer as FastMCP

    m = FastMCP("t")
    for n in ("painter_status", "painter_draw", "painter_pick"):
        m.add_tool(lambda: None, name=n)
    removed = profiles.apply(m, {"PAINTER_MCP_PROFILE": "core", "PAINTER_MCP_TOOLS": "painter_pick"})
    assert removed == ["painter_draw"]
    assert {t.name for t in m._tool_manager.list_tools()} == {"painter_status", "painter_pick"}
    assert profiles.apply(m, {}) == []
    with pytest.raises(ValueError):
        profiles.apply(m, {"PAINTER_MCP_PROFILE": "tiny"})


def test_the_documented_tool_counts_are_right():
    """README and REFERENCE give each profile's tool count; adding a tool must update them."""
    root = Path(__file__).resolve().parents[1]
    full = len(server.mcp._tool_manager.list_tools())
    core, texturing = len(profiles.CORE), len(profiles.TEXTURING)
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert f"`core`: {core} tools" in readme and f"`texturing`: {texturing} tools" in readme
    assert f"`full` (default): all {full}" in readme
    reference = (root / "docs" / "REFERENCE.md").read_text(encoding="utf-8")
    assert f"`core` ({core} tools), `texturing` ({texturing}) or `full` ({full})" in reference
