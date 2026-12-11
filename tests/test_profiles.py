"""Tool profiles keep a smaller tool set; every name in them is a real tool."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402

from substance_painter_mcp import profiles, server  # noqa: E402


def test_profile_names_are_real_tools():
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert set(profiles.TEXTURING) <= names, set(profiles.TEXTURING) - names


def test_core_profile_removes_the_rest():
    from mcp.server.fastmcp import FastMCP

    m = FastMCP("t")
    for n in ("painter_status", "painter_draw", "painter_pick"):
        m.add_tool(lambda: None, name=n)
    removed = profiles.apply(m, {"PAINTER_MCP_PROFILE": "core", "PAINTER_MCP_TOOLS": "painter_pick"})
    assert removed == ["painter_draw"]
    assert {t.name for t in m._tool_manager.list_tools()} == {"painter_status", "painter_pick"}
    assert profiles.apply(m, {}) == []
    with pytest.raises(ValueError):
        profiles.apply(m, {"PAINTER_MCP_PROFILE": "tiny"})
