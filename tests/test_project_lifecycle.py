"""Project lifecycle: a project made from a template is not mistaken for a saved file, saving it
needs a path, and closing (directly or to make room for create / open) never loses unsaved
changes silently.

Painter 12.2 reports a project created from a template as being at the template's .spt (title
bar "(Read only)") until it is saved; the fake below does the same."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import fake_export as FE
import fake_painter as F
import pytest


@pytest.fixture()
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("PAINTER_MCP_DATA", str(tmp_path / "data"))
    F.install()
    FE.install()
    pj = sys.modules["substance_painter.project"]
    S = {"open": False, "path": None, "name": None, "dirty": False, "busy": False, "calls": [],
         "template_path_is_none": False}

    def create(mesh_file_path, mesh_map_file_paths=None, template_file_path=None, settings=None):
        S["calls"].append(("create", mesh_file_path, template_file_path))
        S.update(open=True, dirty=True, template=template_file_path)
        if template_file_path and not S["template_path_is_none"]:
            S.update(path=template_file_path, name=Path(template_file_path).stem)
        else:
            S.update(path=None, name="Untitled")

    def open_(path):
        S["calls"].append(("open", path))
        S.update(open=True, dirty=False, path=path, name=Path(path).stem)

    def close():
        assert S["open"]
        S["calls"].append(("close", S["path"], S["dirty"]))
        S.update(open=False, path=None, name=None, dirty=False)

    def save(mode=None):
        if not S["path"] or S["path"].endswith(".spt"):     # what the bridge must never do
            raise AssertionError(f"project.save() into {S['path']!r}")
        S["calls"].append(("save", S["path"]))
        S["dirty"] = False

    def save_as(path, mode=None):
        S["calls"].append(("save_as", path))
        S.update(path=path, name=Path(path).stem, dirty=False)

    for name, fn in (("create", create), ("open", open_), ("close", close), ("save", save),
                     ("save_as", save_as)):
        monkeypatch.setattr(pj, name, fn, raising=False)
    monkeypatch.setattr(pj, "is_open", lambda: S["open"])
    monkeypatch.setattr(pj, "is_busy", lambda: S["busy"])
    monkeypatch.setattr(pj, "file_path", lambda: S["path"])
    monkeypatch.setattr(pj, "name", lambda: S["name"])
    monkeypatch.setattr(pj, "needs_saving", lambda: S["dirty"])
    monkeypatch.setattr(pj, "ProjectSaveMode", FE.enum.Enum("ProjectSaveMode", "Full Incremental"),
                        raising=False)
    from substance_painter_mcp_bridge import registry

    mesh = tmp_path / "Character.fbx"
    mesh.write_text("fbx")
    tpl_dir = tmp_path / "Program Files" / "templates"
    tpl_dir.mkdir(parents=True)
    template = tpl_dir / "Roblox (SurfaceAppearance).spt"
    template.write_text("spt")
    spp = tmp_path / "work" / "other.spp"
    spp.parent.mkdir()
    spp.write_text("spp")

    class Api:
        state = S
        OpError = registry.OpError
        tmp = tmp_path

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def made():
            return [c[0] for c in S["calls"]]

    Api.mesh, Api.template, Api.spp = str(mesh), str(template), str(spp)
    return Api


def refused(P, kind, op, **params):
    with pytest.raises(P.OpError) as info:
        P.call(op, **params)
    assert info.value.kind == kind, (info.value.kind, str(info.value))
    return str(info.value)


# ---------------------------------------------------------------------------------------------
# a project made from a template is not at the template's path
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("painter_reports_no_path", [False, True])
def test_template_project_reports_no_file_and_names_the_template(P, painter_reports_no_path):
    P.state["template_path_is_none"] = painter_reports_no_path
    created = P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template)
    info = P.call("project.info")
    for out in (created, info):
        assert out["file_path"] is None and out["never_saved"] is True
        assert Path(out["template"]) == Path(P.template)
        assert out["name"] is None          # not the template's name


def test_template_project_saved_as_reports_its_own_file(P):
    P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template)
    target = str(P.tmp / "out" / "char.spp")
    assert P.call("project.save", file_path=target)["file_path"] == target
    info = P.call("project.info")
    assert info["file_path"] == target and info["never_saved"] is False
    assert "template" not in info and info["name"] == "char"


def test_spt_path_counts_as_unsaved_without_the_bridge_having_made_it(P):
    # made in Painter's UI (or before a plugin reload): the .spt extension alone tells
    P.state.update(open=True, path=P.template, name="Roblox (SurfaceAppearance)", dirty=True)
    info = P.call("project.info")
    assert info["file_path"] is None and info["template"] == P.template
    from substance_painter_mcp_bridge import ops, server
    assert ops.saved_project_path() is None
    assert server._project_dir() is None     # "<project>" must not open Painter's templates


def test_project_without_template_is_unsaved_with_painters_name(P):
    out = P.call("project.create", mesh_file_path=P.mesh)
    assert out["file_path"] is None and out["never_saved"] is True
    assert "template" not in out and out["name"] == "Untitled"


def test_opened_project_reports_its_file(P):
    info = P.call("project.open", file_path=P.spp)
    assert info["file_path"] == P.spp and info["never_saved"] is False and "template" not in info
    from substance_painter_mcp_bridge import server
    assert server._project_dir() == str(Path(P.spp).parent)


# ---------------------------------------------------------------------------------------------
# saving
# ---------------------------------------------------------------------------------------------
def test_save_without_path_refuses_for_a_template_project(P):
    P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template)
    msg = refused(P, "no_save_path", "project.save")
    assert "file_path" in msg and "template" in msg
    assert "save" not in P.made()            # nothing written over the template


def test_save_without_path_refuses_for_a_project_never_saved(P):
    P.call("project.create", mesh_file_path=P.mesh)
    assert "file_path" in refused(P, "no_save_path", "project.save")


def test_save_without_path_saves_an_opened_project(P):
    P.call("project.open", file_path=P.spp)
    P.state["dirty"] = True
    assert P.call("project.save") == {"saved": True, "file_path": P.spp}
    assert P.state["calls"][-1] == ("save", P.spp)


def test_save_refuses_a_template_path(P):
    P.call("project.open", file_path=P.spp)
    assert "save_template" in refused(P, "bad_params", "project.save", file_path=str(P.tmp / "x.spt"))


# ---------------------------------------------------------------------------------------------
# closing never loses unsaved changes silently
# ---------------------------------------------------------------------------------------------
def test_close_refuses_unsaved_changes(P):
    P.call("project.open", file_path=P.spp)
    P.state["dirty"] = True
    msg = refused(P, "unsaved_changes", "project.close")
    assert "save" in msg and "discard" in msg
    assert P.state["open"] and "close" not in P.made()


def test_close_without_changes(P):
    P.call("project.open", file_path=P.spp)
    out = P.call("project.close")
    assert out == {"open": False, "file_path": P.spp, "saved": False, "discarded_changes": False}


def test_close_with_save_saves_first(P):
    P.call("project.open", file_path=P.spp)
    P.state["dirty"] = True
    out = P.call("project.close", save=True)
    assert out["saved"] is True and P.made()[-2:] == ["save", "close"]
    assert P.state["calls"][-1] == ("close", P.spp, False)


def test_close_with_discard(P):
    P.call("project.open", file_path=P.spp)
    P.state["dirty"] = True
    assert P.call("project.close", discard=True)["discarded_changes"] is True
    assert "save" not in P.made() and not P.state["open"]


def test_close_with_save_refuses_a_project_never_saved(P):
    P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template)
    msg = refused(P, "no_save_path", "project.close", save=True)
    assert "painter_save_project" in msg and "discard" in msg
    assert P.state["open"]


def test_close_refuses_save_and_discard_together(P):
    P.call("project.open", file_path=P.spp)
    refused(P, "bad_params", "project.close", save=True, discard=True)


@pytest.mark.parametrize("what", ["painter", "bake", "reload"])
def test_close_refuses_while_painter_is_busy(P, what):
    P.call("project.open", file_path=P.spp)
    from substance_painter_mcp_bridge import ops, projectops
    if what == "painter":
        P.state["busy"] = True
    elif what == "bake":
        ops._bake_state["running"] = True
    else:
        projectops._reload["running"] = True
    try:
        assert "painter_wait_idle" in refused(P, "busy", "project.close", discard=True)
        refused(P, "busy", "project.open", file_path=P.spp, close_current="discard")
    finally:
        ops._bake_state["running"] = projectops._reload["running"] = False
    assert P.state["open"] and "close" not in P.made()


def test_close_clears_the_template(P):
    P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template)
    P.call("project.close", discard=True)
    P.call("project.create", mesh_file_path=P.mesh)
    assert "template" not in P.call("project.info")


# ---------------------------------------------------------------------------------------------
# open / create with a project already open: close_current
# ---------------------------------------------------------------------------------------------
def _dirty_open(P):
    P.call("project.open", file_path=P.spp)
    P.state["dirty"] = True
    P.state["calls"].clear()


def test_open_refuses_by_default_and_says_how_to_proceed(P):
    _dirty_open(P)
    msg = refused(P, "project_already_open", "project.open", file_path=P.spp)
    assert 'close_current="save"' in msg and 'close_current="discard"' in msg
    assert P.spp in msg and "unsaved changes" in msg
    assert refused(P, "project_already_open", "project.open", file_path=P.spp, close_current="refuse")
    assert P.made() == []


def test_open_with_save_saves_and_closes_first(P):
    _dirty_open(P)
    other = P.tmp / "b.spp"
    other.write_text("spp")
    out = P.call("project.open", file_path=str(other), close_current="save")
    assert P.made() == ["save", "close", "open"]
    assert out["file_path"] == str(other)
    assert out["closed_previous"] == {"file_path": P.spp, "saved": True, "discarded_changes": False}


def test_open_with_discard_closes_without_saving(P):
    _dirty_open(P)
    out = P.call("project.open", file_path=P.spp, close_current="discard")
    assert P.made() == ["close", "open"] and out["closed_previous"]["discarded_changes"] is True


def test_open_with_save_refuses_an_unsaved_template_project(P):
    P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template)
    msg = refused(P, "no_save_path", "project.open", file_path=P.spp, close_current="save")
    assert "discard" in msg
    assert P.made() == ["create"] and P.state["open"]   # work kept, nothing opened


def test_open_checks_the_file_before_closing(P):
    _dirty_open(P)
    refused(P, "bad_params", "project.open", file_path=str(P.tmp / "missing.spp"), close_current="discard")
    refused(P, "bad_params", "project.open", file_path=P.spp, close_current="maybe")
    assert P.made() == [] and P.state["open"]


def test_create_refuses_by_default(P):
    _dirty_open(P)
    msg = refused(P, "project_already_open", "project.create", mesh_file_path=P.mesh)
    assert "close_current" in msg and P.made() == []


@pytest.mark.parametrize("mode, made", [("save", ["save", "close", "create"]),
                                        ("discard", ["close", "create"])])
def test_create_with_close_current(P, mode, made):
    _dirty_open(P)
    out = P.call("project.create", mesh_file_path=P.mesh, template_file_path=P.template, close_current=mode)
    assert P.made() == made
    assert out["closed_previous"]["file_path"] == P.spp and out["file_path"] is None


def test_create_checks_its_settings_before_closing(P):
    _dirty_open(P)
    refused(P, "bad_params", "project.create", mesh_file_path=P.mesh, normal_map_format="metal",
            close_current="discard")
    refused(P, "bad_params", "project.create", mesh_file_path=str(P.tmp / "nope.fbx"), close_current="discard")
    assert P.made() == [] and P.state["open"]


def test_open_and_create_need_no_close_current_with_nothing_open(P):
    out = P.call("project.open", file_path=P.spp, close_current="save")
    assert out["file_path"] == P.spp and "closed_previous" not in out
    P.call("project.close")
    assert "closed_previous" not in P.call("project.create", mesh_file_path=P.mesh, close_current="discard")
    assert P.made() == ["open", "close", "create"]


# ---------------------------------------------------------------------------------------------
# the MCP tools
# ---------------------------------------------------------------------------------------------
@pytest.fixture()
def tools(P, monkeypatch):
    from substance_painter_mcp import bridge, server, tools_pro

    def call(op, params=None, timeout=None):
        try:
            return P.call(op, **(params or {}))
        except P.OpError as exc:
            raise bridge.BridgeError(str(exc), kind=exc.kind) from exc

    monkeypatch.setattr(server._bridge, "call", call)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    return server, tools_pro


def test_tools_pass_close_current_and_report_the_closed_project(P, tools):
    server, tools_pro = tools
    _dirty_open(P)
    out = json.loads(server.painter_open_project(P.spp))
    assert out["kind"] == "project_already_open" and P.made() == []
    out = json.loads(server.painter_open_project(P.spp, close_current="save"))
    assert out["closed_previous"]["saved"] is True and out["file_path"] == P.spp
    out = json.loads(server.painter_create_project(P.mesh, template_file_path=P.template,
                                                   close_current="discard"))
    assert out["closed_previous"]["file_path"] == P.spp
    assert out["file_path"] is None and out["never_saved"] and out["template"] == P.template
    info = json.loads(server.painter_project_info())
    assert info["file_path"] is None and info["template"] == P.template
    assert json.loads(server.painter_save_project())["kind"] == "no_save_path"


def test_tools_leave_close_current_out_when_refusing(P, tools, monkeypatch):
    server, _ = tools
    sent = []
    real = server._bridge.call
    monkeypatch.setattr(server._bridge, "call", lambda op, params=None, timeout=None:
                        sent.append((op, params)) or real(op, params, timeout))
    server.painter_open_project(P.spp)
    assert sent[0] == ("project.open", {"file_path": P.spp})   # an older plugin knows these


def test_project_file_close_action(P, tools):
    _, tools_pro = tools
    _dirty_open(P)
    assert json.loads(tools_pro.painter_project_file("close"))["kind"] == "unsaved_changes"
    assert "close_current" in json.loads(tools_pro.painter_project_file("close", close_current="later"))["error"]
    out = json.loads(tools_pro.painter_project_file("close", close_current="save"))
    assert out["saved"] is True and not P.state["open"] and P.made() == ["save", "close"]


def test_project_file_close_refuses_a_plugin_without_the_close_guard(P, tools, monkeypatch):
    """An older plugin's project.close ignores save / discard and closes at once: never send
    it a close that could lose work."""
    server, tools_pro = tools
    _dirty_open(P)
    real = server._bridge.call
    sent = []

    def older(op, params=None, timeout=None):
        sent.append(op)
        got = real(op, params, timeout)
        if op == "project.info":                 # as before the close guard
            got = {k: v for k, v in got.items() if k not in ("never_saved", "template")}
        return got

    monkeypatch.setattr(server._bridge, "call", older)
    for mode in ("refuse", "save", "discard"):
        out = json.loads(tools_pro.painter_project_file("close", close_current=mode))
        assert out["kind"] == "plugin_outdated" and "Nothing was closed" in out["error"]
    assert "project.close" not in sent and P.state["open"] and "close" not in P.made()
    # the current plugin: the guard answers
    monkeypatch.setattr(server._bridge, "call", real)
    assert json.loads(tools_pro.painter_project_file("close"))["kind"] == "unsaved_changes"


def test_workflow_trial_skips_closing():
    from substance_painter_mcp import workflow as W
    assert W.outside_history({"tool": "painter_project_file", "args": {"action": "close"}})
    assert W.outside_history({"op": "project.close"})


def _job(params):
    from substance_painter_mcp_bridge import registry

    return registry.dispatch("jobs.start", params)


def test_close_refuses_while_a_job_is_queued_or_running(P, monkeypatch):
    """A queued job (a layer edit, an export) would run on whatever project is open next."""
    from substance_painter_mcp_bridge import eventops

    queue: list = []
    monkeypatch.setattr(eventops, "_schedule", queue.append)
    P.call("project.open", file_path=P.spp)
    job = _job({"kind": "op", "op": "app.info"})
    msg = refused(P, "busy", "project.close", discard=True)
    assert f"job {job['id']} (app.info, queued)" in msg and "painter_jobs" in msg
    refused(P, "busy", "project.open", file_path=P.spp, close_current="discard")
    assert P.state["open"] and "close" not in P.made()
    eventops._state()["jobs"][job["id"]]["state"] = "running"
    assert "app.info, running" in refused(P, "busy", "project.close", discard=True)
    eventops._state()["jobs"][job["id"]]["state"] = "queued"
    queue.pop()()                                  # the job runs: nothing holds the close back
    assert P.call("jobs.status", id=job["id"])["state"] == "done"
    assert P.call("project.close", discard=True)["open"] is False


def test_a_job_may_close_the_project_itself(P, monkeypatch):
    from substance_painter_mcp_bridge import eventops

    queue: list = []
    monkeypatch.setattr(eventops, "_schedule", queue.append)
    P.call("project.open", file_path=P.spp)
    job = _job({"kind": "op", "op": "project.close", "params": {"discard": True}})
    queue.pop()()
    assert P.call("jobs.status", id=job["id"])["state"] == "done" and not P.state["open"]
