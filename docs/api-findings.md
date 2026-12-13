# Substance Painter API findings

Verified against the **installed** SDK rather than the online docs:

* Substance 3D Painter **12.1.1**
* Python API **0.3.5** (`resources/python/modules/substance_painter/_version.py`)
* Bundled CPython **3.13.9** at `resources/pythonsdk/python.exe`

Much of the material online refers to API 0.3.4 / Painter 11.0.0, so everything below is
one version newer than most documentation assumes.

Everything marked **verified live** was exercised against a running Painter through the
bridge (`scripts/smoke_test.py`), not just read out of the source.

Module source is readable on disk at:

```
<install>/resources/python/modules/substance_painter/
```

This is the authoritative reference — the shipped `.py` files are the real signatures.

---

## Key questions answered

### 1. Does `insert_smart_material` exist? ✅ Yes

`layerstack.insert_smart_material(position, smart_material)` is present at
`layerstack.py:2293`. The resource must have `Usage.SMART_MATERIAL`.

Also present and useful:

| Call | Purpose |
| -- | -- |
| `insert_smart_mask` | Instantiate a smart mask into a mask stack |
| `create_smart_material` / `export_as_smart_material` | Save a group back out as a reusable smart material |
| `create_smart_mask` / `export_as_smart_mask` | Same for masks |
| `insert_generator_effect` | Insert a generator (both `position` and resource are arguments; resource is optional) |
| `insert_filter_effect` | Insert a filter, resource optional |
| `insert_anchor_point_effect` | Anchor points, for referencing one layer's output from another |

`create_smart_material` matters more than it first appears: once a look is dialled in, it
can be captured as a shelf resource and reapplied to the next asset without re-deriving
it.

### 2. Are smart-material / generator parameters settable? ✅ Yes, and introspectable

This was flagged as the unknown that would cap the project's usefulness. It resolves
well.

`source.SourceSubstance` (`source.py:769`) exposes:

| Method | Returns |
| -- | -- |
| `get_properties()` | `Dict[str, Property]` — full schema |
| `get_parameters()` | `Dict[str, PropertyValue]` — current values |
| `set_parameters(dict)` | writes values |
| `get_preset_list()` | named presets on the substance |
| `apply_preset(name)` | applies one |
| `set_source(identifier, source)` | feed an image input |

And `properties.Property` carries `name`, `short_name`, `label`, `widget_type`,
`enum_values` and `value`.

That metadata is what makes conversational tuning viable: the model can *discover* that a
generator exposes a "Dirt Level" slider with a given range, instead of guessing parameter
names. The bridge surfaces it through `source.get_parameters`.

**Caveat on where the parameters live.** The accessor differs by node type:

* `GeneratorEffectNode`, `FilterEffectNode` → `get_source()`
* `FillLayerNode`, `FillEffectNode` → `get_material_source()` (via `SourceEditorMixin`)

Generators are the ones that carry the wear knobs, so both paths are handled in
`ops._tunable_source`. Getting this wrong silently targets the wrong object.

A smart material is a *group of layers*, so "tuning the smart material" means walking
into the group and tuning the generator effects inside it — `painter_layer_tree` returns
the whole hierarchy with uids in one call for exactly this reason.

**Verified live.** Walking into an inserted smart material, its internal generator
`mg_edge_damages` exposed 5 parameters (`Level`, `Contrast`, `Damages_Intensity`, ...),
each with a label and widget type. Setting `Level` from `0.5` to `0.83` round-tripped
correctly. Conversational tuning is real, not theoretical.

### 3. `BakingParameters` high-poly config ⚠️ Discoverable, not statically named

There are **no** dedicated methods for the high-poly path or cage distance. The typed
API surface is only:

```
from_texture_set(ts)      common()                  baker(MeshMapUsage)
set(dict)                 get/set_curvature_method  get/set_enabled_bakers
is_baker_enabled          set_baker_enabled         get/set_enabled_uv_tiles
```

High-poly path, cage, max frontal/rear distance and antialiasing are **string-keyed
entries in `common()`**, which returns `Dict[str, Property]`. `set()` is a static method
taking `{Property: value}` — you pass the Property *object* from `common()`, not the
string.

Practical consequence: **read the keys before writing them**. The bridge's
`baking.set_parameters` rejects unknown keys with the list of valid ones rather than
silently dropping them — a silently ignored high-poly path produces a plausible but wrong
bake, which is worse than an error.

**The actual keys**, read from a live 12.1.1 session (`common()`):

```
OutputSize        DilationWidth     ApplyDiffusion    LowAsHigh
HipolyMesh        CageMode          MaxHeight         MaxDepth
RelativeScale     SmoothNormals     SkewFaceBehavior  OffsetMap
CageMesh          IgnoreBackface    FilterMethod      LowpolySuffix
HipolySuffix      BackfaceCullingSuffix               SubSampling
```

The ones that matter:

* `HipolyMesh` — path to the high-poly scene
* `MaxHeight` / `MaxDepth` — the cage distances. Dial these **down** on meshes with
  layered or overlapping shells; a generous cage samples interior surfaces and produces
  black patches.
* `CageMode` / `CageMesh` — explicit cage mesh, if the distance controls prove too blunt
* `IgnoreBackface` and `SkewFaceBehavior` — also relevant to overlapping shells

Per-baker settings come from `baker(MeshMapUsage.AO)` and friends, keyed separately.

**Cage distances are relative by default.** `MaxHeight` ("Max frontal distance") and
`MaxDepth` ("Max rear distance") both default to `0.01`, and `RelativeScale` defaults to
`True` — meaning a *fraction of the bounding box*, not centimetres. On a ~370cm vehicle
that default works out to ≈3.7cm of cage in each direction, which is easily enough to
reach an interior shell on a mesh with layered geometry. If a bake comes back with black
patches, this is the first thing to check; `0.003` (≈1.1cm at that scale) is a safer
starting point. Set `RelativeScale` to `False` to work in absolute units instead.

### 4. Headless operation ❌ Not via this bridge

The bridge is a Qt server on Painter's UI event loop, so it needs Painter running. It
does **not** need `--enable-remote-scripting`.

For CI-style batch work, Painter supports a separate `--enable-remote-scripting` HTTP
endpoint on port 60041 (the flag string is present in the 12.1.1 binary). That path was
deliberately not taken here — see below.

---

## Why the plugin, not remote scripting

Remote scripting is the more obvious starting point. Two findings pushed the other way:

1. **Thread affinity.** The `substance_painter` API must be called from the main/UI
   thread. A `QTcpServer` created inside a plugin lives on Painter's event loop, so
   handlers run on the correct thread by construction. This is the root cause of the
   result-marshalling awkwardness in other implementations, which tend to shuttle results
   through a temp file.
2. **Undocumented wire format.** Adobe does not document the remote-scripting request
   shape; the endpoint had to be reverse-engineered from strings in the binary. Owning
   both ends of a plugin protocol removes that unknown entirely.

Cost: the plugin has to be installed, and Painter must be running with it enabled.

---

## Plugin loading: `plugins/` vs `startup/`

From `resources/python/modules/substance_painter_plugins.py`, Painter searches each
plugin path for three subdirectories:

| Directory | Behaviour |
| -- | -- |
| `plugins/` | **Optional components.** Discovered and listed in the Python > Plugins menu, but `start_plugin()` is *not* called until the user enables them. The choice is remembered. |
| `startup/` | Loaded and started automatically at application launch (`load_startup_modules()`). |
| `modules/` | Utility modules added to `sys.path`, never started. |

This is a real install trap: dropping the plugin into `plugins/` and restarting Painter
looks like a silent failure — the module never appears in "Loaded plugins" in the log and
the port never opens — when in fact it just needs ticking once.

`_list_available_plugins` resolves each candidate with `importlib.util.find_spec` and
checks that the module's origin sits under the plugins directory, so a **package**
directory works as well as a single `.py` file (its origin is `<pkg>/__init__.py`).

`scripts/install_plugin.py --startup` targets `startup/` for a no-UI-step install.

Note also `plugins/` takes precedence over `startup/` on `sys.path`, and a module may
define `discard_plugin()` to exclude itself from discovery conditionally.

## Gotchas found by running it

Each of these silently produced wrong behaviour rather than an obvious error.

### ⚠️ `HipolyMesh` needs a `file:///` URL, not a path — silent no-op otherwise

The worst one found. Setting `HipolyMesh` to `C:/path/high.fbx`:

* is accepted without error
* **reads back unchanged**, so a verify-after-write check passes
* bakes in ~4s and reports `BakingStatus.Success`
* produces **nothing** for every map that needs the high poly

Only `WorldSpaceNormal` and `Position` appeared — precisely the two maps derived
from the low poly alone. `Normal`, `AO`, `Curvature`, `Thickness` and `ID` were all
silently absent.

With `file:///C:/path/high.fbx` the same bake takes ~12s and produces all maps.
Controlled A/B with the mesh maps cleared between runs:

| `HipolyMesh` value | Result |
| -- | -- |
| `C:/.../high.fbx` | Success in 4s, Normal/AO/Curvature all `None` |
| `file:///C:/.../high.fbx` | Success in 10s, all maps present |

This is an easy failure to miss: a
plausible-looking result from a step that quietly did nothing. The bridge now
converts File/FileList parameters to URLs automatically (`ops._as_file_url`), keyed
off the property's `widget_type`, so a plain path works. `CageMesh` is the same
widget type and gets the same treatment. Multiple paths are `;`-separated.

### `get_node_by_uid` returns a single node, not a list

Annotated `-> List[Union[HierarchicalNode, EffectNode]]`, but it returns the node
itself. Indexing `[0]` raises `TypeError: 'FillLayerNode' object is not subscriptable`.
The bridge handles both shapes.

### `Property` members are methods, not properties

`value`, `label`, `widget_type`, `name`, `short_name` and `enum_values` are all plain
methods. Reading `prop.value` without calling it yields a bound method, which serialises
to a useless string instead of erroring — the parameter list looks populated but every
value is garbage. `enum_values()` is meaningful only for `Combobox` widgets.

### Shelf usage tokens strip underscores

`resource.search("u:smart_material")` returns **zero** results while
`u:smartmaterial` returns 121. The token is the enum name lowercased with separators
removed, and an unknown usage matches nothing rather than raising:

| Usage enum | Query token |
| -- | -- |
| `SMART_MATERIAL` | `u:smartmaterial` |
| `SMART_MASK` | `u:smartmask` |
| `BASE_MATERIAL` | `u:basematerial` |
| `COLOR_LUT` | `u:colorlut` |
| `GENERATOR`, `FILTER`, `PROCEDURAL`, `ALPHA` | unchanged |

The bridge normalises either spelling. Shelf contents on a stock 12.1.1 install with
starter assets: 2042 resources — 529 alpha, 276 procedural, 246 brush, 149 texture,
**121 smart material**, 106 base material, 66 smart mask, 62 filter, 21 generator.

Also note `Resource.usages()` raises `'postfx' is not a valid Usage` for 25 starter
resources — a usage exists in the app that is missing from the Python enum, so iterating
usages needs a guard.

### `exportParameters` replaces the preset's defaults

Supplying `exportParameters` does not merge with the preset — it overrides. Passing only
`fileFormat` and `sizeLog2` drops the padding setting and the whole export fails with
`padding algorithm could not be resolved`. The trap is that the missing key is not the
one named in the error, and nothing in the config looks wrong.

At least this one fails loudly. The bridge fills in `paddingAlgorithm: "infinite"` when
`exportParameters` is given without it, so the obvious config just works; pass the key
explicitly to choose a different algorithm.

### The glTF preset also writes the .glb

`export-preset-generator://gltf` emits `Untitled.glb`, `.gltf` and `.bin` alongside the
PNGs — so a web-ready `.glb` comes straight out of the
export step rather than needing a separate assembly pass. Maps are named
`<TextureSet>_baseColor`, `_normal`, `_occlusionRoughnessMetallic`.

### Fill sources take a ResourceID, and Color has no alpha

`set_source(channel, source)` accepts a `ResourceID`, a `Color`, or an
`AnchorPointEffectNode` — but not a file path. A bitmap must first go through
`resource.import_project_resource(path, Usage.TEXTURE)`; the bridge's
`layers.set_fill_source` does both in one step.

`colormanagement.Color(r, g, b, color_space=None)` takes **three** components — a fourth
positional argument is the colour space, not alpha, so passing RGBA silently sets a
bogus colour space.

A bitmap source's `set_color_space(name)` takes Painter's names: on 12.2 (legacy colour
management) `sRGB` and `Data` work and `Raw` is refused with `Invalid colorspace 'Raw'`.
`fill.set` tries the name as given, then its alias (`Raw`, `linear`, `Non-Color` -> `Data`).

### Export presets are not shelf resources

`resource.search("u:export")` returns nothing. The built-in presets come from
`export.list_predefined_export_presets()`, returning objects with `.name` and `.url`
(e.g. `export-preset-generator://viewport2d`). The bridge merges those with shelf
results.

### `project.create` returns before the project is usable

Creation and opening are asynchronous. Immediately afterwards `project.is_open()` is
already `True`, but `textureset.all_texture_sets()` is empty and every subsequent call
fails with "Project has no texture sets". Readiness means `is_open() and
is_in_edition_state() and not is_busy()` **and** texture sets actually existing.

The bridge cannot block waiting for this — the load runs on the same Qt event loop that
serves bridge requests, so blocking would deadlock. Hence `project.status` for the client
to poll; the MCP tools do this automatically.

### A project made from a template reports the template as its file

On 12.2, after `project.create(..., template_file_path=".../Roblox (SurfaceAppearance).spt")`,
`project.file_path()` returns the template's path and `project.name()` its name, and the
title bar says "(Read only)" until the project is saved somewhere. Projects are .spp, so the
bridge treats a .spt path (or the template it created from) as "never saved": `file_path`
null, the template reported separately, and a save without a new path refused.

### Opacity and blending need an explicit channel outside mask stacks

`set_opacity(v)` on a normal layer raises a bare `ValueError` that does not name the
missing argument. Outside a mask stack a `ChannelType` is required
(`BaseColor`, `Roughness`, ...). The bridge checks `is_in_mask_stack()` and returns an
actionable message.

### Reloading a plugin package needs a `reload_plugin` hook

`importlib.reload` on a package only re-executes `__init__.py`; submodules stay cached,
so edits to `ops.py` appear to do nothing. Painter calls a module-level `reload_plugin()`
between reloading and restarting for exactly this. Reload `registry` before `ops`, since
reloading the registry empties the op table that importing `ops` refills. See
`scripts/reload_plugin.py` for hot-reloading without restarting Painter.

## Other API notes

### Baking is asynchronous

There is no synchronous `bake()` in 0.3.5 — only `bake_async(texture_set)` and
`bake_selected_textures_async()`, both returning a `StopSource` with `request_stop()`.

Completion is signalled by events, not a return value:

* `BakingProcessAboutToStart(stop_source)`
* `BakingProcessProgress(progress: float)` — 0.0 to 1.0
* `BakingProcessEnded(status: BakingStatus)`

Subscribe via `event.DISPATCHER.connect_strong(EventClass, callback)`. Use
`connect_strong`, not `connect` — plain `connect` holds a weak reference, so a
module-level callback can be garbage collected and silently stop firing.

The bridge subscribes at plugin start and exposes `baking.status` for polling.

### Resource search

`resource.search(query)` takes Painter's shelf query syntax. `u:` filters by usage:

```
u:smart_material rust
u:generator edge
u:export
```

Usage values are in `resource.Usage` — `SMART_MATERIAL`, `SMART_MASK`, `GENERATOR`,
`FILTER`, `PROCEDURAL`, `EXPORT`, `TEXTURE`, `ALPHA`, `BASE_MATERIAL`, and more.

`StandardQuery` provides `ALL_RESOURCES`, `PROJECT_RESOURCES` (`s:project!`),
`SESSION_RESOURCES`, `SHELVES_RESOURCES`.

### Enums are native, not `enum.Enum`

Many enums are created through `_utility.expose_private_obj` wrapping a pybind type —
`BlendingMode`, `MaskBackground`, `ChannelType`, `ProjectSaveMode`, `NormalMapFormat`,
`TangentSpace`, `BakingStatus`. They do **not** support `EnumType["Name"]` subscripting,
so resolve members with `getattr`. `resource.Usage` and `layerstack.NodeStack` *are* real
`enum.Enum`s. The bridge normalises both through `ops._enum_member`.

### Insert positions

`InsertPosition` is built with `from_textureset_stack(stack)`, `above_node(node)`,
`below_node(node)`, or `inside_node(node, NodeStack.{Substack,Content,Mask})`.
Masks are reached through `inside_node(layer, NodeStack.Mask)`.

### `ScopedModification`

`layerstack.ScopedModification(name)` is a context manager that batches edits and defers
texture recomputation. Not yet used by the bridge — worth adding around multi-step stack
construction once the first milestone is running, since each op currently triggers its
own recompute.

---

## A verified end-to-end run

Weathering an existing textured asset: start from a baked albedo as the base layer rather
than painting from scratch, bake mesh maps from a high-poly, then drive wear from those
maps. Run end to end through the bridge against Painter 12.1.1, with real values:

1. `painter_create_project(mesh_file_path=".../low.fbx", default_texture_resolution=4096)`
   → waits for readiness automatically, since creation returns before the project is usable
2. `painter_insert_layer(kind="fill", name="Base color")`
3. `painter_set_fill_source(uid=..., channel="BaseColor", file_path=".../basecolor_4k.png")`
   → imports and assigns as a `SourceBitmap`, preserving detail that cannot be
   regenerated procedurally
4. `painter_set_baking_parameters(common_json='{"HipolyMesh": ".../high.fbx",
   "MaxHeight": 0.003, "MaxDepth": 0.003}')` — plain paths are fine, the bridge converts
   them to the `file:///` URLs the API silently requires
5. `painter_bake()` → `BakingStatus.Success` in ~12s for a 1.9M-triangle high-poly,
   all 7 maps present
6. Build the weathering stack — a group of masked fill layers driven by generators:
   `mg_dripping_rust` for broad oxidation, `mg_metal_edge_wear` for edges and bolts,
   `mg_position` multiplied into the mask to bias wear vertically. Then
   `painter_layer_tree()` → `painter_get_parameters(uid=...)` →
   `painter_set_parameters(...)`, checking each change with `painter_screenshot()`
7. `painter_export_textures` with `export-preset-generator://gltf` and
   `paddingAlgorithm: "infinite"` → baseColor / normal / occlusionRoughnessMetallic PNGs
   plus a ready `.glb`

Step 6 is the loop the tool exists for, and the only step that needs human judgement —
the rest is deterministic and scriptable.

### Notes from doing step 6

* Generator names come from `.sbsar` files and are `"<file>/<graph>"`, e.g.
  `mg_dripping_rust/mg_dripping_rust`. Free-text search does not reliably match these;
  the bridge resolves against the usage-filtered list instead.
* `3d_linear_gradient` takes its direction from two world-space points
  (`point_1_world` / `point_2_world`) whose defaults are not aligned to any particular
  axis, so it does very little out of the box. `mg_position` is the better tool for
  height-biased wear: it has explicit `position_direction_topbottom_*` controls with
  their own invert and blend mode.
* Mask effects blend with each other, so a positional gradient set to `Multiply` on top of
  a wear generator is how "more here, less there" gets expressed.
* Effects inside a mask stack accept `set_opacity`/`set_blending_mode` without a channel;
  layers outside one do not.


## Confirmed live on Painter 12.x (F.3 scratch project, 2 texture sets at 2048)

* `layerstack.ScopedModification(name)`: a native build (fills, masks, generator inserts and
  their parameters) inside the scope is one history entry named after the scope, and one
  undo removes it from every texture set. `bridge.batch` of four layer ops: one entry.
* Undo: the main window owns one `QUndoView` (the History panel) whose `stack()` is the
  project's `QUndoStack`. `undo()`, `redo()`, `count()`, `index()` and `text(i)` work from the
  plugin, so `history.undo` / `history.redo` / `history.list` use it. The Edit menu's
  Undo/Redo `QAction`s are owned by that view; the action is only a fallback.
* `ui.get_main_window()` returns a temporary Python wrapper. Once it is garbage collected,
  wrappers of children found through it raise "Internal C++ object already deleted" while
  the Qt objects live on. This made undo fail intermittently; the bridge keeps one
  reference to the main window for its lifetime (`_main_window()`).
* `export.export_project_textures` with inline `exportPresets`, one preset per `exportList`
  entry: `documentMap`, `meshMap` (`ambient_occlusion`, `curvature`, `position`) and
  `virtualMap` (`Normal_OpenGL`, `Normal_DirectX`, `AO_Mixed`) all export; `srcChannel: "L"`
  packs a grey source into one channel. `export.maps` at 512 for 7 maps x 2 sets: 0.7 s.
  `export.profile` (unreal) at 512: 0.4 s, 6 files, channels the project lacks are listed
  as omitted instead of failing the export.

* Channel names: `Stack.all_channels()` on 12.x reports the OpenPBR members
  (`SpecularRoughness`, `BaseMetalness`, `EmissionColor`), while export `srcMapName` still
  takes `roughness` / `metallic` / `emissive` (it also accepts the new names, case and
  underscores ignored). `doc_map_name` maps them; without that the packed exports silently
  left roughness and metallic out.
* `bridge.batch` with `dry_run` and with a failing call: both undo back to the recorded
  history index; one `ScopedModification` is one index. `baking.preflight`,
  `textureset.list`, `textureset.set_channel` (add and remove Emissive), `set_resolution`,
  `project.audit` and the strict parameter check all run. `set_resolution` to the current
  size still adds a history entry. The baked position map agrees with the engine's atlas on
  the F.3 (median error 0.1 % of the model size, the 8-bit step).

* Viewport captures: the 3D view is a native child window, so `QWidget.grab()` returns a flat
  colour, and a screen grab of a covered or minimised Painter contains whatever else is on
  screen. Captures now use `PrintWindow(hwnd, PW_RENDERFULLCONTENT)` on the top-level window
  (the window renders into our bitmap even when covered) and crop the viewport out; a
  minimised window is restored without activation at the bottom of the z-order for the
  call (`capture.behind`) and minimised again. Screen pixels are read only as a last
  resort, and only when `WindowFromPoint` on a grid finds no other window over Painter.
  Captures wait for `project.is_busy()` so a grab right after a build shows computed
  textures. Read-back plus the offline render (`painter_surface_view(mode="painter")`)
  needs no window at all.

* Export bit depth: the global `exportParameters` entry overrides every map's own
  parameters. With `bitDepth: "8"` there, a height map asked for at 16 bit was written at 8.
  The read-back and profile configs no longer put `bitDepth` in the global entry.
  The same holds for `fileFormat` and `dithering`: the global entry now carries each only
  when every map shares it. Exports read every written PNG / TIFF / EXR header back and warn
  when the depth differs from what was asked. Note that Pillow opens a 16-bit RGB(A) PNG as
  8-bit "RGB" / "RGBA", so "PIL mode RGB" does not show that a file is 8 bit.
* 16-bit mask PNGs keep their precision: a 16-bit gradient mask on a height fill, exported
  at 16 bit, follows the ideal ramp with an error of 8/65535, against 36/65535 (the 8-bit
  step) for the same mask at 8 bit. No colour-space curve is applied to either.
* Baked world-space normals of the F.3 differ from smooth normals by more than 10 degrees on
  7 % (fuselage) and 14 % (wings) of texels. Painter's `mg_world_space_normals` reads that
  map, so `facing` masks are painted by the engine when a read-back finds this.

* A mask carried into an export through the Height channel (anchor point in the mask, a fill
  at the top of the stack taking it as its Height source) came back as 0.5 everywhere for a
  freshly reset, empty black mask (12.2): Height is written signed, with 0 at mid-grey.
  `export.layer` therefore exports the same path fed a uniform black and a uniform white mask
  (a fill effect under the anchor) and decodes with the measured values; the exact mapping
  (expected 0 -> 0.5, 1 -> 1.0) is still to be read from those references on a live run.

## Researched from the 12.x documentation, not yet confirmed in a running Painter

* The virtual map name `Glossiness`, and `meshMap` names `thickness`,
  `world_space_normals`, `id`, `normal_base`.
* `textureset.TextureSet.get_mesh_map_resource(MeshMapUsage.X)` returning `None` for maps
  that were not baked (used to leave unavailable mesh maps out of the export).
* Not used yet, worth knowing: `application.disable_engine_computations()` /
  `enable_engine_computations()`, `project.execute_when_not_busy(fn)`,
  `event.BusyStatusChanged`, `event.TextureStateEvent` (fires when a stack's textures are
  recomputed: the right signal for "Painter has finished updating"), JavaScript
  `alg.mapexport.save([texture set, channel], file path, settings)` for single-map exports (argument order to be checked).

* Second batch, also offline-tested only: `bridge.batch` rollback and `dry_run` (undo back to
  the history index recorded before the batch, through the QUndoStack); `layers.snapshot`;
  `baking.preflight` (reads the common parameters `HipolyMesh`, `LowAsHigh`, `CageMesh`,
  `MaxHeight`, `MaxDepth`); `textureset.list` / `set_channel` / `set_resolution`
  (`Stack.add_channel` / `edit_channel` / `remove_channel` / `has_channel`,
  `Channel.format` / `bit_depth` / `label` / `is_color`, `textureset.Resolution(w, h)`);
  `project.audit` (`resource.list_project_resources`, and `list_layer_stack_resources`
  if this version has it; without it the unused-resource part is left out).
* `resource` has no call to delete a project or session resource
  (`replace_project_resources` swaps, it does not remove).
* UDIM (written from the 0.3.7 reference, not yet run): `project.Settings(project_workflow=
  ProjectWorkflow.UVTile)` at creation (`painter_create_project(project_workflow="UVTile")`).
  The engine compiles one mask per tile ("Body.1002"); `surface.apply` installs each as a
  fill layer inside a group named after the layer, limited to its tile by a geometry mask
  (`set_geometry_mask(GeometryMaskUVTilesParams(uv_tiles=[ts.uv_tile(u, v)], ...))`, falling
  back to the deprecated `set_geometry_mask_type(UVTile)` + `set_geometry_mask_enabled_uv_tiles`).
  Assumed: a bitmap in UV projection repeats on every tile, so tile 1002 samples its image at
  u - 1. Legacy per-tile texture sets are looked up as "Body_1002" and similar.
  Test mesh: `/mnt/project-files/engine/udim_test.obj` (two quads, tiles 1001 and 1002).

## Measured on a real read-back (jet, native stack, 2048)

* Painter composites base colour in **linear light**, and uses an imported 8-bit mask PNG
  **as is** (no sRGB decoding). Fitted at anti-aliased panel-line edges: linear blend with the
  mask as is, 3.5-3.9 levels mean error; sRGB-space blend 11.6-11.8; mask decoded as sRGB
  17-18. The preview (`compose.flatten`) now blends colour channels the same way.
* Mask bitmaps land exactly on their texels: best correlation at shift (0, 0), none when V is
  flipped.

## Probed on Painter 12.2.0 (read-only `dir()` probe, December 2026)

* `layerstack` has every insert function (`insert_compare_mask_effect`,
  `insert_color_selection_effect`, `instantiate`, `insert_anchor_point_effect`), the projection
  parameter classes (`UVProjectionParams`, `TriplanarProjectionParams`, `PlanarProjectionParams`,
  `SphericalProjectionParams`, `CylindricalProjectionParams`, `WarpProjectionParams`,
  `UVSetToUVSetProjectionParams`, `UVTransformationParams`, `Projection3DParams`,
  `ProjectionCullingParams`), `MirrorSymmetryParams` / `RadialSymmetryParams`, and
  `GeometryMaskMeshParams(inclusion_list, meshes)` / `GeometryMaskUVTilesParams(inclusion_list,
  uv_tiles)`. `SelectionType`: Content, Mask, GeometryMask, Properties.
* There is **no move or duplicate** call in Python, and JavaScript has no `alg.layers`. The
  bridge moves and copies layers by capturing them as a recipe, re-creating them and (for a
  move) deleting the original. Paint strokes cannot be read, so layers with strokes are refused.
* `textureset` also has `set_resolutions` (several sets at once). `MeshMapUsage`: AO, BentNormals,
  Curvature, Height, ID, Normal, Opacity, Position, Thickness, WorldSpaceNormal. `ChannelType`
  carries both the legacy and the OpenPBR names (Roughness and SpecularRoughness, Metallic and
  BaseMetalness, Emissive and EmissionColor, ...); `stack.has_channel` tells which one a
  project uses.
* `resource` also has `list_layer_stack_resources` and `update_layer_stack_resource`
  (deprecated since 0.3.4).
* `display`: environment, colour LUT, tone mapping and the camera only.
  `get_tone_mapping()` raises "The project is color managed" on colour-managed projects.
* `substance_painter.js.evaluate` returns parsed data (a dict), not a JSON string as the docs say.
  The JavaScript API has `alg.shaders` (`instances`, `parameters`, `parameter`, `setParameters`,
  `groups`, `materials`, `updateShaderInstance`, ...), `alg.display` (environment and LUT only),
  `alg.texturesets`, `alg.mapexport`, `alg.baking`, `alg.resources`, `alg.project`,
  `alg.fileIO`, `alg.subprocess`, `alg.ui`, `alg.log`. Shader parameters go through `alg.shaders`.
* The paint tools' symmetry is the main window's checkable QAction with objectName `SYMMETRY`
  ("Enable symmetry"). Its axis settings sit in a popup (`symmetry_settings` button) with no API.
  Exposure, environment rotation and the renderer settings are only in the Display Settings
  panel; neither Python nor JavaScript exposes them.

## Smart materials on another mesh (Painter 12.2, a rifle smart material on a receiver)

* Painter normalises triplanar fill space and the baked Position map by the mesh's **longest
  bounding-box side**. `project.get_scene_bounding_box()` returns
  `BoundingBox(dimensions=[19.73, 103.08, 120.87], center=[...], radius=60.43)` (no min / max).
  A material made on a 329.6 cm mesh came out 2.73x denser on the 120.9 cm one; multiplying
  every triplanar fill's `uv_transformation.scale` by 120.87 / 329.58 = 0.36674 restored it.
  Generators that read the Position map follow the size too and cannot be compensated this way.
* Projection parameters are dataclasses (`TriplanarProjectionParams(filtering_mode,
  shape_crop_mode, hardness, uv_transformation=UVTransformationParams(scale_mode=Factors,
  scale=[12.92, 12.92], rotation, offset), projection_3d=Projection3DParams(offset, rotation,
  scale))`); `get_projection_parameters()` returns a copy, so a change needs
  `set_projection_parameters()`. The restricted exec sandbox can edit their fields (to plain
  data) and set them back; `projections.scale` (painter_scale_projections) remains the tool
  for scaling every fill under some nodes in one undo step.
* A `.spsm` carries no source-mesh information. Painted strokes and polygon-fill selections
  (all 8 group masks of that material) are stored per face / UV of the source mesh and land on
  unrelated faces of another mesh.

## Confirmed live on Painter 12.2 (MCP Pro matching tools, two batches on the F.3 scratch copy)

Every step of both batches was undone through the undo stack afterwards with nothing left over.

* `fill.set`: a colour given as `#808080` (sRGB) reads back `#808080`; a uniform colour without
  a colour space comes back tagged sRGB, so greyscale channels are reported from `value_raw`
  (roughness 0.35 reads 0.35). Triplanar with scale, rotation, hardness and filtering, and
  mirror symmetry (`MirrorSymmetryParams`) round-trip.
* `set_material_source` accepts only a substance material's `ResourceID`; a smart material of
  the same name (`Copper.spsm`) raises "Expected a substance material".
* Effects: generator (parameters by label), levels, compare mask, anchor point, fill effect
  with a procedural, filter, and colour selection using the baked ID map
  (`resource://project0/id <texture set>`) all insert and read back.
* Anchors: a fill channel reads an anchor (`SourceReference.anchor`). Painter refuses a
  reference to an anchor above the reader ("... because it will create a cycle"), so a move that
  would do that is refused before anything changes.
* Geometry masks by mesh name, selection with a selection type, instances in another texture
  set, copy and move through recipes, `stack.apply` on every texture set.
* The paint tools' symmetry QAction (`SYMMETRY`) is not a child of the main window; it is found
  through `QApplication.allWidgets()` and toggles on and off.
* `export_as_smart_material(group, name, path)` writes the .spsm at `path`; an empty group writes
  nothing, so the bridge refuses it. `save_as_copy`, `export_mesh` (.obj), metadata, shelves,
  active texture set, idle state and validation run.
* The Height channel of a new fill blends with LinearDodge, not Normal; recipes record it.
* `alg.shaders.setParameters` writes a numeric shader parameter live: `ao_intensity`
  0.75 → 0.375 read back, then restored to 0.75. Bool parameters (such as `alpha_dither`) are
  refused by the bridge with a clear message rather than written.

## Wear generators, measured (12.2, jet scratch copy, 2026-12-11)

Coverage was measured by giving the wear layer a magenta base colour, exporting base colour
at 256 px and comparing with a baseline. Scripts and results: `wear-presets/live_wear*.py`.

* Shelf names are `folder/graph` (`mg_metal_edge_wear/mg_metal_edge_wear`); the bridge
  resolves bare names. No `mg_dust`, `mg_rust`, `mg_leaks` generators on this shelf; dust and
  rust are smart masks (66 of them) or built from World Space Normals / Dripping Rust.
* Metal Edge Wear `Wear_Level` 0.2 / 0.8 covered 2 % / 20 % of the fuselage; Dirt
  `dirt_level` 24 % / 80 %; Dripping Rust `Rust_Spreading` 23 % / 83 %. Contrast sliders
  move texels from the soft ramp into solid as expected.
* Ambient Occlusion with `global_invert` 1: balance runs backwards (0.2 → 55 %, 0.8 → 21 %).
* World Space Normals: `ws_balance` is the cut along (n·dir + 1) / 2; more balance, less
  coverage (0.08 → 88 %, 0.49 → 55 % facing up). Facing up / down correlate +0.6 / -0.6 with
  the baked normal's Y. The surface engine's native facing used 1 − cut and was fixed.
* Position: the map is (p − centre) / (2 r) + 0.5 over the scene bounding sphere (measured
  percentiles match), `project.get_scene_bounding_box()` has `dimensions`, `center`, `radius`
  but no minimum / maximum. The generator's `position_balance` moves the cut about 4x slower
  than map values around 0.5 (fitted from 7 balances); `position_invert` flips the side
  after the cut. With that, "bottom / top N % of the height" lands within about 3 % of the
  model's height (coverage 84 % vs 88 % of texels expected, 97 % vs 97 %, 3 % vs 3 %).

## Channels, bakes and texture sets (12.2, scratch copy, 2026-12-11)

A read-only probe, then one live run of every new op; the project was closed without saving.
Scripts: `channels-bake/probe_channels_bake.py`, `channels-bake/live_channels_bake*.py`.

* **Viewport view.** The 3D view's view menu is a `QComboBox` whose parent's object name is
  `viewermode_viewport_combobox` (a hidden twin is `viewmodebox`). Entries: Lighting,
  Material, a "Single channel" header, one entry per channel, Mask, a "Mesh maps" header, one
  entry per mesh map. Choosing an entry (and emitting `activated`) really changes the
  viewport for channels and mesh maps (checked by screenshot), and the twin menus follow.
  Lighting chosen the same way changed only that menu: the twins stayed on Material and the
  viewport did not change, so the bridge treats twins that do not follow as a failed switch. The viewer's own actions `DISPLAY_MATERIAL` (M),
  `DISPLAY_NEXT_CHANNEL` (C) and `DISPLAY_NEXT_ADDITIONAL_MAP` (B) step through the same
  menu; no `DISPLAY_` action leads to Lighting.
* **Hidden channel = blending `Disable`**, as the layer stack's menu does. New fill and paint
  layers blend Height with `LinearDodge`, Normal with `NormalMapDetail`, the rest `Normal`.
* **A new fill has no active channel** (`active_channels` is empty) but still has a blending
  mode per channel. **Paint layers have no `active_channels`** at all: which channels hold
  paint cannot be read.
* `TextureSet.name` / `description` and `UVTile.name` / `description` are **properties with
  setters** on 12.2: renaming a texture set and setting its description round-trip.
  `TextureSet.name()` is deprecated since API 0.3.4 (Painter 11.0): the property's string can
  still be called, and each call shows "[Python] This method is deprecated, use the property
  with the same name instead." in Painter's status bar. Read it with `ops.prop_or_method`.
  `TextureSet` has no member for its UV set; the "UV set 0..7" choosers belong to the fill
  projection (`UVSetToUVSetProjectionParams.source_uv_set`).
* `textureset.set_resolutions(sets, Resolution)` changes several sets in one call (one history
  entry); halving two 2048 sets and putting them back took one call each.
* Baking: `OutputSize` is `(log2 width, log2 height)`, e.g. `(11, 11)`.
  `BakingParameters.set_enabled_bakers` plus `BakingParameters.set({OutputSize: ...})` before
  `bake_async` bakes only those maps at that size; putting both back after
  `BakingProcessEnded` restored the sets' settings exactly. AO on two sets at 1024 took
  about 2 s. Links (common settings and per baker) were read, changed and put back.
* **Baking switches Painter to its Baking mode and leaves it there.** The bridge reads the
  mode with `substance_painter.ui.get_current_mode()` before a bake and goes back with
  `switch_to_mode(...)` (UIMode: Edition, Visualisation, Baking) once Painter is not busy;
  checked live: Baking while the queue ran, Edition after it.
* **A bake stopped at once wedges.** `bake_async(...)` then `request_stop()` in the same
  Python call (before Painter had run anything): Painter showed the bake running in its
  Baking mode at 0 % for over 10 minutes, `stop_requested()` was True, a second
  `request_stop()` changed nothing, and clicking Painter's own "Cancel bake" button
  (`QPushButton` `bake_button`) only greyed it out. `BakingProcessEnded` never came and
  `project.is_busy()` stayed False. `ui.switch_to_mode(Edition)` worked at once, and closing
  and reopening the project recovered. `StopSource` has `request_stop()`, `stop_requested()`
  and `stop_source`; `BakingProcessAboutToStart` carries the bake's `stop_source`.
* A layer uid goes stale after an undo; Painter then raises "This node is not valid". Ops
  that take a list of uids skip such a uid and report it.
* `MeshReloadingSettings(import_cameras, preserve_strokes, mesh_settings,
  auto_unwrap_settings)`: reloading the same mesh with strokes kept took about 6 s and left
  the texture sets and every layer as they were. `AutoUnwrapSettings(...)` builds with
  margin, island orientation and UV tile settings (built live, not applied).
* **Levels gamma is an exponent**: a uniform 0.25 under levels gamma 2 exports as 0.0627
  (0.25² = 0.0625); stacking a second levels with input_max 0.5 gives 0.1255 (0.0625 / 0.5).
  Gamma above 1 darkens, unlike Photoshop's levels. Levels fitted to a curve matched too:
  points (0, 0) (0.5, 0.25) (1, 1) gave 0.0627 for 0.25 (0.0625 expected), and (0, 0.2)
  (1, 0.8) gave 0.349 (0.35 expected).
* The shelf has no curves filter. Curve-like filters: gradient_curve, color_correct,
  hsl_perceptive, threshold, contrast_luminosity, gradient, gradient_dynamic, height_adjust,
  invert, histogram_scan, histogram_shift.

## Display, shaders, colour, symmetry and selection, confirmed live (12.2, scratch copy, 2026-12-11)

Two read-only widget probes, then two live runs of the new ops (48 of 50 steps, then the two
fixed steps and 23 more). Viewport brightness was measured as the mean grey of the 3D view
in a window capture taken after the view had redrawn.

**Shaders.** `alg.shaders.instances()` lists `{id, label, shader, url}`;
`alg.shaders.materials(id)` returns `{}` on 12.2. `alg.shaders.shaderInstancesToObject()`
holds which texture set uses which instance (`texturesets: {name: {shader: label}}`) and
every instance's parameters; `shaderInstancesFromObject(obj)` applies such an object, which
is how one texture set gets its own instance (and how a saved setup is restored: the extra
instance disappears again). `updateShaderInstance(id, url)` replaces an instance's shader
for all its users, with `url` from `resource.identifier().url()` of a shelf shader
(`pbr-metal-rough-with-alpha-blending`, `open-pbr`, `pbr-coated`, ...).
`alg.shaders.parameters(id)` gives each parameter's label, group, range and default under
`description.properties.default`, so parameters can be set by label and reset.
`alg.texturesets.structure(name)` also has `shaderId` but is about 5 MB; avoid it.

**Colour management.** In a colour-managed project `display.get_tone_mapping()` raises
("The project is color managed ..."). `colormanagement.Color(...).working` is the working
space value; `Color.convert(name)` accepts the configuration's colour-space names
(`Linear`, `sRGB`, `ACES - ACEScg`, ...) but returns the input unchanged for a name it does
not know, so names are checked against the configuration first: the list is the items of
Display Settings' environment colour-space menu (`envmap_colorspace_combobox`) minus
`Auto`. The view transform has no API: it is an unnamed combo box under
`Alg::DisplayTransformsView` in each viewer's colour button (`Viewer3D`, `TextureViewer`),
items "Default - sRGB", "Default - ACES sRGB", "Default - Display P3", "Default - Rec709",
"Default - Rec2020", "Default - False Color", "Default - Raw". Setting it needs
`setCurrentIndex` and `activated`: sRGB 67.4 → ACES 40.7 → sRGB 67.4 mean grey. The colour
picker has its own `displaytransformsCombobox`, which does not change the viewport; the
picking space is the combo under `Alg::PickingColorSpaceView`.

**Display Settings.** No API for exposure, environment rotation, blur, shadows, post effects,
camera or render settings; they are widgets of the `displaySettings` dock
(`Alg::ViewerSettings`). Painter's sliders are `Alg::Slider` with a `title` label and a
`value` line edit, set with `QMetaObject.invokeMethod(slider, "setValue", float)`. Effect
groups are `Alg::GroupWidget` with a title button and an `enable` tool button; their sliders
are disabled while the effect is off, so switches go first when turning on and last when
turning off. "Activate Post Effects" is a checkable `QGroupBox`: PySide6 binds its
`clicked` to the no-argument overload, so `clicked.emit(True)` raises; `clicked[bool]` works.
Exposure +2 EV: 67.4 → 105.6, back to 67.4. Vignette (amount 1) with post effects on:
67.4 → 52.8, back to 67.4. There is no MSAA setting; anti-aliasing is "Activate Temporal
Anti-Aliasing / Accumulations". The renderer switch is the checkable action
`rendering_mode` ("Rendering (Iray)", F10) and Iray's settings are the `irayParametersView`
dock (found, not toggled).

**Paint symmetry.** The toolbar's `symmetry` button (`Alg::ToolButtonMenu`) carries the
checkable action `SYMMETRY` ("Enable symmetry", L); its popup builds
`Alg::SymmetryParametersView` with a `type` combo (Mirror / Radial), radios `axis_x/y/z`,
`flip_copy_u/v`, sliders `position_x/y/z` (only the current axis is enabled),
`radial_count`, `radial_angle_span` and a "display" group. The widgets exist while hidden,
so they are read and set without opening the popup. With a fill layer selected the same
toolbar edits the fill's symmetry and is disabled under UV projection; fill symmetry is set
through the API (`set_symmetry`, needs a 3D projection). With a lookup cache each symmetry
read or write takes 0.1 to 0.2 s.

**Widget lookups.** `QApplication.allWidgets()` lists thousands of widgets and one Python
scan costs about 0.5 s; selection reads that scanned once per tool took about 5 s. Docks,
menus, tool buttons and actions are now found once and reused while Painter keeps them
(selection.get 0.5 s on the first call, then under 10 ms).
