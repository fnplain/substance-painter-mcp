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

## What others have and we still lack

Listed by how much it would matter for an LLM texturing an asset, most useful first.

1. **Display, shader, environment and symmetry settings** (MCP Pro, Navelol).
2. **Instance layers, compare-mask and colour-selection effects** (vvvssfffg, MCP Pro).
3. **UV tile masks and per-tile resolution** (MCP Pro).
4. **Sandboxed code execution and filesystem allowlists** (Navelol, vvvssfffg). Our
   `painter_exec` runs anything; acceptable for a single-user private setup, not for sharing.
5. **Workflow record and replay, configurable naming and budget rules** (MCP Pro).
6. **Remote scripting transport with no plugin install** (MCP Pro, vvvssfffg). We need the
   plugin because stroke injection and viewport access need to live inside Painter's Qt loop.
7. **Deleting unused project resources.** Nobody can: Painter exposes no API for it. Repaints
   leave replaced mask images in the .spp; `painter_audit` counts them and File > Clean
   removes them.
8. **macOS / Linux testing.** Only verified on Windows with Painter 12.2.

Raw count of thin API wrappers (215 vs our 57) is not on this list on purpose: `painter_call`
and `painter_batch` reach every bridge op, and `painter_exec` reaches the whole Python API.

## Known weak spots of ours

* Line work extracted automatically from a reference is topologically clean after repair
  (no loose ends or doubles on the F.3), but its positions are only as good as the tracing.
  Hand-traced or section-plane lines are still more accurate.
* Offline generator previews (edge wear, dirt) approximate Painter's; exact only after
  `painter_surface_build` and a read-back.
* The read-back, batch, undo and engine-profile ops are confirmed in a running Painter 12.x
  on one project; `docs/api-findings.md` lists the few names still unconfirmed.
