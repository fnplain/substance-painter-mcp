"""End-to-end: look at the model, point at it, draw on it, through the MCP server.

    python scripts/e2e_views.py <out_dir>

Run against a scratch project; it adds test layers. Images the tools return
are written to out_dir so a human can check them.
"""
import asyncio
import base64
import json
import os
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

OUT = sys.argv[1] if len(sys.argv) > 1 else "."


async def main():
    os.makedirs(OUT, exist_ok=True)
    params = StdioServerParameters(command=sys.executable, args=["-m", "substance_painter_mcp"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            n = [0]

            async def call(tool, **kw):
                t = time.time()
                res = await s.call_tool(tool, kw)
                texts = [c.text for c in res.content if c.type == "text"]
                imgs = [c for c in res.content if c.type == "image"]
                for im in imgs:
                    n[0] += 1
                    ext = "jpg" if "jpeg" in im.mimeType else "png"
                    p = os.path.join(OUT, f"{n[0]:02d}_{tool}.{ext}")
                    with open(p, "wb") as f:
                        f.write(base64.b64decode(im.data))
                print(f"--- {tool} ({time.time() - t:.1f}s, {len(imgs)} image(s)): "
                      f"{(texts[0] if texts else '')[:900]}", flush=True)
                return json.loads(texts[0]) if texts and texts[0].startswith("{") else {}

            cap = await call("painter_capture_views",
                             views_json=json.dumps(["front_right", {"name": "right", "id": "side"}, "top"]),
                             source="mesh", mode="parts")
            await call("painter_capture_views",
                       views_json=json.dumps([{"name": "right", "id": "nose", "center": [0, 60, 600],
                                               "world_height": 500}]), labels=False)
            await call("painter_pick", view_id="nose", points_json=json.dumps([[0.894, 0.645], [0.2, 0.2]]))
            # a hatch panel outline with a rivet row, drawn on the nose view
            hatch = [[0.12, 0.66], [0.26, 0.66], [0.26, 0.76], [0.12, 0.76]]
            await call("painter_draw", view_id="nose", method="mask", layer_name="E2E drawn hatch",
                       width_px=2.5, fill_json=json.dumps({"basecolor": "#101010"}),
                       shapes_json=json.dumps([{"points": hatch, "closed": True,
                                                "rivets": {"spacing": 2.5, "offset": -1.6, "diameter_px": 2}}]))
            # a reference: the nose view image aligned onto the whole-jet side view
            side = next(v for v in cap.get("views", []) if v.get("view_id") == "side")
            print("side image", side.get("image"))


asyncio.run(main())
