"""Workflows: recording tool calls, saving them as named JSON, and replaying them.

The MCP tools run against the in-memory fake Painter through a stand-in bridge that keeps a
small undo history (each changing op is one entry; undoing it deletes the layers it made),
so recording, replay, dry runs, trial runs and rollback are tested end to end offline.
"""
from __future__ import annotations

import asyncio
import json

import fake_painter as F
import pytest

from substance_painter_mcp import workflow as W
from substance_painter_mcp.bridge import BridgeError


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def painter(monkeypatch, tmp_path):
    monkeypatch.setenv("PAINTER_MCP_WORKFLOWS", str(tmp_path / "workflows"))
    F.install()
    from substance_painter_mcp_bridge import exportcfg, registry

    from substance_painter_mcp import server
    from substance_painter_mcp import tools_workflow as T

    history: list[list[int]] = []
    calls: list[tuple[str, dict]] = []

    def call(op, params=None, timeout=None):
        params = json.loads(json.dumps(params or {}))
        calls.append((op, params))
        if op == "history.list":
            return {"index": len(history), "count": len(history)}
        if op == "history.undo":
            n = 0
            for _ in range(int(params.get("steps", 1))):
                if not history:
                    break
                for uid in reversed(history.pop()):
                    if uid in F.STATE["nodes"]:
                        registry.dispatch("layers.delete", {"uid": uid})
                n += 1
            return {"undo": n}
        if op == "bridge.ping":
            return {"ops": []}
        if op == "textureset.list":   # the fake's stacks have no name(); only the names matter here
            return {"texture_sets": [{"name": t.name()} for t in F.STATE["sets"]]}
        before = set(F.STATE["nodes"])
        try:
            if op == "bridge.batch":
                results = []
                for c in params["calls"]:
                    results.append(registry.dispatch(c["op"], exportcfg.substitute(c.get("params") or {}, results)))
                got = {"results": results}
            else:
                got = registry.dispatch(op, params)
        except Exception as exc:  # the real bridge reports every failure as a BridgeError
            raise BridgeError(str(exc), kind=getattr(exc, "kind", "bridge_error")) from exc
        if not W.op_is_read_only(op):
            history.append([u for u in F.STATE["nodes"] if u not in before])
        return json.loads(json.dumps(got, default=str))

    monkeypatch.setattr(server._bridge, "call", call)
    T.RECORDER.clear_journal()
    T.RECORDER.discard()

    class P:
        state = F.STATE
        hist = history
        log = calls
        tools = T

        @staticmethod
        def tool(_tool, **args):
            raw = run(T.run_tool(_tool, args, None, source="test"))
            return W.Outcome(raw).parsed

        @staticmethod
        def client(_tool, **args):
            """As an MCP client call would arrive (through the server's tool manager)."""
            tm = server.mcp._tool_manager
            raw = run(tm.call_tool(_tool, args, None))
            return W.Outcome(raw).parsed

        @staticmethod
        def names(i=0):
            return [n.get_name() for n in F.STATE["sets"][i].stack.roots]

    yield P
    T.RECORDER.discard()


# ---------------------------------------------------------------------------
# format and placeholders (no Painter)
# ---------------------------------------------------------------------------


def test_placeholders_keep_type_interpolate_and_escape():
    vals = {"n": 0.5, "ts": "Body", "s1": {"uid": 42, "results": [{"uid": 7}]}, "flag": True}

    def look(expr):
        head, _, rest = expr.partition(".")
        return W.navigate(vals[head], rest, expr)

    assert W.resolve("${n}", look) == 0.5
    assert W.resolve("${s1.uid}", look) == 42
    assert W.resolve("${s1.results.0.uid}", look) == 7
    assert W.resolve("Rust on ${ts} at ${n}", look) == "Rust on Body at 0.5"
    assert W.resolve("${flag}", look) is True
    assert W.resolve("cost $${5} and ${ts}", look) == "cost ${5} and Body"
    assert W.resolve({"a": ["${ts}", {"b": "${s1.uid}"}]}, look) == {"a": ["Body", {"b": 42}]}
    # inside JSON text: values keep their type, the text stays text
    assert json.loads(W.resolve('{"uid": "${s1.uid}", "name": "${ts} rust"}', look)) == {"uid": 42, "name": "Body rust"}
    with pytest.raises(W.WorkflowError, match="unclosed"):
        W.resolve("${ts", look)
    with pytest.raises(W.WorkflowError, match="no item"):
        W.resolve("${s1.results.3.uid}", look)


def test_nested_placeholder_inside_a_layer_reference():
    seen = []

    def look(expr):
        seen.append(expr)
        return "Wings" if expr == "ts" else 99

    assert W.resolve("${layer:${ts}/Rust}", look) == 99
    assert seen == ["ts", "layer:Wings/Rust"]
    assert W.placeholders("${layer:${ts}/Rust}") == ["ts", "layer:${...}/Rust"]


def test_escape_round_trip():
    raw = "alg.log(`${x}`) costs $${y}"
    assert W.resolve(W.escape(raw), lambda e: pytest.fail("no lookup expected")) == raw


def test_normalize_fills_ids_and_rejects_mistakes():
    wf = W.normalize([{"tool": "painter_status"}, {"op": "layers.tree"}, {"id": "s2", "tool": "x"}])
    assert [s["id"] for s in wf["steps"]] == ["s1", "s3", "s2"]
    for bad, msg in [
        ({"steps": [{"tool": "a", "arg": {}}]}, "unknown keys"),
        ({"steps": [{"tool": "a", "op": "b"}]}, "exactly one"),
        ({"steps": [{"id": "a", "tool": "x"}, {"id": "a", "tool": "y"}]}, "used twice"),
        ({"steps": [{"tool": "a", "params": {}}]}, "takes \"args\""),
        ({"variables": {"layer": 1}, "steps": []}, "reserved"),
        ({"variables": {"s1": 1}, "steps": [{"tool": "a"}]}, "also a variable"),
        ({"steps": [{"tool": "a", "foreach": {"a": 1, "b": 2}}]}, "foreach"),
        ({"format": "other", "steps": []}, "not a"),
        ({"version": 9, "steps": []}, "newer"),
    ]:
        with pytest.raises(W.WorkflowError, match=msg):
            W.normalize(bad)
    spec = W.normalize({"variables": {"a": 1, "b": {"description": "needed"}, "c": {"default": {"x": 1}},
                                      "d": {"x": 1}}, "steps": []})["variables"]
    assert spec == {"a": {"default": 1}, "b": {"description": "needed", "required": True},
                    "c": {"default": {"x": 1}}, "d": {"default": {"x": 1}}}


def test_build_links_made_layers_and_names_existing_ones():
    index = W.LayerIndex({"nodes": {"5": {"path": "Body/Base"}, "6": {"path": "Body/Dup"},
                                    "7": {"path": "Body/Dup"}}})
    recs = [
        {"tool": "painter_insert_layer", "args": {"name": "Rust"}, "ok": True,
         "ids": [["i", 100, "results.0.uid"], ["i", 100, "results.1.uid"]]},
        {"tool": "painter_set_layer", "args": {"uid": 100, "opacity": 0.5}, "ok": True, "ids": [["i", 100, "uid"]]},
        {"tool": "painter_delete_layer", "args": {"uid": 999}, "ok": False, "error": "nope"},
        {"tool": "painter_set_layer", "args": {"uids_json": "[5, 7, 100, 12345]"}, "ok": True, "ids": []},
        {"tool": "painter_batch", "args": {"calls_json": [{"op": "layers.set", "params": {"uid": 100}},
                                                          {"op": "x", "params": {"uid": "$0.uid"}}]},
         "ok": True, "ids": []},
        {"tool": "painter_capture_views", "args": {}, "ok": True, "ids": [["s", "v3", "views.0.view_id"]]},
        {"tool": "painter_draw", "args": {"view_id": "v3", "note": "price ${x}"}, "ok": True, "ids": []},
    ]
    wf, notes = W.build(recs, "t", layer_index=index)
    steps = wf["steps"]
    assert notes["left_out_failed_calls"] == 1 and len(steps) == 6
    assert steps[1]["args"]["uid"] == "${s1.results.0.uid}"
    assert json.loads(steps[2]["args"]["uids_json"]) == ["${layer:Body/Base}", "${layer:Body/Dup#2}",
                                                         "${s1.results.0.uid}", 12345]
    assert notes["fixed_uids"] == [{"uid": 12345, "step": "s3"}]
    assert steps[3]["args"]["calls_json"][0]["params"]["uid"] == "${s1.results.0.uid}"
    assert steps[3]["args"]["calls_json"][1]["params"]["uid"] == "$0.uid"   # the batch's own reference
    assert steps[5]["args"] == {"view_id": "${s5.views.0.view_id}", "note": "price $${x}"}
    assert index.uid_of("Body/Dup#2") == 7 and index.uid_of("Body/Base") == 5
    with pytest.raises(W.WorkflowError, match="close"):
        index.uid_of("body/base")                      # no guessing: exact paths only
    with pytest.raises(W.WorkflowError, match="2 layers"):
        index.uid_of("Body/Dup")
    with pytest.raises(W.WorkflowError, match="close"):
        index.uid_of("Body/Bse")


def test_parameterize_whole_values_and_inside_paths():
    wf = W.normalize({"steps": [
        {"tool": "a", "args": {"texture_set": "Body", "uid": "${layer:Body/Rust}", "level": 0.4, "n": 4,
                               "doc_json": '{"set": "Body", "k": 0.4}'}},
        {"tool": "b", "args": {"other": "Bodywork"}}]})
    out, counts = W.parameterize(wf, {"ts": "Body", "amount": 0.4})
    a = out["steps"][0]["args"]
    assert a["texture_set"] == "${ts}" and a["uid"] == "${layer:${ts}/Rust}" and a["level"] == "${amount}"
    assert a["n"] == 4
    assert json.loads(a["doc_json"]) == {"set": "${ts}", "k": "${amount}"}
    assert out["steps"][1]["args"]["other"] == "${ts}work"
    assert counts == {"ts": 4, "amount": 2}
    refs = W.normalize({"steps": [{"tool": "a", "args": {"uid": "${s0.layers.0.uid}", "p": "${layer:layers/x}",
                                                         "t": "layers and $${layers}"}}]})
    a = W.parameterize(refs, {"ts": "layers"})[0]["steps"][0]["args"]
    assert a == {"uid": "${s0.layers.0.uid}", "p": "${layer:${ts}/x}", "t": "${ts} and $${${ts}}"}
    assert out["variables"] == {"ts": {"default": "Body"}, "amount": {"default": 0.4}}
    with pytest.raises(W.WorkflowError, match="step id"):
        W.parameterize(out, {"s1": 1})


def test_read_only_classification():
    assert W.is_read_only("painter_layer_tree", {})
    assert W.is_read_only("painter_batch", {"dry_run": True})
    assert not W.is_read_only("painter_batch", {})
    assert W.is_read_only("painter_stack_recipe", {"action": "capture"})
    assert not W.is_read_only("painter_stack_recipe", {"action": "apply"})
    assert W.is_read_only("painter_call", {"op": "layers.find"})
    assert not W.is_read_only("painter_call", {"op": "layers.set"})
    assert W.is_read_only("painter_display", {"environment": None})
    assert not W.is_read_only("painter_display", {"environment": "Studio"})
    assert not W.is_read_only("painter_some_new_tool", {})      # unknown tools are recorded
    assert W.outside_history({"tool": "painter_export_textures"})
    assert W.outside_history({"tool": "painter_stack_recipe", "args": {"action": "save"}})
    assert not W.outside_history({"tool": "painter_stack_recipe", "args": {"action": "apply"}})
    assert not W.outside_history({"op": "layers.set"})
    assert W.outside_history({"op": "project.save"})


def test_layer_exports_and_mask_probes_are_not_plain_reads():
    """painter_export_layer writes files; probe_mask makes temporary edits, writes files and
    marks the project modified: a trial run skips both. A probe is a check, not part of the
    work: a recording leaves it out like a read."""
    assert "writes image files" in W.outside_history({"tool": "painter_export_layer"})
    assert W.outside_history({"op": "export.layer"})
    assert W.is_read_only("painter_inspect_layer", {"uid": 3})
    assert not W.outside_history({"tool": "painter_inspect_layer"}, {"uid": 3})
    probe = {"uid": 3, "probe_mask": True}
    assert not W.is_read_only("painter_inspect_layer", probe) and W.is_look("painter_inspect_layer", probe)
    assert "temporary edits" in W.outside_history({"tool": "painter_inspect_layer"}, probe)


def test_outcome_reads_every_result_shape():
    assert W.Outcome('{"uid": 3}').parsed == {"uid": 3}
    o = W.Outcome(['{"error": "bad"}', object()])
    assert not o.ok and o.error == "bad" and o.images == 1

    class Text:
        text = '{"ok": 1}'

    class Result:
        content = [Text()]
        is_error = True

    o = W.Outcome(Result())
    assert not o.ok and o.parsed == {"ok": 1}
    assert W.Outcome(([Text()], {"x": 1})).parsed == {"ok": 1}
    assert W.Outcome("plain text").parsed == "plain text"


# ---------------------------------------------------------------------------
# recording through the server
# ---------------------------------------------------------------------------


def test_record_stop_and_replay_on_another_texture_set(painter):
    P = painter
    assert P.tool("painter_workflow_record", action="start", name="rusty")["recording"] == "rusty"
    made = P.client("painter_insert_layer", name="Rust", texture_set="Body",
                    fill_json={"channels": {"BaseColor": "#7a5c3e"}})
    uid = made["results"][0]["uid"]
    P.client("painter_layer_tree")                                  # a look: not recorded
    P.client("painter_set_layer", uid=uid, opacity=0.5)
    P.client("painter_delete_layer", uid=987654)                    # fails: left out
    status = P.tool("painter_workflow_record", action="status")
    assert [c["call"] for c in status["calls"]] == ["painter_insert_layer", "painter_set_layer",
                                                     "painter_delete_layer"]
    saved = P.tool("painter_workflow_record", action="stop", variables_json={"texture_set": "Body"})
    assert saved["saved"] == "rusty" and saved["left_out_failed_calls"] == 1
    assert saved["variables"] == {"texture_set": "Body"}
    wf = P.tool("painter_workflows", action="show", name="rusty")["workflow"]
    assert wf["steps"][0]["args"]["texture_set"] == "${texture_set}"
    assert wf["steps"][1]["args"]["uid"] == "${s1.results.0.uid}"
    assert P.tool("painter_workflow_record", action="status")["recording"] is None

    out = P.tool("painter_workflow_run", workflow="rusty", vars_json={"texture_set": "Wings"})
    assert out["ok"], out
    assert out["ran"] == 2 and out["undo_steps"] == 2
    assert "Rust" in P.names(1)
    new_uid = out["steps"][0]["result"]["results"][0]["uid"]
    assert new_uid != uid
    assert out["steps"][1]["args"]["uid"] == new_uid
    node = P.state["nodes"][new_uid]
    assert node.opacity and set(node.opacity.values()) == {0.5}


def test_existing_layers_are_referred_to_by_path(painter):
    P = painter
    base = P.tool("painter_insert_layer", name="Base", texture_set="Body")["uid"]
    P.tool("painter_workflow_record", action="start", name="dim base")
    P.client("painter_set_layer", uid=base, name="Base coat")      # renames: path read before the call
    saved = P.tool("painter_workflow_record", action="stop")
    assert "fixed_uids" not in saved
    wf = P.tool("painter_workflows", action="show", name="dim base")["workflow"]
    assert wf["steps"][0]["args"]["uid"] == "${layer:Body/Base}"
    # replay in a "fresh project" with the same layer name
    P.tool("painter_set_layer", uid=base, name="Base")
    dry = P.tool("painter_workflow_run", workflow="dim base", dry_run=True)
    assert dry["ok"] and dry["painter_checked"] and dry["steps"][0]["args"]["uid"] == base
    out = P.tool("painter_workflow_run", workflow="dim base")
    assert out["ok"] and P.state["nodes"][base].get_name() == "Base coat"
    again = P.tool("painter_workflow_run", workflow="dim base")
    assert not again["ok"] and "no layer at 'Body/Base'" in again["error"]


def test_save_recent_without_a_recording(painter):
    P = painter
    P.client("painter_insert_layer", name="A", texture_set="Body")
    P.client("painter_insert_layer", name="B", texture_set="Body")
    P.client("painter_insert_layer", name="C", texture_set="Body")
    recent = P.tool("painter_workflow_record", action="status")["recent_calls"]
    assert [r["n"] for r in recent] == [3, 2, 1]
    saved = P.tool("painter_workflow_record", action="save_recent", name="two", last=2)
    assert saved["steps"] == [{"id": "s1", "call": "painter_insert_layer"}, {"id": "s2", "call": "painter_insert_layer"}]
    wf = P.tool("painter_workflows", action="show", name="two")["workflow"]
    assert [s["args"]["name"] for s in wf["steps"]] == ["B", "C"]


def test_recording_survives_a_restart_and_takes_cli_calls(painter):
    P = painter
    P.tool("painter_workflow_record", action="start", name="r")
    P.tool("painter_insert_layer", name="X", texture_set="Body")        # e.g. painter-cli
    fresh = W.Recorder()                                                 # a new server process
    assert fresh.active()["name"] == "r"
    assert [s["tool"] for s in fresh.steps()] == ["painter_insert_layer"]
    assert fresh.steps()[0]["source"] == "test"
    with pytest.raises(W.WorkflowError, match="already recording"):
        fresh.start("other")


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------

DOC = {
    "description": "a group with a fill per texture set",
    "variables": {"color": "#aa3311", "label": {"description": "layer name"}},
    "steps": [
        {"id": "grp", "tool": "painter_insert_layer", "args": {"kind": "group", "name": "${label} group",
                                                                "texture_set": "${ts}"},
         "foreach": {"ts": "*"}},
        {"id": "fill", "tool": "painter_insert_layer", "args": {"at": "inside", "uid": "${grp.0.uid}",
                                                                 "name": "${label}"}},
        {"id": "paint", "tool": "painter_set_fill", "args": {"uid": "${fill.uid}",
                                                              "channels_json": {"BaseColor": "${color}"}}},
    ],
}


def test_dry_run_fills_in_and_checks_without_changing_anything(painter):
    P = painter
    P.tool("painter_workflows", action="save", name="grp", workflow_json=DOC)
    before = len(P.hist)
    dry = P.tool("painter_workflow_run", workflow="grp", vars_json={"label": "Paint"}, dry_run=True)
    assert dry["ok"], dry
    assert len(P.hist) == before
    s = {r["id"]: r for r in dry["steps"]}
    assert s["grp"]["foreach"] == {"ts": ["Body", "Wings"]}
    assert s["grp"]["args"] == {"kind": "group", "name": "Paint group", "texture_set": "Body"}
    assert s["fill"]["args"]["uid"] == "<grp.0.uid>"
    assert s["paint"]["args"]["channels_json"] == {"BaseColor": "#aa3311"}
    missing = P.tool("painter_workflow_run", workflow="grp", dry_run=True)
    assert not missing["ok"] and "variable 'label' needs a value (layer name)" in missing["problems"][0]


def test_problems_are_found_before_anything_runs(painter):
    P = painter
    bad = {"variables": {"color": "#fff"}, "steps": [
        {"tool": "painter_insert_layer", "args": {"name": "ok"}},
        {"tool": "painter_insert_layr", "args": {}},
        {"tool": "painter_set_layer", "args": {"uid": "${s9.uid}", "opacty": 1}},
        {"tool": "painter_set_fill", "args": {"uid": "${s4.uid}"}},
        {"tool": "painter_delete_layer", "args": {"uid": "${colr}"}},
        {"tool": "painter_delete_layer", "args": {}},
    ]}
    out = P.tool("painter_workflow_run", workflow=bad, vars_json={"colour": 1})
    assert out["ran"] == 0 and not out["ok"]
    text = "\n".join(out["problems"])
    assert "no tool 'painter_insert_layr' (did you mean ['painter_insert_layer'" in text
    assert "has no argument ['opacty']" in text
    assert "${s9.uid} is not a variable or an earlier step" in text
    assert "${s4.uid} uses s4, which runs later" in text
    assert "painter_delete_layer needs ['uid']" in text
    assert "${colr}" in text and "did you mean ['color']" in text
    assert out["warnings"] == ["value for 'colour' is not used by the workflow"]
    assert P.names() == []


def test_run_foreach_and_step_results(painter):
    P = painter
    out = P.tool("painter_workflow_run", workflow=DOC, vars_json={"label": "Paint", "color": "#112233"})
    assert out["ok"], out
    assert P.names(0) == ["Paint group"] and P.names(1) == ["Paint group"]
    grp = P.state["sets"][0].stack.roots[0]
    assert [c.get_name() for c in grp.sub_layers()] == ["Paint"]
    assert out["undo_steps"] == 4 and "painter_undo(steps=4)" in out["hint"]


def test_failure_rolls_back_by_default(painter):
    P = painter
    wf = {"steps": [{"tool": "painter_insert_layer", "args": {"name": "A", "texture_set": "Body"}},
                    {"tool": "painter_insert_layer", "args": {"name": "B", "texture_set": "Body"}},
                    {"tool": "painter_delete_layer", "args": {"uid": 424242}},
                    {"tool": "painter_insert_layer", "args": {"name": "never", "texture_set": "Body"}}]}
    out = P.tool("painter_workflow_run", workflow=wf)
    assert not out["ok"] and out["failed_at"] == "s3" and out["rolled_back"] and out["undo_steps"] == 2
    assert P.names() == []
    kept = P.tool("painter_workflow_run", workflow=wf, on_error="stop")
    assert kept["failed_at"] == "s3" and "rolled_back" not in kept
    assert P.names() == ["B", "A"]
    wf["steps"][2]["optional"] = True
    P.tool("painter_workflow_run", workflow=wf, on_error="stop")
    assert P.names()[:3] == ["never", "B", "A"]


def test_trial_runs_reports_and_undoes(painter):
    P = painter
    wf = {"steps": [
        {"tool": "painter_insert_layer", "args": {"name": "T", "texture_set": "Body"}},
        {"tool": "painter_export_textures", "args": {"config_json": "{}"}},
        {"tool": "painter_set_layer", "args": {"uid": "${s1.uid}", "opacity": 0.2}}]}
    out = P.tool("painter_workflow_run", workflow=wf, trial=True)
    assert out["ok"] and out["trial"] and out["undone"], out
    assert out["changes"]["summary"].startswith("1 added")
    assert "left_behind" not in out
    s = {r["id"]: r for r in out["steps"]}
    assert s["s2"]["skipped"].startswith("not run in a trial: writes texture files")
    assert s["s3"]["ok"]
    assert P.names() == []
    assert not any(op.startswith("export") for op, _ in P.log)


def test_included_workflows_and_their_results(painter):
    P = painter
    P.tool("painter_workflows", action="save", name="base", workflow_json={
        "variables": {"ts": "Body"},
        "steps": [{"id": "lay", "tool": "painter_insert_layer", "args": {"name": "Base", "texture_set": "${ts}"}}]})
    out = P.tool("painter_workflow_run", workflow={"steps": [
        {"id": "b", "workflow": "base", "vars": {"ts": "Wings"}},
        {"tool": "painter_set_layer", "args": {"uid": "${b.lay.uid}", "name": "Base (Wings)"}}]})
    assert out["ok"], out
    assert P.names(1) == ["Base (Wings)"]
    assert [r["id"] for r in out["steps"]] == ["b", "b/lay", "s2"]
    loop = P.tool("painter_workflows", action="save", name="loop", workflow_json={
        "steps": [{"workflow": "loop"}]})
    assert loop["saved"] == "loop"
    deep = P.tool("painter_workflow_run", workflow="loop", dry_run=True)
    assert not deep["ok"] and deep["problems"] == ["s1: 'loop' includes itself"]


def test_raw_op_steps_and_recording_a_replay_flattens_it(painter):
    P = painter
    P.tool("painter_workflow_record", action="start", name="outer")
    out = P.tool("painter_workflow_run", workflow={"steps": [
        {"op": "layers.insert_fill", "params": {"name": "Op fill", "texture_set": "Body"}},
        {"tool": "painter_set_layer", "args": {"uid": "${s1.uid}", "visible": False}}]})
    assert out["ok"], out
    saved = P.tool("painter_workflow_record", action="stop")
    assert [s["call"] for s in saved["steps"]] == ["layers.insert_fill", "painter_set_layer"]
    wf = P.tool("painter_workflows", action="show", name="outer")["workflow"]
    assert wf["steps"][1]["args"]["uid"] == "${s1.uid}"


def test_library_list_parameterize_delete(painter):
    P = painter
    P.tool("painter_workflows", action="save", name="lib one", workflow_json={
        "description": "d", "steps": [{"tool": "painter_insert_layer", "args": {"name": "Rust", "texture_set": "Body"}}]})
    listed = P.tool("painter_workflows", action="list")["workflows"]
    assert listed == [{"name": "lib one", "description": "d", "steps": 1, "variables": {},
                       "tools": ["painter_insert_layer"]}]
    got = P.tool("painter_workflows", action="parameterize", name="lib one", values_json={"ts": "Body", "x": "zz"})
    assert got["replaced"] == {"ts": 1, "x": 0} and "x" in got["warning"]
    assert P.tool("painter_workflows", action="delete", name="lib one")["deleted"] is True
    assert "no workflow 'lib one'" in P.tool("painter_workflow_run", workflow="lib one")["error"]


def test_hidden_profile_tools_still_run(painter, monkeypatch):
    from substance_painter_mcp import profiles, server

    tool = server.mcp._tool_manager.get_tool("painter_delete_layer")
    monkeypatch.setitem(profiles.HIDDEN, "painter_delete_layer", tool)
    monkeypatch.delitem(server.mcp._tool_manager._tools, "painter_delete_layer")
    uid = painter.tool("painter_insert_layer", name="gone", texture_set="Body")["uid"]
    out = painter.tool("painter_workflow_run", workflow={"steps": [
        {"tool": "painter_delete_layer", "args": {"uid": uid}}]})
    assert out["ok"] and painter.names() == []
