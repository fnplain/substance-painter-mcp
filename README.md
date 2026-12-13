# substance-painter-mcp

Let Claude texture in Substance 3D Painter while you keep modelling.

![From raw mesh to finished, re-marked receiver: the timelapse of one session](docs/media/timelapse.gif)

This is an MCP server that drives a running copy of Adobe Substance 3D Painter. Claude can
build and edit layer stacks, apply your own smart materials, paint real brush strokes, add
wear, bake and export, and then look at the result to check it. It works as a plugin inside
Painter, so there's no launch flag and no restart.

> "While it applies my pre-made smart material, I keep modelling the next attachment. When I
> come back the texture is done. I do a few finishing touches and export. That's 20–30
> minutes saved per model, and every layer is named properly."

## A real job

The brief was one sentence: *apply my `V2_area51(m4a1)` smart material to this new receiver,
make it match my finished M4A1, and change the marking for an early fixed-carry-handle
model.*

![Left: the smart material dropped on as-is. Right: after one session.](docs/media/before_after.png)

Dropping the smart material on as-is (left) gets you a flat, wrong-looking gun. Here's what
Claude did instead, without anyone touching Painter:

1. **Read the stack before changing it.** The material's masks were Polygon Fill
   selections, which are stored per face. On a different mesh they land on the wrong parts.
2. **Rebuilt those masks on the right faces.** It opened a copy of the original project,
   exported each mask, moved it onto the new mesh by 3D position, and put it back into the
   same layers under the same names.
3. **Matched the scale.** Painter sizes triplanar patterns by the mesh's bounding box. The
   new receiver is 2.7× smaller than the rifle the material was made on, so every grain and
   checker came out too fine. It measured that and corrected all 20 fills.
4. **Changed the marking.** `M4A1 CARBINE` became `XM4A1 CARBINE`, reusing the original
   engraved letters and drawing only the new X.
5. **Checked its work.** It compared the new texture with the original texel by texel and
   rendered both guns side by side before saving.

<img src="docs/media/marking_original_vs_new.png" width="700" alt="The engraved marking, original on the left and the new XM4A1 line on the right">

That session also turned up the bugs and missing tools fixed in the latest release: Polygon
Fill masks are now flagged when you insert a smart material, the bounding-box scale is
reported and can be compensated in one call, and a single mask or layer can be exported as
an image.

## What it's good at

* **Your materials, on new meshes.** Smart materials go on with warnings for anything tied to
  the old mesh (painted masks, paint layers) and for a different mesh size. Give it the
  source mesh's size and `match_scale` rescales the triplanar tiling in the same call.
* **It sees what it did.** Labelled views of the model, viewport screenshots and read-backs
  of the textures Painter computed, so it can correct course instead of guessing.
* **Real painting.** Brush strokes and Path-tool paths through Painter's own brush engine,
  with pressure. Or draw on a picture of the model, or describe the layer ("panel lines
  here, grey above this line") and it lands on the mesh without seams.
* **Wear in one call.** Edge wear, scuffs, dirt, grime, dust, rust, stains and sun fade, as
  normal generator layers with their real sliders.
* **Safe to let loose.** Every call is one undo step. `painter_batch` groups many edits into
  one Ctrl+Z, with a dry run that shows the layer diff first. Closing or switching projects
  won't throw away unsaved work unless you say so.
* **Materials from anywhere.** One search across your library, Poly Haven, ambientCG and
  Adobe's Substance 3D Assets store (downloads only after you approve).
* **Clean hand-off.** Named layers, audits for leftovers, and exports for Unreal, Unity,
  Godot, glTF or any Painter preset, with every file checked, bit depth included.
* **Repeatable.** Record a session as a workflow and replay it on the next model, or run any
  tool from a script with `painter-cli`.

<table>
<tr>
<td><img src="docs/img/results/drum.jpg" alt="Blue steel drum with chipped paint, rust and a hazard label"></td>
<td><img src="docs/img/results/panel-lines.jpg" alt="Panel lines and rivet rows on a jet"></td>
<td><img src="docs/img/results/draw-on-view.jpg" alt="Shapes drawn on a view of the jet's nose, landing on the surface"></td>
</tr>
<tr>
<td>A steel drum in nine editable layers.</td>
<td>Panel lines and rivets on a whole jet in one call.</td>
<td>Drawn on a view, painted on the model.</td>
</tr>
</table>

## Install

You need Substance 3D Painter 12 and Python 3.10+. It's tested on Windows with Painter 12.2.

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

1. Open a project in Painter. It can stay minimised or behind other windows.
2. Ask Claude to run `painter_status`, or `painter_run_smoke_tests` to check the whole setup
   (its one test edit is undone again).
3. Ask for something: "show me the layer stack", "add light edge wear to the hull", "apply
   my rusty trim smart material to the new mesh".

Ctrl+Z in Painter undoes any single call.

## Tools

The ones you'll meet most:

| Tool | For |
| -- | -- |
| `painter_layer_tree`, `painter_inspect_layer`, `painter_insert_layer`, `painter_set_fill`, `painter_add_effect` | Read and build layers |
| `painter_insert_smart_material`, `painter_scale_projections` | Apply a smart material; fix triplanar tiling after a mesh change |
| `painter_add_wear` | Wear and grime as editable layers |
| `painter_batch`, `painter_undo` | Many edits as one undo step, with a dry run |
| `painter_screenshot`, `painter_capture_views`, `painter_surface_readback` | See the result |
| `painter_paint_stroke`, `painter_paint_path`, `painter_draw`, `painter_surface_paint` | Paint strokes, draw on a view, paint from a description ([docs/SURFACE.md](docs/SURFACE.md)) |
| `painter_bake`, `painter_export`, `painter_export_layer` | Bake; export every set; export one mask or layer as an image |
| `painter_open_project`, `painter_project_file` | Open, switch and close projects without losing unsaved work |
| `asset_search`, `asset_apply` | Find a material and put it on the model |
| `painter_workflow_record`, `painter_workflow_run` | Record and replay a workflow ([docs/WORKFLOWS.md](docs/WORKFLOWS.md)) |

There are 100 tools in all. To send fewer to the model, set `PAINTER_MCP_PROFILE`:

* `core`: 29 tools (layers, wear, screenshots, export, finding materials, selection)
* `texturing`: 78 tools (adds baking, strokes, surface tools, layer export, presets, store, display, workflows)
* `full` (default): all 100

Everything outside the profile is still reachable through `painter_call`. The full list and
every setting are in [docs/REFERENCE.md](docs/REFERENCE.md).

## How it compares

| | This server | MCP Pro for Painter | Other open-source servers |
|---|---|---|---|
| Price | Free, MIT | Paid ($15) | Free |
| Connects through | Plugin inside Painter | Remote scripting (launch flag) | Mixed |
| Tools | 100 | 215 | about 30 to 86 |
| Native brush strokes and paths | ✓ | ✗ | ✗ |
| Paint by description, seam-free | ✓ | ✗ | ✗ |
| Wear presets with real sliders | ✓ | ✗ | ✗ |
| Reads back what Painter computed | ✓ | ✗ | capture only |
| One undo step per call, batch dry run | ✓ | ✓ | partly |
| Record and replay workflows | ✓ | ✓ | ✗ |

MCP Pro covers more of Painter's API; this server goes further on what an agent needs to
finish a texture alone: seeing the result, painting precisely and undoing safely. The other
servers were judged from their public pages, not run here. Details and sources are in
[docs/COMPARISON.md](docs/COMPARISON.md).

## Safety

`painter_exec` runs Python in a sandbox by default (Painter's API only, no files or
processes). File arguments are checked against allowed folders. Set `PAINTER_MCP_EXEC=off`
to turn Python off, or `PAINTER_MCP_WRITE_ROOTS` to limit where files may be written. The
sandbox is a strong guard, not a proof; see [SECURITY.md](SECURITY.md).

## Status

Tested on Windows with Painter 12.2, on a handful of projects. A few features (UDIM tile
names, stopping a running bake, some of the newest export checks) are covered by tests but
not yet checked in Painter. Bug reports with a repro are very welcome.

Built with Claude Code, starting from
[jwang47/substance-painter-mcp](https://github.com/jwang47/substance-painter-mcp).
MIT license, see [LICENSE](LICENSE).
