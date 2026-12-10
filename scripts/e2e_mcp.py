"""End-to-end check: start the MCP server over stdio and paint through its tools.

Run against a scratch project (it adds a paint layer to the active texture set).
The UV points suit Painter's PreviewSphere mesh; adjust them for other meshes.
"""
import asyncio
import json
import math
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    params = StdioServerParameters(command=sys.executable, args=["-m", "substance_painter_mcp"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def call(tool, **kw):
                res = await s.call_tool(tool, kw)
                text = res.content[0].text if res.content else ""
                print(f"--- {tool}: {text[:600]}", flush=True)
                return text

            await call("painter_status")
            lay = json.loads(await call("painter_insert_layer", kind="paint", name="MCP smiley"))
            uid = lay.get("uid")
            cx, cy, R = 0.33, 0.33, 0.12
            ring = [[cx + R * math.cos(2 * math.pi * k / 24), cy + R * math.sin(2 * math.pi * k / 24)]
                    for k in range(25)]
            mouth = [[cx - 0.06, cy - 0.02, 0.3], [cx - 0.03, cy - 0.06, 1],
                     [cx + 0.03, cy - 0.06, 1], [cx + 0.06, cy - 0.02, 0.3]]
            eyes = [[[cx - 0.04, cy + 0.04], [cx - 0.04, cy + 0.05]],
                    [[cx + 0.04, cy + 0.04], [cx + 0.04, cy + 0.05]]]
            await call("painter_paint_stroke", strokes_json=json.dumps([ring, mouth] + eyes),
                       layer_uid=uid,
                       brush_json=json.dumps({"size": 3, "flow": 100, "opacity": 100, "color": "#1E90FF"}))
            await call("painter_paint_path",
                       points_json=json.dumps([[0.70, 0.30], [0.78, 0.40], [0.86, 0.30], [0.78, 0.25]]),
                       layer_uid=uid, close=True, brush_json=json.dumps({"size": 3, "color": "#FF8C00"}))
            await call("painter_get_brush")
            await call("painter_screenshot")


asyncio.run(main())
