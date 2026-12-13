"""A small in-memory imitation of Painter's Python API (12.2 / API 0.3.x), enough to run the
bridge's layer-stack and project ops offline.

It models the behaviour the ops depend on, including two traps found live: setting a fill's
active channels resets its sources, and ``get_node_by_uid`` returns a node, not a list.
Install with ``install()``; it puts ``substance_painter`` and a stub ``PySide6`` into
sys.modules and returns the bridge package with every op registered.
"""
from __future__ import annotations

import copy
import dataclasses
import enum
import importlib
import itertools
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest import mock

BRIDGE = Path(__file__).resolve().parents[1] / "painter_plugin"


def _enum(name, members):
    return enum.Enum(name, members)


# ---------------------------------------------------------------------------
# modules
# ---------------------------------------------------------------------------


def build() -> dict[str, types.ModuleType]:
    m: dict[str, types.ModuleType] = {}

    def mod(name):
        x = types.ModuleType("substance_painter." + name)
        m[name] = x
        return x

    # ---- colormanagement
    cm = mod("colormanagement")
    cm.GenericColorSpace = _enum("GenericColorSpace", "sRGB Working Raw")

    class Color:
        def __init__(self, r, g, b, color_space=None):
            self.value_raw = (float(r), float(g), float(b))
            self.color_space = color_space

        @property
        def sRGB(self):
            if self.color_space is None:
                raise RuntimeError("no colour space")
            if self.color_space == cm.GenericColorSpace.sRGB:
                return self.value_raw
            return tuple(c ** (1 / 2.2) for c in self.value_raw)

        @property
        def value(self):
            return self.value_raw

        @property
        def working(self):
            if self.color_space is None:
                raise RuntimeError("no colour space")
            return self.convert(cm.GenericColorSpace.Working)

        def convert(self, space):
            """Like Painter 12.2 with its default configuration: generic spaces, "Linear" and
            "ACES - ACEScg" convert; any other name silently returns the input (seen live)."""
            def lin(c):
                return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

            src = self.value_raw if self.color_space in (cm.GenericColorSpace.Working, "Linear") \
                else tuple(lin(c) for c in self.value_raw)
            if self.color_space in (cm.GenericColorSpace.Raw, None) or (
                    isinstance(self.color_space, str) and self.color_space not in ("Linear", "sRGB")):
                return self.value_raw
            if space in (cm.GenericColorSpace.Working, "Linear"):
                return src
            if space == cm.GenericColorSpace.sRGB or space == "sRGB":
                return tuple(12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in src)
            if space == "ACES - ACEScg":
                m = ((0.6130974, 0.3395231, 0.0473795), (0.0701937, 0.9163539, 0.0134524),
                     (0.0206156, 0.1095698, 0.8698151))
                return tuple(sum(m[r][k] * src[k] for k in range(3)) for r in range(3))
            return self.value_raw

    cm.Color = Color

    # ---- textureset
    ts = mod("textureset")
    ts.ChannelType = _enum("ChannelType", "BaseColor Height Roughness Metallic Normal Opacity Emissive "
                           "SpecularRoughness BaseMetalness EmissionColor AO User0")
    ts.ChannelFormat = _enum("ChannelFormat", "sRGB8 L8 L16 L16F RGB8 RGB16F")
    ts.MeshMapUsage = _enum("MeshMapUsage", "AO Curvature ID Normal Position Thickness WorldSpaceNormal "
                            "Height Opacity BentNormals")

    @dataclasses.dataclass
    class Resolution:
        width: int
        height: int

    @dataclasses.dataclass(unsafe_hash=True)
    class UVTile:
        u: int
        v: int

        @property
        def name(self):
            return STATE.setdefault("tile_names", {}).get((self.u, self.v), f"{1001 + self.u + 10 * self.v}")

        @name.setter
        def name(self, value):
            STATE.setdefault("tile_names", {})[(self.u, self.v)] = value

        @property
        def description(self):
            return STATE.setdefault("tile_descriptions", {}).get((self.u, self.v), "")

        @description.setter
        def description(self, value):
            STATE.setdefault("tile_descriptions", {})[(self.u, self.v)] = value

        def all_mesh_names(self):
            return [f"tile{1001 + self.u + 10 * self.v}_mesh"]

    class Channel:
        def __init__(self, t, fmt):
            self._t, self._f = t, fmt

        def type(self):
            return self._t

        def format(self):
            return self._f

        def is_color(self):
            return self._f.name.startswith(("sRGB", "RGB"))

        def bit_depth(self):
            return 16 if "16" in self._f.name else 32 if "32" in self._f.name else 8

        def label(self):
            return getattr(self, "_label", None)

    class Stack:
        def __init__(self, tset, channels):
            self.tset = tset
            self.channels = {c: Channel(c, f) for c, f in channels.items()}
            self.roots: list = []

        def all_channels(self):
            return dict(self.channels)

        def has_channel(self, c):
            return c in self.channels

        def get_channel(self, c):
            return self.channels[c]

        def add_channel(self, c, fmt, label=None):
            if c in self.channels:
                raise ValueError("channel exists")
            # Painter 12 creates its own variant of a legacy channel (Emissive -> EmissionColor)
            c = {"Emissive": ts.ChannelType.EmissionColor}.get(c.name, c)
            self.channels[c] = Channel(c, fmt)
            STATE["log"].append(("add_channel", self.tset.name(), c.name))
            return self.channels[c]

        def remove_channel(self, c):
            del self.channels[c]
            STATE["log"].append(("remove_channel", self.tset.name(), c.name))

        def edit_channel(self, c, fmt, label=None):
            self.channels[c] = Channel(c, fmt)

        def name(self):
            return ""

        def material(self):
            return self.tset

        def name(self):
            return ""  # the single default stack of a texture set has no name

    class TextureSet:
        def __init__(self, name, channels, meshes, tiles=()):
            self._name = name
            self.stack = Stack(self, channels)
            self.meshes = list(meshes)
            self.tiles = [UVTile(*t) for t in tiles]
            self.res = Resolution(2048, 2048)
            self.mesh_maps: dict = {}
            self.tile_res: dict = {}

        def name(self):
            return self._name

        def all_stacks(self):
            return [self.stack]

        def get_stack(self, stack_name=""):
            return self.stack

        def get_resolution(self):
            return self.res

        def set_resolution(self, res):
            if res.width not in (128, 256, 512, 1024, 2048, 4096, 8192):
                raise ValueError("bad resolution")
            self.res = Resolution(res.width, res.height)
            STATE["log"].append(("set_resolution", self._name, (res.width, res.height)))

        @property
        def description(self):
            return getattr(self, "_description", "")

        @description.setter
        def description(self, value):
            self._description = value

        def all_uv_tiles(self):
            return list(self.tiles)

        def all_mesh_names(self):
            return list(self.meshes)

        def has_uv_tiles(self):
            return bool(self.tiles)

        def all_uv_tiles(self):
            return list(self.tiles)

        def uv_tile(self, u, v):
            t = UVTile(u, v)
            if t not in self.tiles:
                raise ValueError("no such tile")
            return t

        def get_mesh_map_resource(self, usage):
            return self.mesh_maps.get(usage)

        def set_mesh_map_resource(self, usage, rid):
            self.mesh_maps[usage] = rid

        def get_uvtiles_resolution(self):
            return dict(self.tile_res)

        def set_uvtiles_resolution(self, res):
            self.tile_res.update(res)

        def reset_uvtiles_resolution(self, tiles):
            for t in tiles:
                self.tile_res.pop(t, None)

        @staticmethod
        def from_name(name):
            for t in STATE["sets"]:
                if t._name == name:  # Painter itself never goes through the deprecated call
                    return t
            raise ValueError(name)

        def __eq__(self, other):
            return isinstance(other, TextureSet) and other._name == self._name

        def __hash__(self):
            return hash(self._name)

    ts.Resolution, ts.UVTile, ts.Channel, ts.Stack, ts.TextureSet = Resolution, UVTile, Channel, Stack, TextureSet
    ts.all_texture_sets = lambda: list(STATE["sets"])

    def set_resolutions(sets, res):
        if len(set(sets)) != len(sets):
            raise ValueError("duplicated texture sets")
        for t in sets:
            t.res = Resolution(res.width, res.height)
        STATE["log"].append(("set_resolutions", [t.name() for t in sets], (res.width, res.height)))

    ts.set_resolutions = set_resolutions
    ts.get_active_stack = lambda: STATE["active"]

    def set_active_stack(st):
        STATE["active"] = st

    ts.set_active_stack = set_active_stack

    # ---- resource
    rs = mod("resource")
    rs.Usage = _enum("Usage", "ALPHA BASE_MATERIAL BRUSH COLOR_LUT ENVIRONMENT EXPORT FILTER GENERATOR "
                     "PROCEDURAL SMART_MASK SMART_MATERIAL TEXTURE MATERIAL SHADER")
    rs.ResourceLocation = _enum("ResourceLocation", "SESSION PROJECT SHELF")

    @dataclasses.dataclass(frozen=True)
    class ResourceID:
        context: str
        name: str
        version: str | None = None

        def url(self):
            return f"resource://{self.context}/{self.name}"

        @classmethod
        def from_url(cls, url):
            ctx, name = url.split("://", 1)[1].split("/", 1)
            return cls(ctx, name)

        def location(self):
            return rs.ResourceLocation.SHELF

    class Resource:
        def __init__(self, rid, usage):
            self.rid, self.usage = rid, usage

        def identifier(self):
            return self.rid

        def location(self):
            return rs.ResourceLocation.SHELF

        def usages(self):
            return [self.usage]

        def set_custom_preview(self, preview_image_file_path):
            STATE.setdefault("file_calls", []).append(
                ("resource.Resource.set_custom_preview", (self, preview_image_file_path), {}))

        def type(self):
            return types.SimpleNamespace(name="SMART_MATERIAL" if self.usage == rs.Usage.SMART_MATERIAL
                                         else "SUBSTANCE")

        def gui_name(self):
            return self.rid.name

    rs.ResourceID, rs.Resource = ResourceID, Resource

    def search(query):
        q = query.lower().split()
        usage = next((t[2:] for t in q if t.startswith("u:")), None)
        words = [t for t in q if not t.startswith("u:")]
        out = []
        for r in STATE["shelf"]:
            if usage and r.usage.name.lower().replace("_", "") != usage:
                continue
            if words and not all(w in r.rid.name.lower() for w in words):
                continue
            out.append(r)
        return out

    rs.search = search

    def import_project_resource(path, usage, name=None, group=None):
        r = Resource(ResourceID("project", name or Path(path).stem), usage)
        STATE["project_resources"].append(r)
        return r

    rs.import_project_resource = import_project_resource
    rs.import_session_resource = import_project_resource
    rs.list_project_outdated_resources = lambda: {}

    class Shelf:
        def __init__(self, name):
            self._n = name

        def name(self):
            return self._n

        def path(self):
            return "/shelf/" + self._n

        def can_import_resources(self):
            return self._n == "user"

        def is_crawling(self):
            return False

        def import_resource(self, path, usage, name=None, group=None, uuid=None):
            return Resource(ResourceID("user", name or Path(path).stem), usage)

    rs.Shelf = Shelf
    rs.Shelves = types.SimpleNamespace(all=lambda: [Shelf("starter_assets"), Shelf("user")],
                                       user_shelf=lambda: Shelf("user"))

    # ---- properties / substance sources
    class Property:
        def __init__(self, key, value, label, widget="Slider", enum_values=None):
            self._k, self._v, self._l, self._w, self._e = key, value, label, widget, enum_values

        def value(self):
            return self._v

        def name(self):
            return self._k

        def short_name(self):
            return self._k

        def label(self):
            return self._l

        def widget_type(self):
            return self._w

        def enum_values(self):
            if self._w != "Combobox":
                raise ValueError("not a combobox")
            return dict(self._e)

    class SourceSubstance:
        def __init__(self, rid):
            self.resource_id = rid
            spec = STATE["substance_params"].get(rid.name, {"Level": (0.5, "Level")})
            self.props = {}
            for k, v in spec.items():
                if isinstance(v, tuple) and len(v) == 3:
                    self.props[k] = Property(k, v[0], v[1], "Combobox", v[2])
                else:
                    self.props[k] = Property(k, v[0], v[1])
            self.inputs: dict = {}

        def get_properties(self):
            return dict(self.props)

        def set_parameters(self, values):
            for k, v in values.items():
                cur = self.props[k]._v
                if isinstance(cur, int) and not isinstance(cur, bool) and not isinstance(v, int):
                    raise TypeError(f"expected <int32> but got {type(v).__name__}")
                self.props[k]._v = v

        def get_preset_list(self):
            return ["Default"]

        def set_source(self, ident, src):
            self.inputs[ident] = src
            return src

    class SourceUniformColor:
        def __init__(self, c):
            self.c = c

        def get_color(self):
            return self.c

    class SourceBitmap:
        def __init__(self, rid):
            self.resource_id = rid
            self.cs = "sRGB"

        def get_color_space(self):
            return self.cs

        def set_color_space(self, cs):
            if cs not in ("sRGB", "Data"):  # Painter 12.2, legacy colour management
                raise ValueError(f"Invalid colorspace '{cs}'")
            self.cs = cs

    class SourceReference:
        def __init__(self, anchor):
            self._anchor = anchor

        @property
        def anchor(self):                        # a deleted anchor reads as None
            return self._anchor if self._anchor.uid() in STATE["nodes"] else None

    src = mod("source")
    src.SourceSubstance, src.SourceUniformColor = SourceSubstance, SourceUniformColor
    src.SourceBitmap, src.SourceReference = SourceBitmap, SourceReference
    src.SourceMode = _enum("SourceMode", "Material Split")

    # ---- layerstack
    ls = mod("layerstack")
    # layerstack re-exports these (panels.py reads them from there)
    ls.ChannelType, ls.Color = ts.ChannelType, cm.Color
    ls.NodeStack = _enum("NodeStack", "Substack Content Mask")
    ls.MaskBackground = _enum("MaskBackground", "Black White")
    ls.BlendingMode = _enum("BlendingMode", "Normal PassThrough Replace Multiply Overlay Screen LinearDodge "
                            "Subtract Darken Lighten Disable NormalMapCombine NormalMapDetail")
    ls.NodeType = _enum("NodeType", "PaintLayer PaintEffect FillLayer FillEffect GeneratorEffect FilterEffect "
                        "LevelsEffect CompareMaskEffect ColorSelectionEffect GroupLayer InstanceLayer "
                        "AnchorPointEffect")
    ls.SelectionType = _enum("SelectionType", "Content Mask GeometryMask Properties")
    ls.ProjectionMode = _enum("ProjectionMode", "Fill UV Triplanar Planar Spherical Cylindrical Warp UVSetToUVSet")
    ls.FilteringMode = _enum("FilteringMode", "BilinearHQ BilinearSharp Nearest")
    ls.UVWrapMode = _enum("UVWrapMode", "RepeatNone RepeatHorizontally RepeatVertically Repeat")
    ls.ShapeCropMode = _enum("ShapeCropMode", "CroppedToShape ExtendsOutsideShape")
    ls.ScaleMode = _enum("ScaleMode", "Factors MaterialPhysicalSize CustomPhysicalSize")
    ls.SymmetryAxis = _enum("SymmetryAxis", "X Y Z")
    ls.CompareMaskEffectOperand = _enum("CompareMaskEffectOperand", "LayersBelow ThisLayer ThisMask Constant")
    ls.CompareMaskEffectOperation = _enum("CompareMaskEffectOperation", "LesserThan WithinTolerance GreaterThan")
    ls.ColorSelectionBackgroundColor = _enum("ColorSelectionBackgroundColor", "Transparent Black White Gray")

    D = dataclasses.dataclass
    F = dataclasses.field

    @D
    class UVTransformationParams:
        scale_mode: Any = None
        scale: Any = None
        rotation: Any = None
        offset: Any = None

    @D
    class Projection3DParams:
        offset: Any = None
        rotation: Any = None
        scale: Any = None

    @D
    class ProjectionCullingParams:
        enabled: Any = None
        hardness: Any = None

    @D
    class UVProjectionParams:
        filtering_mode: Any = None
        uv_wrapping_mode: Any = None
        uv_transformation: UVTransformationParams = F(default_factory=UVTransformationParams)

    @D
    class TriplanarProjectionParams:
        filtering_mode: Any = None
        shape_crop_mode: Any = None
        hardness: Any = None
        uv_transformation: UVTransformationParams = F(default_factory=UVTransformationParams)
        projection_3d: Projection3DParams = F(default_factory=Projection3DParams)

    @D
    class PlanarProjectionParams:
        filtering_mode: Any = None
        uv_wrapping_mode: Any = None
        shape_crop_mode: Any = None
        depth_culling: ProjectionCullingParams = F(default_factory=ProjectionCullingParams)
        backface_culling: ProjectionCullingParams = F(default_factory=ProjectionCullingParams)
        backface_culling_angle: Any = None
        uv_transformation: UVTransformationParams = F(default_factory=UVTransformationParams)
        projection_3d: Projection3DParams = F(default_factory=Projection3DParams)

    for name in ("SphericalProjectionParams", "CylindricalProjectionParams", "WarpProjectionParams",
                 "UVSetToUVSetProjectionParams"):
        setattr(ls, name, dataclasses.make_dataclass(name, [
            ("filtering_mode", Any, None),
            ("uv_transformation", UVTransformationParams, F(default_factory=UVTransformationParams)),
            ("projection_3d", Projection3DParams, F(default_factory=Projection3DParams))]))
    ls.UVTransformationParams, ls.Projection3DParams = UVTransformationParams, Projection3DParams
    ls.ProjectionCullingParams, ls.UVProjectionParams = ProjectionCullingParams, UVProjectionParams
    ls.TriplanarProjectionParams, ls.PlanarProjectionParams = TriplanarProjectionParams, PlanarProjectionParams

    @D
    class MirrorSymmetryParams:
        axis: Any = None
        flip_u: Any = None
        flip_v: Any = None
        axis_position: Any = None

    @D
    class RadialSymmetryParams:
        axis: Any = None
        flip_u: Any = None
        flip_v: Any = None
        axis_position: Any = None
        count: Any = None
        angle_span: Any = None

    ls.MirrorSymmetryParams, ls.RadialSymmetryParams = MirrorSymmetryParams, RadialSymmetryParams
    ls.is_3d_projection_mode = lambda p: p.name not in ("Fill", "UV", "UVSetToUVSet")

    class GeometryMaskMeshParams:
        def __init__(self, inclusion_list, meshes):
            self.inclusion_list, self.meshes = inclusion_list, list(meshes)

    class GeometryMaskUVTilesParams:
        def __init__(self, inclusion_list, uv_tiles):
            self.inclusion_list, self.uv_tiles = inclusion_list, list(uv_tiles)

    ls.GeometryMaskMeshParams, ls.GeometryMaskUVTilesParams = GeometryMaskMeshParams, GeometryMaskUVTilesParams

    @D
    class CompareMaskEffectParams:
        channel: Any
        left_operand: Any
        right_operand: Any
        operation: Any
        constant: float
        tolerance: float
        hardness: float

    @D
    class ColorSelectionEffectParams:
        id_mask: Any
        output_value: float
        hardness: float
        tolerance: float
        background_color: Any
        colors: list

    @D
    class LevelsParamsMono:
        input_min: float = 0.0
        input_max: float = 1.0
        gamma: float = 1.0
        output_min: float = 0.0
        output_max: float = 1.0
        clamp: bool = False

    ls.CompareMaskEffectParams, ls.ColorSelectionEffectParams = CompareMaskEffectParams, ColorSelectionEffectParams
    ls.LevelsParamsMono = LevelsParamsMono

    uid_counter = itertools.count(100)

    class Node:
        type_name = "Node"

        def __init__(self, stack, container):
            self._uid = next(uid_counter)
            self._stack, self.container = stack, container
            self.parent = None
            self._name = self.type_name
            self._visible = True
            self.in_mask = False
            self.opacity: dict = {}
            self.blend: dict = {}
            STATE["nodes"][self._uid] = self

        def uid(self):
            return self._uid

        def get_type(self):
            return getattr(ls.NodeType, self.type_name)

        def get_name(self):
            return self._name

        def set_name(self, n):
            self._name = n

        def is_visible(self):
            return self._visible

        def set_visible(self, v):
            self._visible = v

        def get_stack(self):
            return self._stack

        def get_texture_set(self):
            return self._stack.tset

        def get_parent(self):
            return self.parent

        def is_in_mask_stack(self):
            return self.in_mask

        def has_blending(self):
            return True

        def _key(self, channel):
            if channel is None and not self.in_mask:
                raise ValueError("")
            if channel is not None and self.in_mask:
                raise ValueError("mask stack: no channel")
            return channel

        def set_opacity(self, v, channel=None):
            self.opacity[self._key(channel)] = v

        def get_opacity(self, channel=None):
            return self.opacity.get(self._key(channel), 1.0)

        def set_blending_mode(self, m, channel=None):
            self.blend[self._key(channel)] = m

        def get_blending_mode(self, channel=None):
            return self.blend.get(self._key(channel), ls.BlendingMode.Normal)

    class LayerNode(Node):
        def __init__(self, stack, container):
            super().__init__(stack, container)
            self.content: list = []
            self.mask: list | None = None
            self.mask_bg = None
            self.mask_on = True
            self.gm = GeometryMaskMeshParams(False, [])

        def content_effects(self):
            return list(self.content)

        def mask_effects(self):
            return list(self.mask or [])

        def has_mask(self):
            return self.mask is not None

        def add_mask(self, bg):
            if self.mask is not None:
                raise ValueError("mask exists")
            self.mask, self.mask_bg = [], bg

        def remove_mask(self):  # live: "Remove this node mask, including all its effects"
            for e in self.mask or []:
                STATE["nodes"].pop(e._uid, None)
            self.mask = None

        def get_mask_background(self):
            return self.mask_bg

        def set_mask_background(self, bg):
            self.mask_bg = bg

        def is_mask_enabled(self):
            return self.mask_on

        def enable_mask(self, e):
            self.mask_on = e

        def get_geometry_mask(self):
            return self.gm

        def set_geometry_mask(self, p):
            if hasattr(p, "meshes") and any(m not in self.get_texture_set().meshes for m in p.meshes):
                raise ValueError("unknown mesh")
            self.gm = p

        def instances(self):
            return [n for n in STATE["nodes"].values() if getattr(n, "source", None) is self]

    class ActiveMixin:
        @property
        def active_channels(self):
            return set(self._active)

        @active_channels.setter
        def active_channels(self, chans):
            self._active = set(chans)
            if hasattr(self, "sources"):
                self.sources = {}          # the live trap: sources reset

    class FillMixin(ActiveMixin):
        def _fill_init(self):
            self._active = set(self._stack.channels)
            self.sources: dict = {}
            self.material = None
            self.proj_mode = ls.ProjectionMode.UV
            self.proj = UVProjectionParams()
            self.sym_on = False
            self.sym = MirrorSymmetryParams()

        @property
        def source_mode(self):
            if self.in_mask:
                return None
            return src.SourceMode.Material if self.material is not None else src.SourceMode.Split

        def _wrap(self, s):
            if isinstance(s, cm.Color):          # live: a colour without a space comes back as sRGB
                return SourceUniformColor(cm.Color(*s.value_raw, s.color_space or cm.GenericColorSpace.sRGB))
            if isinstance(s, AnchorPointEffectNode):
                return SourceReference(s)
            if s.name in STATE["substance_params"]:
                return SourceSubstance(s)
            return SourceBitmap(s)

        def set_source(self, channel, s):
            if isinstance(s, AnchorPointEffectNode) and _order(s) < _order(self):
                raise ValueError(f"Cannot use {s.get_name()} as SourceReference because it will create a cycle")
            if channel is None and not self.in_mask:
                raise ValueError("channel required")
            if channel is not None and channel not in self._active:
                raise ValueError("inactive channel")
            self.material = None
            self.sources[channel] = self._wrap(s)
            return self.sources[channel]

        def get_source(self, channel=None):
            return self.sources.get(channel) or SourceUniformColor(cm.Color(0.5, 0.5, 0.5))

        def set_material_source(self, s):
            if not isinstance(s, AnchorPointEffectNode) and (s.name not in STATE["substance_params"]
                                                             or s.context == "user"):
                raise ValueError("Expected a substance material")
            self.material = SourceReference(s) if isinstance(s, AnchorPointEffectNode) else SourceSubstance(s)
            return self.material

        def get_material_source(self):
            return self.material

        def get_projection_mode(self):
            return self.proj_mode

        def set_projection_mode(self, m):
            self.proj_mode = m
            self.proj = None if m.name == "Fill" else self.proj

        def get_projection_parameters(self):
            return None if self.proj_mode.name == "Fill" else self.proj

        def set_projection_parameters(self, p):
            self.proj = p
            self.proj_mode = getattr(ls.ProjectionMode, type(p).__name__.replace("ProjectionParams", ""))

        def is_symmetry_enabled(self):
            if not ls.is_3d_projection_mode(self.proj_mode):
                raise RuntimeError("3D projections only")
            return self.sym_on

        def set_symmetry_enabled(self, e):
            self.sym_on = e

        def get_symmetry_parameters(self):
            return self.sym

        def set_symmetry_parameters(self, p):
            self.sym = p

    class FillLayerNode(FillMixin, LayerNode):
        type_name = "FillLayer"

        def __init__(self, *a):
            super().__init__(*a)
            self._fill_init()

    class FillEffectNode(FillMixin, Node):
        type_name = "FillEffect"

        def __init__(self, *a):
            super().__init__(*a)
            self._fill_init()

    class PaintLayerNode(LayerNode):
        type_name = "PaintLayer"  # live 12.2: no active_channels (paint can go in any channel)

    class PaintEffectNode(Node):
        type_name = "PaintEffect"

    class GroupLayerNode(LayerNode):
        type_name = "GroupLayer"

        def __init__(self, *a):
            super().__init__(*a)
            self.subs: list = []
            self.collapsed = False

        def sub_layers(self):
            return list(self.subs)

        def is_collapsed(self):
            return self.collapsed

        def set_collapsed(self, c):
            self.collapsed = c

    class InstanceLayerNode(LayerNode):
        type_name = "InstanceLayer"

        def instance_source(self):
            return self.source

    class SubstanceEffect(ActiveMixin, Node):
        def __init__(self, *a):
            super().__init__(*a)
            self._active = set(self._stack.channels)
            self._src = None

        def get_source(self):
            return self._src

    class GeneratorEffectNode(SubstanceEffect):
        type_name = "GeneratorEffect"

    class FilterEffectNode(SubstanceEffect):
        type_name = "FilterEffect"

    class LevelsEffectNode(Node):
        type_name = "LevelsEffect"

        def __init__(self, *a):
            super().__init__(*a)
            self.affected_channel = None
            self.params = LevelsParamsMono()

        def get_parameters(self):
            return dataclasses.replace(self.params)

        def set_parameters(self, p):
            self.params = p

    class CompareMaskEffectNode(Node):
        type_name = "CompareMaskEffect"

        def __init__(self, *a):
            super().__init__(*a)
            self.params = CompareMaskEffectParams(ts.ChannelType.Height, ls.CompareMaskEffectOperand.ThisLayer,
                                                  ls.CompareMaskEffectOperand.Constant,
                                                  ls.CompareMaskEffectOperation.GreaterThan, 0.5, 0.1, 0.5)

        def get_parameters(self):
            return dataclasses.replace(self.params)

        def set_parameters(self, p):
            self.params = p

    class ColorSelectionEffectNode(Node):
        type_name = "ColorSelectionEffect"

        def __init__(self, *a):
            super().__init__(*a)
            self.params = ColorSelectionEffectParams(None, 1.0, 1.0, 0.1, ls.ColorSelectionBackgroundColor.Black, [])

        def get_parameters(self):
            return dataclasses.replace(self.params, colors=list(self.params.colors))

        def set_parameters(self, p):
            if p.id_mask is None:
                raise LookupError("ResourceNotFoundError: id_mask")
            self.params = p

    class AnchorPointEffectNode(Node):
        type_name = "AnchorPointEffect"

    for c in (Node, LayerNode, FillLayerNode, FillEffectNode, PaintLayerNode, PaintEffectNode, GroupLayerNode,
              InstanceLayerNode, GeneratorEffectNode, FilterEffectNode, LevelsEffectNode, CompareMaskEffectNode,
              ColorSelectionEffectNode, AnchorPointEffectNode):
        setattr(ls, c.__name__, c)

    def _order(n):
        """Index of the node's root layer from the top of the stack (0 = topmost)."""
        while n.parent is not None:
            n = n.parent
        return n._stack.roots.index(n)

    class InsertPosition:
        def __init__(self, stack, container, index, parent, in_mask):
            self.stack, self.container, self.index, self.parent, self.in_mask = (stack, container, index,
                                                                                    parent, in_mask)

        @staticmethod
        def from_textureset_stack(stack):
            return InsertPosition(stack, stack.roots, 0, None, False)

        @staticmethod
        def above_node(n):
            return InsertPosition(n._stack, n.container, n.container.index(n), n.parent, n.in_mask)

        @staticmethod
        def below_node(n):
            return InsertPosition(n._stack, n.container, n.container.index(n) + 1, n.parent, n.in_mask)

        @staticmethod
        def inside_node(n, which):
            if which == ls.NodeStack.Substack:
                return InsertPosition(n._stack, n.subs, 0, n, False)
            if which == ls.NodeStack.Mask:
                if n.mask is None:
                    raise ValueError("no mask")
                return InsertPosition(n._stack, n.mask, 0, n, True)
            return InsertPosition(n._stack, n.content, 0, n, False)

    ls.InsertPosition = InsertPosition

    def _place(cls, pos, layer=None):
        is_layer = issubclass(cls, LayerNode)
        content = pos.parent is not None and pos.container is not getattr(pos.parent, "subs", None)
        if is_layer and content:
            raise ValueError("layers cannot go into an effect stack")
        if not is_layer and not content:
            raise ValueError("effects go into a content or mask stack")
        n = cls(pos.stack, pos.container)
        n.parent, n.in_mask = pos.parent, pos.in_mask
        pos.container.insert(pos.index, n)
        STATE["log"].append(("insert", cls.__name__))
        return n

    def _fill_or_paint(layer_cls, effect_cls):
        def insert(pos):
            content = pos.parent is not None and pos.container is not getattr(pos.parent, "subs", None)
            return _place(effect_cls if content else layer_cls, pos)
        return insert

    ls.insert_fill = _fill_or_paint(FillLayerNode, FillEffectNode)
    ls.insert_paint = _fill_or_paint(PaintLayerNode, PaintEffectNode)
    ls.insert_group = lambda pos: _place(GroupLayerNode, pos)

    def _substance(cls):
        def insert(pos, rid=None):
            n = _place(cls, pos)
            if rid is not None:
                n._src = SourceSubstance(rid)
            return n
        return insert

    ls.insert_generator_effect = _substance(GeneratorEffectNode)
    ls.insert_filter_effect = _substance(FilterEffectNode)
    ls.insert_levels_effect = lambda pos: _place(LevelsEffectNode, pos)

    def mask_only(cls):
        def insert(pos):
            if not pos.in_mask:
                raise ValueError("mask stack only")
            return _place(cls, pos)
        return insert

    ls.insert_compare_mask_effect = mask_only(CompareMaskEffectNode)
    ls.insert_color_selection_effect = mask_only(ColorSelectionEffectNode)

    def insert_anchor_point_effect(pos, name):
        n = _place(AnchorPointEffectNode, pos)
        n._name = name
        return n

    ls.insert_anchor_point_effect = insert_anchor_point_effect

    def insert_smart_mask(pos, rid):
        g = _place(GeneratorEffectNode, pos)
        g._src = SourceSubstance(rid)  # a smart mask's generators carry their own sliders
        return [g, _place(FilterEffectNode, pos)]

    ls.insert_smart_mask = insert_smart_mask

    def insert_smart_material(pos, rid):
        """A group like a smart material made on another mesh: a polygon-fill group mask (no
        effects), triplanar fills (one in a mask, one in physical size), a UV fill, a planar
        fill, a paint layer, a paint effect in a mask and a generator."""
        g = _place(GroupLayerNode, pos)
        g._name = rid.name
        g.add_mask(ls.MaskBackground.Black)
        inside = InsertPosition.inside_node

        def fill(name, mode, scale, scale_mode="Factors"):
            n = _place(FillLayerNode, inside(g, ls.NodeStack.Substack))
            n._name = name
            if mode is not None:
                cls = {"Triplanar": TriplanarProjectionParams, "Planar": PlanarProjectionParams,
                       "UV": UVProjectionParams}[mode]
                n.set_projection_parameters(cls(uv_transformation=UVTransformationParams(
                    scale_mode=getattr(ls.ScaleMode, scale_mode), scale=list(scale), rotation=0.0,
                    offset=[0.0, 0.0])))
            return n

        fill("Physical", "Triplanar", [1.0, 1.0], "MaterialPhysicalSize")
        edges = fill("Edges", None, None)
        edges.add_mask(ls.MaskBackground.White)
        _place(PaintEffectNode, inside(edges, ls.NodeStack.Mask))._name = "Touch-up"
        _place(PaintLayerNode, inside(g, ls.NodeStack.Substack))._name = "Decals"
        fill("Stencil", "Planar", [2.0, 2.0])
        fill("Scratches", "UV", [3.0, 3.0])
        dirt = fill("Dirt", "Triplanar", [6.0, 6.0])
        dirt.add_mask(ls.MaskBackground.Black)
        mask_fill = _place(FillEffectNode, inside(dirt, ls.NodeStack.Mask))
        mask_fill.set_projection_parameters(TriplanarProjectionParams(uv_transformation=UVTransformationParams(
            scale_mode=ls.ScaleMode.Factors, scale=[4.0, 4.0], rotation=0.0, offset=[0.0, 0.0])))
        gen = _place(GeneratorEffectNode, inside(dirt, ls.NodeStack.Mask))
        gen._src = SourceSubstance(rs.ResourceID("starter_assets", "Metal Edge Wear"))
        fill("Base metal", "Triplanar", [12.92, 12.92])
        return g

    ls.insert_smart_material = insert_smart_material

    def instantiate(pos, layer):
        n = _place(InstanceLayerNode, pos)
        n.source = layer
        return n

    ls.instantiate = instantiate

    class DeadNode:
        """What a uid of a deleted (or moved, or undone) layer can give back: a node whose every
        use fails with "This node is not valid" (seen live). ``uid()`` still answers here, the
        harder case for a check."""

        def __init__(self, uid):
            self._dead_uid = uid

        def uid(self):
            return self._dead_uid

        def __getattr__(self, name):
            def fail(*a, **k):
                raise ValueError("This node is not valid")
            return fail

    ls.DeadNode = DeadNode

    def delete_node(n):
        def drop(x):
            STATE["nodes"].pop(x._uid, None)
            if STATE.get("dead_wrappers"):
                STATE["dead"][x._uid] = DeadNode(x._uid)
            for c in getattr(x, "subs", []) + getattr(x, "content", []) + (getattr(x, "mask", None) or []):
                drop(c)
        n.container.remove(n)
        drop(n)

    ls.delete_node = delete_node
    ls.get_root_layer_nodes = lambda stack: list(stack.roots)

    def get_node_by_uid(uid):
        if uid in STATE.get("dead", {}) and uid not in STATE["nodes"]:
            return STATE["dead"][uid]
        if uid not in STATE["nodes"]:
            raise ValueError(f"no node {uid}")
        return STATE["nodes"][uid]

    ls.get_node_by_uid = get_node_by_uid

    def set_selected_nodes(nodes):
        if STATE["scope_depth"]:
            raise RuntimeError("cannot select inside ScopedModification")
        STATE["selected"] = [n.uid() for n in nodes]

    ls.set_selected_nodes = set_selected_nodes
    ls.get_selected_nodes = lambda stack: [STATE["nodes"][u] for u in STATE["selected"]]
    ls.set_selection_type = lambda n, t: STATE.__setitem__("selection_type", t)
    ls.get_selection_type = lambda n: STATE.get("selection_type", ls.SelectionType.Content)

    class ScopedModification:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            STATE["scope_depth"] += 1
            STATE["history"].append(self.name)
            undo = STATE.get("undo")  # opt-in history model, see install_undo()
            if undo is not None and STATE["scope_depth"] == 1:
                undo.begin(self.name)

        def __exit__(self, *exc):
            STATE["scope_depth"] -= 1
            undo = STATE.get("undo")
            if undo is not None and STATE["scope_depth"] == 0:
                undo.end()

    ls.ScopedModification = ScopedModification
    for name in ("create_smart_material", "create_smart_mask"):
        setattr(ls, name, lambda node, n: Resource(ResourceID("user", n), rs.Usage.SMART_MATERIAL))

    def _export(node, name, path):
        Path(path).write_text("smart")

    ls.export_as_smart_material = _export
    ls.export_as_smart_mask = _export

    # ---- project / display / js / misc
    pj = mod("project")
    pj.is_open = lambda: True
    pj.is_busy = lambda: False
    pj.is_in_edition_state = lambda: True
    pj.execute_when_not_busy = lambda fn: fn()
    pj.name = lambda: "fake"
    pj.file_path = lambda: STATE.get("file_path")  # None: never saved
    pj.needs_saving = lambda: bool(STATE.get("needs_saving"))
    pj.last_imported_mesh_path = lambda: STATE.get("mesh_path")

    class Metadata:
        store: dict = {}

        def __init__(self, ctx):
            self.d = Metadata.store.setdefault(ctx, {})

        def list(self):
            return list(self.d)

        def get(self, k):
            return self.d.get(k)

        def set(self, k, v):
            self.d[k] = v

    pj.Metadata = Metadata

    @dataclasses.dataclass
    class BoundingBox:
        dimensions: list
        center: list
        radius: float

    def get_scene_bounding_box():  # live 12.2: dimensions, center, radius (no min / max)
        dims = STATE["scene_dimensions"]
        return BoundingBox(list(dims), [0.0, 0.0, 0.0], 0.5 * sum(d * d for d in dims) ** 0.5)

    pj.get_scene_bounding_box = get_scene_bounding_box
    pj.save_as_copy = lambda path, mode=None: Path(path).write_text("spp")

    def _recorded(name, result=None):
        """A Painter function that touches files: records its call in STATE["file_calls"]."""
        def fn(*args, **kwargs):
            STATE.setdefault("file_calls", []).append((name, args, kwargs))
            return result
        fn.__name__ = name.rsplit(".", 1)[-1]
        return fn

    pj.open = _recorded("project.open")
    pj.create = _recorded("project.create")
    pj.save_as = _recorded("project.save_as")
    pj.save_as_template = _recorded("project.save_as_template")
    pj.MeshReloadingSettings = lambda **kw: kw

    def reload_mesh(path, settings, cb):
        cb("SUCCESS")

    pj.reload_mesh = reload_mesh

    dp = mod("display")
    dp.ToneMappingFunction = _enum("ToneMappingFunction", "Linear ACES")
    dp.get_environment_resource = lambda: STATE["display"].get("env")
    dp.set_environment_resource = lambda r: STATE["display"].__setitem__("env", r)
    dp.get_color_lut_resource = lambda: None
    dp.set_color_lut_resource = lambda r: STATE["display"].__setitem__("lut", r)
    dp.get_tone_mapping = lambda: STATE["display"].get("tm", dp.ToneMappingFunction.Linear)
    dp.set_tone_mapping = lambda t: STATE["display"].__setitem__("tm", t)

    js = mod("js")
    js.evaluate = fake_js

    ex = mod("export")
    ex.MeshExportOption = _enum("MeshExportOption", "BaseMesh TriangulatedMesh TessellationNormalsBaseMesh "
                                "TessellationRecomputeNormals")

    def export_mesh(path, option):
        Path(path).write_text("mesh")
        return types.SimpleNamespace(status="Success", message="")

    ex.export_mesh = export_mesh
    ex.export_project_textures = _recorded(
        "export.export_project_textures",
        types.SimpleNamespace(status="Success", message="", textures={}))

    bk = mod("baking")
    bk.MeshMapUsage = ts.MeshMapUsage
    bk.BakingStatus = _enum("BakingStatus", "Success Cancel Fail")
    bk.CurvatureMethod = _enum("CurvatureMethod", "FromMesh FromNormalMap")

    class BakingParameters:
        """Per texture set: enabled bakers and the common OutputSize, kept in STATE["bake"]."""

        def __init__(self, tset):
            self.tset = tset
            self.d = STATE["bake"].setdefault(tset.name(), {
                "enabled": [ts.MeshMapUsage.AO, ts.MeshMapUsage.Curvature],
                "common": {"OutputSize": Property("OutputSize", (11, 11), "Output Size", "SizeSelector"),
                           "HipolyMesh": Property("HipolyMesh", "", "High Definition Meshes", "FileList")}})

        @staticmethod
        def from_texture_set(tset):
            return BakingParameters(tset)

        def texture_set(self):
            return self.tset

        def common(self):
            return dict(self.d["common"])

        def get_enabled_bakers(self):
            return list(self.d["enabled"])

        def set_enabled_bakers(self, usages):
            self.d["enabled"] = list(usages)

        def get_curvature_method(self):
            return bk.CurvatureMethod.FromMesh

        @staticmethod
        def set(values):
            # a Painter function that can name files: recorded like the others (see sinks.py)
            STATE.setdefault("file_calls", []).append(("baking.BakingParameters.set", (values,), {}))
            for prop, v in values.items():
                prop._v = v

    bk.BakingParameters = BakingParameters

    class StopSource:
        def __init__(self, name):
            self.name, self.stopped = name, False

        def request_stop(self):
            self.stopped = True
            STATE["log"].append(("request_stop", self.name))
            return True

    def bake_async(tset):
        if tset.name() in STATE.get("bake_refuse", ()):
            raise RuntimeError("Painter is busy")
        p = BakingParameters(tset)
        STATE["log"].append(("bake", tset.name()))
        STATE["ui_mode"] = "Baking"  # live: bake_async switches to the Baking mode and stays
        STATE["bakes"].append({"texture_set": tset.name(), "enabled": [u.name for u in p.get_enabled_bakers()],
                               "size": p.common()["OutputSize"].value()})
        return StopSource(tset.name())

    bk.bake_async = bake_async
    links = {"common": []}
    bk.get_link_group_common_parameters = lambda: list(links["common"])
    bk.get_linked_texture_sets = lambda t, u: list(links.get(u.name, []))
    bk.get_linked_texture_sets_common_parameters = lambda t: list(links["common"])

    def set_linked_group_common_parameters(group, ref):
        links["common"] = list(group)

    def set_linked_group(group, ref, usage):
        links[usage.name] = list(group)

    bk.set_linked_group_common_parameters = set_linked_group_common_parameters
    bk.set_linked_group = set_linked_group
    bk.unlink_all_common_parameters = lambda: links.__setitem__("common", [])
    bk.unlink_all = lambda usage: links.pop(usage.name, None)

    ev = mod("event")

    class Dispatcher:
        """connect / connect_strong / disconnect like Painter's; fire() is the test's hook."""

        def __init__(self):
            self.handlers: dict = {}

        def connect_strong(self, cls, cb):
            self.handlers.setdefault(cls, []).append(cb)

        connect = connect_strong

        def disconnect(self, cls, cb):
            self.handlers.get(cls, []).remove(cb)

        def fire(self, evt):
            for cb in list(self.handlers.get(type(evt), [])):
                cb(evt)

    @dataclasses.dataclass
    class Event:
        pass

    ev.Event = Event
    ev.DISPATCHER = Dispatcher()
    ev.HANDLERS = ev.DISPATCHER.handlers  # fire() below sends to them directly
    for name, fields in (("BakingProcessEnded", ("status",)), ("BakingProcessProgress", ("progress",)),
                         ("BakingProcessAboutToStart", ("stop_source",)), ("TextureStateEvent", ("action", "stack_id")),
                         ("LayerStacksModelDataChanged", ()), ("BusyStatusChanged", ("busy",)),
                         ("ProjectSaved", ()), ("ExportTexturesEnded", ("status", "message", "textures")),
                         ("_TestEvent", ())):
        cls = dataclasses.make_dataclass(name, [(f, Any, None) for f in fields], bases=(Event,))
        setattr(ev, name, cls)

    app = mod("application")
    app.engine_computations_status = lambda: True
    app.version = lambda: "12.2.0"
    app.version_info = lambda: (12, 2, 0)
    ui = mod("ui")
    ui.UIMode = _enum("UIMode", "Edition Visualisation Baking")
    ui.get_current_mode = lambda: getattr(ui.UIMode, STATE.get("ui_mode", "Edition"))

    def switch_to_mode(mode):
        STATE["ui_mode"] = mode.name
        STATE["log"].append(("switch_to_mode", mode.name))

    ui.switch_to_mode = switch_to_mode
    lg = mod("logging")
    lg.info = lg.warning = lg.error = lambda *a: None
    mod("properties").Property = Property
    return m


def fake_js(code):
    """alg.shaders.* in Painter's JavaScript API, enough for the display and shader ops.
    Shapes as seen live on 12.2 (instances(), shaderInstancesToObject(), parameters())."""
    sh = STATE["shaders"]
    if "alg.shaders.instances()" in code and "out.push" in code:
        return [{"instance": {"id": i, "label": s["label"]}, "parameters": dict(s["params"])}
                for i, s in sh.items()]
    if code == "alg.shaders.instances()":
        return [{"id": i, "label": s["label"], "shader": s["shader"],
                 "url": f"resource://starter_assets/{s['shader']}?version=1.shader"} for i, s in sh.items()]
    if code == "alg.shaders.shaderInstancesToObject()":
        return {"format": {"version": "1.0"},
                "shaders": {s["label"]: {"shader": s["shader"], "shaderInstance": s["label"],
                                         "parameters": {"Base Surface": dict(s["params"])},
                                         "displacementTessellation": {"enable": True}} for s in sh.values()},
                "texturesets": {t: {"shader": lab} for t, lab in STATE["shader_sets"].items()}}
    if code.startswith("alg.shaders.shaderInstancesFromObject("):
        obj = json.loads(code[len("alg.shaders.shaderInstancesFromObject("):-1])
        STATE["shader_loads"].append(obj)
        by_label = {s["label"]: i for i, s in sh.items()}
        for label, spec in obj["shaders"].items():
            if label not in by_label:
                i = max(sh) + 1
                sh[i] = {"label": label, "shader": spec["shader"], "params": {}}
                by_label[label] = i
            else:
                sh[by_label[label]]["shader"] = spec.get("shader", sh[by_label[label]]["shader"])
            for group in (spec.get("parameters") or {}).values():
                sh[by_label[label]]["params"].update(group)
        for t, v in (obj.get("texturesets") or {}).items():
            STATE["shader_sets"][t] = v["shader"]
        return None
    if code.startswith("alg.shaders.updateShaderInstance("):
        sid, url = json.loads("[" + code[len("alg.shaders.updateShaderInstance("):-1] + "]")
        sh[sid]["shader"] = url.split("://", 1)[1].split("/", 1)[1].split("?")[0]
        return None
    if code.startswith("alg.shaders.parameters(") and STATE.get("rich_shader_params"):
        sid = json.loads(code[len("alg.shaders.parameters("):-1])
        return {k: {"identifier": k, "value": v, "description": {
            "dataType": "Float", "label": k.replace("_", " ").title(), "group": "Base Surface", "min": 0, "max": 10,
            "properties": {"default": 1.0}}} for k, v in sh[sid]["params"].items()}
    if "setParameters" in code:
        sid = json.loads(code.split("var id=")[1].split(";")[0])
        vals = json.loads(code.split("var v=")[1].split(";try")[0])
        sh[sid]["params"].update(vals)
        return "setParameters"
    if code.startswith("alg.shaders.parameters("):
        sid = json.loads(code[len("alg.shaders.parameters("):-1])
        return dict(sh[sid]["params"])
    raise RuntimeError("unsupported js in fake: " + code[:60])


STATE: dict[str, Any] = {}


def reset(sets=None) -> dict[str, Any]:
    """A fresh project: texture sets 'Body' (meshes Hull, Canopy, Wheel_L, Wheel_R) and
    'Wings' (Wing_L, Wing_R; UDIM tiles 1001, 1002)."""
    mods = sys.modules
    ts = mods["substance_painter.textureset"]
    rs = mods["substance_painter.resource"]
    STATE.update({"nodes": {}, "dead": {}, "dead_wrappers": False, "log": [], "history": [], "scope_depth": 0, "selected": [], "display": {},
                  "bake": {}, "bakes": [], "bake_refuse": set(), "tile_names": {}, "tile_descriptions": {},
                  "ui_mode": "Edition", "scene_dimensions": [19.73, 103.08, 120.87],
                  "project_resources": [], "undo": None, "needs_saving": False,
                  "substance_params": {"Metal Edge Wear": {"Level": (0.5, "Wear Level"),
                                                           "Seed": (3, "Random Seed"),
                                                           "Mode": (1, "Mode", {"Soft": 0, "Hard": 1})},
                                       "Grunge Map 003": {"Balance": (0.5, "Balance"),
                                                          "Contrast": (0.5, "Contrast")},
                                       "Iron Raw": {"Roughness": (0.4, "Roughness")}, "Copper": {"Roughness": (0.3, "Roughness")}},
                  "shaders": {0: {"label": "Main shader", "shader": "pbr-metal-rough",
                                  "params": {"emissive_intensity": 1.0, "height_force": 1.0}}},
                  "shader_sets": {"Body": "Main shader", "Wings": "Main shader"}, "shader_loads": []})
    sRGB = ts.ChannelFormat.sRGB8
    L8 = ts.ChannelFormat.L8
    base = {ts.ChannelType.BaseColor: sRGB, ts.ChannelType.Height: ts.ChannelFormat.L16F,
            ts.ChannelType.SpecularRoughness: L8, ts.ChannelType.BaseMetalness: L8,
            ts.ChannelType.Normal: ts.ChannelFormat.RGB16F}
    STATE["sets"] = sets or [ts.TextureSet("Body", base, ["Hull", "Canopy", "Wheel_L", "Wheel_R"]),
                             ts.TextureSet("Wings", base, ["Wing_L", "Wing_R"], tiles=[(0, 0), (1, 0)])]
    STATE["active"] = STATE["sets"][0].stack
    U = rs.Usage
    STATE["shelf"] = [rs.Resource(rs.ResourceID("starter_assets", n), u) for n, u in (
        ("Metal Edge Wear", U.GENERATOR), ("Grunge Map 003", U.PROCEDURAL), ("Blur", U.FILTER),
        ("Iron Raw", U.BASE_MATERIAL), ("Copper", U.BASE_MATERIAL), ("Dirt Mask", U.SMART_MASK), ("Studio White Soft", U.ENVIRONMENT),
        ("pbr-metal-rough", U.SHADER), ("pbr-coated", U.SHADER), ("pbr-metal-rough-with-alpha-blending", U.SHADER))]
    STATE["shelf"].insert(0, rs.Resource(rs.ResourceID("user", "Copper"), U.SMART_MATERIAL))
    return STATE


# ---------------------------------------------------------------------------
# history (opt-in): a stand-in for the QUndoStack behind Painter's History panel
# ---------------------------------------------------------------------------

#: the parts of STATE an undo puts back (one deep copy, so references between them stay intact)
_UNDOABLE = ("sets", "nodes", "active", "selected")


def _capture() -> dict[str, Any]:
    return copy.deepcopy({k: STATE[k] for k in _UNDOABLE})


def _restore(snapshot: dict[str, Any]) -> None:
    STATE.update(copy.deepcopy(snapshot))  # copied again: an entry can be undone and redone again


class UndoStack:
    """The QUndoStack calls the bridge makes: index, count, canUndo, canRedo, undo, redo,
    undoText, redoText, text.

    Each outermost ``ScopedModification`` block is one entry holding the layer stacks before
    and after it; undo and redo put those back (node objects are replaced by copies, uids are
    kept). Edits made outside a block are not recorded. Like Painter, an edit marks the project
    as needing saving and an undo does not clear that.

    ``mode``: "working"; "noop" (undo and redo do nothing at all); "index_only" (the cursor
    moves but the edits stay, as if the history and the layer stacks had come apart)."""

    def __init__(self, mode: str = "working"):
        if mode not in ("working", "noop", "index_only"):
            raise ValueError(mode)
        self.mode = mode
        self.entries: list[dict[str, Any]] = []
        self.idx = 0
        self._open: dict[str, Any] | None = None

    # recording, called by the fake ScopedModification
    def begin(self, text: str) -> None:
        self._open = {"text": text, "before": _capture()}

    def end(self) -> None:
        entry, self._open = self._open, None
        if entry is None:
            return
        entry["after"] = _capture()
        del self.entries[self.idx:]  # like QUndoStack.push: the redo tail is discarded
        self.entries.append(entry)
        self.idx += 1
        STATE["needs_saving"] = True

    # the QUndoStack API
    def index(self) -> int:
        return self.idx

    def count(self) -> int:
        return len(self.entries)

    def canUndo(self) -> bool:  # noqa: N802 - Qt's name
        return self.idx > 0

    def canRedo(self) -> bool:  # noqa: N802
        return self.idx < len(self.entries)

    def text(self, i: int) -> str:
        return self.entries[i]["text"] if 0 <= i < len(self.entries) else ""

    def undoText(self) -> str:  # noqa: N802
        return self.text(self.idx - 1) if self.canUndo() else ""

    def redoText(self) -> str:  # noqa: N802
        return self.text(self.idx) if self.canRedo() else ""

    def undo(self) -> None:
        if not self.canUndo() or self.mode == "noop":
            return
        self.idx -= 1
        if self.mode == "working":
            _restore(self.entries[self.idx]["before"])

    def redo(self) -> None:
        if not self.canRedo() or self.mode == "noop":
            return
        if self.mode == "working":
            _restore(self.entries[self.idx]["after"])
        self.idx += 1


def install_undo(mode: str = "working") -> UndoStack:
    """Start recording history. The bridge reaches the stack through ``ops._undo_stack``, which
    the fake cannot provide (no main window): monkeypatch it to return this object."""
    STATE["undo"] = UndoStack(mode)
    return STATE["undo"]


def _fp(v: Any) -> Any:
    if isinstance(v, (list, tuple)):
        return [_fp(x) for x in v]
    if isinstance(v, (set, frozenset)):
        return sorted((_fp(x) for x in v), key=repr)
    if isinstance(v, dict):
        return {repr(_fp(k)): _fp(x) for k, x in v.items()}
    if isinstance(v, enum.Enum):
        return f"{type(v).__name__}.{v.name}"
    uid = getattr(v, "uid", None)
    if callable(uid) and hasattr(v, "_uid"):
        return ("node", v.uid())  # a reference to another node, not walked
    if dataclasses.is_dataclass(v):
        return repr(v)
    if hasattr(v, "__dict__") and not isinstance(v, type):
        return (type(v).__name__, {k: _fp(x) for k, x in sorted(vars(v).items())})
    return v


def fingerprint() -> dict[str, Any]:
    """Everything the fake keeps about the layer stacks (order, every node's state and sources),
    by value, for exact before / after comparisons that survive an undo replacing the objects."""
    out: dict[str, Any] = {
        "stacks": {t.name(): [n.uid() for n in t.stack.roots] for t in STATE["sets"]},
        "selected": list(STATE["selected"]),
    }
    for uid, n in sorted(STATE["nodes"].items()):
        entry = {k: _fp(x) for k, x in sorted(vars(n).items())
                 if k not in ("_stack", "container", "parent")}
        entry["parent"] = n.parent.uid() if n.parent is not None else None
        entry["position"] = next((i for i, x in enumerate(n.container) if x is n), None)
        entry["texture_set"] = n._stack.tset.name()
        out[str(uid)] = entry
    return out


def install():
    """Fake Painter + stub PySide6 in sys.modules; import the bridge package fresh."""
    root = types.ModuleType("substance_painter")
    root.__path__ = []
    sys.modules["substance_painter"] = root
    for name, module in build().items():
        sys.modules["substance_painter." + name] = module
        setattr(root, name, module)
    for name in ("PySide6", "PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "PySide6.QtNetwork"):
        sys.modules[name] = mock.MagicMock(name=name)
    for key in [k for k in sys.modules if k.startswith("substance_painter_mcp_bridge")]:
        del sys.modules[key]
    if str(BRIDGE) not in sys.path:
        sys.path.insert(0, str(BRIDGE))
    pkg = importlib.import_module("substance_painter_mcp_bridge.ops")
    reset()
    return pkg


def fire(event_name: str, **fields) -> None:
    """Send a Painter event to every handler the bridge connected (e.g. a bake ending)."""
    ev = sys.modules["substance_painter.event"]
    cls = getattr(ev, event_name)
    evt = types.SimpleNamespace(**fields)
    for cb in list(ev.HANDLERS.get(cls, [])):
        cb(evt)
