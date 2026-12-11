# painter-mcp-strokes

An MCP server that lets Claude (or any MCP client) work in **Adobe Substance 3D Painter**:
build layer stacks, add wear, paint brush strokes, draw on the model, bake and export.

Written by Claude (Anthropic's AI) in Claude Code, building on
[jwang47/substance-painter-mcp](https://github.com/jwang47/substance-painter-mcp).

## How it compares

Compared with the other Painter MCP servers we know of (judged from their READMEs, not run
here; details in [docs/COMPARISON.md](docs/COMPARISON.md)):

What it does that the others don't:

* **It paints.** Real brush strokes and Path-tool paths through Painter's own brush engine.
  Measured on Painter 12.2, strokes land within about half a texel at 1024 px.
* **Draw or describe, and it lands on the model.** Draw on a labelled view of the model, or
  describe layers ("grey above this line, wear on these edges, panel lines here") and they
  are placed on the mesh without breaks at UV seams.
* **Wear in one call.** `painter_add_wear` builds edge wear, dirt, rust, dust and so on as a
  normal Painter layer with its real sliders, instead of raw generator calls.
* **It checks its own work.** It can read back what Painter actually computed and say which
  layers don't look as planned.

Where it is behind:

* MCP Pro (paid) has many more tools (215 by its own count) and needs no plugin.
* No sandbox: `painter_exec` runs any Python. Fine on your own machine, not for sharing.
* Tested only on Windows with Painter 12.2, on one project. A few features (bake queue,
  mesh reload) are covered by tests but not yet checked in Painter.

## Requirements

* Substance 3D Painter 12
* Python 3.10+
* Tested on Windows only

## Install

```bash
git clone https://github.com/fnplain/painter-mcp-strokes
cd painter-mcp-strokes
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[surface]"   # macOS/Linux: .venv/bin/python
.venv/Scripts/python scripts/install_plugin.py
```

In Painter, run **Python > Reload Plugins Folder**, then tick `substance_painter_mcp_bridge`
under **Python > Plugins** (only needed once).

Add the server to your MCP client. For Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "substance-painter": {
      "command": "C:/path/to/painter-mcp-strokes/.venv/Scripts/python.exe",
      "args": ["-m", "substance_painter_mcp"]
    }
  }
}
```

For Claude Code:
`claude mcp add substance-painter -- C:/path/to/painter-mcp-strokes/.venv/Scripts/python.exe -m substance_painter_mcp`

## First run

1. Open a project in Painter.
2. Ask Claude to run `painter_status` to check the connection.
3. Ask for something, for example "show me the layer stack" or "add light edge wear to
   the hull".

Each tool call is one undo step, so Ctrl+Z in Painter undoes it.

Painter can stay behind other windows or minimised while it works; it just needs to be
running with a project open.

## Main tools

| Tool | What it's for |
| -- | -- |
| `painter_status` | Check the connection |
| `painter_layer_tree`, `painter_insert_layer`, `painter_set_fill`, `painter_add_effect` | Read and build layers |
| `painter_add_wear` | Edge wear, dirt, rust, dust and similar, as editable layers |
| `painter_screenshot` | See the result |
| `painter_paint_stroke`, `painter_paint_path` | Real brush strokes and paths |
| `painter_capture_views`, `painter_draw` | Draw on a view of the model and it lands on the model |
| `painter_surface_paint` | Paint from a description ([docs/SURFACE.md](docs/SURFACE.md)) |
| `painter_bake`, `painter_export_textures` | Bake and export |

## Tool profiles

Set `PAINTER_MCP_PROFILE` in the server's environment to send fewer tools to the model:

* `core`: 25 tools (layers, wear, screenshots, export)
* `texturing`: 53 tools (adds baking, strokes, surface tools)
* `full` (default): all 72

## More

The full tool list, settings and how it works are in [docs/REFERENCE.md](docs/REFERENCE.md).

MIT license, see [LICENSE](LICENSE).
