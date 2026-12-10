"""End-to-end: panel lines + rivets on a mesh through the MCP server (stdio).

    python scripts/e2e_line_mask.py [layer_uids_json]

Run against a scratch project. Without layer uids it creates new layers.
The sources suit the Tornado test jet (groups Fuselage, Wings*, ...).
"""
import asyncio
import json
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SOURCES = [
    {"type": "sections", "axis": "z", "spacing": 60, "group": "Fuselage", "min_length": 15,
     "rivets": {"spacing": 4.5, "offset": [2.2, -2.2], "diameter_px": 1.8}},
    {"type": "sections", "axis": "y", "spacing": 45, "group": "Fuselage", "min_length": 15},
    {"type": "sections", "axis": [1, 0, 0.45], "spacing": 70, "group": "Wings*", "min_length": 15,
     "rivets": {"spacing": 5, "offset": 2, "diameter_px": 1.8}},
    {"type": "sections", "axis": "y", "spacing": 60, "group": "Optimized Rudder", "min_length": 10},
    {"type": "sections", "axis": "x", "spacing": 60, "group": "Horizontal Stabilizer*", "min_length": 10},
    {"type": "edges", "kind": ["group_boundary", "open_boundary"], "min_length": 8, "width_px": 2.0},
]


async def main():
    uids = sys.argv[1] if len(sys.argv) > 1 else None
    params = StdioServerParameters(command=sys.executable, args=["-m", "substance_painter_mcp"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = [t.name for t in (await s.list_tools()).tools]
            print("tools:", len(tools), "painter_line_mask" in tools, flush=True)

            async def call(tool, **kw):
                t = time.time()
                res = await s.call_tool(tool, kw)
                text = res.content[0].text if res.content else ""
                print(f"--- {tool} ({time.time() - t:.1f}s): {text[:1500]}", flush=True)
                return text

            await call("painter_get_camera")
            kw = dict(sources_json=json.dumps(SOURCES), layer_name="Panel lines (MCP)", width_px=2.5,
                      fill_json=json.dumps({"basecolor": "#0c0c0c"}))
            if uids:
                kw["layer_uids_json"] = uids
            await call("painter_line_mask", **kw)


asyncio.run(main())
