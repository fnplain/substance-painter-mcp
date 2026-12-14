# Surface engine: see the model in world coordinates, paint by description

Painting is described, not drawn. Every texel of every texture set knows the 3D point
it shows (the *geometry atlas*), so each paint operation is a function of world
position, normal and part name, evaluated per texel. Results are seamless across UV
seams and texture sets, the same at any resolution, and line widths are in world units
(Painter's scene units: centimetres for an FBX mesh, so 100 x Blender's metres).

The heavy work runs in the MCP server process (numpy, scipy, pillow:
`pip install "substance-painter-mcp[surface]"`). Painter only exports its mesh once and
installs finished masks as fill layers (about 0.1 s per layer per texture set).

## Tools
| tool | what it does |
|---|---|
| `painter_surface_load` | export the mesh, build the geometry atlas (about 10 s, once per mesh) |
| `painter_surface_view` | offline render with a labelled world-coordinate grid and part names; returns a `view_id` (about 1 s) |
| `painter_surface_pick` | 3D position/normal/part under pixels of a view image |
| `painter_surface_paint` | compile a layer document, install it in Painter, self-check it, return a preview |
| `painter_surface_readback` | export what Painter really computed (channels, baked maps) and load it: view it from any angle, compare it with the plan, feed baked AO / curvature to the engine |

## Layer document
See the `painter_surface_paint` docstring for the full mask language. Example:

```json
{"layers": [
  {"name": "Base", "fill": {"basecolor": "#b4b8b6", "roughness": 0.55}, "mask": "all"},
  {"name": "Upper grey", "fill": {"basecolor": "#8a9096"}, "mask": {"facing": {"dir": [0,1,0], "lo": -0.12, "hi": 0.05}}},
  {"name": "Walkway", "fill": {"basecolor": "#202020"},
   "mask": {"curves": {"trace": [{"view_id": "s1", "points": [[507,800],[536,800],[536,918],[507,918]], "closed": true}], "width": 2}}},
  {"name": "Edge wear", "fill": {"basecolor": "#d6d8da", "metallic": 1},
   "mask": {"mul": [{"edges": {"kind": "convex", "min_angle": 40, "radius": 2.5, "power": 2}},
                    {"levels": [{"noise": {"scale": 6}}, 0.45, 0.6]}]}}
]}
```

## Self-check (every paint call, about 0.3 s)
* `seams`: every UV-seam edge on smooth surface is sampled from both sides; a difference
  is a visible break. On the F.3 benchmark the old stroke rasterizer broke 21 of 48 painted
  seam crossings; the field painter broke 0.
* `parts_touched`: area share per part, to catch overspill.
* `symmetry_x` (with `"expect_symmetry": true`): painted texels with no mirror partner.
* `linework` (any `curves` / `rivets` layer): loose ends, doubled runs and orphan fragments,
  with world positions to look at. An end is fine when it meets another line, a hard edge,
  a part passing through, or the end of the surface it lies on.

## Line repair (on by default for `curves` and `rivets`; `"repair": false` turns it off)

Lines traced from several views arrive as pieces of the same seam, each a little off. Before
rasterizing, `linework.repair` works on the 3D surface, not in an image:

1. pieces of one seam seen from different views are shifted onto one section plane;
2. doubled runs are cut, keeping the closed or longer line;
3. every loose end walks on over the surface, inside its own section plane, until it meets
   a line or an edge; lines that go around a body close into rings;
4. an end that stops just beside a line is welded to it; short stubs are cut back.

F.3 benchmark (384 traced pieces): loose ends 138 to 0, doubled runs 13 to 0, in about 3 s.
It cannot know where the real aircraft's seams are; it only makes the traced ones whole.

## Read-back: checking the real result (`painter_surface_readback`)

The preview is the engine's own prediction. The read-back is Painter's answer: the project's
actual maps, exported at a small size (1024 by default) through an in-memory export preset.

* `painter_surface_view(mode="painter")` renders the real base colour on the labelled views;
  `channel="roughness"`, `"mesh:curvature"` and so on show any other map that was read back.
* `clay` and `parts` views render the low-poly mesh only. Pockets, holes and parting lines
  that exist only in the baked normal map do not show there, so text placed from a clay view
  can cross a pocket. Read back `"mesh:curvature"` and place text and decals on
  `painter_surface_view(mode="painter", channel="mesh:curvature")`. A clay or parts view
  says so in `baked_detail` whenever the project has baked maps (`painter_surface_load` asks
  Painter which sets have them). Shading clay with the baked normal map instead was left
  out: Painter's normal map is tangent-space and the engine has no tangent frames to decode
  it.
* `compare` (returned by the read-back whenever a paint document exists) lists, per texture
  set, the share of texels where Painter differs from the plan, where they are (parts, world
  position), and the document layers that mostly do not show as planned. Only texels the
  document covers completely are compared, at the read-back's resolution with a one-texel
  tolerance. On the jet, dropping any one of 11 layers in the "Painter" result names that
  layer; an identical result reports 0.1 % (thin lines at half resolution).
  `mode="difference"` shows the differing texels in white. Layers deleted in Painter since
  they were painted are left out of the comparison and listed as `deleted_since_painted`.
* Baked mesh maps become inputs: `{"baked": "curvature"}`, `{"baked": "ambient_occlusion"}`,
  `{"baked": {"map": "position", "channel": 1}}`. Once Painter's AO or curvature is loaded,
  the offline `dirt`, `cavity`, `ao` and `curvature` terms use it instead of the engine's
  own approximation, and cached masks that depend on it are rebuilt.

* Reading back `"mesh:position"` also checks the engine itself: Painter's baked position map
  is fitted to the atlas' per-texel 3D positions and the result says whether they agree
  (`atlas_vs_painter_position`). Disagreement means the engine is working on a stale or
  different mesh than the one Painter textures, which would misplace everything it paints.

Installing a document, building a native stack and `painter_batch` each make one entry in
Painter's history and trigger one texture recompute (`layerstack.ScopedModification`), so a
whole livery is a single Ctrl+Z, or `painter_undo`.

## Speed (F.3 jet, 22k triangles, 2 x 2048^2 texture sets, 4-core cloud CPU)
| step | before | now |
|---|---|---|
| load: geometry atlases | 8.4 s | 4.1 s, 1.6 s from the disk cache |
| demo1 document, full compile (11 layers, with line repair) | 78.5 s | 7.3 s |
| same document in a new session (MCP server restarted) | 78.5 s | 0.9 s |
| re-send unchanged document | 2 s | 0.6 s |
| edit edge-wear levels / panel-line width | ~20 s | 0.8 s / 2.3 s |
| ambient occlusion for dirt / cavity (128 soft directions, smoothed, seam-free) | 17.6 s (32 directions) | 28 s once per mesh, then from disk |

How: masks are evaluated on compact per-texel arrays; a product evaluates its cheapest,
most selective factor first and every later factor only where the result can still be
non-zero (noise only near edges, curve distance only on upward-facing skin...); local
shapes query a spatial grid; KD-tree queries are parallel and k=8 only where the normal
gate needs it; expensive terms are memoised by texel subset so edits recompute only what
changed; texture sets and independent layers compile in parallel (identical masks); atlases rasterize vectorized, in parallel, and
are cached on disk. Inside UV islands the masks are identical to the old engine.

Kept on disk beside the atlases, so a restarted server does not redo them: compiled layer
masks, repaired line work and the ambient occlusion bake. Each entry is keyed by the mesh,
the layer's own description, the modification times and sizes of every file it reads
(chains files, decal images) and a hash of the engine's source, so an edited file or an
updated engine never gets an old result.

Masks with broad soft areas (fades, grime, soot) are written as 16-bit PNGs, hard masks and
lines as 8-bit (`"mask_bits"`: 8, 16 or "auto" per document or layer). Painter blends colour
in linear light, where one 8-bit mask step near the dark end is up to 13 sRGB levels: bands.
Checked live: Painter keeps the 16-bit precision and reads both depths the same way.

## Any mesh
* Tolerances are relative to the model size (a 7 cm toy car and a 28 m jet behave alike).
* UDIM: a material whose UVs span several tiles gives one atlas per tile, keyed
  `"Material.1002"`; a material on a single off-origin tile wraps into 0..1.
* Stacked / overlapping UV islands are detected at load (`uv_overlaps`): paint on one copy
  shows on all, fine for symmetric paint, wrong for text and decals. The atlas keeps, for
  each stacked texel, the point of the hidden copy too (`Atlas.shadow`): masks are evaluated
  on every copy and a shared texel takes the larger value, so a world-space region on the
  hidden side (a box on -X of a mirrored part) paints, on both copies as Painter shows it,
  and the self-check names the hidden parts and where. `painter_surface_pick` marks points
  whose texels another copy shares (`stacked_uv`). Bakes, earlier layers (anchors) and
  occlusion are per texel and read from the shared texel. Cost: up to twice the texels to
  evaluate on fully mirrored texture sets.
* Decal images paint their alpha when they have transparency (RGBA, LA, a palette with a
  transparent colour) and their brightness otherwise (L, RGB, 16-bit grey, 1-bit, or an
  alpha that is opaque everywhere): white paints, black does not.
* `text` and `decal` are planar projectors looking along `-(right x up)`. `center` need not
  lie on the surface: the projector snaps to the surface nearest to `center` along that
  axis (in front of it or behind it) that faces it within `max_angle` (if nothing under
  `center` does, a hole, the nearest such surface under the rectangle). It reaches `depth`
  world units in front of and behind that surface (default: half the rectangle's diagonal)
  and paints only the first surface each ray meets, so the far wall of a hollow part or a
  second object behind stays clean. Before, it took surfaces within half the rectangle's
  longer side of `center` itself: text 2.8 units off a receiver painted at height 1 and
  vanished at height 0.8.
* Every term of a mask that covers nothing is named in the self-check with its likely cause
  (`'Markings': union item 3 (text 'SAFE') covers nothing: it lands on no surface ...`; an
  empty image, a projector that meets no surface, an unknown part name, other factors of a
  product removing it), not only a layer that paints nothing at all. Only the deepest empty
  term is named: a product emptied by one factor names that factor.
* Paint normals are continuous across UV seams (many assets split shading normals there),
  hard edges sharper than 50 degrees stay hard.
* Edge wear skips edges the model shades smoothly (`respect_smoothing`), so low-poly smooth
  surfaces get no facet dashes. Densely sampled chains are split at long 3D chords
  (`split_chords`).
* The seam check skips spots the texture cannot resolve (UV islands thinner than a texel)
  and reports them as `unresolved_seam_edges`.

## Reference pictures (`painter_surface_reference`)
Register a blueprint, photo or render to a view of the model by silhouette, with no point
pairs: moments for the 8 axis orientations (rotated or mirrored references are found),
then a robust least-squares fit on boundary distance fields that ignores outline parts that
genuinely differ (stores, wing sweep). F.3 top/bottom renders: IoU 0.89, median boundary
error 2 px, 1.5 s, with the external tanks reported as mismatch. Afterwards:
* pick or trace on the reference picture itself (`ref_id`);
* paint from it: `{"reference": {"ref_id", "mode": "color"|"dark_lines"|"luma"}}` projects
  the picture onto every texel the view sees (depth tested), e.g. a colour-keyed roundel or
  the reference's own panel lines as a first draft or a check.
* extract its lines as clean 3D chains (`painter_surface_reference_lines`): dark-line
  strength, thinned to 1-px centrelines with T/X junctions closed, simplified, lifted onto
  the surface; paint at any constant world width. F.3 top + bottom: 480 chains in 0.7 s.
  They follow the reference, so where the reference and the model's own relief disagree
  (about half the lines on the F.3, whose interior layout differs from the WT renders by up
  to 60 cm) the hand-traced model positions remain the better choice; use them as a first
  draft for meshes without relief, and as a check.

