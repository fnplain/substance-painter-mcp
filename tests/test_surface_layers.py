"""The surface engine's layers in Painter (bridge op surface.apply) after other tools or the
person moved or deleted them, against the in-memory imitation of Painter's API.

Live (Painter 12.2): after painter_set_layer moved a painted layer (a move re-creates it under
a new uid), every re-send of that layer failed with "ValueError: This node is not valid",
also after the moved layer was deleted: the old uid was handed to Painter as it was."""
from __future__ import annotations

import json

import fake_painter as F
import pytest


@pytest.fixture()
def P(tmp_path):
    F.install()
    from substance_painter_mcp_bridge import registry

    png = tmp_path / "mask.png"
    png.write_bytes(b"\x89PNG fake")

    class Api:
        state = F.STATE
        OpError = registry.OpError
        mask = str(png)

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def paint(uid=None, name="Lines", ts="Body", **extra):
            layer = {"name": name, "fill": {"basecolor": "#111111"}, "masks": {ts: str(png)}, **extra}
            if uid is not None:
                layer["layer_uids"] = {ts: uid}
            return registry.dispatch("surface.apply", {"layers": [layer]})["layers"][0]

        @staticmethod
        def ours(name="Lines"):
            """uids of the layers named ``name`` anywhere in Body's stack."""
            out, todo = [], list(F.STATE["sets"][0].stack.roots)
            while todo:
                n = todo.pop()
                todo += getattr(n, "subs", [])
                if n.get_name() == name:
                    out.append(n.uid())
            return out

    return Api


@pytest.fixture(params=[False, True], ids=["uid_raises", "uid_gives_dead_node"])
def dead(request, P):
    """Both ways a stale uid can come back from get_node_by_uid."""
    F.STATE["dead_wrappers"] = request.param
    return request.param


def test_resend_after_a_move_updates_the_moved_layer(P, dead):
    uid = P.paint()["texture_sets"]["Body"]
    other = P.call("layers.insert_fill", name="Other")["uid"]
    new = P.call("layers.edit", uid=uid, move={"below": other})["edited"][0]["new_uid"]
    assert new != uid
    e = P.paint(uid)                                  # the server still holds the old uid
    assert e["texture_sets"]["Body"] == new and e["relinked"] == {"Body": {"from": uid, "to": new}}
    assert P.ours() == [new]                          # updated in place, no second copy
    # unchanged mask, new colour: kept, and the colour lands on the moved layer
    e = P.paint(uid, unchanged=["Body"], fill_changed=True, fill={"basecolor": "#ff0000"})
    assert e["mask_image_kept"] == ["Body"] and e["texture_sets"]["Body"] == new and P.ours() == [new]


def test_resend_finds_a_layer_moved_into_a_group_without_the_move_record(P, dead):
    from substance_painter_mcp_bridge import stackwatch

    uid = P.paint()["texture_sets"]["Body"]
    group = P.call("layers.insert_group", name="Markings")["uid"]
    new = P.call("layers.edit", uid=uid, move={"inside": group})["edited"][0]["new_uid"]
    stackwatch._state["moved"] = {}                   # e.g. the plugin was reloaded since
    e = P.paint(uid)
    assert e["texture_sets"]["Body"] == new and P.ours() == [new]


def test_resend_after_delete_makes_a_new_layer(P, dead):
    uid = P.paint()["texture_sets"]["Body"]
    P.call("layers.delete", uid=uid)
    e = P.paint(uid)
    new = e["texture_sets"]["Body"]
    assert new != uid and "no longer exists" in e["recreated"]["Body"] and P.ours() == [new]
    # moved, then the moved layer deleted: the name can still be painted
    other = P.call("layers.insert_fill", name="Other")["uid"]
    moved = P.call("layers.edit", uid=new, move={"above": other})["edited"][0]["new_uid"]
    P.call("layers.delete", uid=moved)
    e = P.paint(uid, unchanged=["Body"])              # "unchanged", but there is nothing to keep
    assert "mask_image_kept" not in e and P.ours() == [e["texture_sets"]["Body"]]


def test_layer_moved_by_the_person_in_painter(P):
    """The Layers panel gave the layer a new uid; only the stale uid is known."""
    F.STATE["dead_wrappers"] = True
    uid = P.paint()["texture_sets"]["Body"]
    node = F.STATE["nodes"].pop(uid)
    import sys

    F.STATE["dead"][uid] = sys.modules["substance_painter.layerstack"].DeadNode(uid)
    node._uid = 999
    F.STATE["nodes"][999] = node
    e = P.paint(uid)
    assert e["texture_sets"]["Body"] == 999 and e["relinked"]["Body"]["to"] == 999 and P.ours() == [999]


def test_two_candidates_are_reported_not_guessed(P):
    uid = P.paint()["texture_sets"]["Body"]
    copies = [P.call("layers.edit", uid=uid, copy={"top": "Body"})["edited"][0]["new_uid"] for _ in range(2)]
    P.call("layers.delete", uid=uid)
    e = P.paint(uid)
    assert "several layers" in e["recreated"]["Body"]
    assert sorted(P.ours()) == sorted(copies + [e["texture_sets"]["Body"]])


def test_install_into_a_stale_uid_is_a_caller_error_and_imports_nothing(P, dead):
    from substance_painter_mcp_bridge import panels

    uid = P.paint()["texture_sets"]["Body"]
    P.call("layers.delete", uid=uid)
    before = len(F.STATE["project_resources"])
    with pytest.raises(panels.PanelError, match="no longer exists"):
        panels._install_mask("Body", P.mask, "Lines", uid)
    assert len(F.STATE["project_resources"]) == before


def test_udim_tile_layer_is_found_again_after_a_delete(P, dead):
    e = P.paint(ts="Wings.1002")
    uid = e["texture_sets"]["Wings.1002"]
    P.call("layers.delete", uid=uid)
    e = P.paint(uid, ts="Wings.1002")
    roots = F.STATE["sets"][1].stack.roots
    groups = [n for n in roots if n.get_name() == "Lines"]
    assert len(groups) == 1 and [c.uid() for c in groups[0].subs] == [e["texture_sets"]["Wings.1002"]]
    assert "recreated" in e


# -- the server keeps its layer per name current when other tools delete or move layers ----------
def test_server_follows_deletes_and_moves_of_painted_layers(monkeypatch):
    from substance_painter_mcp import server
    from substance_painter_mcp.surface import service

    S = service.SESSION
    monkeypatch.setattr(S, "layer_uids", {"Lines": {"Body": 10, "Wings": 11}, "Serial": {"Body": 12}})
    monkeypatch.setattr(S, "installed", {("Lines", "Body"): ("d", "f"), ("Serial", "Body"): ("d", "f")},
                        raising=False)
    answers = {
        "layers.edit": {"edited": [{"uid": 10, "changed": {}, "new_uid": 20}]},
        "layers.delete": {"deleted": [{"uid": 99, "name": "A group", "layers_inside": [12]}]},
        "bridge.batch": {"results": [{"deleted": [{"uid": 11, "name": "Lines"}]}, {"uid": 5}]},
        "surface.find": {"layers": [{"name": "Serial", "found": {"Wings": 30}}]},   # kept: still in Painter
    }
    monkeypatch.setattr(server._bridge, "call", lambda op, params, timeout=None: answers[op])
    fn = lambda f: getattr(f, "fn", f)  # noqa: E731
    fn(server.painter_set_layer)(uid=10, move_json={"top": "Body"})
    assert S.layer_uids["Lines"] == {"Body": 20, "Wings": 11}
    fn(server.painter_delete_layer)(uid=12)
    assert "Serial" not in S.layer_uids and ("Serial", "Body") not in S.installed
    fn(server.painter_batch)([{"op": "layers.delete", "params": {"uid": 11}},
                              {"op": "layers.insert_fill", "params": {}}])
    assert S.layer_uids["Lines"] == {"Body": 20}
    answers["bridge.batch"] = {"results": [{"deleted": [{"uid": 20}]}], "dry_run": ["Claude: batch"]}
    fn(server.painter_batch)([{"op": "layers.delete", "params": {"uid": 20}}], dry_run=True)
    assert S.layer_uids["Lines"] == {"Body": 20}       # a dry run was undone again
    json.dumps(S.layer_uids)


def test_server_keeps_the_original_when_a_painted_layer_is_copied(monkeypatch):
    """layers.edit with copy also answers with a new_uid: the layer per name followed the copy
    as if it were a move, and the next re-send painted the copy, not the original."""
    from substance_painter_mcp import server
    from substance_painter_mcp.surface import service

    S = service.SESSION
    monkeypatch.setattr(S, "layer_uids", {"Lines": {"Body": 10}, "Serial": {"Body": 12}})
    answers = {"layers.edit": {"edited": [{"uid": 10, "changed": {}, "new_uid": 20}]},
               "bridge.batch": {"results": [{"edited": [{"uid": 12, "changed": {}, "new_uid": 22}]},
                                            {"edited": [{"uid": 10, "changed": {}, "new_uid": 21}]}]}}
    monkeypatch.setattr(server._bridge, "call", lambda op, params, timeout=None: answers[op])
    fn = lambda f: getattr(f, "fn", f)  # noqa: E731
    fn(server.painter_set_layer)(uid=10, copy_json={"top": "Wings"})
    assert S.layer_uids == {"Lines": {"Body": 10}, "Serial": {"Body": 12}}
    fn(server.painter_set_layer)(uid=10, name="Lines", visible=True)      # no move: nothing to follow
    assert S.layer_uids["Lines"] == {"Body": 10}
    # in a batch: the copy leaves the original, the move is followed
    fn(server.painter_batch)([{"op": "layers.edit", "params": {"uid": 12, "copy": {"top": "Body"}}},
                              {"op": "layers.edit", "params": {"uid": 10, "move": {"top": "Body"}}}])
    assert S.layer_uids == {"Lines": {"Body": 21}, "Serial": {"Body": 12}}


def test_copy_then_resend_paints_the_original_layer(P, monkeypatch):
    """End to end against the imitation: copy a painted layer, re-send it through the server's
    tracking; the original (not the copy) is the one updated."""
    from substance_painter_mcp import server
    from substance_painter_mcp.surface import service

    first = P.paint()["texture_sets"]["Body"]
    S = service.SESSION
    monkeypatch.setattr(S, "layer_uids", {"Lines": {"Body": first}})
    params = {"uid": first, "copy": {"top": "Body"}}
    copy = P.call("layers.edit", **params)
    server._track_layers("layers.edit", params, copy)
    assert S.layer_uids["Lines"] == {"Body": first}
    again = P.paint(uid=S.layer_uids["Lines"]["Body"])
    assert again["texture_sets"]["Body"] == first and "relinked" not in again


# -- which painted layers are still in Painter (surface.find), and the kept document ------------
def test_find_reports_found_moved_missing_and_ambiguous(P, dead):
    a = P.paint(name="A")["texture_sets"]["Body"]
    b = P.paint(name="B")["texture_sets"]["Body"]
    c = P.paint(name="C")["texture_sets"]["Body"]
    tile = P.paint(name="T", ts="Wings.1002")["texture_sets"]["Wings.1002"]
    moved = P.call("layers.edit", uid=a, move={"top": "Body"})["edited"][0]["new_uid"]
    P.call("layers.delete", uid=b)
    for _ in range(2):
        P.call("layers.edit", uid=c, copy={"top": "Body"})
    P.call("layers.delete", uid=c)
    got = P.call("surface.find", layers=[{"name": n, "layer_uids": {"Body": u}} for n, u in
                                         (("A", a), ("B", b), ("C", c))])["layers"]
    assert [(e["found"], e["missing"], e["ambiguous"]) for e in got] == [
        ({"Body": moved}, [], []), ({}, ["Body"], []), ({}, [], ["Body"])]
    # by name alone, in every texture set (UDIM tile layers included)
    got = P.call("surface.find", layers=[{"name": "T"}, {"name": "B"}])["layers"]
    assert got[0]["found"] == {"Wings": tile} and got[1]["found"] == {}


def test_paint_report_follows_what_the_plugin_did(P):
    """The plugin's answer for a layer deleted or moved in Painter, as layer_report reads it."""
    from substance_painter_mcp.surface.service import layer_report

    first = P.paint()["texture_sets"]["Body"]
    L = {"name": "Lines", "coverage": 0.1, "unchanged": ["Body"],
         "update": {"Body": "unchanged (same mask image and fill)"}}
    moved = P.call("layers.edit", uid=first, move={"top": "Body"})["edited"][0]["new_uid"]
    e = P.paint(uid=first, unchanged=["Body"])
    assert e["relinked"] == {"Body": {"from": first, "to": moved}}
    assert layer_report(L, True, e)["painter"] == ("unchanged (same mask image and fill); relinked: layer "
                                                   f"{first} is now layer {moved} (moved or re-made in Painter)")
    P.call("layers.delete", uid=moved)
    e = P.paint(uid=moved, unchanged=["Body"])
    assert "recreated" in e and e["texture_sets"]["Body"] != moved
    assert layer_report(L, True, e)["painter"].startswith(f"installed anew (layer {moved} no longer exists")


def test_paint_tool_passes_the_plugin_answer_to_the_report(monkeypatch):
    from substance_painter_mcp import server
    from substance_painter_mcp.surface import service

    class Session:
        last_doc = None

        def compile(self, doc):
            return {"seconds": 0, "layers": [{"name": "Lines", "coverage": 0.1, "masks": {"Body": "m.png"},
                                              "cached": True}]}

        def plan_apply(self, res):
            res["layers"][0].update(unchanged=["Body"], update={"Body": "unchanged (same mask image and fill)"})

        def remember(self, applied, res):
            pass

    answer = {"layers": [{"name": "Lines", "texture_sets": {"Body": 5},
                          "recreated": {"Body": "layer 4 no longer exists: a new layer was made"}}]}
    monkeypatch.setattr(server, "_surface", Session)
    monkeypatch.setattr(service, "check", lambda *a, **k: {})
    monkeypatch.setattr(server, "_call_raw", lambda op, params, timeout=None: (answer, ""))
    fn = getattr(server.painter_surface_paint, "fn", server.painter_surface_paint)
    out = json.loads(fn({"layers": [{"name": "Lines", "mask": "all"}]}, preview_view=None)[0])
    assert out["layers"][0]["painter"] == "installed anew (layer 4 no longer exists: a new layer was made)"


def test_find_by_name_walks_each_stack_once(P, monkeypatch):
    """surface.find with names only (painter_surface_document runs it on every read) walked a
    texture set's whole stack once per name; now once for all the names, with the same answer."""
    import substance_painter.layerstack as ls

    a = P.paint(name="A")["texture_sets"]["Body"]
    tile = P.paint(name="T", ts="Wings.1002")["texture_sets"]["Wings.1002"]
    P.call("layers.edit", uid=a, copy={"top": "Body"})
    P.call("layers.insert_fill", name="B")                          # same name, not one of ours
    walks = []
    real = ls.get_root_layer_nodes
    monkeypatch.setattr(ls, "get_root_layer_nodes", lambda stack: walks.append(stack) or real(stack))
    names = ["A", "T", "B", "Nope", "A"]
    got = P.call("surface.find", layers=[{"name": n} for n in names])["layers"]
    assert len(walks) == len(F.STATE["sets"])
    assert [e["name"] for e in got] == names
    copies = got[0]["found"]["Body"]
    assert isinstance(copies, list) and a in copies and len(copies) == 2
    assert got[1]["found"] == {"Wings": tile}
    assert got[2]["found"] == got[3]["found"] == {} and got[4] == got[0]
    assert all(e["missing"] == [] and e["ambiguous"] == [] for e in got)


def _metadata_bridge(monkeypatch, server, answers):
    """server._bridge.call answering project.metadata from a dict, other ops from ``answers``."""
    meta: dict = {}

    def call(op, params, timeout=None):
        if op == "project.metadata":
            meta.update(params.get("set") or {})
            if params.get("list_only"):
                return {"keys": list(meta)}
            keys = params.get("keys") or list(meta)
            return {"metadata": {k: meta[k] for k in keys if k in meta}}
        answer = answers[op]
        return answer(params) if callable(answer) else answer

    monkeypatch.setattr(server._bridge, "call", call)
    return meta


def test_deleting_a_painted_layer_leaves_the_kept_document_as_it_is(monkeypatch):
    """Deleting a painted layer used to drop it from the paint document kept in the project:
    painter_undo (or a workflow trial undoing its steps) brought the layer back but not its
    document entry, and after a restart nothing was dropped at all. The document now changes
    only on request; deleted layers are pointed out when it is read."""
    from substance_painter_mcp import server
    from substance_painter_mcp.surface import service

    S = service.SESSION
    monkeypatch.setattr(S, "layer_uids", {"TEST text": {"Body": 12}, "Roundel": {"Body": 13}, "Lines": {"Body": 14}})
    in_painter = {"Roundel", "Lines"}
    finds = []

    def find(p):
        finds.append(p)
        return {"layers": [{"name": L["name"], "found": {"Body": 7} if L["name"] in in_painter else {}}
                           for L in p["layers"]]}

    answers = {"layers.delete": lambda p: {"deleted": [{"uid": u} for u in p.get("uids", [p.get("uid")])]},
               "surface.find": find}
    meta = _metadata_bridge(monkeypatch, server, answers)
    doc = {"layers": [{"name": n, "mask": "all"} for n in ("Lines", "TEST text", "Roundel")]}
    assert server._save_surface_document("paint", doc)["saved"]
    fn = lambda f: getattr(f, "fn", f)  # noqa: E731
    out = json.loads(fn(server.painter_delete_layer)(uid=12))
    assert "surface_document" not in out and finds == []       # nothing asked, nothing removed
    assert "TEST text" not in S.layer_uids                       # the session's layer per name follows
    kept = json.loads(meta["paint_document"])
    assert [L["name"] for L in kept["layers"]] == ["Lines", "TEST text", "Roundel"]
    # reading the document points the deleted layer out
    out = json.loads(fn(server.painter_surface_document)("paint"))
    assert out["layers"] == ["Lines", "TEST text", "Roundel"] and out["not_in_painter"] == ["TEST text"]
    # an undo brings the layer back: the document still has it, nothing to put back
    in_painter.add("TEST text")
    assert "not_in_painter" not in json.loads(fn(server.painter_surface_document)("paint"))
    # explicit removal, and layers with no Painter layer are pointed out
    in_painter.clear()
    out = json.loads(fn(server.painter_surface_document)("paint", remove_json=["Roundel", "Nope"]))
    assert out["removed"] == ["Roundel"] and out["not_in_document"] == ["Nope"]
    assert out["layers"] == ["Lines", "TEST text"] and out["not_in_painter"] == ["Lines", "TEST text"]
    assert json.loads(fn(server.painter_surface_document)("paint", remove_json=["Lines", "TEST text"]))["layers"] == []
    assert "error" in json.loads(fn(server.painter_surface_document)("paint", remove_json={"a": 1}))


def test_removing_from_the_kept_document_is_not_a_read_in_workflows():
    from substance_painter_mcp import workflow as W

    assert W.is_read_only("painter_surface_document", {"kind": "paint"})
    assert not W.is_read_only("painter_surface_document", {"remove_json": ["TEST text"]})
    assert W.outside_history({"tool": "painter_surface_document"}, {"remove_json": ["TEST text"]})


def test_deleting_a_group_reports_the_layers_inside(P):
    uid = P.paint(ts="Wings.1002")["texture_sets"]["Wings.1002"]
    group = next(n for n in F.STATE["sets"][1].stack.roots if n.get_name() == "Lines").uid()
    single = P.call("layers.insert_fill", name="Plain")["uid"]
    out = P.call("layers.delete", uids=[group, single])["deleted"]
    assert out == [{"uid": group, "name": "Lines", "layers_inside": [uid]}, {"uid": single, "name": "Plain"}]
