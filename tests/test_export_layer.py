"""One layer as images (export.layer / painter_export_layer) and telling a painted mask from an
empty one (may_hold_paint, probe_mask): the matting maths, the temporary probes against the
fake Painter (what the stack looks like while Painter exports, and that it is put back
exactly), and the server's statistics."""
from __future__ import annotations

import io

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
    assert s == {"coverage": 0.5, "painted_fraction": 0.5, "min": 0.0, "max": 1.0, "texels": 4}
    assert L.mask_stats(v)["coverage"] == 0.125


# ---------------------------------------------------------------------------------------------
# the bridge op against the fake Painter
# ---------------------------------------------------------------------------------------------
@pytest.fixture()
def P(tmp_path, monkeypatch):
    F.install()
    S = FE.install()
    from substance_painter_mcp_bridge import ops, registry

    hist = F.install_undo()
    monkeypatch.setattr(ops, "_undo_stack", lambda: hist)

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
        if probe is not None:                       # the mask: painted in the top half
            v = np.zeros((h, w), np.uint8)
            v[:4, :4] = P.state.get("mask_value", 255)
            return _png(np.dstack([v, a8]), "LA")
        cover = np.zeros((h, w))
        cover[:4, :4] = ALPHA
        if "L" in dests:                            # roughness 0.25 under the layer
            lin = cover * 0.25 + (1 - cover) * shade
            return _png(np.dstack([np.round(lin * 255).astype(np.uint8), a8]), "LA")
        lin = cover[..., None] * L.srgb_to_linear(RED) + (1 - cover[..., None]) * shade
        rgb = np.round(L.linear_to_srgb(lin) * 255).astype(np.uint8)
        return _png(np.dstack([rgb, a8]), "RGBA")
    return render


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
    cfg = P.state["exports"][-1]
    m = cfg["exportPresets"][0]["maps"][0]
    assert [(c["destChannel"], c["srcMapType"], c["srcMapName"]) for c in m["channels"]] == [
        ("L", "documentMap", "height"), ("A", "defaultMap", "white")]
    glob = cfg["exportParameters"][0]["parameters"]
    assert (glob["paddingAlgorithm"], glob["dilationDistance"], glob["bitDepth"]) == ("transparent", 0, "16")
    assert [e["rootPath"] for e in cfg["exportList"]] == ["Body"]


def test_content_export_isolates_the_layer_and_the_server_mattes_it(P):
    from substance_painter_mcp import tools_export

    under, top = _stack(P)
    seen: list = []
    P.state["render"] = _render(P, seen)
    before = F.fingerprint()
    out = tools_export.export_layer(lambda op, p: P.call(op, **p), top, "content",
                                    ["basecolor", "roughness"], str(P.tmp / "out"))
    assert F.fingerprint() == before and out["restore"]["restored"]
    # Painter rendered over black, then white, with only the layer (and the matte fill) shown
    assert [s["shade"] for s in seen] == [0.0, 0.0, 1.0, 1.0]
    assert all(s["visible"]["Under"] is False and s["visible"]["Top"] is True for s in seen)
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
