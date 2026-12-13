# substance-painter-mcp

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
* **It finds materials.** Describe a surface and it searches your own library, free CC0
  libraries (Poly Haven, ambientCG) and Adobe's Substance 3D Assets store inside Painter,
  shows you pictures to choose from, and puts the pick on the model. Store downloads happen
  only after you OK that item.

Where it is behind:

* MCP Pro (paid) has many more tools (215 by its own count) and needs no plugin.
* `painter_exec` runs Python in a sandbox by default (Painter's API only, no files or
  processes), and can be turned off. The sandbox is a strong guard, not a proof; see
  [SECURITY.md](SECURITY.md).
* Tested only on Windows with Painter 12.2, on one project. A few features (UDIM tile
  names, stopping a running bake) are covered by tests but not yet checked in Painter.

## Results

Real outputs from Painter 12.2 on Windows, not mock-ups. Claude drove Painter through this
server; nothing was painted by hand. Most pictures are Painter's viewport; the livery and
line-repair pictures are the server's own render of the mesh. The test models were a jet
(two 2K texture sets) and a steel drum.

**Steel drum, nine editable layers.** Bare steel, blue paint on the body and lids, sun fade
on top, chipped edges, rust at the bottom, grime on the lid, a hazard label and a lot number.
The wear layers use Painter's own generators (edge wear, dirt, gradients), so their sliders
still work; the label and stencil are bitmap masks. Painter's viewport, captured by
`painter_capture_views`.

<img src="docs/img/results/drum.jpg" width="700" alt="Blue steel drum with chipped paint, rust and a hazard label, in Painter's viewport">

**Drawing on a view.** Left: a view of the nose. Right: the same view after drawing shapes on
the picture with `painter_draw` (outlines, a filled shape, a line with rivets and a brush
trace); each lands on the surface where it was drawn.

<img src="docs/img/results/draw-on-view.jpg" width="700" alt="Before and after drawing outlines and filled shapes on the jet's nose">

**Panel lines and rivets on the whole jet in one call** (`painter_line_mask`, about 16 s). The
lines come from plane sections and part boundaries, so they are tidy but are not the real
aircraft's panel layout.

<img src="docs/img/results/panel-lines.jpg" width="800" alt="Panel lines and rivet rows on the jet in Painter">

**A full livery from a layer document**: two-tone grey, radome, mottle, sun-faded patches,
panel lines, rivets, edge wear, dirt, exhaust soot, roundels and a serial number (18
layers). This is Painter's own computed base colour, exported with
`painter_surface_readback` and shown on the mesh. It is a plausible scheme, not a match for
any real aircraft.

<img src="docs/img/results/jet-livery.jpg" width="800" alt="The jet from top, side and bottom with a grey livery, panel lines and roundels">

**Line repair.** Panel lines traced from several views arrive in pieces. Top: before, with
loose ends circled (134 loose ends, 13 doubled runs). Bottom: after the automatic repair
(0 and 0).

<img src="docs/img/results/line-repair.jpg" width="600" alt="Tail panel lines before and after repair, loose ends circled in the before image">

**A native brush stroke** with pen pressure, sent to Painter's viewport as tablet input
(an early test on Painter's material ball).

<img src="docs/img/results/stroke.jpg" width="300" alt="A soft white pressure stroke on Painter's copper material ball">

## Requirements

* Substance 3D Painter 12
* Python 3.10+
* Tested on Windows only

## Install

```bash
git clone https://github.com/fnplain/substance-painter-mcp
cd substance-painter-mcp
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
      "command": "C:/path/to/substance-painter-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "substance_painter_mcp"]
    }
  }
}
```

For Claude Code:
`claude mcp add substance-painter -- C:/path/to/substance-painter-mcp/.venv/Scripts/python.exe -m substance_painter_mcp`

## First run

1. Open a project in Painter.
2. Ask Claude to run `painter_status` to check the connection, or
   `painter_run_smoke_tests` to check the whole setup (its one test edit is undone).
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
| `painter_events` / `painter_jobs` | Wait for bakes, exports and saves; run long work in the background |
| `painter_shader`, `painter_color_management`, `painter_viewport_settings` | Shader per texture set; ACES / sRGB view and colour conversion; exposure, environment rotation, post effects |
| `painter_symmetry`, `painter_selection` | Paint symmetry axis, plane offset and radial; what is selected, and select |
| `painter_screenshot` | See the result |
| `painter_paint_stroke`, `painter_paint_path` | Real brush strokes and paths |
| `painter_capture_views`, `painter_draw` | Draw on a view of the model and it lands on the model |
| `painter_surface_paint` | Paint from a description ([docs/SURFACE.md](docs/SURFACE.md)) |
| `painter_bake`, `painter_export` | Bake, and export every texture set with a ready-made profile (metal-rough, spec-gloss, Unreal, Unity, glTF), any Painter preset, or your own maps |
| `painter_export_presets` | List and read export presets, and save your own as a Painter preset (`.spexp`) on the shelf |
| `painter_export_mesh` | Export the mesh as FBX, OBJ, glTF / GLB (textures wired into the materials), USD, DAE or PLY |
| `asset_search`, `asset_apply` | Find a material for a described surface (your library, Poly Haven, ambientCG) and put it on the model |
| `painter_store_search`, `painter_store_item`, `painter_store_download` | Adobe's Substance 3D Assets store inside Painter: search, read an item and its cost, download only with your own yes in the client's prompt (credits are never spent on the model's say-so) |
| `painter_capabilities`, `painter_run_smoke_tests`, `painter_verify_undo` | What works on this machine; a test edit that is undone again and checked |
| `painter_workflow_record`, `painter_workflow_run`, `painter_workflows` | Record what was done as a named workflow and replay it elsewhere, with variables, a dry run, a trial run that undoes itself, and rollback on error |

## Tool profiles

Set `PAINTER_MCP_PROFILE` in the server's environment to send fewer tools to the model:

* `core`: 29 tools (layers, wear, screenshots, export, finding materials, selection)
* `texturing`: 77 tools (adds baking, channels, strokes, surface tools, export presets, mesh export, one layer's mask or content, Adobe's store, shaders, colour, display, symmetry, workflows, capabilities)
* `full` (default): all 98

## Workflows and the command line

Say "record this as *rusty trim*", work as usual, then "replay rusty trim on the Wings
texture set". Layers made during the recording are linked step to step, existing layers are
found by their path, and any recorded value can become a variable. A replay can be checked
first (`dry_run`), or tried and undone (`trial`), and is rolled back if a step fails.
Forgot to start a recording? "Save the last five calls as a workflow" works too.

`painter-cli` runs any tool, bridge op or workflow from a terminal or script, without an
MCP client:

```bash
painter-cli insert_layer name=Rust texture_set=Body
painter-cli run "rusty trim" texture_set=Wings --dry-run
```

Details, the file format and every option: [docs/WORKFLOWS.md](docs/WORKFLOWS.md).

## Safety

`painter_exec` is sandboxed by default and file arguments are checked. Set
`PAINTER_MCP_EXEC=off` to turn Python off, or `PAINTER_MCP_WRITE_ROOTS` to limit where
files may be written. Details in [SECURITY.md](SECURITY.md).

## More

The full tool list, settings and how it works are in [docs/REFERENCE.md](docs/REFERENCE.md).

MIT license, see [LICENSE](LICENSE).
