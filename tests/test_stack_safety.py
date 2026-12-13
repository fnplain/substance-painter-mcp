"""Layer-stack safety (ERRORS.md P22): nodes that vanish as a side effect are reported, wear's
replace-by-name stays in its own container and kind, a batch rollback never undoes someone
else's history entry, and a timed-out request is never sent twice."""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import fake_painter as F
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from substance_painter_mcp import wear  # noqa: E402
from substance_painter_mcp.bridge import BridgeError, PainterBridge  # noqa: E402


@pytest.fixture()
def P(monkeypatch):
    F.install()
    import test_wear as TW
    from substance_painter_mcp_bridge import ops, registry

    rs = sys.modules["substance_painter.resource"]
    F.STATE["substance_params"].update(TW.REAL)
    for name in TW.REAL:
        usage = rs.Usage.SMART_MASK if " " in name else rs.Usage.GENERATOR
        F.STATE["shelf"].append(rs.Resource(rs.ResourceID("starter_assets", name), usage))

    class Api:
        OpError = registry.OpError
        hist = None

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def alive(uid):
            return uid in F.STATE["nodes"]

        @staticmethod
        def use_undo():
            Api.hist = F.install_undo()
            monkeypatch.setattr(ops, "_undo_stack", lambda: Api.hist)
            return Api.hist

    return Api


def bolt(P):
    """A group 'bolts' holding 'bolt_background', whose black mask has a UV fill effect."""
    g = P.call("layers.insert_group", at="top", texture_set="Body", name="bolts")["uid"]
    layer = P.call("layers.insert_fill", at="inside", uid=g, name="bolt_background")["uid"]
    eff = P.call("effects.insert", kind="fill", uid=layer, stack="mask", fill={"value": 1.0})
    effect = eff["inserted"][0]["uid"]
    P.call("fill.set", uid=effect, value=0.8, projection="UV")
    return g, layer, effect


# --------------------------------------------------------------------------- the safety net


def test_a_node_removed_as_a_side_effect_is_reported(P, monkeypatch):
    _g, layer, effect = bolt(P)
    other = P.call("layers.insert_fill", at="top", texture_set="Body", name="metal")["uid"]
    from substance_painter_mcp_bridge import stackops

    real = stackops.apply_fill

    def careless(node, spec, anchors=None):  # an edit that also drops an unrelated node
        F.STATE["nodes"][effect].container.remove(F.STATE["nodes"][effect])
        F.STATE["nodes"].pop(effect)
        return real(node, spec, anchors)

    monkeypatch.setattr(stackops, "apply_fill", careless)
    out = P.call("fill.set", uid=other, channels={"BaseColor": "#808080"})
    gone = out["unexpected_removals"]
    assert gone["count"] == 1 and gone["nodes"][0]["uid"] == effect
    assert gone["nodes"][0]["path"] == "bolts > bolt_background > FillEffect"
    assert gone["nodes"][0]["where"] == "mask" and gone["nodes"][0]["texture_set"] == "Body"
    assert "did not target" in gone["warning"]


def test_a_failing_op_names_what_it_removed_in_its_error(P, monkeypatch):
    _g, _layer, effect = bolt(P)
    from substance_painter_mcp_bridge import stackops

    def broken(node, spec, anchors=None):
        F.STATE["nodes"][effect].container.remove(F.STATE["nodes"][effect])
        F.STATE["nodes"].pop(effect)
        raise P.OpError("boom", kind="bad_params")

    monkeypatch.setattr(stackops, "apply_fill", broken)
    other = P.call("layers.insert_fill", at="top", texture_set="Body", name="metal")["uid"]
    with pytest.raises(P.OpError, match=rf"boom 1 node\(s\).*uid {effect}") as exc:
        P.call("fill.set", uid=other, channels={"BaseColor": "#808080"})
    assert exc.value.kind == "bad_params"


def test_deliberate_removals_are_not_reported(P):
    g, layer, effect = bolt(P)
    spare = P.call("layers.insert_fill", at="inside", uid=g, name="spare")["uid"]
    out = P.call("layers.delete", uid=spare)
    assert "unexpected_removals" not in out
    out = P.call("layers.edit", uid=layer, mask="remove")  # takes the mask's effects with it
    assert not P.alive(effect) and "unexpected_removals" not in out
    run = lambda **o: P.call("wear.add", **wear.plan("dirt", o))  # noqa: E731
    run(group="MAG polymer wear")
    assert "unexpected_removals" not in run(group="MAG polymer wear", amount=0.8)
    moved = P.call("layers.edit", uid=layer, move={"top": "Body"})
    assert "unexpected_removals" not in moved


def test_the_logged_sequence_leaves_the_untargeted_mask_effect_alone(P):
    """The calls made between setting bolt_background's mask fill and finding it gone, each
    checked: none removes it, and none reports a removal."""
    hist = P.use_undo()
    g, layer, effect = bolt(P)
    other = P.call("layers.insert_fill", at="top", texture_set="Body", name="metal")["uid"]
    oeff = P.call("effects.insert", kind="fill", uid=other, stack="mask",
                  fill={"value": 1.0})["inserted"][0]["uid"]
    sub = P.call("layers.insert_group", at="top", texture_set="Body", name="others")["uid"]
    outs = [
        P.call("fill.set", uid=oeff, value=0.3),
        # painter_insert_layer inside another group, with a fill that fails: rolled back
        P.call("bridge.batch", name="Claude: x", calls=[
            {"op": "layers.insert_fill", "params": {"at": "inside", "uid": sub, "name": "x"}},
            {"op": "fill.set", "params": {"uid": "$0.uid", "channels": {"Nope": 1}}}]),
        P.call("bridge.batch", name="Claude: y", calls=[
            {"op": "layers.insert_fill", "params": {"at": "inside", "uid": sub, "name": "y"}},
            {"op": "fill.set", "params": {"uid": "$0.uid", "channels": {"BaseColor": "#202020"}}}]),
        P.call("layers.edit", uid=other, visible=False, opacity=0.5, blending_mode="Multiply"),
        P.call("wear.add", **wear.plan("edge_wear", {"group": "MAG polymer wear"})),
        P.call("wear.add", **wear.plan("dirt", {"group": "MAG polymer wear"})),
        P.call("stack.capture", texture_set="Body"),
        *[P.call("effects.insert", kind=k, uid=other, stack="mask")
          for k in ("levels", "paint", "fill", "levels")],
    ]
    assert outs[1]["rolled_back"] is True
    assert P.alive(effect) and P.alive(layer) and P.alive(g)
    assert F.STATE["nodes"][layer].mask_effects()[0].uid() == effect
    assert all("unexpected_removals" not in o for o in outs)
    assert hist.count() > 5


# --------------------------------------------------------------------------- wear replace


def test_wear_replace_never_deletes_a_group_or_a_plain_layer_of_the_same_name(P):
    g = P.call("layers.insert_group", at="top", texture_set="Body", name="Dirt")["uid"]
    inner = P.call("layers.insert_fill", at="inside", uid=g, name="bolt_background")["uid"]
    plain = P.call("layers.insert_fill", at="top", texture_set="Body", name="Dirt")["uid"]
    out = P.call("wear.add", **wear.plan("dirt", {"group": None, "texture_sets": ["Body"]}))
    assert P.alive(g) and P.alive(inner) and P.alive(plain)
    body = out["layers"][0]
    assert "replaced" not in body
    assert sum("is not a wear layer" in w for w in body["warnings"]) == 2
    # the wear layer it made is replaced on a re-send, and only it
    again = P.call("wear.add", **wear.plan("dirt", {"group": None, "texture_sets": ["Body"],
                                                     "amount": 0.9}))
    assert [r["uid"] for r in again["layers"][0]["replaced"]] == [body["uid"]]
    assert P.alive(g) and P.alive(inner) and P.alive(plain)


def test_wear_replace_stays_in_its_group(P):
    other = P.call("layers.insert_group", at="top", texture_set="Body", name="bolts")["uid"]
    P.call("wear.add", **wear.plan("dirt", {"group": "bolts", "texture_sets": ["Body"]}))
    elsewhere = P.call("wear.add", **wear.plan("dirt", {"group": "MAG polymer wear",
                                                         "texture_sets": ["Body"]}))
    assert "replaced" not in elsewhere["layers"][0]
    assert [n.get_name() for n in F.STATE["nodes"][other].sub_layers()] == ["Dirt"]


def test_wear_extra_mask_cannot_be_placed_next_to_another_node(P):
    _g, layer, effect = bolt(P)
    plan = wear.plan("dirt", {"extra_mask": [{"kind": "levels", "above": effect}],
                              "texture_sets": ["Body"]})
    out = P.call("wear.add", **plan)
    wear_layer = F.STATE["nodes"][out["layers"][0]["uid"]]
    assert "LevelsEffect" in [e.get_type().name for e in wear_layer.mask_effects()]
    assert [e.uid() for e in F.STATE["nodes"][layer].mask_effects()] == [effect]


# --------------------------------------------------------------------------- batch rollback


def test_rollback_never_undoes_an_entry_the_batch_did_not_make(P, monkeypatch):
    """If the history cursor read at the start of a batch is behind (an entry not yet counted),
    a rollback must stop at the first entry that is not the batch's own."""
    hist = P.use_undo()
    _g, layer, effect = bolt(P)  # history: ..., "Claude: fill" made the mask effect's value
    real = hist.index
    calls = {"n": 0}

    def stale():
        calls["n"] += 1
        return real() - 1 if calls["n"] == 1 else real()  # the first read misses one entry

    monkeypatch.setattr(hist, "index", stale)
    out = P.call("bridge.batch", name="Claude: z", calls=[
        {"op": "layers.insert_fill", "params": {"at": "top", "texture_set": "Body", "name": "z"}},
        {"op": "fill.set", "params": {"uid": "$0.uid", "channels": {"Nope": 1}}}])
    assert out["rolled_back"] is False and "is not this batch's" in out["hint"]
    assert P.alive(effect)
    assert F.STATE["nodes"][effect].sources[None] is not None
    assert hist.undoText() == "Claude: fill"  # the earlier edit is still in the history


# --------------------------------------------------------------------------- bridge client


def test_a_timed_out_request_is_not_sent_again():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    seen = []

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return

            def handle(conn=conn):
                with conn, conn.makefile("rb") as reader:
                    for line in reader:
                        req = json.loads(line)
                        seen.append(req["op"])
                        time.sleep(1.0)  # longer than the client waits
                        try:
                            answer = {"id": req["id"], "ok": True, "result": 1}
                            conn.sendall(json.dumps(answer).encode() + b"\n")
                        except OSError:
                            return

            threading.Thread(target=handle, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    try:
        bridge = PainterBridge(port=port, timeout=0.3)
        with pytest.raises(BridgeError) as exc:
            bridge.call("wear.add", {"name": "x"})
        assert exc.value.kind == "timeout" and "not sent again" in str(exc.value)
        time.sleep(0.2)
        assert seen == ["wear.add"]
        bridge.close()
    finally:
        srv.close()


# --------------------------------------------------------------------------- colour spaces


def _bitmap_fill(P, tmp_path, color_space):
    img = tmp_path / "plate_r.png"
    img.write_bytes(b"png")
    if P.hist is None:
        P.use_undo()
    return P.call("bridge.batch", name="Claude: plate", calls=[
        {"op": "layers.insert_fill", "params": {"at": "top", "texture_set": "Body", "name": "plate"}},
        {"op": "fill.set", "params": {"uid": "$0.uid", "channels": {
            "BaseColor": {"file": str(img), "color_space": color_space}}}}])


def test_a_rolled_back_batch_hands_back_no_uid(P, tmp_path):
    """Live: painter_insert_layer with an unknown colour space returned results [{uid: 4668}]
    next to rolled_back true, so the uid looked valid but named a node that was undone."""
    P.use_undo()
    before = set(F.STATE["nodes"])
    out = _bitmap_fill(P, tmp_path, "sRGBish")
    assert out["rolled_back"] is True and out["failed_at"] == 1
    assert "results" not in out and out["undone_calls"] == ["layers.insert_fill"]
    assert "uid" not in json.dumps(out)
    assert set(F.STATE["nodes"]) == before
    # the error names the colour spaces Painter accepts
    assert "Invalid colour space 'sRGBish'" in out["error"] and "['sRGB', 'Data']" in out["error"]


@pytest.mark.parametrize("given", ["Raw", "linear", "Non-Color", "data"])
def test_colour_space_aliases_reach_painters_raw_data_name(P, tmp_path, given):
    out = _bitmap_fill(P, tmp_path, given)
    assert "failed_at" not in out, out
    fill = out["results"][1]
    assert fill["channels"]["BaseColor"]["color_space"] == "Data"
    assert f"color space {given!r} is not a Painter name; used 'Data'" in fill["warnings"]


def test_a_colour_space_painter_knows_is_set_as_given(P, tmp_path):
    fill = _bitmap_fill(P, tmp_path, "sRGB")["results"][1]
    assert fill["channels"]["BaseColor"]["color_space"] == "sRGB" and "warnings" not in fill
