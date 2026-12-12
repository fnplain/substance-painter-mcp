# Error log

Every defect this MCP has had, why, what fixed it, and what stops it coming back.
One row per defect. Add new ones at the bottom of their section; keep rows short.
Guard = the test (in `tests/`) or the built-in self-check that fails if the fix is undone.
"live" = Painter-only behaviour, confirmed in Painter, no offline test possible.

Self-checks that run on every result: `painter_surface_paint` reports per layer the parts
touched, `anomalies` (from `surface/anomaly.py`: seam breaks, thin or beaded lines,
pinholes, specks, sub-texel dots, gutter faults, posterised gradients, out-of-range
values) and line-work faults; `painter_surface_readback` runs the same checker on
Painter's real textures. `scripts/anomaly_bench.py` runs a standard document on any OBJ.

## Output quality (what the person sees)

| # | Defect | Cause | Fix | Guard | Status |
|---|---|---|---|---|---|
| Q1 | Lines break at UV seams (21 of 48 crossings on the F.3) | UV-space stroke rasteriser | per-texel field painter (`fields.curve_distance_v`) | `test_surface_engine::test_line_crosses_uv_seam_without_break`, `test_surface_general::test_line_across_seam_any_scale`, self-check `seam_break` | fixed |
| Q2 | Crisp edges and lines next to a UV seam read 0.75 on one side and 0.25 on the other | `Atlas._pad` clamped gutter texels onto the triangle, so bilinear filtering at island borders blended the edge value, not the continued surface | gutter within 2.5 texels uses extrapolated barycentrics (cache v3) | `test_regressions::test_crisp_edge_on_uv_seam_is_continuous` | fixed (bottle 31 breaks to 0, F.3 panel lines 12 to 0) |
| Q3 | Beaded / shimmering lines at 2K | lines about 1 texel wide | world-unit widths; checker flags lines whose centre never reaches full value | self-check `thin_lines`, `beading`; `test_regressions::test_checker_flags_lines_thinner_than_two_texels` | fixed (guarded) |
| Q4 | Rivets one texel across: flicker, vanish, 873 lone dots on the jet | rivet radius below the texel size | rivets leaf never paints under 2.5 texels (`min_texels`, reported as adjusted) | self-check `subtexel_dots`; `test_regressions::test_checker_finds_seeded_defect[subtexel_dots]` | fixed |
| Q5 | Dangling, doubled and stray line fragments (134 free ends, 13 doubles on the jet) | each view traces part of a seam, slightly misaligned | `linework.repair` (merge views, extend, weld, trim doubles/stubs, drop orphans), `chains.prune` | `test_surface_linework.py`, `test_junctions.py`, self-check `linework` | fixed |
| Q6 | Stray line across the wing underside | straight UV chord between samples on different parts | `uvmask.lines_from_chains` splits UV steps > `max_uv_jump`; back-facing points dropped | `test_regressions::test_uv_mask_never_draws_long_uv_chord` | fixed |
| Q7 | Dotted fragments across hidden geometry | long 3D chords in traced chains | `fields.split_long_chords` (default on) | `test_regressions::test_long_chords_are_split` | fixed |
| Q8 | Stray blob of line paint inside a recess (-16,-54,-507) | the traced chain itself began with two points that jump 5 units up the recess wall; repair kept them | `linework._trim_hooks`: an end piece under 2.5 tol that turns over 60° and reaches no other line is cut (5 on the jet) | `test_hook_at_a_line_end_is_cut`; report `trimmed_hooks` | fixed (live native18 read-back: no anomaly there) |
| Q9 | Uneven line widths | widths in UV units on the bridge path | world-unit widths (`uvmask` width × piece ratio; engine distance field) | self-check `uneven_width` (width constant in texels while density varies); `test_regressions::test_checker_flags_width_set_in_texels` | fixed |
| Q10 | Wobbly ellipses, overshoots | cleanup fitting in the benchmark harness | overshoot trim in `junctions.connect`; ellipse fit harness-only | `test_junctions::test_trim_overshoot` | fixed / harness |
| Q11 | White dashes in edge wear on faceted curves | feature edges on edges the model shades smoothly | `edges.feature_edges(respect_smoothing=True)` | `test_edge_wear_ignores_facets_of_smooth_curves`; self-check `speck`, `subtexel_dots` | fixed |
| Q12 | AA smear around degenerate UV triangles | raw texel size of zero-UV-area faces | clamped `Atlas.TEXC` (0.05–3 × median) | `test_regressions::test_halfspace_survives_zero_area_faces` | fixed |
| Q13 | Halfspace / box edges: divide by zero and hard edges on zero-area faces | used raw `TEX`, not `TEXC` | `fields.halfspace_v` uses `TEXC` | same test | fixed |
| Q14 | Decal and disc facing cut aliased | hard angle gate | `fields._gate`: 4-degree ramp | self-check `hard_edges` | fixed |
| Q15 | Facing masks break at UV seams | shading normals split at UV seams | `Mesh.paint_normals` (smoothing groups across seams) | self-check `seam_break` | fixed; residual on sliver triangles whose corner normals swing about 90° (mesh limit) |
| Q16 | Face-normal gating dropped texels on faceted curves | gate on face normals | gate on smooth paint normals | | fixed, no unit test |
| Q17 | Rivets / repair silently skipped on chains without normals | `rivets()` skips chains lacking normals | normals taken from the surface (`Compiler._chains`) | `test_regressions::test_rivets_on_chains_without_normals` | fixed |
| Q18 | Seam breaks in Painter's real base colour (173 at 0.12) | Painter generators reading baked AO / world normals that jump at UV seams | facing painted by the engine; baked AO health check; seam check counts only breaks beyond the local slope | read-back `anomalies`, `baked_occlusion_seams` | fixed: live native18/19 read-backs 0 at 0.25, 12 faint at 0.12 (cavity/dirt now engine bitmaps, Q24) |
| Q19 | Old seam check: 38 "breaks" on clean thin lines | inset samples 0.5 texel apart on a steep line | slope allowance + on-edge reading; sub-1.5-texel triangles unresolved | `test_regressions::test_checker_finds_seeded_defect[seam_break]` | fixed |
| Q20 | Overlapping UV islands: asymmetric paint on every copy; overlap under-reported | stacked UVs; bridge subsampled 4000 points | engine counts every texel (`Atlas.overlap_report`), checker skips stacked texels | `test_surface_general::test_stacked_uvs_are_reported` | fixed: bridge report tests every distinct 1/4096 UV cell (up to 200k) instead of 4000 points |
| Q21 | Tolerances broke small models (7 cm model welded to a few points) | absolute tolerances | all tolerances relative to the mesh diagonal | `test_surface_general::test_line_across_seam_any_scale[0.001]`; bench meshes from 2 cm to 30 m | fixed |
| Q22 | Cavity mask banded: 92 levels, a step every 1.1 % (jet native12, 227k texels flagged) | Painter's 8-bit AO bake stretched 2.86x by cavity contrast | `service.dequantize`: an in-island blur of 8-bit scalar bakes, clipped to half a code step (still rounds to the export) | `test_eight_bit_bake_is_dequantized_before_stretching`; jet cavity banding 227,692 → 0 | fixed |
| Q23 | A new bake could get an older bake's masks after a restart | `baked_stamp` was a read-back counter, part of the disk cache key | stamp is a digest of the baked data | `test_new_bake_is_not_served_a_cached_mask` | fixed |
| Q24 | Cavity and dirt broke at seams (181 and 114 breaks) though bitmap terms were asked for | a bake breaking on 2–4 % of seam edges still "agreed" at 5 %, so the engine and Painter's generators used it | bake fails above 1 %; a failing bake is not fed to the engine; cavity, ao, dirt go to engine bitmaps unless `native_terms` keeps them | `test_bake_that_breaks_at_seams_routes_cavity_ao_dirt_to_engine`; jet native14: cavity 13, dirt 8 breaks | fixed |
| Q25 | Cluster of rivet specks where two seams meet (-14,54,-466) | each seam's rivet rows run through the junction: rivets land on the other seam or nearly touch | `chains._declutter`: drop a rivet within 0.6 offset of another seam or within half a pitch of a kept rivet of another seam (501 of 19,654 on the jet) | `test_rivet_rows_are_thinned_where_seams_meet` | fixed (live native18 read-back: no anomaly there) |
| Q26 | Rivets on a flap edge paint 1 to 2 texel dots on the wing beside it (463,1,-231); then rivets cut in half where two parts are flush | rivet discs are a 3D distance gated only by normal; parallel skins of two parts pass. Part-only tagging then cut flush neighbours | rivet samples carry the part under them (`Compiler._sample_parts`); `curve_distance_v` skips another part only if it lies more than 1/4 texel off the rivet's tangent plane | `test_rivets_paint_their_skin_not_a_parallel_one`; jet rivets: specks 21 → 10 vs part-only | fixed (live native18 read-back: no anomaly there) |
| Q27 | Rivets became 1-texel dots on stretched UVs (Suzanne: 72 dots, toy car 9) | minimum size taken from the median texel of the texture set | rivets sized from the largest texel near each one on any set (seam sides agree), grown up to 4x; beyond that listed in `adjusted.rivets_too_small_for_uvs` | `test_rivets_hold_their_size_in_texels_on_stretched_uvs`; Suzanne dots 72 → 0 | fixed |
| Q28 | Lines beaded into dots on stretched UVs (Suzanne panel line: 13 dots) | fixed world width, no texel minimum | lines at least 1.5 texels where they lie (same local texel rule, per 10 % width group), up to 4x | `test_lines_hold_their_width_in_texels_on_stretched_uvs`; jet panel lines: 1 % of texels change | fixed |

## Painter integration

| # | Defect | Cause | Fix | Guard | Status |
|---|---|---|---|---|---|
| P1 | Painter crashed during a UV-overlap job | `bytes(QImage.constBits())` on Painter's main thread | `pixels.rgb_bytes`: copy through Qt's PPM writer | `test_regressions::test_plugin_never_reads_raw_image_memory`, `::test_ppm_copy_parses` | fixed (live: 4 view captures, colours correct) |
| P2 | Roughness and metallic missing from exports on Painter 12 | channels renamed (SpecularRoughness, BaseMetalness) | `exportcfg.doc_map_name` | `test_readback::test_openpbr_channel_names_map_to_export_names` | fixed |
| P3 | Texture-set names returned as "<bound method …>" | `TextureSet.name` is a method on 12.2 | `ops._tsname` (also `stackops.tsn`): call it when callable | `test_regressions::test_texture_set_name_is_called` | fixed |
| P4 | Undo failed about one time in three | main-window wrapper garbage-collected, children died | `ops._main_window` keeps one reference | live (9 consecutive calls) | fixed |
| P5 | Undo hit dead Edit-menu actions | actions rebuilt after each step | Painter's QUndoStack via QUndoView | live | fixed |
| P6 | Unknown parameters silently ignored | ops read params with `.get` | `paramcheck` + `registry.dispatch` refuse unknown keys | `test_paramcheck.py` | fixed |
| P7 | "Internal C++ object already deleted" after relaunch | stale widget wrappers | `native._live_widgets`, `_live_child`, re-fetch `viewer()` per view | live | fixed |
| P8 | Native strokes misplaced on real-size meshes | ortho height is in scene-radius units | `native.ortho_unit` | live | fixed |
| P9 | Fill colour stayed default grey | `active_channels` set after `set_source` resets sources | `panels._apply_fill` order | live | fixed |
| P10 | New layer stuck on a spinner | resource re-imported under an existing name | unique `claude_…_<ms>` names; `resource.import` and fill sources add the suffix to a caller's name (`keep_name` opts out) | live (masks); `test_imports_get_fresh_names` | fixed (live: two imports got distinct names, `keep_name` kept it) |
| P11 | Captures showed other windows; Painter had to stay in front (captures popped it on top, `ui.screenshot` read the screen even when covered) | screen grabs of a covered or minimised window | `capture.py`: PrintWindow renders the window into our bitmap; minimised Painter restored behind other windows for captures and strokes; the screen is read only if nothing covers Painter | `test_no_capture_reads_the_screen_without_checking_for_covering_windows`, `test_capture_crop_box_maps_widget_into_printwindow_bitmap` | fixed (live: minimised and covered by 18 windows; correct pixels, nothing from other apps, foreground and z-order unchanged) |
| P12 | Capture right after a build showed white | Painter still computing | wait for `project.is_busy()` | live | fixed |
| P13 | `junctions.connect` IndexError | grid indices stale after trims | collect trims/extensions, apply after the scan | `test_junctions.py` | fixed |
| P14 | `HipolyMesh` silently ignored | needs a `file:///` URL | `ops._as_file_url`, bake preflight | `test_review::test_preflight_catches_silent_bake_failures` | fixed |
| P15 | Dry run left layers behind when history was unreachable | applied before checking the stack | refuse up front | live | fixed |
| P16 | `set_brush` size had no effect / "Tool toolbar not found" after relaunch | Painter builds the brush toolbar only while a paint layer or mask is selected and a painting tool is active; after a relaunch a fill layer was selected, so there was no toolbar to set | `paint.set_brush` takes `layer_uid`/`target` and selects it first; the error is now kind `no_paint_target` and says what to select. Live on 12.2, Painter minimised: size 6 and 14 set and read back | live check | fixed |
| P17 | Captures include grid, axis and HUD | not hidden during grab | `capture.hud_hidden`: overlay widgets inside the viewport hidden for the grab (listed as `hud_hidden`) | | fixed (live: hides viewport_comboboxes and viewer_help, restored after) |
| P18 | Top/bottom view lines spill onto side-facing skin | no view ownership in engine tracing | bridge `own_dirs` (opt-in) | | open in the engine |
| P19 | Side lines ~5 px off; perspective references | low-res, perspective drawing; affine registration only | | | open (needs pose solve) |
| P20 | Every surface tool failed after following the README install | README installed without the `[surface]` extra (numpy, scipy, Pillow) | README installs `.[surface]`; the error names the extra | usefulness review | fixed |
| P21 | Installing downgraded mcp 2.x to 1.x | `mcp<2` pin; mcp 2 renamed FastMCP to MCPServer | import falls back to `mcp.server.mcpserver.MCPServer`; pin `mcp<3` (70 tools list and call on mcp 2.3.0) | usefulness review | fixed (image results on mcp 2 not yet exercised) |
| P22 | `painter_set_fill(active_channels_json="keep")` refused: "active_channels is not valid JSON" (also "all", `projection_json="Triplanar"`, `painter_surface_view(fit_json="<part>")`, `painter_add_effect` "all") | the documented bare words went to `json.loads` before any word was checked | `server._json_or_word`: listed words first (any case, bare or JSON-quoted), other non-JSON text kept as a name, malformed JSON still an error; `tools_channels._list` decodes JSON-quoted names | `test_pro_tools::test_set_fill_accepts_the_documented_active_channel_words`, `::test_bare_word_json_arguments_of_other_tools` | fixed |
| P23 | `painter_import_resource` without a name kept the file's name (`m_bolt_bg`, no suffix) while a named import got one; importing the same file again clashed (P10 spinner); fill sources and mesh maps given as files had no suffix either | `_fresh_name` suffixed only a caller's name; with none Painter named the resource after the file | `ops.import_name`: every import is `<name or file stem>_<ms>`, strictly increasing; used by `resource.import`, `layers.set_fill_source`, fill sources by file (`stackops.resource_id`) and `textureset.mesh_map`; `keep_name` keeps the name; docstring says so | `test_pro_tools::test_every_import_gets_a_fresh_name` | fixed |
| P24 | Painter's status bar showed "[Python] This method is deprecated, use the property with the same name instead." after bridge calls | `TextureSet.name()` is deprecated since API 0.3.4 (Painter 11.0); the property's string stays callable for old scripts and warns on each call. `_tsname` (P3) called it whenever callable, and `ts.name()`, `_try(ts.name)` and `setops._texts` (UV tile names) called it directly | `ops.prop_or_method`: a string is used as is, only a non-string (an older Painter's method) is called; every texture-set name read goes through `_tsname`. Not changed: `surfacelayers.mesh_info` still calls `s.name()` (being reworked separately) | `test_pro_tools::test_texture_set_names_are_read_as_properties_without_the_deprecated_call` | fixed offline (not yet seen gone in Painter) |

## Dev harness (not shipped)

| # | Defect | Fix |
|---|---|---|
| H1 | Jobs ran empty | atomic write + done marker |
| H2 | Job ran before the project loaded | runner waits for the project |
| H3 | Tracers overwrote each other's /tmp scripts | one work dir per tracer |
| H4 | Tar of mask folders raced with the copy | tar from local disk |
| H5 | Checker called an edge lying on a UV seam a hard edge (fox halfspace on its mirror seam: 1,506) | hard-edge test starts two texels in from island borders |
