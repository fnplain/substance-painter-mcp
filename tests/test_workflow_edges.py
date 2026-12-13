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


def test_display_tools_read_or_change():
    ro = W.is_read_only
    assert ro("painter_shader", {}) and ro("painter_shader", {"action": "parameters", "texture_set": "Body"})
    assert not ro("painter_shader", {"action": "parameters", "values_json": {"Emissive": 1}})
    assert not ro("painter_shader", {"action": "switch", "shader": "pbr-coated"})
    assert ro("painter_color_management", {}) and ro("painter_color_management", {"convert_json": "#ff0000"})
    assert not ro("painter_color_management", {"profile": "ACES"})
    assert ro("painter_viewport_settings", {"include_iray": True})
    assert not ro("painter_viewport_settings", {"settings_json": {"Shadows": True}})
    assert ro("painter_symmetry", {"layer_uid": 5}) and not ro("painter_symmetry", {"enabled": True})
    assert ro("painter_selection", {}) and not ro("painter_selection", {"uids_json": [5]})
    assert W.op_is_read_only("color.convert") and W.op_is_read_only("symmetry.get")
    out = W.outside_history
    assert out({"tool": "painter_shader"}, {"action": "switch"}) and out({"tool": "painter_viewport_settings"}, {})
    assert out({"tool": "painter_symmetry"}, {"enabled": True}) is None      # a trial runs it ...
    assert W.not_restored({"tool": "painter_symmetry"})                        # ... and lists it
    assert out({"op": "selection.set"}, {}) is None and W.not_restored({"op": "selection.set"})
    assert out({"op": "color.set"}, {})
    assert W.arg_ids({"uids_json": "[12, 13]"}) == [("i", 12), ("i", 13)]


def test_export_tools_read_or_change():
    ro, out = W.is_read_only, W.outside_history
    assert ro("painter_export_presets", {}) and ro("painter_export_presets", {"action": "show", "name": "x"})
    assert not ro("painter_export_presets", {"action": "save", "name": "x", "maps_json": []})
    assert out({"tool": "painter_export_presets"}, {"action": "save"})
    assert ro("painter_export", {"dry_run": True}) and out({"tool": "painter_export"}, {"dry_run": True}) is None
    assert not ro("painter_export", {}) and out({"tool": "painter_export"}, {}) == "writes texture files"
    assert out({"tool": "painter_export_mesh"}, {"path": "a.fbx"}) == "writes mesh files"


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


def test_files_named_by_path_go_through_the_safety_check(painter, monkeypatch, tmp_path, capsys):  # noqa: F811
    import types

    import substance_painter_mcp as pkg

    asked = []

    def check_local(path, access, base_dir=None):
        asked.append((access, path))
        if "secret" in path:
            raise ValueError(f"{path} is outside the allowed folders")
        return path

    fake = types.SimpleNamespace(check_local=check_local)
    monkeypatch.setattr(pkg, "safety", fake, raising=False)
    monkeypatch.setitem(__import__("sys").modules, "substance_painter_mcp.safety", fake)
    P = painter
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"steps": [{"tool": "painter_status"}]}))
    (tmp_path / "secret.json").write_text(ok.read_text())
    assert P.tool("painter_workflow_run", workflow=str(ok), dry_run=True)["ok"]
    refused = P.tool("painter_workflow_run", workflow=str(tmp_path / "secret.json"), dry_run=True)
    assert not refused["ok"] and "outside the allowed folders" in refused["error"]
    inc = P.tool("painter_workflow_run", dry_run=True,
                 workflow={"steps": [{"workflow": str(tmp_path / "secret.json")}]})
    assert not inc["ok"] and "outside the allowed folders" in inc["problems"][0]
    P.tool("painter_workflows", action="save", name="lib", workflow_json={"steps": [{"tool": "painter_status"}]})
    asked.clear()
    assert P.tool("painter_workflow_run", workflow="lib", dry_run=True)["ok"]
    assert asked == []                                  # the library's own files are not asked about
    assert cli.main(["workflow", "export", "lib", str(tmp_path / "secret-out.json")]) == 1
    assert "outside the allowed folders" in _out(capsys)["error"]
    assert not (tmp_path / "secret-out.json").exists()
    assert cli.main(["workflow", "save", "x", str(tmp_path / "secret.json")]) == 1
    capsys.readouterr()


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


# ---------------------------------------------------------------------------
# what a recording keeps: looks, dry runs and calls that failed without raising
# ---------------------------------------------------------------------------


def test_every_registered_tool_is_classified():
    """Each tool is a read, a check, an edit, a workflow tool or decided by its arguments, so a
    new tool cannot silently end up recorded (or left out) by the default."""
    from substance_painter_mcp import tools_workflow as T

    groups = {"read": W.READ_ONLY_TOOLS, "check": W.CHECK_TOOLS, "edit": W.EDIT_TOOLS,
              "workflow": W.WORKFLOW_TOOLS, "by arguments": W.ARG_TOOLS}
    names = set(T.tool_names())
    for tool in sorted(names):
        homes = [g for g, members in groups.items() if tool in members]
        assert len(homes) == 1, f"{tool}: classified as {homes or 'nothing'} (workflow.py)"
    listed = set().union(*groups.values())
    assert listed <= names, f"not registered: {sorted(listed - names)}"
    assert set(W.OUTSIDE_HISTORY) <= names
    assert not set(W.OUTSIDE_HISTORY) & W.READ_ONLY_TOOLS       # a read has no lasting effect
    for tool in W.READ_ONLY_TOOLS:
        assert W.is_read_only(tool, {}) and W.is_look(tool, {}) and not W.outside_history({"tool": tool})
    for tool in W.CHECK_TOOLS:
        assert W.is_look(tool, {}) and not W.is_read_only(tool, {}) and W.outside_history({"tool": tool})
    for tool in W.EDIT_TOOLS:
        assert not W.is_look(tool, {}), tool
        assert W.is_look(tool, {"dry_run": True}), tool


def test_looks_dry_runs_and_soft_failures_are_classified():
    look = W.is_look
    for tool in ("painter_capture_views", "painter_wait_idle", "painter_screenshot", "painter_inspect_layer",
                 "painter_surface_view", "painter_surface_lookup", "painter_surface_pick",
                 "painter_surface_readback", "painter_capabilities", "painter_probe_api"):
        assert look(tool, {}), tool
    assert look("painter_inspect_layer", {"uid": 3, "probe_mask": True})          # a check, not an edit
    assert not W.is_read_only("painter_inspect_layer", {"uid": 3, "probe_mask": True})
    assert look("painter_run_smoke_tests", {}) and look("painter_verify_undo", {})
    assert look("painter_surface_paint", {"document_json": {}, "apply": False})
    assert not look("painter_surface_paint", {"document_json": {}})
    assert look("painter_line_mask", {"sources_json": [], "dry_run": True})
    assert look("painter_jobs", {"action": "start", "kind": "export", "params_json": '{"dry_run": true}'})
    assert not look("painter_jobs", {"action": "start", "kind": "export", "params_json": "{}"})

    applied = W.Outcome([json.dumps({"layers": [], "apply_error": {"error": "no project"}}), object()])
    assert not applied.ok and "no project" in applied.error
    rec = W.make_record("tool", "painter_surface_paint", {"document_json": {}}, applied)
    assert not rec["ok"] and "applying failed" in rec["error"]
    soft = W.Outcome(json.dumps({"ok": False, "problems": ["texture set busy"]}))
    assert not W.make_record("tool", "painter_set_layer", {"uid": 1}, soft)["ok"]
    assert W.make_record("tool", "painter_validate", {}, soft)["ok"]        # a look found problems: done
    assert W.reported_failure("op", "layers.set", {}, soft.parsed) == "texture set busy"
    assert W.reported_failure("op", "project.validate", {}, soft.parsed) is None


def _record(rec, kind, name, args, answer=None, error=None):
    pre = rec.before(kind, name, args)
    rec.after(kind, name, args, None if error else json.dumps(answer), pre, error=error)


def test_a_recording_keeps_only_the_edits_and_the_views_they_draw_on(monkeypatch, tmp_path):
    monkeypatch.setenv("PAINTER_MCP_WORKFLOWS", str(tmp_path / "wf"))
    rec = W.Recorder()                    # no op_call: no layer paths, uids stay numbers
    rec.start("r")
    _record(rec, "tool", "painter_capture_views", {"views_json": ["front"]},
            {"views": [{"view_id": "v1", "parts": [{"uid": 5}]}]})
    _record(rec, "tool", "painter_capture_views", {"views_json": ["top"]}, {"views": [{"view_id": "v2"}]})
    _record(rec, "tool", "painter_inspect_layer", {"uid": 5, "probe_mask": True}, {"uid": 5, "mask": {}})
    _record(rec, "tool", "painter_wait_idle", {}, {"idle": True})
    _record(rec, "tool", "painter_surface_paint", {"document_json": {"layers": []}, "apply": False},
            {"layers": []})
    _record(rec, "tool", "painter_surface_paint", {"document_json": {"layers": []}},
            {"layers": [], "apply_error": {"error": "Painter is busy"}})
    _record(rec, "tool", "painter_draw", {"view_id": "v1", "shapes_json": []}, {"uid": 40})
    _record(rec, "tool", "painter_set_layer", {"uid": 40, "opacity": 0.5}, {"uid": 40})
    _record(rec, "tool", "painter_screenshot", {}, error="boom")
    wf, notes = W.build(rec.steps(), "r")
    assert [s["tool"] for s in wf["steps"]] == ["painter_capture_views", "painter_draw", "painter_set_layer"]
    assert wf["steps"][1]["args"]["view_id"] == "${s1.views.0.view_id}"
    assert wf["steps"][2]["args"]["uid"] == "${s2.uid}"
    assert notes["left_out_failed_calls"] == 1                        # the surface_paint whose apply failed
    assert "fixed_uids" not in notes        # uid 5 read by the view was not taken as made by it
    assert [r["tool"] for r in rec.steps()].count("painter_wait_idle") == 0   # never stored
    # the journal ("save what we just did") uses the same filter; status numbers edits only
    recent = rec.recent()
    assert [r.get("tool") for r in recent if not r.get("look")] == [
        "painter_surface_paint", "painter_draw", "painter_set_layer"]
    wf2, _ = W.build(W.last_calls(recent, 2), "two")
    assert [s["tool"] for s in wf2["steps"]] == ["painter_capture_views", "painter_draw", "painter_set_layer"]
    wf1, _ = W.build(W.last_calls(recent, 1), "one")
    assert [s["tool"] for s in wf1["steps"]] == ["painter_set_layer"]


def test_a_recording_with_reads_keeps_them(monkeypatch, tmp_path):
    monkeypatch.setenv("PAINTER_MCP_WORKFLOWS", str(tmp_path / "wf"))
    rec = W.Recorder()
    rec.start("r", include_reads=True)
    _record(rec, "tool", "painter_layer_tree", {}, {"layers": []})
    _record(rec, "tool", "painter_wait_idle", {}, {"idle": True})
    _record(rec, "tool", "painter_insert_layer", {"name": "A"}, {"uid": 3})
    wf, _ = W.build(rec.steps(), "r", include_reads=True)
    assert [s["tool"] for s in wf["steps"]] == ["painter_layer_tree", "painter_wait_idle", "painter_insert_layer"]
    assert [r["tool"] for r in rec.recent()] == ["painter_insert_layer"]


def test_a_replayed_paint_whose_apply_failed_stops_the_run(painter, monkeypatch):  # noqa: F811
    P = painter
    from substance_painter_mcp import tools_workflow as T

    tool = T.find_tool("painter_surface_paint")
    monkeypatch.setattr(tool, "fn", lambda **kw: [json.dumps({"layers": [], "apply_error": {"error": "busy"}})])
    out = P.tool("painter_workflow_run", workflow={"steps": [
        {"tool": "painter_surface_paint", "args": {"document_json": {"layers": []}, "preview_view": None}}]})
    assert not out["ok"] and "busy" in out["error"]
