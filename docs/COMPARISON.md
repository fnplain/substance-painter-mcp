# How this compares with other Substance Painter MCP servers

Plain account, December 2026. The other servers were judged from their public READMEs, product
pages and (for dcc-mcp) the published source; none of them was run here. Our own claims are
marked **live** when they were checked in a running Painter 12.2 (Windows, one aircraft
project), and **offline** when only the test suite (a fake Painter API) covers them.

## The others

| Project | How it connects | Size | Stands out for |
|---|---|---|---|
| jwang47/substance-painter-mcp (our upstream) | plugin + socket | ~30 tools | baking, smart materials, generator tuning, screenshot |
| vvvssfffg fork of jwang47 | Painter remote scripting | 74 tools | dry runs, rollback, snapshot diff, bake preflight, engine export profiles, filesystem allowlists |
| MrReverso / elliezu SubstancePainterMCP | startup script + Unix socket (macOS) | 86 tools | viewport / turntable / per-channel capture, export check |
| Navelol/substance-painter-mcp | plugin + TCP | ~48 tools | sandboxed Python execution, camera, environment, tone mapping |
| dcc-mcp-substance3d-painter 0.6 | HTTP server inside Painter | ~35 scripts | no separate process; layer compositing, PBR fill, environment map |
| MCP Pro for Painter (paid, $15) | Painter remote scripting | 215 tools | widest API coverage, tool profiles (25 / 84 / 164 / 215), validation, record / replay, events |

All of them wrap Painter's Python API. None paints strokes, and none builds wear or region
masks from a description; they hand the model Painter's raw calls.

## At a glance

✓ has it, ~ partly, ✗ no, ? not stated. "Others" means at least one of the five above.

| Capability | This server | MCP Pro | Others |
|---|---|---|---|
| Real brush strokes / paths in the viewport | ✓ live | ✗ | ✗ |
| Paint by description in world space (lines, decals, text, regions, seam-free) | ✓ live | ✗ | ✗ |
| Wear presets with real sliders (edge wear, dirt, grime, dust, rust, stains, sun fade) per part / direction / height | ✓ live | ✗ (raw generator calls) | ✗ (raw generator calls) |
| Layers, fills, effects, masks, geometry masks, instances | ✓ live | ✓ | ~ |
| Move / copy layers (Painter's API has no call for it) | ✓ live, via recipes | ? | ✗ |
| Stack recipes: capture to JSON, rebuild anywhere, saved library | ✓ live | ~ record / replay | ✗ |
| Read back what Painter computed and compare with the plan | ✓ live | ✗ | ~ capture only |
| Works with Painter minimised or behind other windows (Windows) | ✓ live | ✓ (no window needed) | ? |
| One undo step per call, undo / redo, batch with dry run and rollback | ✓ live | ✓ | ~ (vvvssfffg) |
| Engine export profiles with file check | ✓ live | ✓ | ✓ |
| Export every texture set in one call: metal-rough and spec-gloss profiles, any Painter preset by name, or your own maps; size, format, bit depth, padding, dilation, UDIM tiles, dry run | ✓ live (profiles, a Painter preset, EXR 32-bit, dry run, as a background job) | ✓ (one tool per setting) | ~ |
| Save your own export preset into Painter (a real `.spexp` on the shelf, read back to verify) | ~ offline only (format decoded from Painter-written presets) | ✓ claimed ("tries known signatures") | ✗ |
| Mesh export to FBX, OBJ, glTF, USD (also DAE, PLY; GLB packed here, with textures wired into glTF / GLB materials) | ✓ live (FBX, USD, glTF and GLB with textures; OBJ, DAE, PLY offline) | ✓ OBJ / FBX / glTF / USD | ? |
| Project settings at creation and on mesh reload (auto-unwrap, normal format, tangent space, UDIM, USD / glTF options) | ~ offline only | ~ (create project, settings not listed) | ~ |
| Baking, bake preflight | ✓ live | ✓ | ✓ |
| Baking several sets with linked settings, bake queue | ~ offline only | ✓ | ✗ |
| Mesh reload | ~ offline only | ✓ | ✓ (dcc-mcp) |
| Display: environment map, LUT, tone mapping, shader parameters | ✓ live | ✓ | ~ |
| Environment exposure and rotation | ✗ (no API in 12.2, checked live) | ✓ claimed | ✗ claimed by dcc-mcp, but the module it looks for does not exist in 12.2 |
| Renderer and MSAA settings | ✗ (no API in 12.2) | ✓ claimed | ✗ |
| Events (poll / wait for bake, export, save, shelf ...) and background jobs (bake, export, save, any op) | ✓ live | ✓ | ✗ |
| Validation (naming, budgets, required channels) and project audit | ✓ live | ✓ | ✗ |
| ID map colours named by mesh part | ✓ live | ✗ | ✗ |
| Tool profiles to cut context | ✓ (`PAINTER_MCP_PROFILE`: core 28, texturing 66, full 85) | ✓ | ✗ |
| Sandboxed code execution, filesystem allowlists | ✗ | ? | ✓ (Navelol, vvvssfffg) |
| No plugin to install | ✗ | ✓ | ✓ (vvvssfffg) |
| macOS / Linux | ✗ untested | ? | ✓ (MrReverso: macOS) |
| Find a material for a described surface across your own library and free CC0 libraries (Poly Haven, ambientCG), with a thumbnail sheet to choose from | ✓ offline (API answers checked live against both sites) | ✗ | ✗ |
| Download, verify and stage materials with Painter closed | ✓ offline | ✗ | ✗ |
| Apply a downloaded material as a fill (bitmaps or .sbsar), per texture set, tiled to the model's size | ✓ live (.sbsar from the store); bitmaps offline | ✗ | ✗ |
| Search Painter's built-in Substance 3D Assets store and download with your OK per item | ✓ live (search, item reading, and one approved download that Painter put on its shelf) | ✗ | ✗ |
| Spend Adobe credits on an asset | ~ only through Painter's own window, only when the item shows the cost and you explicitly agree to it (never seen on a plan with unmetered access) | ✗ | ✗ |

## What we have that nobody else does

* **Brush strokes and paths**, injected as tablet input under an orthographic camera, so a
  stroke lands where a UV or world coordinate says.
* **Painting by description.** A layer document ("panel lines here, wear on convex edges,
  grey above this plane, serial number on the fin") is evaluated outside Painter on a
  per-texel 3D atlas and installed as layers; or, with `painter_surface_build`, as native
  generators, geometry masks and anchors so it stays editable.
* **Wear you can set up in words.** `painter_add_wear("edge_wear", parts="hull", amount=0.3,
  breakup=0.6, material="pbr:aluminium")` builds an ordinary fill layer whose mask is
  Painter's own Metal Edge Wear generator, limited to the hull, with each number on the right
  slider. Also: scuffs, chips to primer, dirt, cavity grime, dust on top faces, rust with
  drips, water stains, sun fade, any shelf smart mask; limit by part, facing direction or
  height. Re-sending tunes the same layer. A setting with no matching slider is refused or
  reported, never silently ignored.
* **Closed loop.** `painter_surface_readback` exports what Painter computed and names the
  layers that do not show as planned.
* **Recipes and moves.** Any stack to JSON and back, losslessly, on any texture set; this is
  also how layers are moved and copied.
* **ID masks by part name**, from the baked ID map with anti-aliased edges folded away.

## What we lack

1. **Exposure, environment rotation, renderer, MSAA.** Painter 12.2 has no API for them,
   checked live: no `environnement` / `environment` / `lighting` Python module, and the
   JavaScript `alg.display` has only the environment map and LUT. dcc-mcp looks for
   `substance_painter.environnement.set_exposure`, which does not exist on 12.2, so its
   exposure and rotation tools would report "unsupported" there. MCP Pro's claim is unchecked.
2. **No sandbox.** `painter_exec` runs any Python. Fine for one person on their own machine,
   not for sharing.
3. **Plugin required.** Strokes and viewport work need code inside Painter's Qt loop.
4. **Only Windows and Painter 12.2 tested**, on one project.
5. **Unused project resources cannot be deleted** by anyone: no API. `painter_audit` counts
   them; File > Clean removes them.
6. **Context cost.** The full set is 85 tools (about 105k characters of descriptions and
   parameters). Use `PAINTER_MCP_PROFILE=texturing` (66) or `core` (28) when the paint and surface tools are
   not needed; everything else stays reachable through `painter_call`.
7. **Adobe Substance 3D Assets needs Painter running.** Adobe has no public API for the
   library and its terms (General Terms 6.6) allow access only through Adobe's own
   interfaces, so the store tools drive Painter's built-in Substance 3D Assets window, not
   Adobe's servers. Painter can stay in the background; with Painter closed only the free
   libraries and a link to Adobe's site are available. If Adobe redesigns the store page,
   the page readers need updating (they fail loudly rather than guess).

## Not yet confirmed live

* Asset tools: `asset_apply` with bitmap maps (Poly Haven, ambientCG) in a running Painter;
  with a store `.sbsar` it was run live (tiling, bottom position, one undo step per texture
  set). The store tools were run live in Painter 12.2: search, item reading, every refusal, and one approved
  download (198 MB .sbsar, imported by Painter into its "your_assets" shelf). Search,
  download and staging from Poly Haven and ambientCG were checked offline against recorded
  API answers; the API shapes were checked live in a browser.

* Bake queue, bake linking across sets, mesh reload.
* Saving export presets and project settings at creation and reload. Painter 12.2's API was
  read for every call they make, but they have only run against the fake Painter so far.
  Export (`painter_export`, including as a background job) and mesh export were checked live.
  Saving a `.spexp` is the riskiest part. A first live run of the old calibration fed
  Painter 12.2 about 110 test presets in one call, including values Painter never writes,
  and crashed it. Saving now writes only values seen in Painter-written presets, and Painter
  reads each file in the session before it reaches a shelf. Calibration is opt-in, one
  journalled probe per call. This version has not run live yet.
* Offline previews of edge wear and dirt only approximate Painter's generators; use
  `painter_surface_build` and a read-back for the exact result.
* Lines traced automatically from a reference are topologically clean but only as accurate
  as the tracing; hand-traced or section-plane lines are better.

## MCP Pro's categories, mapped

MCP Pro has one tool per setting; this server has one tool per intent with the settings as
parameters, so "a rough red-brown fill, triplanar, scale 2, only on the canopy" is one call.

| MCP Pro category (count) | Here |
|---|---|
| Layer stack (25) | `painter_insert_layer`, `painter_set_layer` (rename, visibility, opacity / blending per channel, move, copy, many at once), `painter_add_effect`, `painter_delete_layer` |
| Masks (10) | `painter_set_layer(mask, geometry_mask_json)`, `painter_add_effect`, `painter_add_wear` |
| Materials (15) | `painter_insert_smart_material`, `painter_set_fill`, `painter_assets(save_smart_material)`, `painter_stack_recipe` |
| Channels & properties (13) | `painter_set_channel`, `painter_inspect_layer`, `painter_get_parameters` / `painter_set_parameters` |
| Baking & mesh maps (11) | `painter_bake`, `painter_bake_sets`, `painter_bake_preflight`, `painter_texture_set_tools(mesh_map)` |
| Engine export (16) | `painter_export` (metal-rough, spec-gloss, engine profiles, any Painter preset or inline maps for every texture set, with size, format, bit depth, padding, dilation), `painter_export_presets` (save custom presets as `.spexp`), `painter_export_mesh` (FBX, OBJ, glTF / GLB, USD), `painter_jobs(kind="export")` for async export, `painter_export_engine`, `painter_export_textures` |
| Texture sets & UV (10) | `painter_texture_sets`, `painter_set_resolution`, `painter_texture_set_tools` |
| Project & search (14) | project tools (`painter_create_project` with auto-unwrap, normal format, tangent space, UDIM, USD / glTF options), `painter_project_file`, `painter_find_layers` |
| Colour, shader & display (15) | `painter_display` (no exposure, renderer, MSAA: see above) |
| Symmetry & selection (7) | `painter_display(painting_symmetry)`, `painter_set_fill(symmetry_json)`, `painter_set_layer(select)` |
| Validation / QA (6) | `painter_validate`, `painter_audit` |
| Batch & workflow (12) | `painter_batch`, `painter_stack_recipe` |
| Events (5) | `painter_events` (poll / wait for any of Painter's 23 event types, by name or substring, with field matching), `painter_wait_idle`. Live |
| History (4) | `painter_undo`, `painter_history` |
| Introspection (10) | `painter_status`, `painter_list_ops`, `painter_batch(dry_run)` |
| Utility (6) | `painter_exec`, `painter_screenshot`, `painter_surface_readback` |
| v1.3 additions (36) | `painter_assets`, `painter_project_file`, `painter_bake_sets`, `painter_add_effect`, `painter_set_fill` |

Left out on purpose: one tool per setting, per-engine export tools, `clear_undo_stack`
(destroys the person's history), API-dump tools (`painter_exec` covers them).
