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
| Record tool calls as a named workflow (or save the last few), replay with variables, dry run, trial run that undoes itself, rollback on error, nested workflows, per-texture-set loops | ✓ live | ✓ record / replay (`save_workflow`); dry run, trial and rollback not stated | ✗ |
| Command-line client: any tool, op or workflow from a terminal or script, with exit codes | ✓ live (`painter-cli`) | ✓ (`painter-cli`) | ✗ |
| Read back what Painter computed and compare with the plan | ✓ live | ✗ | ~ capture only |
| Works with Painter minimised or behind other windows (Windows) | ✓ live | ✓ (no window needed) | ? |
| One undo step per call, undo / redo, batch with dry run and rollback | ✓ live | ✓ | ~ (vvvssfffg) |
| Engine export profiles with file check | ✓ live | ✓ | ✓ |
| Export every texture set in one call: metal-rough and spec-gloss profiles, any Painter preset by name, or your own maps; size, format, bit depth, padding, dilation, UDIM tiles, dry run | ✓ live (profiles, a Painter preset, EXR 32-bit, dry run, as a background job) | ✓ (one tool per setting) | ~ |
| Save your own export preset into Painter (a real `.spexp` on the shelf, read back to verify) | ✓ live (saved, read back by Painter, exported with; opt-in calibration found the remaining ids) | ✓ claimed ("tries known signatures") | ✗ |
| Mesh export to FBX, OBJ, glTF, USD (also DAE, PLY; GLB packed here, with textures wired into glTF / GLB materials) | ✓ live (FBX, USD, glTF and GLB with textures; OBJ, DAE, PLY offline) | ✓ OBJ / FBX / glTF / USD | ? |
| Project settings at creation and on mesh reload (auto-unwrap, normal format, tangent space, UDIM, USD / glTF options) | ✓ live (create with DirectX, per-fragment tangents and auto-unwrap; reload with auto-unwrap; UDIM and USD / glTF options offline) | ~ (create project, settings not listed) | ~ |
| Baking, bake preflight | ✓ live | ✓ | ✓ |
| Baking several sets with linked settings, bake queue | ✓ live | ✓ | ✗ |
| Bake only some maps, at a size, for this bake only (each set's settings put back); list baked / missing mesh maps per set | ✓ live | ✓ (per-baker tools, list baked maps) | ✗ |
| Mesh reload | ✓ live (same file, strokes kept) | ✓ | ✓ (dcc-mcp) |
| Channels on several texture sets at once; channel usage and unused channels; removal dry run naming the layers that would lose content | ✓ live | ~ (one set per call) | ~ |
| Hide / show / solo a layer's channels (blending Disable, previous mode remembered) | ✓ live | ✓ | ✗ |
| Viewport single-channel and mesh-map view | ✓ live (Lighting cannot be set from outside the menu) | ? | ~ (MrReverso: per-channel capture) |
| Resolution of many texture sets in one call, by size or scale; UDIM tile names; rename texture sets | ✓ live (no UDIM project tried) | ✓ | ~ |
| Curves on content | ~ live, through levels: a curve by points is fitted to levels settings, with the fit's error (no curves effect in Painter's API) | ✓ claimed | ✗ |
| Switch a texture set's UV set | ✗ (no API in 12.2, checked live; a fill can project from another UV set) | ✓ claimed | ✗ |
| Display: environment map, LUT, tone mapping, shader parameters | ✓ live | ✓ | ~ |
| Environment exposure, rotation, blur, shadows, post effects, camera, anti-aliasing (TAA) | ✓ live, through Painter's Display Settings panel by label (no API in 12.2) | ✓ claimed | ✗ claimed by dcc-mcp, but the module it looks for does not exist in 12.2 |
| Renderer switch (real-time / Iray) and Iray settings | ~ offline (switch and panel found live, not toggled) | ✓ claimed | ✗ |
| MSAA | ✗ Painter 12.2 has no MSAA setting; anti-aliasing is TAA accumulations (row above) | ✓ claimed | ✗ |
| Shader per texture set: switch, own instance for one set, parameters by label, save / load the setup | ✓ live | ✓ | ✗ |
| Colour management: working space, ACES / sRGB / linear view per viewport, picking space, conversion between the configuration's spaces | ✓ live (viewport brightness measured before and after) | ✓ | ✗ |
| Paint symmetry: on / off, mirror axis, plane offset, radial count and angle, display options; fill-layer symmetry | ✓ live | ✓ | ✗ |
| Selection: selected layers, content or mask, texture set, active tool; select them | ✓ live | ✓ | ? |
| Events (poll / wait for bake, export, save, shelf ...) and background jobs (bake, export, save, any op) | ✓ live | ✓ | ✗ |
| Validation (naming, budgets, required channels) and project audit | ✓ live | ✓ | ✗ |
| ID map colours named by mesh part | ✓ live | ✗ | ✗ |
| Tool profiles to cut context | ✓ (`PAINTER_MCP_PROFILE`: core 29, texturing 78, full 100) | ✓ | ✗ |
| Turn raw code execution off | ✓ live (`PAINTER_MCP_EXEC=off` removes `painter_exec` and refuses `python.exec` everywhere, also in batches and background jobs) | ✓ (execute-arbitrary disabled) | ? |
| Sandboxed code execution (on by default) | ✓ live (restricted mode: Painter's API and a few standard modules; checked code, read-only modules, time limit) | ? | ✓ (Navelol) |
| File path rules: always-refused places, optional read / write allowlists, enforced inside Painter for every op, batch call and background job | ✓ live (all 17 checks at Painter's own file functions installed; network paths offline) | ? | ~ allowlists (vvvssfffg) |
| Smoke test and undo check (non-destructive, undo verified) | ✓ live (`painter_run_smoke_tests`: 15 of 15 checks pass; `painter_verify_undo`) | ✓ (`run_smoke_tests`, `verify_undo_works`) | ✗ |
| Capabilities report, environment, API probe | ✓ live (`painter_capabilities`, `painter_probe_api`) | ✓ (`get_painter_environment`, `probe_api_path`, `dump_painter_api`) | ✗ |
| Explicit "unsupported" errors when the Painter build lacks an API | ✓ offline (every op; the probe that reports a missing API ran live) | ✓ (`UnsupportedError`) | ✗ |
| No plugin to install | ✗ | ✓ | ✓ (vvvssfffg) |
| macOS / Linux | ✗ untested | ? | ✓ (MrReverso: macOS) |
| Find a material for a described surface across your own library and free CC0 libraries (Poly Haven, ambientCG), with a thumbnail sheet to choose from | ✓ offline (API answers checked live against both sites) | ✗ | ✗ |
| Download, verify and stage materials with Painter closed | ✓ offline | ✗ | ✗ |
| Apply a downloaded material as a fill (bitmaps or .sbsar), per texture set, tiled to the model's size | ✓ live (.sbsar from the store); bitmaps offline | ✗ | ✗ |
| Search Painter's built-in Substance 3D Assets store and download with your OK per item | ✓ live (search, item reading, and one approved download that Painter put on its shelf) | ✗ | ✗ |
| Spend Adobe credits on an asset | ~ only through Painter's own window, and only after you accept the shown cost in the client's confirmation prompt; the model cannot approve it, and `PAINTER_MCP_STORE_SPEND=never` / `SP_MCP_BRIDGE_STORE_SPEND=never` turn it off (never seen on a plan with unmetered access) | ✗ | ✗ |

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

1. **Exposure, environment rotation, post effects and the renderer go through Painter's
   panels.** Painter 12.2 has no API for them, checked live: no `environnement` /
   `environment` / `lighting` Python module, and the JavaScript `alg.display` has only the
   environment map and LUT. `painter_viewport_settings` sets them in the Display Settings and
   Renderer Settings panels by the labels a person sees, as a click would (live: +2 EV
   brightened the viewport and went back exactly). It works with Painter in the background
   but depends on the panel layout: a label that is not there is refused with the list of
   current ones, never guessed. There is no MSAA setting in 12.2. dcc-mcp looks for
   `substance_painter.environnement.set_exposure`, which does not exist on 12.2, so its
   exposure and rotation tools would report "unsupported" there. MCP Pro's claim is unchecked.
2. **The sandbox is not a proof.** `painter_exec` runs in a restricted sandbox by default,
   and file arguments are checked inside Painter, but Python was not built to contain
   hostile code. Work done entirely in C can still freeze Painter, memory is not limited,
   and objects returned by Painter's API are real objects. `PAINTER_MCP_EXEC=off` is the
   hard guarantee. Any program running as you can still connect to the plugin's port.
3. **Plugin required.** Strokes and viewport work need code inside Painter's Qt loop.
4. **Only Windows and Painter 12.2 tested**, on one project.
5. **Unused project resources cannot be deleted** by anyone: no API. `painter_audit` counts
   them; File > Clean removes them.
6. **Context cost.** The full set is 100 tools (about 144k characters of descriptions and
   parameters). Use `PAINTER_MCP_PROFILE=texturing` (78) or `core` (29) when the paint and
   surface tools are not needed; everything else stays reachable through `painter_call`,
   and `painter-cli` and workflows can run every tool whatever the profile.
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

* Channels, bakes and texture sets: stopping a running bake, and UDIM tile names (no UDIM
  project). A stop sent in the same call that started a bake wedged Painter 12.2's bake for
  good (even Painter's own Cancel button could not end it), so a cancel now lets the
  running set finish and skips the rest; stopping the running set is opt-in and is only
  sent once Painter has started the bake, which has not been tried live. The queue, linking, mesh
  reload, the viewport view, batch resolution, renaming, hide / show / solo, the return
  from Baking mode and levels by curve were run live.
* Safety: the "unsupported" errors (no op hit a missing API in the live run) and network
  paths (no network share was tried). The sandbox, the file rules, the settings handshake,
  background jobs under exec off, the self-test tools and a plugin reload were run live.
* Switching the renderer to Iray and its settings: the switch and the Renderer Settings
  panel were found live but not toggled (a switch starts an Iray render).
* Project settings: the UDIM workflow and the USD / glTF import options have only run against
  the fake Painter. Creating with normal format, tangent space and auto-unwrap, and reloading
  with auto-unwrap, were run live; Painter's API cannot read normal format or tangent space
  back, so only their acceptance is confirmed. Painter 12.2 rewrites a preset imported onto a
  shelf in a newer file version (header word 5) that numbers document channels differently;
  this server reads those files but does not name their document channels.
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
| Channels & properties (13) | `painter_set_channel` (one, several or all sets, removal dry run), `painter_channels` (usage, hide / show / solo per layer, viewport channel view), `painter_add_effect(levels curve)`, `painter_inspect_layer`, `painter_get_parameters` / `painter_set_parameters` |
| Baking & mesh maps (11) | `painter_bake`, `painter_bake_sets` (several sets, only some maps, size, linking), `painter_baking_status` (progress, cancel), `painter_bake_preflight`, `painter_texture_set_tools(mesh_maps, mesh_map)` |
| Engine export (16) | `painter_export` (metal-rough, spec-gloss, engine profiles, any Painter preset or inline maps for every texture set, with size, format, bit depth, padding, dilation), `painter_export_presets` (save custom presets as `.spexp`), `painter_export_mesh` (FBX, OBJ, glTF / GLB, USD), `painter_jobs(kind="export")` for async export, `painter_export_engine`, `painter_export_textures` |
| Texture sets & UV (10) | `painter_texture_sets`, `painter_set_resolution` (several sets, by size or scale), `painter_texture_set_tools` (uv_tiles, rename, tile resolution), `painter_project_file(reload_mesh)` |
| Project & search (14) | project tools (`painter_create_project` with auto-unwrap, normal format, tangent space, UDIM, USD / glTF options), `painter_project_file`, `painter_find_layers` |
| Colour, shader & display (15) | `painter_display` (environment map, LUT, legacy tone mapping), `painter_shader` (switch per texture set, parameters, save / load), `painter_color_management` (ACES / sRGB / linear view, picking space, conversion), `painter_viewport_settings` (exposure, rotation, shadows, post effects, camera, TAA, Iray). Live, except the Iray switch |
| Symmetry & selection (7) | `painter_symmetry` (on / off, axis, plane offset, radial, display; fill layers too), `painter_selection` (layers, content or mask, texture set, tool), `painter_set_fill(symmetry_json)`. Live |
| Validation / QA (6) | `painter_validate`, `painter_audit` |
| Batch & workflow (12) | `painter_batch`, `painter_stack_recipe`, `painter_workflow_record` / `painter_workflow_run` / `painter_workflows` (a step with `foreach: "*"` covers the batch-over-every-texture-set tools), `painter-cli` |
| Events (5) | `painter_events` (poll / wait for any of Painter's 23 event types, by name or substring, with field matching), `painter_wait_idle`. Live |
| History (4) | `painter_undo`, `painter_history`, `painter_verify_undo` |
| Introspection (10) | `painter_status`, `painter_capabilities` (environment and features), `painter_probe_api` (probe and dump), `painter_run_smoke_tests`, `painter_verify_undo`, `painter_list_ops`, `painter_batch(dry_run, diff)`; snapshot / diff through the `layers.snapshot` op |
| Utility (6) | `painter_exec` (restricted, full or off), `painter_screenshot`, `painter_surface_readback` |
| v1.3 additions (36) | `painter_assets`, `painter_project_file`, `painter_bake_sets`, `painter_add_effect`, `painter_set_fill` |

Left out on purpose: one tool per setting, per-engine export tools, `clear_undo_stack`
(destroys the person's history), API-dump tools (`painter_exec` covers them).
