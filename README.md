# painter-mcp-strokes

An MCP server that lets an AI assistant (Claude, or any MCP client) work in **Adobe
Substance 3D Painter**: read and build layer stacks, add wear, paint real brush strokes,
draw on the model from a picture of it, bake and export.

<p align="center">
  <img src="docs/img/thanks-claude.gif" alt="Claude's little orange pixel mascot hopping: thank you, Claude!" width="380">
</p>

## Who made this

To be clear up front: the code and docs added in this fork were written by **Claude**,
Anthropic's AI model, working in Claude Code. fnplain asked for the features and directed
the work. It builds on
[jwang47/substance-painter-mcp](https://github.com/jwang47/substance-painter-mcp) by Jiahua
Wang (MIT), which supplied the plugin bridge, baking and the first set of tools.

## What it does

* **Layers**: read the stack, add fill layers, effects, masks and smart materials, tune
  generator sliders, undo.
* **Wear**: edge wear, dirt, grime, dust, rust, sun fade and more as normal Painter layers
  whose sliders you can still move afterwards.
* **Brush strokes**: real strokes and Path-tool paths with Painter's own brush engine, at
  UV or world positions (about half a texel off at 1024 px, measured).
* **Look and draw**: labelled views of the model; point at a spot on a view and draw lines,
  filled shapes or rivet rows exactly there.
* **Paint by description**: a JSON "layer document" (panel lines here, grey above this
  plane, wear on these edges) turned into layers, then read back and checked.
* **Bake and export**, including packed exports for Unreal, Unity, Godot and glTF.

What it doesn't do, and how it compares with other Painter MCP servers:
[docs/COMPARISON.md](docs/COMPARISON.md).

## Requirements

* Substance 3D Painter 12 (checked on 12.1 and 12.2).
* Python 3.10 or newer for the server. Painter ships its own Python at
  `<Painter install>/resources/pythonsdk/python.exe` if you have none.
* Tested on Windows only. macOS and Linux may work but nobody has tried them.

## Install

**1. Get the code and install the server**

```bash
git clone https://github.com/fnplain/painter-mcp-strokes
cd painter-mcp-strokes
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[surface]"    # macOS/Linux: .venv/bin/python
```

`[surface]` adds numpy, scipy and Pillow, which the drawing and paint-by-description tools
need. Without it the plain layer tools still work.

**2. Install the Painter plugin**

```bash
.venv/Scripts/python scripts/install_plugin.py
```

This copies the bridge plugin into `Documents/Adobe/Adobe Substance 3D Painter/python/plugins/`
(OneDrive-redirected Documents folders are found too).

**3. Turn the plugin on in Painter (once)**

In Painter: **Python > Reload Plugins Folder**, then tick `substance_painter_mcp_bridge`
under **Python > Plugins**. Painter remembers this. The log window should show:

```
[substance-painter-mcp] listening on 127.0.0.1:60043
```

If you'd rather skip the menu step, install with `--startup` instead; the plugin then
always loads, but has no on/off tick box.

**4. Add the server to your MCP client**

For Claude Desktop, add this to `claude_desktop_config.json` (use your own path):

```json
{
  "mcpServers": {
    "substance-painter": {
      "command": "C:/path/to/painter-mcp-strokes/.venv/Scripts/python.exe",
      "args": ["-m", "substance_painter_mcp"],
      "env": { "PAINTER_MCP_PROFILE": "texturing" }
    }
  }
}
```

For Claude Code: `claude mcp add substance-painter -- C:/path/to/painter-mcp-strokes/.venv/Scripts/python.exe -m substance_painter_mcp`

Restart the client after editing its config.

## First run

1. Start Painter and open a project (or let the assistant create one from a mesh).
2. Ask the assistant to call `painter_status`. It tells you whether Painter is reachable,
   and is the first thing to try whenever something fails.
3. Try a few plain requests, for example:
   * "Show me the layer stack."
   * "Add a dark grey base fill, then light edge wear on the hull only."
   * "Capture the front and top views, then draw a red stripe along the top of the
     fuselage."
   * "Take a screenshot so we can see the result."

Each tool call is one undo step, so Ctrl+Z in Painter (or `painter_undo`) takes back
anything you don't like.

## Painter can stay in the background

You don't need to watch Painter while it works. It can sit behind other windows or be
minimised (checked on Windows): screenshots and views are drawn by Painter into a bitmap
instead of being grabbed from the screen, and a minimised Painter is restored behind your
other windows for a capture or stroke and minimised again. Painter does need to be running
with a project open, and its 3D view must be showing (not 2D only).

## The main tools

| Tool | What it's for |
| -- | -- |
| `painter_status` | Is Painter there? Start here. |
| `painter_layer_tree`, `painter_find_layers`, `painter_inspect_layer` | Look at the layer stack. |
| `painter_insert_layer`, `painter_set_fill`, `painter_add_effect`, `painter_set_layer` | Build and change layers, fills, masks and effects. |
| `painter_add_wear` | Edge wear, dirt, rust, dust, sun fade and so on, as editable layers. |
| `painter_get_parameters`, `painter_set_parameters` | See and move a generator's sliders. |
| `painter_screenshot` | See what Painter shows, so the assistant can check its own work. |
| `painter_capture_views`, `painter_pick`, `painter_draw` | Labelled views of the model; draw on a view and it lands on the model. |
| `painter_paint_stroke`, `painter_paint_path`, `painter_set_brush` | Real brush strokes and paths. |
| `painter_surface_paint`, `painter_surface_build`, `painter_surface_readback` | Paint from a layer document, as baked masks or native layers, and check Painter's real result. See [docs/SURFACE.md](docs/SURFACE.md). |
| `painter_line_mask` | Panel lines and rivets as a crisp mask, a whole aircraft in seconds. |
| `painter_bake`, `painter_export_textures`, `painter_export_engine` | Bake mesh maps, export textures. |
| `painter_undo`, `painter_batch` | Undo; several changes as one step, with a dry run. |
| `painter_list_ops`, `painter_call` | Anything without its own tool. |

## Tool profiles

Every tool's description is sent to the model with each request, so fewer tools means less
context used. Pick a set with `PAINTER_MCP_PROFILE`:

| Profile | Tools | Good for |
| -- | -- | -- |
| `core` | 25 | Layers, fills, wear, screenshots, export. |
| `texturing` | 53 | `core` plus baking, brush strokes, the surface tools and assets. |
| `full` (default) | 72 | Everything, including camera, views and drawing, line masks, audit and `painter_exec`. |

`PAINTER_MCP_TOOLS=painter_draw,painter_capture_views` adds named tools on top of a
profile. Tools outside the profile can still be reached through `painter_call`.

Other settings: `SP_MCP_BRIDGE_PORT` (default `60043`), `SP_MCP_BRIDGE_HOST` (default
`127.0.0.1`) and `SP_MCP_BRIDGE_TIMEOUT` (seconds, default `600`). The plugin only listens
on localhost and can run any Python inside Painter (`painter_exec`), so don't expose the
port to a network.

## Limits worth knowing

* `painter_set_brush` sets size, flow, colours and material values, but can't pick brush,
  alpha or material presets from the shelf yet; choose those in Painter.
* Brush strokes can be caught by geometry in front of the target (deep cavities,
  overlapping parts). `painter_line_mask` and the surface tools build masks from the mesh
  instead, so they don't have that problem.
* Only one bake runs at a time.
* Known problems and how they were fixed are logged in [docs/ERRORS.md](docs/ERRORS.md).

## More detail

* [docs/REFERENCE.md](docs/REFERENCE.md): the previous, longer README (how strokes are
  placed, line masks, the full tool list, the wire protocol, development).
* [docs/SURFACE.md](docs/SURFACE.md): the paint-by-description engine.
* [docs/api-findings.md](docs/api-findings.md): what was checked against Painter's API.

Tests run without Painter: `.venv/Scripts/python -m pytest`.

## License

MIT, see [LICENSE](LICENSE). The original copyright notice from the upstream project is
kept.

The animation above is fan art of Claude's little orange mascot, drawn pixel by pixel with
a short Pillow script ([docs/img/make_thanks.py](docs/img/make_thanks.py)). It isn't an
official Anthropic asset, and Claude and Anthropic are Anthropic's trademarks.
