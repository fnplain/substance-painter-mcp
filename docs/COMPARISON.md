# How this compares with other Substance Painter MCP servers

Checked December 2026 from each project's public README or product page. Tool counts are the
authors' own. This is a private fork of `jwang47/substance-painter-mcp`; nothing here was
tested by running the other servers.

## The others, in one line each

| Project | Transport | Size | Notable |
|---|---|---|---|
| jwang47/substance-painter-mcp (our upstream) | plugin + socket | ~30 tools | baking, smart materials, generator parameter tuning, screenshot |
| vvvssfffg-blip fork of jwang47 | remote scripting | 74 tools | dry-run previews, rollback, snapshot diff, bake preflight and cancel, instance layers, every effect type, engine export profiles with file verification, filesystem allowlists |
| MrReverso / elliezu SubstancePainterMCP | startup script + Unix socket (macOS) | 86 tools | viewport, turntable and per-channel capture, export profile with omitted-file check |
| Navelol/substance-painter-mcp | plugin + TCP | ~48 tools | sandboxed `execute_python` (AST checked), camera / environment / tone mapping |
| dcc-mcp-substance3d-painter | HTTP MCP server inside Painter | small typed set | no separate server process |
| MCP Pro for Painter (paid, $15) | remote scripting, no plugin | 215 tools | broadest API coverage: channels, UV tiles, symmetry, display and shader settings, naming / budget validation, unused-resource audit, workflow record and replay, events, undo with one-step mutations, async bake and export |

All of them wrap Painter's Python API. None paints: MrReverso's README says so directly
("Painter's Python API has no brush strokes"), and none of the others lists a stroke tool.

## What only this one does

* **Real brush strokes and paths.** Tablet events injected into the viewport under an
  orthographic camera, so a stroke lands where a UV or world coordinate says it should.
* **Painting by description in world space.** A layer document ("panel lines here, wear on
  convex edges, grey above this plane, serial number on the fin") is evaluated on a per-texel
  3D atlas outside Painter and installed as fill layers with masks. Seam-free, in world units,
  any mesh, UDIMs, about 8 s for a full aircraft livery and under 1 s for an edit.
* **Eyes that do not depend on the Painter window.** Offline labelled orthographic views with
  a world grid and part names, pixel picking to 3D, lines traced on a view.
* **Reference pictures.** A blueprint or photo is registered to the model by silhouette;
  colours, dark lines or line centrelines are taken from it onto the surface.
* **A closed loop.** `painter_surface_readback` exports what Painter really computed and
  compares it with the plan, naming the layers that do not show as planned. Baked AO and
  curvature from Painter feed the offline engine.
* **Native, editable result when possible.** `painter_surface_build` turns the same document
  into geometry masks, generators, anchors and smart materials; only what Painter cannot
  express becomes a bitmap.
* Self-checks on every paint call: seam continuity, left / right symmetry, parts touched.

## What others have and we now match

| Capability | Who had it | Here |
|---|---|---|
| One undo step and one recompute per operation | MCP Pro, vvvssfffg | paint documents, native builds, line masks and `painter_batch` run inside `ScopedModification` |
| Batch several calls in one round trip | MCP Pro | `painter_batch`, with `$0.uid` references between calls |
| Undo / redo | MCP Pro | `painter_undo`, `painter_history` (Painter's own QUndoStack, reached through the History panel; the Python API has no undo call) |
| Engine export profiles with verification | vvvssfffg, MrReverso, MCP Pro | `painter_export_engine`: unreal, unity_urp, unity_hdrp, godot, gltf; reports missing files and omitted channels |
| Per-channel capture without the window | MrReverso | `painter_surface_readback` + `painter_surface_view(mode="painter", channel=...)`, from any labelled view |
| Dry run and rollback | vvvssfffg | `painter_batch`: all or nothing by default; `dry_run` runs the calls, reports what changed in the layer stacks, then undoes them |
| Snapshot and diff of the layer stack | vvvssfffg, MCP Pro | `layers.snapshot` op and `"changes"` in `painter_batch` (nodes added, removed, changed, moved) |
| Bake preflight | vvvssfffg, MCP Pro | `painter_bake_preflight`: high-poly / cage files, the file URL trap, enabled bakers, plus UV checks from the mesh (no UV area, stacked islands, tile borders, uneven density) |
| Channel and texture-set management | MCP Pro | `painter_texture_sets`, `painter_set_channel`, `painter_set_resolution` |
| Project QA | MCP Pro | `painter_audit`: default names, hidden and empty layers, duplicate names, unused project resources. No naming-rule or budget configuration |
| Refusing bad parameters | (none listed) | ops reject parameters they do not read, with the accepted names |

## MCP Pro's 215 tools, category by category

MCP Pro lists its tools by category on its product page (names given for about a third). Each
category is matched below with the tool that covers it here. Where MCP Pro has one tool per
setting, this server has one tool per intent with every setting as a parameter, so an LLM
makes one call ("a rough red-brown fill, triplanar, scale 2, only on the canopy") instead of
six.

| MCP Pro category (count) | Here |
|---|---|
| Layer stack (25): add fill / paint / group, delete, rename, move, opacity, blending, visibility, content filters, anchor layers, instances | `painter_insert_layer` (fill set up in the same step, `kind="instance"`), `painter_set_layer` (rename, visibility, opacity and blending per channel or all, move, copy, several layers at once), `painter_add_effect`, `painter_delete_layer` |
| Masks (10): black / white mask, mask generators, geometry mask per mesh, UDIM masks | `painter_set_layer(mask=..., geometry_mask_json=...)` (mesh parts matched loosely or by regex; UDIM numbers), `painter_add_effect` (generator, fill, levels, compare, colour selection, smart mask) |
| Materials (15): smart materials, smart material from layers, variations, set colour, set source | `painter_insert_smart_material`, `painter_set_fill` (material, channels, parameters by UI label, presets, image inputs, anchors), `painter_assets(save_smart_material)`, `painter_stack_recipe` for variations on every texture set |
| Channels & properties (13): add / remove channel, channel visibility, content curves, generic get / set | `painter_set_channel`, `painter_set_layer(active_channels_json)`, `painter_add_effect(kind="levels")`, `painter_inspect_layer`, `painter_get_parameters` / `painter_set_parameters`, `painter_call` |
| Baking & mesh maps (11): bake all, AO, curvature, status, list baked, import mesh map | `painter_bake`, `painter_bake_sets` (several sets, linked settings), `painter_bake_preflight`, `painter_texture_sets` (baked maps), `painter_texture_set_tools(mesh_map)` |
| Engine export (16): Unreal, Godot, Unity URP / HDRP, metal-rough / spec-gloss, async, custom preset | `painter_export_engine` (verified files, omitted channels listed), `painter_export_textures` (any preset or config) |
| Texture sets & UV (10): list, info, resolution, select, UV tiles | `painter_texture_sets`, `painter_set_resolution`, `painter_texture_set_tools(active / tile_resolution)` |
| Project & search (14): open / create / save, metadata, find layers by type or blending | project tools, `painter_project_file(metadata)`, `painter_find_layers` (name, regex, type, blending, resource, every texture set) |
| Colour, shader & display (15): colour profile, shader, environment, exposure / tone map, renderer, MSAA | `painter_display`: environment, LUT, tone mapping, every shader parameter (`alg.shaders`). Exposure, renderer and MSAA have no API in Painter 12.2 |
| Symmetry & selection (7) | `painter_display(painting_symmetry)` for the paint tools, fill-projection symmetry in `painter_set_fill`, `painter_set_layer(select=...)` |
| Validation / QA (6): naming, budget, unused resources, audit | `painter_validate` (naming regex, default names, resolution range, texture-memory budget, required channels, layer count, nesting), `painter_audit` |
| Batch & workflow (12): apply across sets, export all sets, record / replay | `painter_batch` (one undo step, dry run, rollback), `painter_stack_recipe` (capture once, apply to `"*"`), `painter_export_engine` on every set by default |
| Events (5): subscribe, poll, wait | `painter_wait_idle` (busy flag plus texture-recompute events), bake and reload status polled inside the tools |
| History (4) | `painter_undo`, `painter_history`; every mutating tool here is one undo step |
| Introspection / self-test (10) | `painter_status`, `painter_list_ops`, `painter_batch(dry_run)` diff, the offline fake-API test suite |
| Utility (6): ping, execute_python / js, screenshot | `painter_status`, `painter_exec`, `painter_screenshot`, `painter_surface_readback` (real maps, no window needed) |
| v1.3 (36): smart material / mask export, mesh export, geometry mask include / exclude, async and linked bakes, colour selection and compare mask, fill projection modes | `painter_assets`, `painter_project_file(export_mesh / reload_mesh / save_copy / save_template)`, `painter_set_layer`, `painter_bake_sets`, `painter_add_effect`, `painter_set_fill` |

Left out on purpose: one tool per setting (`set_layer_opacity`, `set_blending_mode`, ...),
per-engine export tools (one profile parameter instead), `clear_undo_stack` (destroys the
person's history), `dump_painter_api` / `probe_api_path` (`painter_exec` does both when needed).

## Beyond what the others offer

* **Recipes.** `painter_stack_recipe` turns any stack into readable JSON (fills with sRGB
  colours, every generator parameter, projections, masks, anchors) and builds it back
  exactly, on any texture set or project. Round trip tested to be lossless. This is also how
  layers are moved and copied, which Painter's API cannot do.
* **ID masks by name.** `painter_id_map_colors` reads the baked ID map, folds anti-aliased
  border pixels into the real IDs and says which mesh parts each colour covers, so a colour
  selection mask can be asked for as "the canopy frame".
* **Geometry masks by meaning.** Mesh parts are matched loosely or by regex
  (`"/wheel/"`), UDIM tiles by number; a mask with no pixels at all is the cleanest mask.
* **No silent half-states.** Setting a fill's active channels resets its sources in Painter,
  so the fill tool always sets channels first; a roughness-only fill does not paint grey
  base colour over the stack; every mutating call is one undo step; `painter_wait_idle`
  keeps read-backs and exports from catching a half-computed stack.

## What others have and we still lack

1. **Exposure, environment rotation, renderer and MSAA settings** (MCP Pro). Painter 12.2
   exposes none of them to Python or JavaScript; only the Display Settings panel has them.
2. **Sandboxed code execution and filesystem allowlists** (Navelol, vvvssfffg). Our
   `painter_exec` runs anything; acceptable for a single-user private setup, not for sharing.
3. **Remote scripting transport with no plugin install** (MCP Pro, vvvssfffg). We need the
   plugin because stroke injection and viewport access need to live inside Painter's Qt loop.
4. **Deleting unused project resources.** Nobody can: Painter exposes no API for it.
   `painter_audit` counts them and File > Clean removes them.
5. **macOS / Linux testing.** Only verified on Windows with Painter 12.2.

## Known weak spots of ours

* Line work extracted automatically from a reference is topologically clean after repair
  (no loose ends or doubles on the F.3), but its positions are only as good as the tracing.
  Hand-traced or section-plane lines are still more accurate.
* Offline generator previews (edge wear, dirt) approximate Painter's; exact only after
  `painter_surface_build` and a read-back.
* The read-back, batch, undo and engine-profile ops, and the MCP Pro matching tools (fills,
  effects, layer edits, recipes, display, assets), are confirmed in a running Painter 12.2 on
  one project; `docs/api-findings.md` lists what was checked and the few names still
  unconfirmed (bake queue, mesh reload and the shader-parameter write were not run live).
