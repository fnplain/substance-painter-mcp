# Painter MCP benchmark: error and issue log

Format: date | area | symptom | cause | status

## Found before the benchmark
- 2026-12-09 | camera | native strokes misplaced on real-size meshes | Camera.orthographic_height is in units of the scene bounding radius, not world units (sphere test had radius ~1) | FIXED (native.ortho_unit via project.get_scene_bounding_box)
- 2026-12-09 | layers | fill layer colour stayed default grey | setting FillLayerNode.active_channels after set_source resets the sources | FIXED (activate channels first)
- 2026-12-09 | resources | new layer stuck on spinner, never rendered | re-importing a resource under a name that already exists (with spaces) | FIXED (unique plain resource names)
- 2026-12-09 | capture | screenshots showed other apps | viewport covered by other windows; screen grab copies screen pixels | FIXED (hold Painter on top during grab + occlusion check, fallback to mesh render)
- 2026-12-09 | dev harness | jobs ran empty | spike runner read job files while still being written | FIXED (atomic write + done marker)
- 2026-12-09 | native paint | strokes painted on canopy frame in front of target | native brush paints whatever is in front | KNOWN (use mask method or views without occluders)
- 2026-12-09 | painting quality | test panel layout looked unrealistic | invented layout, no references | ADDRESSED by reference-driven workflow (this benchmark)

## Benchmark run
- 2026-12-09 | references | WT top/bottom renders align to the model silhouette with one affine each (ECC on silhouettes, cc 0.94 top / 0.84 bottom, ~1 px at nose, tail, wing tips) | n/a | OK. Tool gap: registration had to be done in the cloud with OpenCV; Painter's Python has no numpy/cv2, so view.reference only supports hand-picked point pairs | OPEN (port silhouette-based auto-registration into the MCP)
- 2026-12-09 | references | bottom view: silhouette threshold failed first (underside renders dark/yellow, threshold 70 lost most of the jet, cc 0.49) | fixed threshold relative to background | FIXED in benchmark script; MCP capture should return the id-buffer silhouette so callers never threshold colours | OPEN
- 2026-12-09 | references | interior features differ from the user's model: top-fuselage oval hatches and round panels sit ~35 px (~60 units) further aft on the model's own relief than on the WT render, even with the silhouette aligned | different source proportions | RULE: where the model already has modelled/relief detail for a feature, trace on the model's position; the reference decides which lines exist
- 2026-12-09 | references | mirror ambiguity: a symmetric silhouette cannot tell a mirrored reference apart | checked asymmetric items (gun side, probe side) by eye | KNOWN
- 2026-12-09 | tracing | 5 parallel tracers, 213 shapes (top fus 48, top wings 60, bottom fus 26, bottom wings 38, side 41, side mirrored to left = 254 drawn) | ~7-12 min per tracer | OK
- 2026-12-09 | drawing | all 254 shapes drawn in ONE build_line_mask call over 4 views, 2 texture sets: 7.8 s (geometry 6.9 s, rasterize 0.9 s, layers 0.07 s), 0 empty shapes | OK
- 2026-12-09 | capture | verification capture of 4 viewport views: 6.2 s, no occlusion | OK
- 2026-12-09 | capture | viewport captures include Painter's own grid, the red axis line on the centre line, and the colour-space/material dropdowns; tracers mistook grid lines for seams and could not trace on the centre line | OPEN (hide grid/axis/HUD during grab)
- 2026-12-09 | capture | mesh renders are square only and annotate() downsizes to max_size, so hi-res side views needed a hand-written job (define_view 2400x900 + render_mesh) | OPEN (allow width/height + raw image output)
- 2026-12-09 | capture | underside renders dark/yellow-translucent in the viewport; wings show no relief from below | OPEN (offer a flat-lit "relief" render mode: normal/height only)
- 2026-12-09 | tools | tracers had to build their own dark-line (black-hat) maps and "snap to ridge" helpers; look.py had no model enhancement | OPEN (add snap-to-reference-line and a relief/edge view to the MCP)
- 2026-12-09 | tools | tracers shared /tmp and overwrote each other's helper scripts | FIXED for next run (give each tracer its own work dir)
- 2026-12-09 | references | model vs WT internal layout differs up to 40 px (60 cm) on the top fuselage and 4-18 px on the bottom frames; model relief positions used | KNOWN (source mismatch, not a tool bug)
- 2026-12-09 | references | side drawing is low-res and non-uniform (vertically squashed forward, fin off by ~25 px); side lines carry ~5 px error; radome joint position uncertain (x 495 vs 522) | OPEN (needs a better side reference or perspective-aware registration of wt_side_low)
- 2026-12-09 | references | wt_side_low / wt_rear_top are perspective shots; the affine reference tool cannot align them | OPEN (needs camera-pose solve / homography per panel)
- 2026-12-09 | model | right nacelle ends ~y258 with no nozzle in top view, right rear half missing in bottom render below y~1024 | check model / render (may be hidden part)
- 2026-12-09 | mask | uv_overlap_warning: a few samples land on shared UV islands (Fuselage 3, Wings L 3, Wings R 2) | KNOWN, minor
- 2026-12-09 | judgement doubts (for review) | slat trailing edge (8 px vs 30 px line, both drawn), rudder top edge angle, gun port oval, intake lip drawn although physical edge, bottom nose longerons may be gear-well edges | OPEN

## Round 2/3 (cleanup, QA, crash)
- 2026-12-09 23:07 | CRASH | Painter crashed while running job b161 (a UV-overlap analysis: rasterised each part's UVs into 512x512 QImages and read pixels via bytes(QImage.constBits())) | most likely an out-of-bounds raw memory read through constBits() in Painter's PySide, on Painter's main thread; job printed nothing before the crash. Not caused by drawing (v3 layer finished 9 s earlier) | Recovery: relaunch Painter, reopen the scratch copy (autosave 22:58 has v2; v3 is regenerated in ~9 s). Real tornadof3.spp untouched.
- 2026-12-09 | crash safety | NEW RULES: (1) never touch raw image memory inside Painter; pixel analysis happens in the cloud on exported PNGs; (2) save the scratch project before any heavy job; (3) one heavy operation per job, with a time budget; (4) analysis jobs that don't need Painter's scene don't run in Painter | ADOPTED
- 2026-12-09 | masks | stray lines on the wings (e.g. top view right wing at base px (671,460)-(680,442), bottom view left wing diagonal) match mirrored copies of the other wing's lines: Wings Left/Right partly share (mirrored) UV islands, so a line painted on one wing also lands on the other. overlap_report subsamples (max 4000) so it under-reports | OPEN (need per-island overlap map, then draw shared islands from one side only)
- 2026-12-09 | cleanup | QA findings fixed in tools/cleanup.py: ridge snap now limits each END to 1.5 px and prefers the model's own seams over the reference; direction snapping limited to 1 px end movement; split pieces of one seam are unified onto one line; per-shape "snap": auto|model|none, "fit": poly|raw, "side": port|stbd|both, "kind": keepout (clips, not drawn) | FIXED
- 2026-12-09 | side | the "right" camera view (camera at +X) is the jet's PORT side; pass 1/2 put starboard-only items (gun) on it. Side shapes now carry an explicit side and each side is cleaned separately | FIXED
- 2026-12-09 | views | lines stop where the surface turns from one view's ownership to another; frame stations differ slightly between top/bottom and side traces, so some frames kink or don't meet at the view boundary | OPEN (shared frame-station list across views, or an overlap band with matching)
- 2026-12-09 | projection | QA saw 1.5-2.5 px shifts between surfaces at different heights after painting; possible small mismatch between Painter's ortho camera and the stored view camera | OPEN (measure with a known 3D point)
- 2026-12-09 | dev harness | the claude_spike job runner plugin file on disk is a disabled stub since 20:47; Painter was still running the older in-memory runner. After relaunch, jobs will not run until the runner is restored | OPEN
- 2026-12-09 | masks | stray wing lines were NOT shared UVs (checked from the OBJ: no part-to-part or island overlaps). Cause: the line builder drew a straight UV chord of length 0.57 between two samples of one top-view seam (slat/wing/airbrake part change), painting a stray line across the wing underside | FIXED (uvmask.lines_from_chains splits any UV step > max_uv_jump; views.chains_from_view also drops back-facing seam-filler points; side views skip wing parts)
- 2026-12-09 | bridge | after Painter was relaunched, findChild/findChildren kept returning wrappers of deleted widgets (viewport, tool buttons, tool options bar after a tool switch, status bar) -> "Internal C++ object already deleted" | FIXED (native._live_child/_live_widgets: skip dead wrappers, fall back to QApplication.allWidgets, re-find rebuilt parents)
- 2026-12-09 | quality | 2048 texture made 1.5-unit lines look beaded at close range; scratch copy texture sets raised to 4096 and lines redrawn with 2x supersampling: crisp, even width | DONE on scratch copy (user's choice whether to keep 4096)
- 2026-12-09 | native brush | hybrid test: same 7 wing shapes as native screen-space strokes. Brush size from set_brush did not take effect (strokes stayed huge and soft, size 0.4 and 0.03 gave identical results), 11 s vs <1 s for the bitmap | OPEN (brush size control broken after relaunch); bitmap path recommended for panel lines
- 2026-12-09 | timings | v3 full redraw: 281 shapes, 2 texture sets at 4096, 9.0 s (geometry 6.5 s, rasterize 2.5 s); cleanup tool 2-6 s per view; 19 close-up QA captures ~20 s

## Round 4 (2026-12-10): surface engine

- **Runner ran a job before the project loaded** (`s001`: "No project loaded"): jobs dropped while Painter starts. Re-ran as `s010`. TODO: runner should wait for `project.is_open()`.
- **`junctions.connect` IndexError**: trimming and extending chains while the segment grid still pointed at old indices. Fixed by collecting trims/extensions first and applying after the scan.
- **`views.capture` dead viewport wrapper again** (`Internal C++ object already deleted` at `v.width()`): fixed by re-fetching `native.viewer()` per view and requiring `width()` to succeed when choosing the candidate.
- **Painter's Python has no numpy/scipy/PIL**: the surface engine therefore lives in the MCP server process; Painter only imports PNGs.
- **Seam breaks quantified**: the old UV stroke rasterizer broke 21 of 48 painted UV-seam crossings (smooth surface) on the v4 panel lines; the per-texel field painter: 0.
- **Field painter edge cases found and fixed**: degenerate UV triangles (huge texel size) smeared anti-aliasing over a wide area (texel size now clamped to 0.05–3× median); line gating used face normals and dropped texels on faceted curves (now smooth normals, gate at 90°).
- **Open**: a few chains contain long 3D chords (up to 12 units) across hidden geometry; they paint as short dotted fragments. Edge wear on the low-poly mesh shows as white dashes along facet edges; needs a higher min_angle or curvature from a smoothed normal field.
