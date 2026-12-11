"""Workflow edge cases: things that went wrong in review, kept fixed.

Uses the ``painter`` fixture of test_workflow (fake Painter with a small undo history).
"""
from __future__ import annotations

import json
import time

import pytest
from test_workflow import DOC, painter  # noqa: F401 - the fixture

from substance_painter_mcp import cli
from substance_painter_mcp import workflow as W

# ---------------------------------------------------------------------------
# recording
# ---------------------------------------------------------------------------


def test_a_stop_that_fails_keeps_the_recording(painter):  # noqa: F811
    P = painter
    P.tool("painter_workflow_record", action="start", name="keep me")
    P.client("painter_insert_layer", name="A", texture_set="Body")
    bad = P.tool("painter_workflow_record", action="stop", variables_json={"s1": "Body"})
    assert "error" in bad and "step id" in bad["error"]
    assert P.tool("painter_workflow_record", action="status")["recording"] == "keep me"
    good = P.tool("painter_workflow_record", action="stop")
    assert good["saved"] == "keep me" and len(good["steps"]) == 1


def test_recorder_trouble_never_fails_a_tool_call(painter, monkeypatch, tmp_path):  # noqa: F811
    P = painter
    P.tool("painter_workflow_record", action="start", name="r")

    def boom(*_a, **_k):
        raise PermissionError("file in use")

    with monkeypatch.context() as m:
        m.setattr(W.Recorder, "_append", boom)
        m.setattr(W.Recorder, "_rewrite", boom)
        made = P.client("painter_insert_layer", name="A", texture_set="Body")
        assert made.get("uid") and P.names() == ["A"]
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("PAINTER_MCP_WORKFLOWS", str(blocker / "wf"))    # cannot be made
    assert P.client("painter_insert_layer", name="B", texture_set="Body").get("uid")
    assert P.names() == ["B", "A"]


def test_a_uid_sent_as_text_is_linked(painter):  # noqa: F811
    P = painter
    P.tool("painter_workflow_record", action="start", name="s")
    uid = P.client("painter_insert_layer", name="Rust", texture_set="Body")["uid"]
    P.client("painter_set_layer", uid=str(uid), opacity=0.5)
    P.tool("painter_workflow_record", action="stop")
    wf = P.tool("painter_workflows", action="show", name="s")["workflow"]
    assert wf["steps"][1]["args"]["uid"] == "${s1.uid}"
    out = P.tool("painter_workflow_run", workflow="s")
    new = out["steps"][0]["result"]["uid"]
    assert out["ok"] and new != uid and out["steps"][1]["args"]["uid"] == new
    assert set(P.state["nodes"][new].opacity.values()) == {0.5}


def test_layer_paths_are_read_when_each_call_is_made(painter):  # noqa: F811
    P = painter
    base = P.tool("painter_insert_layer", name="Base", texture_set="Body")["uid"]
    P.tool("painter_workflow_record", action="start", name="ren")
    P.client("painter_set_layer", uid=base, opacity=0.5)
    P.client("painter_set_layer", uid=base, name="Tmp")
    P.client("painter_set_layer", uid=base, name="Final")
    P.tool("painter_workflow_record", action="stop")
    wf = P.tool("painter_workflows", action="show", name="ren")["workflow"]
    assert [s["args"]["uid"] for s in wf["steps"]] == ["${layer:Body/Base}", "${layer:Body/Base}",
                                                      "${layer:Body/Tmp}"]
    P.tool("painter_set_layer", uid=base, name="Base")
    assert P.tool("painter_workflow_run", workflow="ren", dry_run=True)["ok"]
    out = P.tool("painter_workflow_run", workflow="ren")
    assert out["ok"], out
    assert P.names() == ["Final"]


def test_save_recent_counts_failed_calls_too(painter):  # noqa: F811
    P = painter
    P.client("painter_insert_layer", name="A", texture_set="Body")
    P.client("painter_delete_layer", uid=99999)
    P.client("painter_insert_layer", name="C", texture_set="Body")
    recent = P.tool("painter_workflow_record", action="status")["recent_calls"]
    assert [(r["n"], r["call"]) for r in recent] == [(3, "painter_insert_layer"), (2, "painter_delete_layer"),
                                                     (1, "painter_insert_layer")]
    P.tool("painter_workflow_record", action="save_recent", name="x", last=2)
    wf = P.tool("painter_workflows", action="show", name="x")["workflow"]
    assert [s["args"]["name"] for s in wf["steps"]] == ["C"]
    assert "error" in P.tool("painter_workflow_record", action="save_recent", name="y", last=0)


def test_a_rolled_back_run_leaves_nothing_in_the_recording(painter):  # noqa: F811
    P = painter
    P.tool("painter_workflow_record", action="start", name="rec")
    P.client("painter_insert_layer", name="Kept", texture_set="Body")
    out = P.client("painter_workflow_run", workflow={"steps": [
        {"tool": "painter_insert_layer", "args": {"name": "A", "texture_set": "Body"}},
        {"tool": "painter_delete_layer", "args": {"uid": 424242}}]})
    assert not out["ok"] and out["rolled_back"]
    assert P.names() == ["Kept"]
    saved = P.tool("painter_workflow_record", action="stop")
    assert [s["call"] for s in saved["steps"]] == ["painter_insert_layer"]


# ---------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------


def test_a_foreach_that_fails_halfway_is_rolled_back(painter):  # noqa: F811
    P = painter
    out = P.tool("painter_workflow_run", workflow={"steps": [
        {"tool": "painter_insert_layer", "args": {"name": "X", "texture_set": "${ts}"},
         "foreach": {"ts": ["Body", "Nope"]}}]})
    assert not out["ok"] and out["rolled_back"], out
    assert P.names() == []


def test_dry_run_knows_what_earlier_steps_will_make(painter):  # noqa: F811
    P = painter
    P.tool("painter_workflows", action="save", name="sub", workflow_json={
        "variables": {"target": {"description": "uid"}},
        "steps": [{"tool": "painter_set_layer", "args": {"uid": "${target}", "opacity": 0.5}}]})
    cases = [
        [{"tool": "painter_insert_layer", "args": {"name": "X", "texture_set": "Body"}},
         {"workflow": "sub", "vars": {"target": "${s1.uid}"}}],
        [{"tool": "painter_insert_layer", "args": {"name": "X", "texture_set": "Body"}},
         {"tool": "painter_set_layer", "args": {"uid": "${u}", "opacity": 0.5}, "foreach": {"u": "${s1.uids}"}}],
        [{"tool": "painter_insert_layer", "args": {"name": "Rust", "texture_set": "Body"}},
         {"tool": "painter_set_layer", "args": {"uid": "${layer:Body/Rust}", "opacity": 0.3}}],
    ]
    for steps in cases:
        dry = P.tool("painter_workflow_run", workflow={"steps": steps}, dry_run=True)
        assert dry["ok"] and not dry.get("problems"), (steps, dry)
    assert P.names() == []
    # without a step that could make it, a missing layer is still a problem
    dry = P.tool("painter_workflow_run", dry_run=True, workflow={"steps": [
        {"tool": "painter_set_layer", "args": {"uid": "${layer:Body/Rust}", "opacity": 0.3}}]})
    assert not dry["ok"] and "no layer at 'Body/Rust'" in dry["problems"][0]


def test_include_cycles_are_found_quickly(painter):  # noqa: F811
    P = painter
    P.tool("painter_workflows", action="save", name="fan3",
           workflow_json={"steps": [{"workflow": "fan3"}, {"workflow": "fan3"}, {"workflow": "fan3"}]})
    t = time.time()
    out = P.tool("painter_workflow_run", workflow="fan3", dry_run=True)
    assert time.time() - t < 5
    assert not out["ok"] and all("includes itself" in p for p in out["problems"])


def test_trial_skips_work_outside_the_undo_history():
    batch = {"tool": "painter_batch"}
    inside = json.dumps([{"op": "layers.insert_fill", "params": {}}])
    outside = json.dumps([{"op": "layers.insert_fill"}, {"op": "export.textures"}])
    assert W.outside_history(batch, {"calls_json": inside}) is None
    assert W.outside_history(batch, {"calls_json": outside}).startswith("a call in the batch")
    assert W.outside_history({"op": "bridge.batch"}, {"calls": json.loads(outside)})
    assert W.outside_history({"tool": "painter_export_engine"}, {"dry_run": True}) is None
    assert W.outside_history({"tool": "painter_export_engine"}, {})
    assert W.outside_history({"tool": "painter_stack_recipe"}, {"action": "save"})
    assert W.outside_history({"tool": "painter_stack_recipe"}, {"action": "apply"}) is None
    assert W.not_restored({"tool": "painter_set_camera"}) and W.not_restored({"op": "paint.set_brush"})


def test_background_jobs_and_event_waits():
    jobs, events = "painter_jobs", "painter_events"
    assert W.is_read_only(jobs, {}) and W.is_read_only(jobs, {"action": "status", "job_id": 3})
    assert not W.is_read_only(jobs, {"action": "start", "kind": "bake"})
    assert not W.is_read_only(jobs, {"action": "wait", "job_id": 3})
    assert W.is_read_only(events, {}) and W.is_read_only(events, {"action": "types"})
    assert not W.is_read_only(events, {"action": "wait", "types": "ProjectSaved"})
    assert W.outside_history({"tool": jobs}, {"action": "start", "kind": "bake"})
    assert W.outside_history({"tool": jobs}, {"action": "start", "params_json": '{"dry_run": true}'}) is None
    assert W.outside_history({"tool": jobs}, {"action": "wait", "job_id": 3}) is None
    assert W.outside_history({"tool": events}, {"action": "wait"})

    def rec(tool, args, result):
        return W.make_record("tool", tool, args, W.Outcome(json.dumps(result)))

    records = [
        rec(jobs, {"action": "start", "kind": "bake", "params_json": '{"texture_sets": "*"}'},
            {"id": 7, "kind": "bake", "state": "queued"}),
        rec(jobs, {"action": "wait", "job_id": 7}, {"id": 7, "kind": "bake", "state": "done"}),
        rec(events, {"action": "wait", "types": "ProjectSaved", "since": 41}, {"event": {"seq": 44}}),
        rec(jobs, {"action": "cancel", "job_id": 3}, {"id": 3, "kind": "op", "state": "cancelled"}),
    ]
    wf, notes = W.build(records, "bake and wait")
    args = [s["args"] for s in wf["steps"]]
    assert args[1] == {"action": "wait", "job_id": "${s1.id}"}
    assert "since" not in args[2] and "s3" in notes["event_waits"]
    assert args[3]["job_id"] == 3          # a job from before the recording stays as it was


# ---------------------------------------------------------------------------
# library and parameterize
# ---------------------------------------------------------------------------


def test_parameterize_leaves_dollar_signs_and_refs_alone():
    wf = W.normalize({"steps": [{"tool": "a", "args": {"name": "cost$Body", "n": "US$ Body", "p": "Body/Base"}}]})
    out, counts = W.parameterize(wf, {"ts": "Body"})
    args = out["steps"][0]["args"]
    assert args["p"] == "${ts}/Base"
    look = {"ts": "Wings"}.__getitem__
    assert args["name"] == "cost$Body"          # right after a "$": replacing would make "$${"
    assert W.resolve(args["name"], look) == "cost$Body"
    assert W.resolve(args["n"], look) == "US$ Wings"
    assert counts == {"ts": 2}


def test_listing_skips_hidden_files(painter):  # noqa: F811
    P = painter
    P.tool("painter_workflows", action="save", name="seen", workflow_json={"steps": [{"tool": "painter_status"}]})
    (W.workflow_dir() / ".scratch.json").write_text(json.dumps({"steps": []}))
    names = [w["name"] for w in P.tool("painter_workflows", action="list")["workflows"]]
    assert names == ["seen"]


# ---------------------------------------------------------------------------
# painter-cli
# ---------------------------------------------------------------------------


def _out(capsys):
    return json.loads(capsys.readouterr().out)


def test_cli_exit_code_follows_the_answer(painter, capsys):  # noqa: F811
    painter.tool("painter_workflows", action="save", name="grp", workflow_json=DOC)
    assert cli.main(["run", "grp", "--dry-run"]) == 1          # a variable has no value
    assert _out(capsys)["ok"] is False
    assert cli.main(["run", "grp", "label=Paint", "--dry-run"]) == 0
    assert _out(capsys)["ok"] is True


def test_cli_variables_keep_their_type(painter, capsys):  # noqa: F811
    painter.tool("painter_workflows", action="save", name="nm", workflow_json={
        "variables": {"label": "Rust", "opacity": 1.0},
        "steps": [{"tool": "painter_insert_layer", "args": {"name": "${label}", "texture_set": "Body"}},
                  {"tool": "painter_set_layer", "args": {"uid": "${s1.uid}", "opacity": "${opacity}"}}]})
    assert cli.main(["run", "nm", "label=2024", "opacity=0.25"]) == 0, capsys.readouterr()
    assert _out(capsys)["ok"]
    assert painter.names() == ["2024"]
    assert cli.main(["run", "nm", 'label:="quoted"', "opacity:=0.5"]) == 0
    capsys.readouterr()
    assert painter.names() == ["quoted", "2024"]


def test_cli_reads_files_with_a_byte_order_mark(painter, capsys, tmp_path):  # noqa: F811
    f = tmp_path / "wf.json"
    for enc, name in (("utf-8-sig", "bom"), ("utf-16", "u16")):
        f.write_text(json.dumps({"steps": [{"tool": "painter_status"}]}), encoding=enc)
        assert cli.main(["workflow", "save", name, str(f)]) == 0
        assert _out(capsys)["saved"] == name
    assert cli.main(["run", str(f), "--dry-run"]) == 0


def test_cli_bad_input_is_an_error_not_a_traceback(painter, capsys, tmp_path):  # noqa: F811
    assert cli.main(["workflow", "export", "nope", str(tmp_path / "x.json")]) == 1
    assert "error" in _out(capsys)
    assert cli.main(["workflow", "save-recent", "x", "--last", "abc"]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("argv", [["workflow", "record", "status"], ["workflow", "list"]])
def test_cli_workflow_commands_answer_json(painter, capsys, argv):  # noqa: F811
    assert cli.main(argv) == 0
    assert isinstance(_out(capsys), dict)
