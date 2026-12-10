# Surface engine: see the model in world coordinates, paint by description

Painting is described, not drawn. Every texel of every texture set knows the 3D point
it shows (the *geometry atlas*), so each paint operation is a function of world
position, normal and part name, evaluated per texel. Results are seamless across UV
seams and texture sets, the same at any resolution, and line widths are in world units.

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

## Speed (F.3, 2 × 2048², cloud CPU)
* local edits (lines, discs, text, decals): 1–3 s per document (only texels near the shape are evaluated)
* global effects (3D noise, edge wear): 8–20 s per layer
* re-sending a document where only colours changed: 0.3 s (masks are cached by expression)
