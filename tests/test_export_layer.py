"""One layer as images (export.layer / painter_export_layer) and telling a painted mask from an
empty one (may_hold_paint, probe_mask): the matting maths, the temporary probes against the
fake Painter (what the stack looks like while Painter exports, and that it is put back
exactly), and the server's statistics."""
from __future__ import annotations

import io
import sys

import fake_export as FE
import fake_painter as F
import numpy as np
import pytest
from PIL import Image

from substance_painter_mcp import layerimage as L


# ---------------------------------------------------------------------------------------------
# the maths
# ---------------------------------------------------------------------------------------------
def _renders(colour_lin, alpha, srgb, bits=8):
    """What Painter writes for a layer (straight colour, alpha) over black and over white:
    linear blending, then sRGB encoding for a colour channel, then quantisation."""
    a = alpha[..., None] if colour_lin.ndim == 3 else alpha
    black, white = a * colour_lin, a * colour_lin + (1 - a)
    if srgb:
        black, white = L.linear_to_srgb(black), L.linear_to_srgb(white)
    q = 2 ** bits - 1
    return np.round(black * q) / q, np.round(white * q) / q


def test_matting_in_linear_space_recovers_alpha_and_colour():
    rng = np.random.default_rng(3)
    alpha = rng.uniform(0, 1, (32, 32))
    colour = rng.uniform(0.05, 1, (32, 32, 3))
    black, white = _renders(colour, alpha, srgb=True)
    a, c = L.matte(black, white, srgb=True)
    assert np.abs(a - alpha).max() < 0.02
    seen = alpha > 0.2
    assert np.abs(L.srgb_to_linear(c)[seen] - colour[seen]).max() < 0.05
    # grey linear channel (roughness): no decoding
    rough = rng.uniform(0, 1, (32, 32))
    b, w = _renders(rough, alpha, srgb=False, bits=16)
    a, c = L.matte(b, w, srgb=False)
    assert np.abs(a - alpha).max() < 1e-3 and np.abs(c[seen] - rough[seen]).max() < 1e-3


def test_matting_encoded_values_underestimates_coverage():
    """Why matte decodes first: a 50 % black layer over white is 0.5 linear, 0.735 encoded;
    matting the encoded values reads 26 % coverage."""
    alpha = np.full((4, 4), 0.5)
    black, white = _renders(np.zeros((4, 4, 3)), alpha, srgb=True)
    right, _ = L.matte(black, white, srgb=True)
    wrong, _ = L.matte(black, white, srgb=False)
    assert abs(right.mean() - 0.5) < 0.01
    assert 0.24 < wrong.mean() < 0.28                     # about half the real coverage


def test_mask_stats_count_only_uv_islands():
    v = np.zeros((4, 4))
    v[0, :2] = 1.0
    islands = np.zeros((4, 4), bool)
    islands[0] = True
    s = L.mask_stats(v, islands)
    assert s == {"coverage": 0.5, "painted_fraction": 0.5, "min": 0.0, "max": 1.0, "uniform": False,
                 "texels": 4}
    assert L.mask_stats(np.full((4, 4), 0.3))["uniform"] is True
    assert L.mask_stats(v)["coverage"] == 0.125


# ---------------------------------------------------------------------------------------------
# the bridge op against the fake Painter
# ---------------------------------------------------------------------------------------------
@pytest.fixture()
def P(tmp_path, monkeypatch):
    F.install()
    S = FE.install()
    for k in ("content", "subject", "empty", "group_mask", "group_opacity", "anchor_sees",
              "mask_value", "signed_height"):
        S.pop(k, None)                                  # the fake's STATE outlives a test
    from substance_painter_mcp_bridge import ops, registry

    hist = F.install_undo()
    monkeypatch.setattr(ops, "_undo_stack", lambda: hist)
    import tempfile                                     # renders and references go here

    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))

    class Api:
        state = S
        OpError = registry.OpError
        tmp = tmp_path
        undo = hist

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def named(name):
            return next((n for n in F.STATE["nodes"].values() if n.get_name() == name), None)

    return Api


def _png(arr: np.ndarray, mode: str) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(arr, mode).save(buf, format="PNG")
    return buf.getvalue()


#: the fake's "render": left half of the UV square is an island, right half padding; the
#: layer under test covers the top half of the island at 60 % with colour (200, 40, 40) sRGB
ALPHA = 0.6
RED = np.array([200, 40, 40]) / 255


def _render(P, seen):
    def render(ts, m, params, path):
        shade = None
        matte = P.named("mcp_matte")
        if matte is not None:
            src = next(iter(matte.sources.values()))
            shade = src.get_color().value_raw[0]
        probe = P.named("mcp_probe")
        seen.append({"file": path, "params": params, "shade": shade,
                     "probe_source": type(next(iter(probe.sources.values()))).__name__ if probe else None,
                     "visible": {n.get_name(): n.is_visible() for n in F.STATE["nodes"].values()
                                 if n.parent is None}})
        h = w = 8
        island = np.zeros((h, w), bool)
        island[:, :4] = True
        a8 = np.where(island, 255, 0).astype(np.uint8)
        dests = {c["destChannel"] for c in m["channels"]}
        if probe is not None:
            return _probe_png(P, m, params, island)
        mapname = m["channels"][0]["srcMapName"]
        colour = "L" not in dests
        lin = _composite(P, mapname, (h, w, 3) if colour else (h, w))
        if mapname == "height":                     # signed: 0 is written as mid-grey
            lin = (lin + 1) / 2
        if colour:
            rgb = np.round(L.linear_to_srgb(lin) * 255).astype(np.uint8)
            return _png(np.dstack([rgb, a8]), "RGBA")
        return _png(np.dstack([np.round(np.clip(lin, 0, 1) * 255).astype(np.uint8), a8]), "LA")
    return render


def _subject(P, mapname):
    """(coverage, linear colour) of the layer under test, state["subject"] (default "Top"):
    state["content"](mapname) or the top half of the island at 60 % in RED, roughness 0.25,
    height 0.4."""
    if P.state.get("content"):
        return P.state["content"](mapname)
    cover = np.zeros((8, 8))
    cover[:4, :4] = ALPHA
    return cover, {"basecolor": L.srgb_to_linear(RED), "roughness": 0.25, "height": 0.4}.get(mapname, 0.5)


def _composite(P, mapname, shape):
    """The stack as Painter computes one channel (linear values), bottom to top, visible nodes
    only: an empty stack holds state["empty"] (0); a fill replaces with its uniform source; the
    layer under test lerps by its coverage; a group composites its sub-layers on what is under
    it and lerps by its mask (state["group_mask"]) and opacity (state["group_opacity"])."""
    from substance_painter_mcp_bridge.exportcfg import doc_map_name

    def lerp(a, b, t):
        t = np.asarray(t, dtype=float)
        return a + (b - a) * (t[..., None] if a.ndim == 3 and t.ndim == 2 else t)

    def apply(nodes, res):
        for n in reversed(nodes):
            if not n.is_visible():
                continue
            kind = type(n).__name__
            if n.get_name() == P.state.get("subject", "Top"):
                cover, colour = _subject(P, mapname)
                res = lerp(res, np.broadcast_to(np.asarray(colour, float), shape), cover)
            elif kind == "GroupLayerNode":
                inner = apply(n.subs, res.copy())
                gm = P.state.get("group_mask") if n.mask is not None else None
                res = lerp(res, inner, (1.0 if gm is None else gm) * P.state.get("group_opacity", 1.0))
            elif kind == "FillLayerNode":
                src = next((v for c, v in n.sources.items() if doc_map_name(c.name) == mapname), None)
                if src is not None:
                    rgb = np.asarray(src.get_color().value_raw, float)
                    res = np.broadcast_to(rgb if len(shape) == 3 else rgb[0], shape).astype(float)
        return res

    return apply(F.STATE["sets"][0].stack.roots, np.full(shape, float(P.state.get("empty", 0.0))))


def _png_la16(grey: np.ndarray, alpha: np.ndarray) -> bytes:
    """A 16-bit grey + alpha PNG written by hand (Pillow cannot write one), rows Sub-filtered
    like many encoders do."""
    import struct
    import zlib

    g = np.round(np.clip(grey, 0, 1) * 65535).astype(">u2")
    a = np.round(np.clip(alpha, 0, 1) * 65535).astype(">u2")
    rows = []
    for y in range(g.shape[0]):
        line = np.frombuffer(np.dstack([g[y:y + 1], a[y:y + 1]]).astype(">u2").tobytes(), np.uint8)
        sub = (line.astype(int) - np.r_[np.zeros(4, int), line[:-4]]) % 256
        rows.append(b"\x01" + sub.astype(np.uint8).tobytes())

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", g.shape[1], g.shape[0], 16, 4, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


def _mask_value(P):
    """What the probe's anchor sees: a uniform fill effect right under it (in Normal at full
    opacity) wins; otherwise the layer's own mask, painted in the top half with
    state["mask_value"] (0..255) over its black background. state["anchor_sees"](ref) replaces
    it (ref: the reference effect's value, or None)."""
    anchor = next(n for n in F.STATE["nodes"].values() if str(n.get_name()).startswith("mcp_probe_"))
    stack = anchor.container
    below = stack[stack.index(anchor) + 1] if stack.index(anchor) + 1 < len(stack) else None
    ref = None
    if below is not None and type(below).__name__ == "FillEffectNode" and below.is_visible():
        ref = next(iter(below.sources.values())).get_color().value_raw[0]
    if P.state.get("anchor_sees"):
        return P.state["anchor_sees"](ref)
    if ref is not None:
        return np.full((8, 8), ref)
    v = np.zeros((8, 8))
    v[:4, :4] = P.state.get("mask_value", 255) / 255
    return v


def _probe_png(P, m, params, island):
    """The probe file as Painter 12.2 writes it: Height is signed, so a mask m carried by it is
    written as (m + 1) / 2 (an empty black mask reads 0.5); other channels as is."""
    v = _mask_value(P)
    if m["channels"][0]["srcMapName"] == "height" and P.state.get("signed_height", True):
        v = (v + 1) / 2
    alpha = island.astype(float)
    if str(params.get("bitDepth")) == "16":
        return _png_la16(v, alpha)
    return _png(np.dstack([np.round(v * 255).astype(np.uint8), (alpha * 255).astype(np.uint8)]), "LA")


def _stack(P):
    under = P.call("layers.insert_fill", name="Under")["uid"]
    top = P.call("layers.insert_fill", name="Top")["uid"]       # stack top-first: Top, Under
    P.call("layers.add_mask", uid=top, background="Black")
    return under, top


def test_mask_export_carries_the_mask_through_a_linear_channel_and_puts_everything_back(P):
    under, top = _stack(P)
    seen: list = []
    P.state["render"] = _render(P, seen)
    before, start = F.fingerprint(), P.undo.index()
    out = P.call("export.layer", uid=top, part="mask", out_dir=str(P.tmp / "out"))
    assert out["restore"] == {"via": "undo", "restored": True}
    assert F.fingerprint() == before and P.undo.index() == start
    assert out["carried_by"] == "height" and (out["format"], out["bit_depth"]) == ("png", "16")
    assert out["mask"]["may_hold_paint"] is True
    assert [p.rsplit("/", 1)[-1] for p in out["files"]] == [f"Top_{top}_mask.png"]
    # while Painter exported: a probe fill fed by an anchor, Height only, no padding
    assert seen[0]["probe_source"] == "SourceReference"
    cfg = P.state["exports"][0]
    m = cfg["exportPresets"][0]["maps"][0]
    assert [(c["destChannel"], c["srcMapType"], c["srcMapName"]) for c in m["channels"]] == [
        ("L", "documentMap", "height"), ("A", "defaultMap", "white")]
    glob = cfg["exportParameters"][0]["parameters"]
    assert (glob["paddingAlgorithm"], glob["dilationDistance"], glob["bitDepth"]) == ("transparent", 0, "16")
    assert [e["rootPath"] for e in cfg["exportList"]] == ["Body"]
    # then the same path fed a uniform black and white mask, small, for the server to calibrate
    refs = P.state["exports"][1:]
    assert len(refs) == 2 and all(r["exportParameters"][0]["parameters"]["sizeLog2"] == 8 for r in refs)
    assert [r["exportPresets"][0]["maps"][0]["channels"][0]["srcMapName"] for r in refs] == ["height"] * 2
    assert [p.rsplit("/", 1)[-1] for p in out["calibration"]["black"]] == [f"Top_{top}_ref_black.png"]
    assert out["calibration"]["dir"].rsplit("/", 2)[-2] == "substance_painter_mcp_layers"


def test_content_export_isolates_the_layer_and_the_server_mattes_it(P):
    from substance_painter_mcp import tools_export

    under, top = _stack(P)
    seen: list = []
    P.state["render"] = _render(P, seen)
    before = F.fingerprint()
    out = tools_export.export_layer(lambda op, p: P.call(op, **p), top, "content",
                                    ["basecolor", "roughness"], str(P.tmp / "out"))
    assert F.fingerprint() == before and out["restore"]["restored"]
    # Painter rendered over black, then white, with only the layer (and the matte fill) shown,
    # then the matte alone, small, white then black: how each channel writes 0 and 1
    assert [s["shade"] for s in seen] == [0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 0.0, 0.0]
    assert all(s["visible"]["Under"] is False for s in seen)
    assert [s["visible"]["Top"] for s in seen] == [True] * 4 + [False] * 4
    assert [e["exportParameters"][0]["parameters"].get("sizeLog2") for e in P.state["exports"]] == [
        None, None, 8, 8]
    assert out["stats"]["BaseColor"]["encoding"] == {"black": 0.0, "white": 1.0, "identity": True}
    assert sorted(p.rsplit("/", 1)[-1] for p in out["files"]) == [
        f"Top_{top}_basecolor.png", f"Top_{top}_roughness.png"]
    st = out["stats"]["BaseColor"]
    assert abs(st["coverage"] - ALPHA / 2) < 0.01 and abs(st["alpha_max"] - ALPHA) < 0.01
    img = np.asarray(Image.open(P.tmp / "out" / f"Top_{top}_basecolor.png"))
    assert img.shape == (8, 8, 4) and abs(int(img[0, 0, 3]) - 153) <= 2
    assert np.abs(img[0, 0, :3].astype(int) - [200, 40, 40]).max() <= 3   # straight colour back
    assert img[6, 0, 3] == 0 and img[0, 6, 3] == 0              # uncovered / outside islands
    grey = np.asarray(Image.open(P.tmp / "out" / f"Top_{top}_roughness.png"))
    assert grey.shape == (8, 8, 2) and abs(int(grey[0, 0, 0]) - 64) <= 2
    assert out["channels"] == [{"channel": "BaseColor", "encoding": "srgb"},
                               {"channel": "SpecularRoughness", "encoding": "linear"}]
    assert not any(P.tmp.joinpath("out").glob("*_on_*"))     # renders are not left behind


def _grouped(P, mask=True):
    """Top inside group "TEXT" (with a mask over the left column pair of the island when
    ``mask``), Under at the root."""
    under = P.call("layers.insert_fill", name="Under")["uid"]
    g = P.call("layers.insert_group", name="TEXT")["uid"]
    top = P.call("layers.insert_paint", at="inside", uid=g, name="Top")["uid"]
    if mask:
        P.call("layers.edit", uid=g, mask="black")
        gm = np.zeros((8, 8))
        gm[:, :2] = 1.0
        P.state["group_mask"] = gm
    return under, g, top


def _content(P, top, chans=("basecolor", "roughness", "height")):
    from substance_painter_mcp import tools_export

    P.state["render"] = _render(P, [])
    before = F.fingerprint()
    out = tools_export.export_layer(lambda op, p: P.call(op, **p), top, "content", list(chans),
                                    str(P.tmp / "out"))
    assert F.fingerprint() == before and out["restore"]["restored"]
    return out


def test_an_empty_layer_in_a_masked_group_covers_nothing(P):
    """Seen on Painter 12.2: an empty paint layer inside a group read 43.7 % coverage of black
    base colour on every island. The matte fill went inside the group, so where the group's
    mask hides, both renders showed the empty stack and matted as an opaque layer."""
    under, g, top = _grouped(P)
    P.state["content"] = lambda mapname: (np.zeros((8, 8)), 0.0)
    out = _content(P, top)
    for ch in ("BaseColor", "SpecularRoughness", "Height"):
        st = out["stats"][ch]
        assert st["coverage"] == 0.0 and st["alpha_max"] == 0.0, (ch, st)
    img = np.asarray(Image.open(P.tmp / "out" / f"Top_{top}_basecolor.png"))
    assert (img[..., 3] == 0).all()


def test_an_opaque_layer_in_a_masked_group_covers_where_the_group_shows_it(P):
    """Coverage counts the texels where the layer changes the result: an opaque layer inside a
    group masked to a quarter of the island covers that quarter, at the group's opacity."""
    under, g, top = _grouped(P)
    P.state["group_opacity"] = 0.8
    P.state["content"] = lambda mapname: (np.ones((8, 8)), {"basecolor": L.srgb_to_linear(RED),
                                                             "roughness": 0.25, "height": 0.4}[mapname])
    out = _content(P, top)
    for ch in ("BaseColor", "SpecularRoughness", "Height"):
        st = out["stats"][ch]
        assert abs(st["coverage"] - 0.4) < 0.01 and abs(st["alpha_max"] - 0.8) < 0.01, (ch, st)
    grey = np.asarray(Image.open(P.tmp / "out" / f"Top_{top}_roughness.png"))
    assert abs(int(grey[0, 0, 0]) - 64) <= 2 and abs(int(grey[0, 0, 1]) - 204) <= 2
    assert grey[0, 3, 1] == 0                            # hidden by the group's mask


def test_a_partial_layer_without_a_group_keeps_its_alpha_in_every_channel(P):
    """Height is written signed (0 at mid-grey): matting its raw values would read an empty
    texel as half covered. The reference renders measure the encoding first."""
    under, top = _stack(P)
    out = _content(P, top)
    for ch in ("BaseColor", "SpecularRoughness", "Height"):
        st = out["stats"][ch]
        assert abs(st["coverage"] - ALPHA / 2) < 0.01 and abs(st["alpha_max"] - ALPHA) < 0.01, (ch, st)
        assert st["calibrated"] is True
    h = np.asarray(Image.open(P.tmp / "out" / f"Top_{top}_height.png"))
    assert abs(int(h[0, 0, 0]) - 102) <= 3 and h[6, 0, 1] == 0      # 0.4, then uncovered
    assert out["stats"]["Height"]["encoding"]["black"] == pytest.approx(0.5, abs=0.003)


def test_failed_reference_renders_leave_the_matte_uncalibrated_and_say_so(P):
    under, g, top = _grouped(P, mask=False)
    render = _render(P, [])

    def no_small(ts, m, params, path):
        if params.get("sizeLog2") == 8:
            raise RuntimeError("out of memory")
        return render(ts, m, params, path)

    from substance_painter_mcp import tools_export

    P.state["render"] = no_small
    before = F.fingerprint()
    out = tools_export.export_layer(lambda op, p: P.call(op, **p), top, "content", ["roughness"],
                                    str(P.tmp / "out"))
    assert F.fingerprint() == before and out["restore"]["restored"]
    assert any("out of memory" in w for w in out["warnings"])
    st = out["stats"]["SpecularRoughness"]
    assert st["calibrated"] is False and "no reference renders" in st["warning"]
    assert abs(st["coverage"] - ALPHA / 2) < 0.01            # roughness is written as is


def test_probes_are_removed_even_when_the_export_fails(P):
    under, top = _stack(P)
    before = F.fingerprint()

    def broken(*_):
        raise RuntimeError("disk full")

    P.state["render"] = broken
    for part in ("mask", "content"):
        with pytest.raises(P.OpError, match="refused the export: disk full"):
            P.call("export.layer", uid=top, part=part, out_dir=str(P.tmp / "o"))
        assert F.fingerprint() == before


def test_without_undo_the_probes_are_deleted_directly(P, monkeypatch):
    from substance_painter_mcp_bridge import ops

    monkeypatch.setattr(ops, "_undo_stack", lambda: None)
    under, top = _stack(P)
    P.call("layers.edit", uid=under, visible=False)
    before = F.fingerprint()
    P.state["render"] = _render(P, [])
    for part in ("mask", "content"):
        out = P.call("export.layer", uid=top, part=part, out_dir=str(P.tmp / "o"))
        assert out["restore"] == {"via": "cleanup", "restored": True}
        assert F.fingerprint() == before


def test_export_layer_refusals(P):
    under, top = _stack(P)
    with pytest.raises(P.OpError, match="has no mask"):
        P.call("export.layer", uid=under, part="mask")
    with pytest.raises(P.OpError, match="part: mask or content"):
        P.call("export.layer", uid=top, part="alpha")
    with pytest.raises(P.OpError, match="png cannot be written at 32f"):
        P.call("export.layer", uid=top, bit_depth="32f")
    out = P.call("bridge.batch", calls=[{"op": "export.layer", "params": {"uid": top}}])
    assert "inside a batch" in out["error"]
    # an unscoped batch opens no ScopedModification, and is still a batch
    P.state["render"] = _render(P, [])
    before = F.fingerprint()
    out = P.call("bridge.batch", scoped=False, calls=[{"op": "export.layer", "params": {"uid": top}}])
    assert "inside a batch" in out["error"] and not out["results"] and F.fingerprint() == before
    assert not P.state["exports"]
    P.state.pop("render")
    # someone else's undone step would be lost: refuse unless told
    P.undo.begin("Fill colour")
    P.undo.end()
    P.undo.undo()
    with pytest.raises(P.OpError, match="redone"):
        P.call("export.layer", uid=top)
    P.state["render"] = _render(P, [])
    assert P.call("export.layer", uid=top, discard_redo=True)["restore"]["restored"]
    # a set with no grey channel cannot carry a mask without colour encoding
    stack = F.STATE["sets"][0].stack
    for ct in [c for c, ch in stack.channels.items() if not ch.is_color()]:
        del stack.channels[ct]
    with pytest.raises(P.OpError, match="no grey channel"):
        P.call("export.layer", uid=top)


# ---------------------------------------------------------------------------------------------
# telling a painted mask from an empty one
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value, painted", [(255, True), (0, False)])
def test_probe_mask_says_whether_a_bare_mask_is_painted(P, value, painted):
    from substance_painter_mcp import tools_pro

    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    P.state["mask_value"] = value
    before = F.fingerprint()
    mask = P.call("layers.inspect", uid=top)["mask"]
    got = tools_pro.mask_probe(lambda op, p: P.call(op, **p), top, mask)
    assert got["painted"] is painted and got["probe_restored"] is True
    assert got["coverage"] == (0.5 if painted else 0.0)     # top half of the island
    assert "Polygon Fill" in got["probe_note"] and F.fingerprint() == before
    assert [n for n in got["probe_notes"] if "Ctrl+Y" in n]      # the probe is not a pure read


def test_an_empty_black_mask_reads_zero_through_the_signed_height_channel(P):
    """Seen on Painter 12.2: a freshly reset, empty black mask came back as coverage 0.5,
    min = max = 0.5, painted: true. Height writes a mask of 0 as mid-grey; the reference
    exports measure that and the values are decoded."""
    from substance_painter_mcp import tools_pro

    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    P.state["mask_value"] = 0
    mask = P.call("layers.inspect", uid=top)["mask"]
    got = tools_pro.mask_probe(lambda op, p: P.call(op, **p), top, mask)
    st = got["probe"]
    assert (got["coverage"], st["min"], st["max"], got["painted"]) == (0.0, 0.0, 0.0, False)
    assert st["calibrated"] is True and st["uniform"] is True
    assert st["encoding"] == {"black": pytest.approx(0.5, abs=1e-4), "white": 1.0, "identity": False}
    assert "uniform" not in got                         # uniform, but as the background


def test_a_uniformly_filled_mask_is_painted_and_says_uniform(P):
    """painted: true with min = max only when the whole mask really holds something else than
    the background, and then it says so."""
    from substance_painter_mcp import tools_pro

    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    P.state["anchor_sees"] = lambda ref: np.full((8, 8), 0.6 if ref is None else ref)
    mask = P.call("layers.inspect", uid=top)["mask"]
    got = tools_pro.mask_probe(lambda op, p: P.call(op, **p), top, mask)
    assert got["painted"] is True and got["uniform"] is True and "0.6" in got["uniform_note"]
    assert got["probe"]["min"] == got["probe"]["max"] == 0.6


def test_a_probe_that_carries_nothing_claims_nothing(P):
    """The anchor reference not reaching the channel (black and white references written
    alike), a leak under the probe (references not uniform), or an older bridge without
    references: painted is unknown, never a guess from raw values."""
    from substance_painter_mcp import tools_pro

    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    P.state["mask_value"] = 0
    mask = P.call("layers.inspect", uid=top)["mask"]
    cases = {"did not carry": lambda ref: np.zeros((8, 8)),
             "not written uniformly": lambda ref: np.linspace(0, 1, 64).reshape(8, 8)}
    for why, sees in cases.items():
        P.state["anchor_sees"] = sees
        got = tools_pro.mask_probe(lambda op, p: P.call(op, **p), top, mask)
        assert got["painted"] is None and why in got["probe_warning"], got
    P.state.pop("anchor_sees")

    def old_bridge(op, p):
        out = P.call(op, **p)
        out.pop("calibration")
        return out

    got = tools_pro.mask_probe(old_bridge, top, mask)
    assert got["painted"] is None and "no reference exports" in got["probe_warning"]


def test_failed_references_still_put_everything_back(P, monkeypatch):
    from substance_painter_mcp import tools_pro
    from substance_painter_mcp_bridge import exportops

    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    before = F.fingerprint()

    def refuse(anchor, *a):
        exportops.layerstack.insert_fill(exportops.layerstack.InsertPosition.below_node(anchor))
        raise RuntimeError("fill effects refuse colours here")

    monkeypatch.setattr(exportops, "_mask_references", refuse)
    mask = P.call("layers.inspect", uid=top)["mask"]
    got = tools_pro.mask_probe(lambda op, p: P.call(op, **p), top, mask)
    assert got["painted"] is None and "refuse colours" in got["probe_warning"]
    assert got["probe_restored"] is True and F.fingerprint() == before


@pytest.mark.parametrize("signed", [True, False])
def test_exported_mask_files_hold_the_mask_values(P, signed):
    """painter_export_layer(part="mask"): the files are rewritten with the decoded mask when
    the channel encoded it (16 bit kept), left alone when it wrote the mask as is; the
    reference exports are deleted."""
    import os

    from substance_painter_mcp import tools_export

    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    P.state["signed_height"] = signed
    out = tools_export.export_layer(lambda op, p: P.call(op, **p), top, "mask", out_dir=str(P.tmp / "m"))
    v, a = L.read_grey(out["files"][0])
    expect = np.zeros((8, 8))
    expect[:4, :4] = 1.0
    assert np.abs(v[:, :4] - expect[:, :4]).max() < 1e-4 and (a[:, :4] == 1).all() and (a[:, 4:] == 0).all()
    assert L._bits(out["files"][0]) == 16
    assert ("decoded" in out) is signed and "file_encoding" not in out
    if signed:
        assert (out["decoded"]["black"], out["decoded"]["white"]) == (pytest.approx(0.5, abs=1e-4), 1.0)
    assert out["stats"]["coverage"] == 0.5 and out["stats"]["encoding"]["identity"] is (not signed)
    assert "calibration" not in out
    assert not [d for d in os.listdir(P.tmp / "tmp" / "substance_painter_mcp_layers") if "_ref_" in d]


def test_16_bit_grey_alpha_png_is_read_at_full_precision(tmp_path):
    rng = np.random.default_rng(5)
    g, a = rng.integers(0, 65536, (9, 13)) / 65535, rng.integers(0, 65536, (9, 13)) / 65535
    path = tmp_path / "m.png"
    path.write_bytes(_png_la16(g, a))
    v, al = L.read_grey(str(path))
    assert np.abs(v - g).max() < 1e-9 and np.abs(al - a).max() < 1e-9
    L._write_la16(str(tmp_path / "w.png"), g, a)
    v2, a2 = L.read_grey(str(tmp_path / "w.png"))
    assert np.abs(v2 - g).max() < 1e-9 and np.abs(a2 - a).max() < 1e-9


def test_probe_channel_prefers_a_precise_channel_that_is_not_height(P):
    from substance_painter_mcp_bridge import exportops

    stack = F.STATE["sets"][0].stack
    ts = sys.modules["substance_painter.textureset"]
    assert exportops._probe_channel(stack).name == "Height"
    stack.channels[ts.ChannelType.User0] = type(stack.channels[ts.ChannelType.Height])(
        ts.ChannelType.User0, ts.ChannelFormat.L16F)
    assert exportops._probe_channel(stack).name == "User0"


def test_export_layer_is_in_the_texturing_profile_and_its_folder_is_checked(P):
    from substance_painter_mcp import policy, profiles

    assert "painter_export_layer" in profiles.TEXTURING and "painter_export_layer" not in profiles.CORE
    assert policy.PATH_PARAMS["export.layer"] == {"out_dir": "write"}


def test_an_undo_that_does_not_restore_falls_back_to_cleanup(P, monkeypatch):
    """History and stacks came apart (the cursor moves, the edits stay): the stacks are
    compared, not trusted, and the probes are taken out directly."""
    from substance_painter_mcp_bridge import ops

    hist = F.install_undo("index_only")
    monkeypatch.setattr(ops, "_undo_stack", lambda: hist)
    under, top = _stack(P)
    before = F.fingerprint()
    P.state["render"] = _render(P, [])
    out = P.call("export.layer", uid=top, part="content", channels=["roughness"], out_dir=str(P.tmp / "o"))
    assert out["restore"] == {"via": "cleanup", "restored": True}
    assert F.fingerprint() == before


def test_redo_stops_before_the_undone_probes(P):
    """export.layer undoes its probes, which leaves them on Painter's redo side: history.redo
    must not bring the probe fill and anchor back, and the result says Painter's own Redo
    would."""
    under, top = _stack(P)
    P.call("layers.edit", uid=under, visible=False)
    P.undo.begin("Fill colour")                 # one of the person's edits, then undone
    P.undo.end()
    P.undo.undo()
    P.state["render"] = _render(P, [])
    before = F.fingerprint()
    out = P.call("export.layer", uid=top, discard_redo=True, out_dir=str(P.tmp / "o"))
    assert any("Ctrl+Y" in n and "any new edit clears them" in n for n in out["notes"])
    assert P.undo.canRedo()
    got = P.call("history.redo", steps=3)
    assert got["redo"] == 0 and got["refused"].startswith("Claude: export layer (temporary)")
    assert "would put them back" in got["note"]
    assert F.fingerprint() == before and P.named("mcp_probe") is None
    # an ordinary redo still works
    P.undo.begin("Mine")
    P.undo.end()
    P.undo.undo()
    assert P.call("history.redo")["redo"] == 1


def test_no_redo_note_when_nothing_is_left_to_redo(P, monkeypatch):
    from substance_painter_mcp_bridge import ops

    monkeypatch.setattr(ops, "_undo_stack", lambda: None)      # cleaned up directly
    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    out = P.call("export.layer", uid=top, out_dir=str(P.tmp / "o"))
    assert not any("Ctrl+Y" in n for n in out.get("notes", []))


def test_a_saved_project_marked_modified_by_the_probes_is_reported(P, monkeypatch):
    from substance_painter_mcp_bridge import ops

    # like Painter (and fake_painter's history): an edit sets the flag, an undo keeps it
    monkeypatch.setattr(ops.project, "needs_saving", lambda: bool(F.STATE.get("needs_saving")))
    under, top = _stack(P)
    P.state["render"] = _render(P, [])
    F.STATE["needs_saving"] = False                  # just saved
    out = P.call("export.layer", uid=top, out_dir=str(P.tmp / "o"))
    assert out["restore"]["restored"] and out["marked_modified"] is True
    assert any("unsaved changes" in n and "save or discard" in n for n in out["notes"])
    # already modified before: nothing new to say
    out = P.call("export.layer", uid=top, out_dir=str(P.tmp / "o"))
    assert "marked_modified" not in out
    assert not any("unsaved changes" in n for n in out["notes"])
