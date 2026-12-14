# Reference (the previous, longer README)

An MCP server for driving **Adobe Substance 3D Painter** conversationally — bake mesh maps,
stack smart materials, and tune generator parameters by talking to the app instead of
guessing weights and re-baking.

Built for look-dev iteration, where weathering is authored by taste against a reference
rather than by fixed numbers.

## Requirements

* **Substance 3D Painter 12.x** (developed against 12.1.1 / Python API 0.3.5), running
* **Python 3.10+** for the MCP server

Windows, macOS and Linux. No launch flags and no `--enable-remote-scripting` — Painter can
be started normally. If you have no Python installed, Painter bundles a complete CPython
3.13 at `<install>/resources/pythonsdk/python.exe` that works fine.

## Native brush strokes and paths (private fork addition)

Painter's Python API cannot paint, so this fork paints the way a pen tablet does:
the bridge plugin sends `QTabletEvent`s (with pressure) straight to Painter's 3D
viewport widget from inside Painter's own Qt event loop. Painter's brush engine
does the painting, so the result is ordinary paint on a paint layer or mask, with
the current brush, alpha, material, symmetry and undo. The OS mouse is never used.

Precision comes from the camera, not from guessing pixels. For each part of a
stroke the camera is switched to orthographic, pointed straight down the surface
normal and centred on the stroke, so the world-to-pixel mapping is exact. UV and
world points are mapped onto the surface through an exported copy of the mesh
(`meshindex.py`, pure Python). The user's camera is restored afterwards.

Measured on Painter 12.2 by exporting the base colour and checking pixels: strokes
land within about half a texel at 1024px (median 0.3 to 0.6 px off), and Path-tool
vertices within 1 px.

| Tool | What it does |
| -- | -- |
| `painter_paint_stroke` | Native strokes through UV, world or screen points, with per-point pressure. A few control points are smoothed into a curve that follows the surface. Splits at UV seams and where the surface turns. |
| `painter_paint_path` | An editable Path-tool path (paint along, filled, ribbon, erase, smudge) through UV or world vertices; optional `close`. |
| `painter_set_brush` / `painter_get_brush` | Tool, size, flow, stroke opacity, spacing, colours and material sliders (Roughness, Metallic, Height, ...). |
| `painter_surface_lookup` | UV or world points to surface position and normal, to check points before painting. |
| `painter_get_camera` / `painter_set_camera` | Read or set the viewport camera. |

Coordinates: UV (0,0) is the bottom-left of the texture and (1,1) the top-right.

Notes and limits:

* Painter must be running with a project open, but its window can sit behind other
  windows or be minimised while you work (Windows): captures ask the window to draw
  itself (PrintWindow), and a minimised Painter is restored behind your windows for a
  capture or stroke and minimised again. The 3D view must be the active view (not 2D-only).
* Geometry in front of the target along its normal can catch the stroke (deep
  cavities, overlapping shells).
* The mesh is re-exported when the project changes; pass `refresh_mesh` to
  `painter_surface_lookup` after reloading a mesh in the same project.
* Brush, alpha and material presets from the shelf are not set yet; choose them
  in Painter, or use `painter_set_brush` for the values.

`scripts/e2e_mcp.py` paints a test smiley and a closed path through a real MCP
client session. `tests/test_meshindex.py` covers the maths.

## Seeing the model and drawing on what you see (private fork addition)

The loop an LLM uses to paint accurately:

1. `painter_capture_views` returns an image: labelled orthographic views
   (front, right, top, three-quarter, close-ups on any point or part) with a
   0..1 grid, part names and an axis legend. Source "viewport" is Painter's
   real render (the window is held on top for about a second per view, with
   a check that nothing covered it); "mesh" is a built-in render coloured by
   part or texture set that never touches the screen.
2. `painter_pick` turns [x, y] on a view into the exact surface point,
   normal, UV, texture set and part (ray cast against the mesh).
3. `painter_draw` takes shapes in a view's coordinates and puts them on the
   model exactly where they are in the image: lines and outlines, filled
   regions (markings, painted panels), rivet rows, as a crisp mask or as
   native brush strokes painted in that view's camera. It returns a check
   image of the same view.
4. `painter_add_reference` aligns a reference image (blueprint, panel
   diagram, photo) to a view from 2+ matching points and shows the overlay;
   `painter_draw` shapes with `ref_id` are then given in the reference's own
   coordinates, so tracing a diagram lands on the model.

Views persist (by id) across calls and plugin reloads.

## Panel lines, rivets and other line-work masks (private fork addition)

`painter_line_mask` builds line work on the 3D mesh and bakes it into a black
and white mask on a fill layer (lines white, everything else exactly black).
One call does a whole aircraft:

```json
[
  {"type": "sections", "axis": "z", "spacing": 60, "group": "Fuselage",
   "rivets": {"spacing": 4.5, "offset": [2.2, -2.2], "diameter_px": 1.8}},
  {"type": "sections", "axis": "y", "spacing": 45, "group": "Fuselage"},
  {"type": "edges", "kind": ["group_boundary", "open_boundary"], "min_length": 8}
]
```

How it works:

1. **Line sources** (`geometry.py`): plane sections (frames and stringers),
   mesh edges (group/material/open boundaries, sharp edges, UV seams) and free
   polylines in world or UV space, all as surface chains with exact UVs.
2. **Outer skin only** (`visibility.py`): each line sample is ray-cast over the
   hemisphere above it; parts that see little sky (cockpit tub, intake ducts,
   inner faces) are dropped.
3. **Rivets**: rows along any chain, offset sideways along the surface.
4. **Rasterize in UV** (`uvmask.py`): antialiased QPainter lines with round
   caps at texture resolution. Widths are in world units (converted per island
   with the local texel density) or in texels. Every piece is clipped to its own
   UV island, so nothing bleeds across the atlas.
5. **Layer** (`panels.py`): a fill layer with a black mask and a fill effect
   holding the bitmap, one per texture set. Pass `layer_uids_json` to update
   the same layers on later runs.

Measured on a 40k-triangle fighter, two 2K texture sets, 48 m of lines and
7,700 rivets: about 16 s in total (geometry under 1 s, exterior test about 8 s
on first use and cached afterwards, rasterizing about 4 s). The same line work
painted with native brush strokes takes about 12 s per metre of line (about
10 minutes for the jet) and is blocked by parts in front of the surface; the
Path tool takes about 40 s per metre. Native strokes stay the right tool for
hand-painted, pressure-driven work; masks of line work should use
`painter_line_mask`.

Note: world units are Painter's scene units, the units the mesh was imported in:
centimetres for an FBX mesh, so 100 x Blender's metres (a 2 m part spans 200). This
holds for line widths and spacing, camera positions, and the `center` / `world_height`
of `painter_capture_views` and `painter_set_camera`. `painter_get_camera` reports the
mesh's bounding box (`mesh.bbox_min` / `bbox_max`) in the same units. Painter's
`Camera.orthographic_height` is in units of the scene's bounding radius, not world
units; `painter_get_camera` reports `world_height` and `painter_set_camera` accepts it.
In `painter_capture_views`, `world_height` / `world_width` name the area to show whole:
Painter's viewport can be portrait (e.g. 840 x 1281), where the width is the limiting side,
so the view zooms out until the width fits too. Each view reports `visible_world`, and
`camera_adjusted` when Painter applied the camera differently (pitch limited, zoom
clamped); the view then follows what Painter shows, so picks still match the image.

## Finding materials: your library, free CC0 libraries, Adobe's store (private fork addition)

Ask for a surface in words and the model picks, downloads and applies a material:

```
asset_search("worn olive drab painted metal")   -> ranked candidates + a numbered thumbnail sheet
asset_download("ambientcg:Metal027", "2k")       -> verified files in the cache (Painter can be closed)
asset_apply("ambientcg:Metal027")                -> one fill layer per texture set, triplanar, tiled to the model
```

| Tool | What it does | Needs Painter |
| -- | -- | -- |
| `asset_search` | Ranks candidates from your own library (Painter's library folders, where its Substance 3D Assets window downloads to; earlier downloads; `.sbsar` / `.spsm` in Downloads; Painter's shelf when it is running), Poly Haven and ambientCG, and returns a contact sheet of thumbnails so the choice is made by looking. Adds a link to the same search in Adobe's catalogue. | no |
| `asset_download` | Fetches a Poly Haven or ambientCG asset at a chosen resolution (jpg maps, 16-bit png height, `.sbsar` when ambientCG has one), checks size and md5, refuses oversized downloads and unknown hosts, writes an `asset.json` describing the maps. `to_painter_library=True` also copies it into Painter's `materials/`, `textures/` or `environments/` folder so it is on the shelf next start. | no |
| `asset_apply` | Imports and applies: bitmap maps become a fill (base colour, roughness, metallic or 0, normal in the project's format; height and AO on request), an `.sbsar` becomes the fill's material, a smart material is inserted, an HDRI becomes the environment. Tiling is worked out from the model's size and the material's real tile size (`tile_m`; 2 m assumed if unknown) unless `scale` is given; `position` puts it on top, at the bottom (under existing work) or above / below a layer. It waits until Painter has computed the result and notes texture-set channels (Height, AO) the material cannot use. | yes |
| `asset_library` | The folders searched and the assets downloaded so far. | no |
| `painter_store_search` | Searches Adobe's Substance 3D Assets store **inside Painter's own Assets window** (signed in as you), by relevance, optionally by type and category, and returns the result names with a picture of the results grid. A check mark flags items you already have. | yes (any window state) |
| `painter_store_item` | Reads one store item: title, category, keywords, technique, format, size, what the Download button says and any price or credit wording, plus a preview picture and a `quote`. Clicks nothing. | yes |
| `painter_store_download` | Presses that item's Download button once, through Painter's own downloader (Painter then puts it on its "your_assets" shelf), and reports the shelf resource for `asset_apply`. The person decides, not the model: when the MCP client can show a confirmation prompt (MCP elicitation), the person is asked there and their answer decides. An item that shows a price or credits is downloaded only after the person ticks "spend" in that prompt; on a client without prompts it is refused. The page must still match the `quote` they saw. See [Store downloads and credits](#store-downloads-and-credits). | yes |
| `painter_store_status` | Whether the Assets window is there, loaded and signed in, plus the downloads it started. | yes |

Sources and rules:

* **Poly Haven and ambientCG** are CC0 and have public APIs that allow this use; Poly Haven
  asks for a credit line, which results carry (`"credit"`).
* **Adobe Substance 3D Assets** has no public API, and Adobe's General Terms (6.6) allow
  access only through interfaces Adobe provides. So the `painter_store_*` tools never call
  Adobe's servers themselves: they drive the store page in Painter's own Substance 3D Assets
  window, the way you would. They search with the window's own search box, read the page
  and press its Download button. They never read cookies, tokens or account details.
  Collection and Texturing plans have had unmetered access since January 2025 (no credits).
  Other plans may show a cost on the item. The tools report it, and only your own answer
  in the client's confirmation prompt can spend it (below). With Painter closed, `asset_search` gives a link to
  the same search on Adobe's site instead.
* Painter must be running for the store tools, but it can stay behind other windows. The
  Assets window is opened for the action and closed again unless `keep_window_open` is set.
* Nothing here buys anything.

### Store downloads and credits

Whether a store download may spend Adobe credits is not the model's call. The gate is in
code the model cannot reach:

* **The person answers, not the model.** `painter_store_download` asks the person in an
  MCP confirmation prompt (elicitation) that the client shows to them directly. For an item
  with a price or credits the prompt says "Spend <cost> on <item>?" and only a ticked yes
  spends. A client without confirmation prompts can still download free items after the
  person's OK in the chat (`person_approved=true`), but never an item that shows a cost.
* **One-time permit.** The tool then gives the bridge client a permit for that one item
  and that exact page `quote`, valid for 5 minutes and used up by the first download. The
  bridge client refuses `store.download` without one, and refuses any other operation whose
  parameters mention `store.download` (so `painter_call`, `painter_batch`, `bridge.batch`
  and `jobs.start` cannot reach it).

Settings the person can tighten (an unknown value for the two MCP server variables counts as the strictest):

| Variable | Where | Default | Meaning |
| -- | -- | -- | -- |
| `PAINTER_MCP_STORE_DOWNLOADS` | MCP server | `ask` | `ask`: prompt, or the person's OK in chat for free items when the client has no prompts. `confirm`: only the prompt counts. `off`: no store downloads |
| `PAINTER_MCP_STORE_SPEND` | MCP server | `confirm` | `confirm`: an item with a cost needs a yes in the prompt. `never`: such items are always refused |
| `SP_MCP_BRIDGE_STORE_DOWNLOADS` | Painter | | `off`: the plugin refuses every store download, whatever connects to it |
| `SP_MCP_BRIDGE_STORE_SPEND` | Painter | | `never`: the plugin refuses any item that shows a cost, whatever connects to it |

**Limits.** The default exec mode (`PAINTER_MCP_EXEC=restricted`) keeps Qt and the web
view away from `painter_exec`, so it cannot reach the store page. With
`PAINTER_MCP_EXEC=full` a model can run any Python inside Painter and click the store page
itself, past every check above; keep `full` off if you rely on this gate. Another program on your computer that talks
to the bridge port directly skips the MCP server's permit; the Painter-side variables still
stop its `store.download` calls.

`scripts/e2e_assets.py` runs search, download and (with `--apply`) apply against the real
services and a running Painter.

## Export, saved export presets, mesh export and project settings (private fork addition)

Export every texture set in one call and get the written files checked:

```
painter_export()                                        -> PBR metal-rough for every texture set
painter_export(preset="pbr_spec_gloss", file_format="tga")
painter_export(preset="PBR Metallic Roughness")        -> any Painter preset, by name or URL
painter_export(maps_json=[{"file": "$textureSet_ORM",
               "channels": {"R": "mesh:ambient_occlusion", "G": "roughness", "B": "metallic"}}])
painter_export_presets("save", name="Studio ORM", maps_json=[...])   -> a real preset on the shelf
painter_export_mesh("C:/out/crate.glb", textures=True)  -> one file, textured in any glTF viewer
```

| Tool | What it does |
| -- | -- |
| `painter_export` | Exports every texture set (or some) with a profile, any Painter preset, or maps you list. Profiles are built from the channels each set really has: `pbr_metal_rough`, `pbr_spec_gloss` (from a spec-gloss set, or converted from metal-rough), `unreal`, `unity_urp`, `unity_hdrp`, `godot`, `gltf`, `document_channels`, `mesh_maps`. Size, format, bit depth (checked against the format), padding (infinite, passthrough, transparent, colour, diffusion), dilation, dithering, UDIM tiles, a subset of the preset's files, shader parameters. `dry_run` lists what Painter would write. Returns the files per set, missing or empty files, channels a set lacks, and a bit-depth check of every written PNG / TIFF / EXR header. |
| `painter_export_presets` | `list` Painter's presets and the profiles; `show` one in the same form `maps_json` takes, so it can be copied and edited; `save` writes a real Painter `.spexp` onto your shelf (and optionally a file to share), only after Painter has read it back correctly in this session; `read` a `.spexp` file; `remove` a preset saved here (moved to the data folder, not deleted); `calibrate` (opt-in, see below). |
| `painter_export_mesh` | Mesh export to FBX, OBJ, glTF, GLB, USD, DAE or PLY: base, triangulated or tessellated (with the shader's displacement). With `textures` (glTF / GLB), each texture set is exported in the glTF layout and wired into the matching material; `.glb` packs mesh and textures into one file. Lists every file written. |
| `painter_export_layer` | One layer as images. `part="mask"`: the mask as Painter computes it (background, effects, painted strokes), carried through a grey linear channel so nothing is colour-encoded; grey = mask, alpha = UV islands; png 16 by default; coverage, painted fraction, min, max and uniform. The channel may still encode the mask (Height writes 0 as mid-grey), so the same path is also exported fed a uniform black and white mask: the statistics are decoded with that measurement and PNG files rewritten with the mask values (`decoded`); `probe_mask` in `painter_inspect_layer` claims nothing about paint when the measurement fails. `part="content"`: the layer's own channels with straight alpha, rendered over black and white with everything else hidden and matted in linear space. The matte fill sits outside every group, so coverage is what the layer changes in the result (an empty layer reads 0; parent masks and opacity scale it), and small renders of the matte alone measure how each channel writes 0 and 1 before matting. The probes (anchor point, fills, hidden layers) are undone afterwards and the result confirms the stacks match the start. Painter still marks the project modified (`marked_modified`), and the undone probes stay on its redo side until the next edit: `painter_undo` redo stops before them, Painter's own Redo would bring them back. Refused inside a batch. |
| `painter_create_project` | Project settings at creation: normal map format, tangent space (per vertex / per fragment), UDIM workflow, resolution, unit scale, cameras, auto-unwrap (seams, islands, packing, margin, orientation, UV tile count or texel density), USD and glTF import options, mesh maps to import, export and save folders. |
| `painter_project_file` | `reload_mesh` takes the same auto-unwrap and USD options. |
| `painter_jobs` | `kind="export"` and `kind="export_mesh"` run these in the background. |

How saving a preset works. Painter's API can import an export preset but has no call to
write one, so the server writes the `.spexp` itself. The format is Painter's private binary
serialisation; it was decoded from presets Painter wrote, and the encoder reproduces those
files byte for byte. A saved preset contains only values seen in those files: the layout
Painter 10.1 and later write, channel sources as numeric ids of the kinds Painter uses, and
no bit depth (the format's default; pass `bit_depth` when exporting with it). Before the
file goes onto a shelf or to `path`, Painter reads it in this session, and it is saved only
if Painter reads exactly what was asked. Each such read is journalled on disk first
(`$PAINTER_MCP_DATA` or `~/.substance_painter_mcp/`): if Painter ever dies while reading a
file written here, the next call says so, and saving stays off for that Painter version
until you pass `force`.

On Painter 12.2 a saved preset can hold every channel, baked mesh map and converted
(`virtual:`) map: their ids were measured live and ship with the server. On other versions,
without calibration, it can hold base colour, metallic, roughness, opacity, emissive, diffuse,
specular, glossiness, user0, user1, ambient occlusion, the baked ambient occlusion map and
converted maps. `painter_export_presets(action="calibrate")` is opt-in and finds the other
channels and mesh maps. It feeds Painter one-map test presets,
one per call, for the session only, and reads them back. It refuses while the project has
unsaved changes, because a test preset Painter cannot handle could crash it. A probe
Painter stopped on is recorded and never sent again.

Limits, honestly:

* A saved preset has one source per channel, fills R, G and B, and cannot hold `black` or
  `white`. Inline maps in `painter_export` have none of these limits.
* Painter's API exports meshes as .usd, .obj, .fbx, .dae, .ply and .gltf. `.glb` is packed
  here from Painter's glTF. Painter writes no textures into a mesh file, so for FBX, OBJ
  and USD export the textures with `painter_export` next to it. glTF / GLB textures are
  wired to materials by name (exact, then case and punctuation folded); unmatched ones are
  reported. UDIM texture sets cannot go into one glTF material.
* `project_workflow` (UDIM) is fixed when the project is created. Unit scale and the USD /
  glTF options apply only to those mesh formats.

## Install

### 1. Install the bridge plugin into Painter

```bash
python scripts/install_plugin.py
```

This copies `painter_plugin/substance_painter_mcp_bridge` into Painter's user plugin
folder, `<Documents>/Adobe/Adobe Substance 3D Painter/python/plugins/`. On Windows the
Documents location is read from the shell-folder registry, so OneDrive redirection and
moved Documents folders are handled; pass `--plugins-dir` to override.

Use `--link` to symlink instead of copy while developing (needs Developer Mode or an
elevated shell on Windows), and `--uninstall` to remove it.

### 2. Enable it in Painter

**Python → Reload Plugins Folder**, then tick `substance_painter_mcp_bridge` under
**Python → Plugins**.

> **This step is required.** Painter treats everything in `python/plugins/` as an
> *optional component*: modules are discovered but not started until enabled. Only
> `python/startup/` loads automatically. Painter remembers the choice, so this is
> one-time — but a fresh install that skips it will simply never open the port.

Prefer no UI step? `python scripts/install_plugin.py --startup` installs into
`startup/` instead, which always loads, at the cost of losing the on/off toggle.

Either way the log window should show:

```
[substance-painter-mcp] listening on 127.0.0.1:60043
```

### 3. Install the MCP server

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[surface]"     # .venv/bin/python on macOS/Linux; [surface] adds numpy, scipy, Pillow for the surface engine
```

### 4. Register it with your MCP client

```json
{
  "mcpServers": {
    "substance-painter": {
      "command": "C:/Users/you/code/substance-painter-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "substance_painter_mcp"]
    }
  }
}
```

Then call `painter_status` — it distinguishes "Painter isn't running" from "that
operation was invalid", so it's the right first thing to try when something fails.

### Configuration

| Variable | Default | Meaning |
| -- | -- | -- |
| `SP_MCP_BRIDGE_HOST` | `127.0.0.1` | Bind/connect address |
| `SP_MCP_BRIDGE_PORT` | `60043` | Bridge port |
| `SP_MCP_BRIDGE_TIMEOUT` | `600` | Client socket timeout, seconds. A call that times out is not sent again (Painter may still be running it) |
| `SP_MCP_STACK_WATCH` | `1` | Set in **Painter's** environment: `0` turns off the before / after check that reports layers and effects a call removed without targeting them (`unexpected_removals`) |
| `PAINTER_MCP_PROFILE` | `full` | Tool set the model sees: `core` (29 tools), `texturing` (78) or `full` (100). Smaller sets cost less context on every request; other ops stay reachable through `painter_call` |
| `PAINTER_MCP_EXEC` | `restricted` | What `painter_exec` (and `python.exec` through `painter_call` / `painter_batch`) may run: `restricted` (sandbox), `full` (any Python) or `off` (refused; `painter_exec` is not offered). See [Safety settings](#safety-settings) |
| `PAINTER_MCP_READ_ROOTS` | | Folders (os.pathsep-separated) that file arguments may be read from. Unset: any folder outside the always-refused places |
| `PAINTER_MCP_WRITE_ROOTS` | | Folders (os.pathsep-separated) that file arguments may be written to. Unset: any folder outside the always-refused places |
| `SP_MCP_BRIDGE_EXEC` | `full` | Set in **Painter's** environment: the plugin's floor for every client, tightened further by each MCP server's own settings |
| `SP_MCP_BRIDGE_READ_ROOTS` / `SP_MCP_BRIDGE_WRITE_ROOTS` | | Set in **Painter's** environment: folder floors for every client |
| `SP_MCP_BRIDGE_PAINTER_LOG` | | Set in **Painter's** environment: Painter's `log.txt`, when it is not in Painter's user folder (`Documents/Adobe/Adobe Substance 3D Painter`, or `~/Library/Application Support/...` on macOS). The plugin only reads it, for `recent_warnings` |
| `SP_MCP_ASSET_DIR` | `~/.substance-painter-mcp/assets` | Download cache for asset tools |
| `SP_MCP_LIBRARY_DIRS` | | Extra folders (os.pathsep-separated) searched as your own library |
| `SP_MCP_PAINTER_LIBRARY` | `<Documents>/Adobe/Adobe Substance 3D Painter/assets` | Painter's user library, if it is somewhere else |
| `PAINTER_MCP_TOOLS` | | Extra tool names (comma-separated) kept on top of a profile |
| `PAINTER_MCP_WORKFLOWS` | `~/.substance-painter-mcp/workflows` | Workflow library, the running recording and the journal of recent calls |
| `PAINTER_MCP_JOURNAL` | `1` | `0` stops keeping the last 200 changing calls (for "save what we just did") |

The bridge binds to loopback only and has no password, so do not expose the port beyond
localhost: whoever reaches it can drive Painter.

### Safety settings

**Exec mode.** `PAINTER_MCP_EXEC` decides what `python.exec` runs, whichever tool sends it:

* `restricted` (default): a sandbox (`painter_plugin/substance_painter_mcp_bridge/sandbox.py`).
  The code may use Painter's API (`substance_painter` and its modules `application`,
  `async_utils`, `baking`, `colormanagement`, `display`, `event`, `export`, `layerstack`,
  `logging`, `project`, `properties`, `resource`, `source`, `textureset`) and import
  `math`, `cmath`, `json`, `re`, `colorsys`, `itertools`, `functools`, `collections`,
  `statistics`, `random`, `datetime`, `fractions`, `decimal` and `dataclasses` (only
  `replace` and `is_dataclass`). Not allowed: any other import, `open` and other file
  access, `eval` / `exec`, `type` (use `isinstance`, or `type_name(obj)` for the class name
  as a string), `setattr`, classes, generators, `async`, `match`, names or attributes
  starting with `_`, `str.format` (use f-strings), `substance_painter.js` and
  `substance_painter.ui`, and Painter calls that open,
  write or import a file chosen by the caller (`project.open` / `save_as` / `close`,
  `export.export_project_textures` / `export_mesh`, `resource.import_*`, shelves, smart
  material export). Those have tools that check the path. `getattr` allows the same names
  as `obj.name`. Attribute stores may set properties an object's class defines and the
  declared fields of Painter's parameter dataclasses (projection, symmetry, effect and
  geometry-mask parameters), to plain data only: numbers, strings, `None`, Painter enums and
  parameter objects, or lists and tuples of those. Edit projection parameters with
  `pr = node.get_projection_parameters()`, `pr.uv_transformation.scale = [2.0, 2.0]`, then
  `node.set_projection_parameters(pr)`. Assign to `result` to return a
  value; `print` output comes back as `output`. A run stops after `timeout` seconds
  (default 30, at most 120).
* `full`: any Python, as before.
* `off`: refused (kind `exec_disabled`), and `painter_exec` is not offered.

The sandbox checks the code before it runs, hands out read-only stand-ins instead of real
modules, and enforces the time limit inside every loop. It is a strong guard, not a proof:
work done entirely in C (`sum(range(10**12))`, a huge string) cannot be stopped and can
freeze Painter, memory is not limited, and objects returned by Painter's API are real
objects. Use `off` for a hard guarantee.

**Files.** Every file argument of every op is checked, including paths nested in options
(an export config's `exportPath`, a bake's high-poly mesh) and each call inside a batch,
after `$i.field` substitution. Ops declare their path parameters in
`policy.PATH_PARAMS`; anything else that looks like a path is checked too. These are
always refused, whatever the settings:

* writing scripts or programs (`.py`, `.pyd`, `.dll`, `.exe`, `.bat`, `.cmd`, `.ps1`,
  `.js`, `.sh`, `.lnk`, `.jar`, `.qml`, `.pth` and similar);
* writing into Painter's Python folders (`Adobe Substance 3D Painter/python/...`, which
  Painter runs at start), the plugin's own folder, autostart folders, dot-files and
  dot-folders in the home folder (except `~/.substance-painter-mcp`), and system folders;
* reading or writing credential folders (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`,
  `~/.kube`, `~/.docker`, `~/.config/gcloud`, `~/.netrc`, `~/.git-credentials`, `~/.pypirc`).

A path is checked as Painter will use it. `~` is not expanded (Painter, Qt and Python's
`open` take it literally, as a folder named `~`), a relative path is resolved against
Painter's working folder, links are followed, and on macOS and Windows names are compared
without regard to case (so `~/.SSH` is `~/.ssh`). A `;`-separated list (a bake's high-poly
meshes) is checked whole and part by part. Network paths (`\\server\share\x`, `//server/x`,
`file://server/x`) are refused unless an allowed folder is on that share, because opening
one sends your Windows sign-in to that computer; administrative shares (`\\localhost\C$`,
any `$` share) are always refused, as are device paths (`\\.\...`), NUL characters and
Windows data streams (`x.png:evil`). Names Painter turns into file names
(`resource.import_shelf`'s `name` and `group`, `resource.save_smart`'s `name`) may not
contain `/`, `\`, `:` or `..`.

Painter's own file functions are checked again where they are used (`sinks.py`):
`resource.import_project_resource` / `import_session_resource`, `Shelf.import_resource`,
`Resource.set_custom_preview`, `project.open` / `create` / `save_as` / `save_as_copy` /
`save_as_template` / `reload_mesh`, `export.export_mesh` / `export_project_textures`
(its `exportPath`, and each `fileName` must stay inside it), the smart material and smart
mask functions, and `baking.BakingParameters.set` (File and FileList properties). These
checks apply only while a bridge request runs, under that connection's settings, so
Painter's own UI is never affected; `bridge.policy` lists them.

`PAINTER_MCP_READ_ROOTS` / `PAINTER_MCP_WRITE_ROOTS` add an allowlist: file arguments must
then be inside one of the folders. A folder may be written as `<project>` (the open
project's folder), `<temp>`, `<mcp_home>` (`~/.substance-painter-mcp`) or with `~` (the
home folder: settings are yours, so `~` is expanded there). The
temp folder and `~/.substance-painter-mcp` are always allowed, because the bridge writes
screenshots, read-backs, masks and views to the temp folder and the server keeps downloads
in `~/.substance-painter-mcp`.
A refusal has kind `path_denied` and names the setting that would allow it. Files the MCP
server reads itself (reference pictures, the files a layer document names, local assets
given to `asset_apply`) follow the same rules.

**How it is enforced.** Each connection to the plugin has its own settings. They start at
the plugin's floor (`SP_MCP_BRIDGE_*` in Painter's environment; exec `full` and no folder
limits when unset) and can only be tightened, with `bridge.restrict`. The MCP server sends
its own settings as the first request on every new connection, including after a plugin
reload, so nothing reaches Painter under looser rules. A request to loosen is ignored and
listed in the answer; a folder is compared after following links, so a link inside an
allowed folder that points elsewhere does not widen it. `bridge.policy` shows the floor
and the connection's settings; `painter_status` shows the server's settings and whether
the plugin enforces them. A bad setting fails closed: exec turns off.
`bridge.reload` waits until no request is running (a request that lets Qt run timers,
such as a bake or a paint pump, finishes under the plugin and settings it started with;
the reload gives up after five minutes), cannot run inside a batch, and is not available
through `painter_call` / `painter_batch`.

**Older plugins.** A plugin installed before these settings has no `bridge.restrict`. The
server then checks each request itself (each call of a batch too) and refuses
`python.exec` unless the exec mode is `full`, since the old plugin has no sandbox. It also
refuses a batch whose calls use `"$<i>.<field>"` references, whose values only Painter
knows.
Reinstall the plugin to have Painter enforce everything; the self-test tools report
`plugin_outdated` until then.

**Missing API.** When an op reaches for Painter API this build does not have, the error has
kind `unsupported` and names it ("... needs substance_painter.x.y, which this Painter
build does not have (Painter 12.2.0)"), instead of a bare Python error.
`painter_capabilities` lists what this build has before you rely on it.

## Tools

| Tool | Purpose |
| -- | -- |
| `painter_status` | Reachability and version check, and `recent_warnings`: Painter's own warnings and errors since the project began opening (read-only, from Painter's `log.txt`; deduplicated, newest 20), also in `painter_project_info` and the answer of create / open |
| `painter_project_info` / `painter_create_project` / `painter_open_project` / `painter_save_project` | Project lifecycle; creation takes Painter's settings (normal format, tangent space, UDIM, auto-unwrap, USD / glTF options). A project never saved reports `file_path: null` (`never_saved`), and one made from a template names the template separately, so its .spt is never taken for the project's file; saving it needs a `file_path`. With a project already open, create and open refuse unless `close_current` is `save` (to its own .spp) or `discard` |
| `painter_search_resources` | Find smart materials, generators, masks, export presets |
| `painter_get_baking_parameters` / `painter_set_baking_parameters` | Inspect and set bake settings, including high-poly path and cage distance |
| `painter_bake` / `painter_baking_status` | Bake mesh maps (async, with optional wait); status of the bake and the bake queue, cancel |
| `painter_layer_tree` | Read the layer stack; every node has a `uid` |
| `painter_insert_smart_material` | Instantiate a shelf smart material; warns about painted / polygon-fill content tied to the mesh it was made on and about a mesh-size mismatch of its triplanar fills (`match_scale` compensates) |
| `painter_scale_projections` | Multiply the tiling of every triplanar / 3D-projected fill under some nodes in one undo step, with before / after per fill (fit a smart material to a mesh of another size) |
| `painter_insert_layer` / `painter_insert_generator` / `painter_add_mask` | Build stacks (fill set up in the same step, instance layers) |
| `painter_set_fill_source` / `painter_import_resource` | Assign a bitmap or flat colour to a fill layer's channel |
| `painter_delete_layer` | Delete layers or effects |
| `painter_screenshot` | **Capture the viewport** — see the result instead of inferring it |
| `painter_get_parameters` / `painter_set_parameters` / `painter_apply_preset` | **Tune generators** — the look-dev loop |
| `painter_list_export_presets` / `painter_export_textures` | Export maps |
| `painter_export_engine` | Packed export for Unreal, Unity URP / HDRP, Godot or glTF, with the written files verified |
| `painter_export` | Export every texture set with a profile (metal-rough, spec-gloss, engines), any Painter preset or your own maps; size, format, bit depth, padding, dilation, UDIM tiles; files checked |
| `painter_export_presets` | List and show export presets; save your own as a Painter `.spexp` on the shelf, verified with Painter's reader |
| `painter_export_mesh` | Mesh export to FBX, OBJ, glTF / GLB (textures wired in), USD, DAE or PLY |
| `painter_batch` | Several ops in one round trip, one undo step, one texture recompute; all or nothing, with a dry run that reports what would change. A param string `"$<i>.<path>"` is replaced by part of call `i`'s result: `"$0.uid"`, or deeper with list indexes, `"$0.inserted.0.uid"` |
| `painter_bake_preflight` | Catch bake settings and UV problems that waste a bake |
| `painter_texture_sets` / `painter_set_channel` / `painter_set_resolution` | Inspect texture sets; add, change or remove a channel and set the resolution on one set, several or all (`"*"`), resolution also by scale; a dry run names the layers a channel removal would empty |
| `painter_channels` | Which channels layers use and which none does (with their memory); hide, show or solo channels of layers (the blending they had is remembered); switch the viewport to one channel or one baked map and back to the material |
| `painter_audit` | Tidy-up report: default names, hidden or empty layers, unused resources |
| `painter_set_fill` | A fill layer or fill effect in one call: per-channel colours (sRGB hex), values, bitmaps, procedurals with parameters, anchors, a material, projection (UV, triplanar, planar, ...) and symmetry |
| `painter_add_wear` | Edge wear, edge scuffs, chips to primer, dirt, cavity grime, dust, rust with drips, water stains, sun fade or any smart mask, as an editable layer built from Painter's own generators: amount, sharpness, breakup, scale, width, seed on the real sliders; limited to mesh parts, a facing direction or a height band; material or colours of your choice. Re-send to tune |
| `painter_add_effect` | Any effect into a mask or content stack, configured: generator, filter, levels (also by a curve's points), compare mask, colour selection (ID map), anchor point, fill, paint, smart mask |
| `painter_set_layer` | Rename, show / hide, opacity and blending per channel, mask, geometry mask (mesh parts or UV tiles), active channels, select, move, copy (also to another texture set), several layers at once |
| `painter_find_layers` / `painter_inspect_layer` | Search every texture set by name, type, blending, resource; everything about one node |
| `painter_stack_recipe` | A layer stack as an editable JSON recipe; re-create it on any texture set or project |
| `painter_id_map_colors` | The distinct colours of the baked ID map, and the mesh parts each covers, for colour-selection masks |
| `painter_display` | Environment map, colour LUT, tone mapping, shader parameters, paint-tool symmetry |
| `painter_shader` | Shader instances and which texture set uses which; switch the shader for one texture set (it gets its own instance, the others keep theirs) or for all users of an instance; parameters by label or id, reset to defaults; save / load the whole setup as JSON |
| `painter_color_management` | Whether the project is colour managed, its working space, each viewport's view transform and the colour picking space; `profile` ACES / sRGB / linear (or any listed view) for the 3D and 2D views; convert colours between the configuration's colour spaces (sRGB hex in and out). Non-managed projects: ACES / linear tone mapping |
| `painter_viewport_settings` | Painter's Display Settings by the labels it shows: environment exposure, rotation, blur, opacity, shadows, camera, every post effect and its sliders, TAA, SSS; switch the renderer to Iray or back and set its samples and time. Effects are switched on before their sliders; values Painter clamps are reported |
| `painter_symmetry` | Paint-tool symmetry: on / off, mirror or radial, axis, plane offset, radial count and angle span, flip U / V, display options (plane, intersection, ...); for a fill layer its own symmetry through the API. Without settings, reads them |
| `painter_selection` | What is selected (texture set, layers and effects, content / mask / geometry mask / properties, active tool, painting symmetry) or select them |
| `painter_project_file` | Backup copy, template, mesh export, mesh reload (with auto-unwrap and USD options), notes stored in the .spp, close (refuses with unsaved changes unless `close_current` is `save` or `discard`; the `project.close` op likewise takes `save` / `discard`, and nothing closes while Painter is baking, exporting or loading) |
| `painter_assets` | Shelves, outdated resources, save smart materials / masks, import to a shelf |
| `painter_texture_set_tools` | Active texture set, baked mesh maps per set (and what still needs a bake, written out as images on request), UDIM tiles with names and per-tile resolution, external mesh maps, rename a texture set |
| `painter_bake_sets` | Bake several texture sets in a row, only some maps (e.g. just AO) and at a size for this bake, each set's settings put back afterwards; link or unlink baking settings across sets |
| `painter_wait_idle` | Wait until Painter has finished computing before a read-back or export |
| `painter_events` / `painter_jobs` | What Painter did (bake, export, save, shelf, texture recompute) since a point, or wait for one; start bakes, exports, saves or any op in the background and check, wait for or cancel them |
| `painter_validate` | Hand-off rules: naming, resolution, texture memory budget, required channels, layer count, nesting |
| `painter_undo` | Undo / redo history steps |
| `painter_history` | List recent history entries and the undo cursor |
| `painter_workflow_record` / `painter_workflow_run` / `painter_workflows` | Record tool calls as a named JSON workflow (or save the last few calls), replay it with variables, dry run, trial run (run, report, undo) and rollback; a library to list, show, edit, parameterize and delete them ([WORKFLOWS.md](WORKFLOWS.md)) |
| `painter_capabilities` | What this Painter build and this server can do: optional API features, what Painter's API lacks, versions, safety settings, tool profile. Read-only |
| `painter_run_smoke_tests` | Non-destructive end-to-end check: reads the project, stacks, shelves, history, display and bake settings, confirms the safety settings are in force, then makes one small edit as one undo step, undoes it and confirms everything is exactly as before |
| `painter_verify_undo` | Insert one fill layer, undo it, and confirm the layer stacks and history are back where they were (removes the layer if undo did not) |
| `painter_probe_api` | Look up a name in Painter's Python API without calling it: exists, kind, signature, docstring, members |
| `painter_list_ops` / `painter_call` / `painter_exec` | Escape hatches; `painter_exec` follows the exec mode (see [Safety settings](#safety-settings)) |

`painter-cli` (installed with the package) runs any of these tools, any bridge op or any
workflow from a terminal: `painter-cli insert_layer name=Rust texture_set=Body`,
`painter-cli run "rusty trim" texture_set=Wings --dry-run`. Exit status 0 / 1 (error or
`"ok": false`) / 2 (bad command line) / 3 (Painter not reachable). See
[WORKFLOWS.md](WORKFLOWS.md).

The surface engine (paint by description, offline views, reference pictures, read-back of
Painter's real result) is described in [SURFACE.md](SURFACE.md). How this server
compares with other Painter MCP servers, including what it lacks:
[COMPARISON.md](COMPARISON.md).

### The tuning loop

`painter_get_parameters` is the tool that makes conversational iteration work. It returns
each parameter's key, human label, widget type, current value and enum options, so the
model discovers that a rust generator exposes *Dirt Level* rather than guessing at names:

```
painter_layer_tree()                        → find the generator's uid
painter_get_parameters(uid=42)              → see what knobs exist
painter_set_parameters(uid=42, '{"Dirt Level": 0.7}')
painter_screenshot()                        → look at what that did
```

`painter_screenshot` closes the loop. Without it the model is editing blind and has to
trust that a parameter did what it claims; with it, each change can actually be checked.

A smart material is a group of layers, so tuning one means walking into the group and
adjusting the generator effects inside it. `painter_layer_tree` returns the full
hierarchy with uids in a single call for that reason.

Wear is driven by the baked mesh maps via generators — `mg_metal_edge_wear` for edges and
bolts, `mg_dirt` for crevices, `mg_position` multiplied into a mask to bias wear
vertically. Mask effects blend with each other, which is how "heavier down low, lighter
up top" gets expressed.

## How it works

```
Claude  ──stdio──>  MCP server (this repo, any Python)
                          │
                          │  newline-delimited JSON over TCP, loopback only
                          ▼
                    Bridge plugin (runs inside Painter, Qt server on the main thread)
                          │
                          ▼
                    substance_painter Python API
```

The bridge is a **Painter plugin** rather than the `--enable-remote-scripting` HTTP
endpoint, for two reasons:

1. **No launch flag.** Painter can be started normally, including from Creative Cloud.
2. **Thread affinity.** The `substance_painter` API is only safe to call from the main/UI
   thread. A Qt `QTcpServer` created inside the plugin lives on Painter's own event loop,
   so every request handler already runs on the right thread — no cross-thread
   marshalling and no temp-file result passing.

### Wire protocol

Newline-delimited JSON, one object per line:

```
→ {"id": 1, "op": "layers.tree", "params": {"deep": true}}
← {"id": 1, "ok": true, "result": {...}}
← {"id": 1, "ok": false, "error": {"kind": "no_project", "message": "..."}}
```

`json.dumps` escapes newlines inside strings, so a serialised message never contains a
raw newline of its own and the framing is safe.

## Development

```bash
.venv/Scripts/python -m pytest      # protocol tests, no Painter needed
.venv/Scripts/python -m ruff check .
```

`tests/` runs the bridge client against a fake NDJSON server, so framing, error mapping
and reconnect-after-plugin-reload are covered without the application installed. Anything
touching the `substance_painter` API needs Painter running.

Against a running Painter:

```bash
python scripts/smoke_test.py                      # exercise the bridge end to end
python scripts/reload_plugin.py                   # hot-reload after editing the plugin
python scripts/smoke_test.py --mesh mesh.fbx --force   # also create a project
```

`reload_plugin.py` avoids a Painter restart on every edit. Install the plugin with
`--link` so the files are already in place and only the reload is needed. It uses the
plugin's `bridge.reload` op, so it works with exec off.

`painter_run_smoke_tests` (op `bridge.smoke_test`) is the in-Painter counterpart: it runs
from any MCP client, needs no script, and leaves the project as it was. Its edit check
refuses (kind `redo_pending`) when undone steps you could still redo would be lost; pass
`discard_redo` to allow it. Painter may still mark the project as modified afterwards.

## Notes and limitations

* **Baking is asynchronous.** API 0.3.5 has no synchronous `bake()`, only `bake_async`.
  The bridge tracks progress through Painter's `BakingProcessProgress` /
  `BakingProcessEnded` events and `painter_bake` polls to completion by default.
* **Cage distance matters on meshes with overlapping shells.** Cage distances are
  *relative to the bounding box* by default, and a generous cage samples interior
  surfaces and produces black patches. Read the real key names with
  `painter_get_baking_parameters` before setting them — they come from Painter, not from
  this server.
* **One bake at a time.** The bridge rejects a second concurrent bake, and a single bake
  while a queue runs (also between two of its sets).
* **Baking switches Painter to its Baking mode** and leaves it there. `painter_bake` and
  `painter_bake_sets` put Painter back in the mode it was in when the bake or the queue
  ends.
* **Cancelling a bake queue lets the running set finish** and skips the rest.
  `painter_baking_status(cancel=true, stop_running=true)` also stops that set, but only once
  Painter has started the bake: on 12.2 a stop sent in the same call that started a bake
  wedged it for good (no end event; Painter's own Cancel button could not end it either).
  Leaving the Baking mode and reopening the project recovered.
* **Hidden channels are blending "Disable".** That is what the layer stack's menu does in
  Painter. `painter_channels` remembers the mode a channel had in the project's metadata
  (with the layer's texture set and name, so it is never applied to another layer), so
  showing it again restores it; a channel hidden in Painter's own UI comes back with
  Painter's default for a new layer (Height: Linear dodge, Normal: Normal map detail,
  others Normal) unless a mode is given.
* **Paint layers count for every channel** in channel usage and removal dry runs: the API
  does not say which channels hold paint.
* **Levels gamma is an exponent** (out = in^gamma, measured live): gamma 2 darkens, unlike
  Photoshop. `painter_add_effect(kind="levels", parameters_json={"curve": [[0, 0],
  [0.5, 0.25], [1, 1]]})` fits levels settings to points and reports how close they come.

See [api-findings.md](api-findings.md) for what was verified against the
installed SDK, including several silent-failure modes worth knowing about.

## License

MIT — see [LICENSE](../LICENSE).
