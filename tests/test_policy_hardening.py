"""Regression tests for the safety review of the policy layer: each test names the finding it
covers. The rules live in painter_plugin/.../policy.py (and its copy in src/), the checks at
Painter's own file functions in painter_plugin/.../sinks.py."""
# ruff: noqa: F811  (the fixtures imported from test_policy are used as test arguments)
from __future__ import annotations

import importlib
import os
import sys
import types

import pytest
from test_policy import BRIDGE, P, Policy, PolicyError, box, bridge, refused  # noqa: F401

# ---------------------------------------------------------------------------
# finding 1: bridge.reload mid-request reset the connection to the base policy
# ---------------------------------------------------------------------------


@pytest.fixture()
def qt_timers(monkeypatch):
    """Qt's single-shot timers, run by hand. ``fire()`` runs the timers due now, as one pass
    of Qt's event loop does: a timer started while they run waits for the next pass."""
    pending: list = []
    timer = sys.modules["PySide6"].QtCore.QTimer
    monkeypatch.setattr(timer, "singleShot", lambda ms, fn: pending.append(fn))

    def fire():
        due, pending[:] = list(pending), []
        for fn in due:
            fn()

    return pending, fire


@pytest.fixture()
def plugin_manager(monkeypatch):
    """Painter's substance_painter_plugins.reload_plugin: close, reload the package, start."""
    reloads: list = []
    spp = types.ModuleType("substance_painter_plugins")

    def reload_plugin(module):
        from substance_painter_mcp_bridge import policy

        reloads.append(policy.current_session())
        module.close_plugin()
        module = importlib.reload(module)
        module.reload_plugin()
        module.start_plugin()

    spp.reload_plugin = reload_plugin
    monkeypatch.setitem(sys.modules, "substance_painter_plugins", spp)
    return reloads


def test_reload_cannot_run_inside_a_batch(bridge, monkeypatch):
    monkeypatch.setattr(bridge.ops, "_undo_stack", lambda: None)
    out = bridge.call("bridge.batch", calls=[{"op": "bridge.reload", "params": {}}])
    assert out["failed_at"] == 0 and "inside a batch" in out["error"]


def test_reload_waits_until_no_request_runs_and_keeps_the_connection_policy(
        bridge, box, qt_timers, plugin_manager, monkeypatch):
    """The review's PoC: bridge.reload, then an op that pumps Qt's event loop (the reload
    timer fired there), then python.exec ran as full Python under the reset policy."""
    pending, fire = qt_timers
    BP, work = bridge.policy, str(box / "work")
    monkeypatch.setitem(bridge.registry._OPS, "test.pump", lambda p: (fire(), {"pumped": 1})[1])
    session = BP.Session(BP.base())  # Painter's default base: full
    with BP.active(session):
        bridge.call("bridge.restrict", exec="off", write_roots=[work])
        assert bridge.call("bridge.reload") == {"scheduled": True}
        bridge.call("test.pump")              # the reload timer fires inside this request...
        assert plugin_manager == []           # ...and does not reload under it
        assert len(pending) == 1              # it tries again later
        with pytest.raises(bridge.registry.OpError) as info:
            bridge.call("python.exec", code="result = 1")
        assert info.value.kind == "exec_disabled"
        assert BP.effective().write_roots == (work,)
    fire()                                     # no request running: now it reloads
    assert plugin_manager == [None] and pending == []


def test_a_reload_that_waits_too_long_gives_up(bridge, qt_timers, plugin_manager, monkeypatch):
    pending, fire = qt_timers
    monkeypatch.setattr(bridge.ops, "RELOAD_WAIT_SECONDS", -1.0)
    warned = []
    monkeypatch.setattr(bridge.ops, "_log_warning", warned.append)
    BP = bridge.policy
    with BP.active(BP.Session(BP.base())):
        bridge.call("bridge.reload")
        fire()
    assert plugin_manager == [] and pending == [] and "gave up" in warned[0]


def test_sessions_and_the_guard_survive_a_module_reload(bridge):
    BP, reg = bridge.policy, bridge.registry
    guard, known = reg._GUARD, dict(reg._KNOWN)
    session = BP.Session(BP.Policy("off", (), ()))
    with BP.active(session):
        importlib.reload(BP)
        assert BP.current_session() is session and BP.effective().exec_mode == "off"
        importlib.reload(reg)
        assert reg._GUARD is guard and reg._KNOWN == known
    assert BP.current_session() is None


def test_the_server_tools_refuse_bridge_reload():
    from substance_painter_mcp import server

    assert "not available" in server.painter_call("bridge.reload")
    out = server.painter_batch([{"op": "layers.tree"}, {"op": "bridge.reload"}])
    assert "not available" in out


# ---------------------------------------------------------------------------
# finding 2: relative paths in resource specs were imported unchecked
# ---------------------------------------------------------------------------


def test_relative_resource_specs_are_checked(bridge, box, monkeypatch):
    work, out = box / "work", box / "elsewhere"
    (out / "secret.png").write_bytes(b"x")
    monkeypatch.chdir(work)
    rel = os.path.join("..", "elsewhere", "secret.png")
    pol = Policy("restricted", (str(work),), (str(work),))
    refused(P.guard, "display.set", {"environment": rel}, pol)
    for spec in ({"resource": rel}, {"name": rel}, rel):
        refused(P.guard, "fill.set", {"uid": 1, "channels": {"BaseColor": spec}}, pol)
    # a relative path without "./" is a path when it names a file that exists
    os.symlink(out / "secret.png", work / "innocent.png") if hasattr(os, "symlink") else None
    if (work / "innocent.png").exists():
        refused(P.guard, "display.set", {"environment": "innocent.png"}, pol)
    P.guard("display.set", {"environment": "Studio White Soft"}, pol)  # a shelf name


def test_relative_resource_specs_are_refused_where_painter_imports_them(bridge, box,
                                                                         monkeypatch):
    """Even with the op guard out of the way, the import itself is checked (sinks.py)."""
    import fake_painter as F

    work, out = box / "work", box / "elsewhere"
    (out / "secret.png").write_bytes(b"x")
    monkeypatch.chdir(work)
    bridge.server.configure_policy({"SP_MCP_BRIDGE_READ_ROOTS": str(work)})
    bridge.registry.set_guard(None)
    rel = os.path.join("..", "elsewhere", "secret.png")
    uid = bridge.call("layers.insert_fill", name="x")["uid"]
    before = len(F.STATE["project_resources"])
    BP = bridge.policy
    with BP.active(BP.Session(BP.base())):
        fill = {"uid": uid, "channels": {"BaseColor": {"resource": rel}}}
        for op, params in (("display.set", {"environment": rel}), ("fill.set", fill)):
            with pytest.raises(bridge.registry.OpError) as info:
                bridge.call(op, **params)
            assert info.value.kind == "path_denied" and "import_project_resource" in str(info.value)
    assert len(F.STATE["project_resources"]) == before


# ---------------------------------------------------------------------------
# finding 3: the fallback stopped at depth 12
# ---------------------------------------------------------------------------


def test_deeply_nested_paths_are_still_checked(box):
    secret = str(box / "home" / ".ssh" / "id_rsa")
    layer = {"kind": "fill", "name": "x", "channels": {"BaseColor": {"file": secret}}}
    for i in range(40):
        layer = {"kind": "group", "name": f"g{i}", "layers": [layer]}
    assert "credentials" in refused(P.guard, "stack.apply", {"recipe": [layer]}, Policy())


def test_too_large_or_too_deep_parameters_are_refused(box, monkeypatch):
    monkeypatch.setattr(P, "GUARD_NODE_BUDGET", 50)
    assert "too large" in refused(P.guard, "stack.apply", {"recipe": ["x"] * 100}, Policy())
    deep: list = []
    for _ in range(5000):
        deep = [deep]
    assert "too deeply" in refused(P.guard, "project.create",
                                   {"mesh_map_file_paths": deep}, Policy())


# ---------------------------------------------------------------------------
# finding 4: ";" lists were split only when every part looked like a path
# ---------------------------------------------------------------------------


def test_every_part_of_a_semicolon_list_is_checked(box):
    work = box / "work"
    secret = str(box / "home" / ".ssh" / "id_rsa")
    pol = Policy("restricted", (str(work),), (str(work),))
    for value in (f"x.fbx;{secret}", f"x.fbx; {secret}", f"{work / 'a.fbx'};{secret}"):
        refused(P.guard, "baking.set_parameters", {"common": {"HipolyMesh": value}}, pol)
        refused(P.guard, "baking.set_parameters", {"baker": {"Normal": {"Cage": value}}}, pol)
    P.guard("baking.set_parameters",
            {"common": {"HipolyMesh": f"{work / 'a.fbx'};{work / 'b.fbx'}"}}, pol)


# ---------------------------------------------------------------------------
# finding 5: bridge.restrict accepted a symlink inside an allowed folder
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_restrict_compares_folders_after_following_links(bridge, box):
    work, out = box / "work", box / "elsewhere"
    link = work / "shared"
    os.symlink(out, link)
    bridge.server.configure_policy({"SP_MCP_BRIDGE_WRITE_ROOTS": str(work)})
    BP = bridge.policy
    with BP.active(BP.Session(BP.base())):
        got = bridge.call("bridge.restrict", write_roots=[str(link)])
        assert got["effective"]["write_roots"] == [] and any(str(link) in i for i in got["ignored"])
        with pytest.raises(bridge.registry.OpError):
            bridge.call("ui.screenshot", file_path=str(out / "victim.png"))
    assert Policy("full", None, (str(work),)).tighten(
        Policy("full", None, (str(link),))).write_roots == ()


# ---------------------------------------------------------------------------
# finding 6: names were compared case-sensitively on macOS and Windows
# ---------------------------------------------------------------------------


def test_case_insensitive_file_systems_compare_without_case(box, monkeypatch):
    monkeypatch.setattr(P, "_CASE_FOLD", True)
    home = str(box / "home")
    swap = home[: -len("home")] + "HOME"
    for path in (os.path.join(home, ".SSH", "id_rsa"), os.path.join(swap, ".ssh", "ID_RSA")):
        assert "credentials" in refused(P.check_path, path, "read")
    agents = os.path.join(home, "library", "launchagents", "x.txt")
    for path in (os.path.join(swap, ".ZSHRC"), agents):
        refused(P.check_path, path, "write")
    if os.name != "nt":
        assert "system folder" in refused(P.check_path, "/LIBRARY/Foo/x.png", "write")
    work = box / "work"
    pol = Policy("full", (str(work),), None)
    assert P.check_path(str(work).upper() + "/x.png", "read", pol)  # same folder there


def test_well_known_names_match_whatever_the_case(box):
    painter = box / "Documents" / "ADOBE SUBSTANCE 3D PAINTER" / "Python" / "Startup"
    assert "Painter runs" in refused(P.check_path, str(painter / "x.json"), "write")
    refused(P.check_path, str(box / "work" / "EVIL.PY"), "write")


# ---------------------------------------------------------------------------
# finding 7: an old plugin's batch let "$<i>.<field>" fill in an unchecked path
# ---------------------------------------------------------------------------


def test_an_older_plugin_refuses_batch_references(monkeypatch, tmp_path):
    from test_bridge import FakeBridgeServer, ok

    from substance_painter_mcp import policy as SP
    from substance_painter_mcp import safety
    from substance_painter_mcp.bridge import BridgeError, PainterBridge

    def legacy(r):
        if r["op"] == "bridge.restrict":
            return {"id": r["id"], "ok": False, "error": {"kind": "unknown_op", "message": "?"}}
        return ok(r, {"op": r["op"]})

    monkeypatch.setattr(safety, "POLICY", SP.Policy("full", None, (str(tmp_path),)))
    with FakeBridgeServer(legacy) as fake:
        bridge = PainterBridge(port=fake.port, timeout=5, restrictions=safety.restrict_params(),
                               precheck=safety.precheck)
        with pytest.raises(BridgeError) as e:
            bridge.call("bridge.batch", {"calls": [
                {"op": "test.echo", "params": {"name": "~/.bashrc"}},
                {"op": "ui.screenshot", "params": {"file_path": "$0.name"}}]})
        assert e.value.kind == "unsupported" and "too old" in str(e.value)
        bridge.close()
    assert "bridge.batch" not in [r["op"] for r in fake.requests]


# ---------------------------------------------------------------------------
# finding 10: names that Painter turns into file names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op,key", [("resource.import_shelf", "name"),
                                    ("resource.import_shelf", "group"),
                                    ("resource.save_smart", "name")])
@pytest.mark.parametrize("bad", ["../evil", "a/b", "a\\b", "..", "C:evil", "a\x00b"])
def test_names_that_become_file_names_are_refused(box, op, key, bad):
    assert "file name" in refused(P.guard, op, {key: bad}, Policy())


def test_plain_names_pass(box):
    P.guard("resource.import_shelf", {"name": "Rusty metal 02", "group": "Claude"}, Policy())
    P.guard("resource.save_smart", {"name": "Hull. paint v2"}, Policy())


# ---------------------------------------------------------------------------
# finding 11: Windows data streams and trailing dots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["x.bat::$DATA", "x.png:evil.py", "x.py.", "x.py ", "x.PY. . ",
                                  "x.bat:"])
def test_streams_and_trailing_dots_cannot_hide_a_script(box, name):
    refused(P.check_path, str(box / "work" / name), "write")


@pytest.mark.parametrize("path", ["\\\\.\\PhysicalDrive0", "//./pipe/x", "\\\\?\\GLOBALROOT\\x",
                                  "a\x00b.png", "file:///a%00b.png"])
def test_device_paths_and_nul_are_refused(box, path):
    refused(P.check_path, path, "read")


def test_long_path_prefixes_are_seen_through(box):
    refused(P.check_path, "\\\\?\\C:\\x\\evil.bat", "write")
    refused(P.check_path, "\\\\?\\UNC\\server\\share\\x.png", "read")


# ---------------------------------------------------------------------------
# finding 12: "~" was expanded when checked but not when used
# ---------------------------------------------------------------------------


def test_tilde_is_checked_as_painter_uses_it(box, monkeypatch):
    work, home = box / "work", box / "home"
    monkeypatch.chdir(work)
    got = P.check_path("~/.ssh/id_rsa", "read")  # Painter opens <working folder>/~/.ssh/id_rsa
    assert got == os.path.realpath(work / "~" / ".ssh" / "id_rsa")
    refused(P.check_path, "~/x.png", "read", Policy("full", (str(home),), None))
    assert P.looks_like_path("~/x.png") and P.looks_like_path("~")


def test_the_server_checks_local_files_without_expanding_tilde(box, monkeypatch):
    from substance_painter_mcp import policy as SP
    from substance_painter_mcp import safety

    monkeypatch.chdir(box / "work")
    monkeypatch.setattr(safety, "POLICY", SP.Policy("restricted", (str(box / "home"),), None))
    with pytest.raises(ValueError):
        safety.check_local("~/x.png", "read")
    assert safety.check_local(str(box / "home" / "x.png"), "read")


# ---------------------------------------------------------------------------
# finding 13: network paths (they send the Windows sign-in to that computer)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["\\\\server\\share\\x.png", "//server/share/x.png",
                                  "file://server/share/x.png", "\\\\server\\share"])
def test_network_paths_are_refused_unless_allowed(box, path):
    assert "another computer" in refused(P.check_path, path, "read")
    allowed = Policy("full", ("\\\\SERVER\\share",), None)
    if path.lower().replace("/", "\\").startswith("\\\\server\\share") or "server/share" in path:
        assert P.check_path(path, "read", allowed)


@pytest.mark.parametrize("path", ["\\\\localhost\\C$\\x.png", "\\\\127.0.0.2\\share\\x.png",
                                  "\\\\server\\ADMIN$\\x.png", "\\\\server\\c$\\x.png",
                                  "//?/UNC/localhost/c$/x.png"])
def test_administrative_shares_are_always_refused(box, path):
    allowed = Policy("full", ("\\\\localhost\\C$", "\\\\server\\ADMIN$", "\\\\server\\c$",
                              "\\\\127.0.0.2\\share"), None)
    assert "administrative" in refused(P.check_path, path, "read", allowed)


def test_network_paths_in_any_parameter_are_caught(box):
    for spec in ("\\\\evil\\share\\x.png", "//evil/share/x.png"):
        refused(P.guard, "fill.set", {"channels": {"BaseColor": {"resource": spec}}}, Policy())
    refused(P.check_path, "\\\\server\\share\\x.bat", "write",
            Policy("full", None, ("\\\\server\\share",)))
    tight = Policy("full", None, ("\\\\srv\\share",)).tighten(
        Policy("full", None, ("\\\\SRV\\share\\sub", "/local")))
    assert tight.write_roots == ("\\\\SRV\\share\\sub",)


def test_looks_like_path_knows_network_and_relative_forms(box, monkeypatch):
    monkeypatch.chdir(box / "work")
    (box / "work" / "here.png").write_bytes(b"x")
    for yes in ("\\\\server\\share\\x", "//server/x", "./x", "../x", "..", "here.png"):
        assert P.looks_like_path(yes), yes
    for no in ("there.png", "Studio White Soft", "/Body/Rust", "resource://a/b"):
        assert not P.looks_like_path(no), no


# ---------------------------------------------------------------------------
# sinks: Painter's file functions check what they are given, during a request only
# ---------------------------------------------------------------------------


def _sink_calls(work, out):
    """One call per sink with a file outside the allowed folders: (label, call)."""
    sp = {n: sys.modules[f"substance_painter.{n}"]
          for n in ("resource", "project", "export", "layerstack", "baking", "properties")}
    rs, pj, ex, ls, bk = (sp[n] for n in ("resource", "project", "export", "layerstack", "baking"))
    bad_in, bad_out = str(out / "secret.png"), str(out / "x.spp")
    usage = rs.Usage.TEXTURE
    prop = sp["properties"].Property("HipolyMesh", "", "High poly", "Text")
    listed = sp["properties"].Property("Extra", "", "Extra meshes", "FileList")
    return [
        ("resource.import_project_resource", lambda: rs.import_project_resource(bad_in, usage)),
        ("resource.import_session_resource", lambda: rs.import_session_resource(bad_in, usage)),
        ("resource.Shelf.import_resource",
         lambda: rs.Shelf("user").import_resource(bad_in, usage, "n", "g")),
        ("resource.Shelf.import_resource",
         lambda: rs.Shelf("user").import_resource(str(work / "ok.png"), usage, "../n")),
        ("resource.Resource.set_custom_preview",
         lambda: rs.Resource(rs.ResourceID("user", "x"), usage).set_custom_preview(bad_in)),
        ("project.open", lambda: pj.open(bad_in)),
        ("project.create", lambda: pj.create(str(work / "m.fbx"), [bad_in])),
        ("project.create", lambda: pj.create(str(work / "m.fbx"), template_file_path=bad_in)),
        ("project.save_as", lambda: pj.save_as(bad_out)),
        ("project.save_as_copy", lambda: pj.save_as_copy(bad_out)),
        ("project.save_as_template", lambda: pj.save_as_template(str(out / "t.spt"), "s")),
        ("project.reload_mesh", lambda: pj.reload_mesh(bad_in, {}, lambda s: None)),
        ("export.export_mesh", lambda: ex.export_mesh(str(out / "m.obj"), None)),
        ("export.export_project_textures",
         lambda: ex.export_project_textures({"exportPath": str(out)})),
        ("export.export_project_textures", lambda: ex.export_project_textures(
            {"exportPath": str(work), "exportPresets": [{"maps": [{"fileName": "../$mesh"}]}]})),
        ("layerstack.export_as_smart_material",
         lambda: ls.export_as_smart_material(None, "n", str(out / "x.spsm"))),
        ("layerstack.export_as_smart_mask",
         lambda: ls.export_as_smart_mask(None, "../n", str(work / "x.spmsk"))),
        ("layerstack.create_smart_material", lambda: ls.create_smart_material(None, "../n")),
        ("layerstack.create_smart_mask", lambda: ls.create_smart_mask(None, "a/b")),
        ("baking.BakingParameters.set",
         lambda: bk.BakingParameters.set({prop: (out / "hi.fbx").as_uri()})),
        ("baking.BakingParameters.set",
         lambda: bk.BakingParameters.set({listed: f"{work / 'a.fbx'};{out / 'b.fbx'}"})),
        ("baking.BakingParameters.set",
         lambda: bk.BakingParameters.set({prop: "https://example.invalid/hi.fbx"})),
    ]


def test_every_sink_is_installed(bridge):
    from substance_painter_mcp_bridge import sinks

    assert set(sinks.installed()) == {f"{m}.{a}" for m, a, *_ in sinks.SINKS}
    assert sinks.skipped() == []
    assert set(bridge.call("bridge.policy")["sinks"]["installed"]) == set(sinks.installed())


def test_sinks_refuse_during_a_request_and_stay_out_of_the_way_otherwise(bridge, box):
    work, out = box / "work", box / "elsewhere"
    bridge.server.configure_policy({"SP_MCP_BRIDGE_READ_ROOTS": str(work),
                                    "SP_MCP_BRIDGE_WRITE_ROOTS": str(work)})
    BP, calls = bridge.policy, _sink_calls(work, out)
    seen = set()
    with BP.active(BP.Session(BP.base())):
        for label, fn in calls:
            with pytest.raises(bridge.registry.OpError) as info:
                fn()
            assert info.value.kind == "path_denied" and label in str(info.value), label
            seen.add(label)
    assert seen == {f"{m}.{a}" for m, a, *_ in __import__(
        "substance_painter_mcp_bridge.sinks", fromlist=["SINKS"]).SINKS}
    for _label, fn in calls:  # Painter's own UI and other plugins: not checked
        fn()


def test_sinks_let_allowed_files_through(bridge, box):
    import fake_painter as F

    work = box / "work"
    bridge.server.configure_policy({"SP_MCP_BRIDGE_READ_ROOTS": str(work),
                                    "SP_MCP_BRIDGE_WRITE_ROOTS": str(work)})
    pj = sys.modules["substance_painter.project"]
    ex = sys.modules["substance_painter.export"]
    BP = bridge.policy
    F.STATE["file_calls"] = []
    with BP.active(BP.Session(BP.base())):
        pj.open(str(work / "a.spp"))
        ex.export_project_textures({"exportPath": str(work / "tex"), "exportPresets": [
            {"maps": [{"fileName": "$mesh_$textureSet_BaseColor"}]}]})
    assert [c[0] for c in F.STATE["file_calls"]] == ["project.open",
                                                     "export.export_project_textures"]


def test_sinks_install_once_and_uninstall_cleanly(bridge):
    from substance_painter_mcp_bridge import sinks

    pj = sys.modules["substance_painter.project"]
    bk = sys.modules["substance_painter.baking"]
    wrapped = pj.open
    assert sinks.install() and pj.open is not wrapped  # a fresh wrapper of the same original
    assert pj.open._sp_mcp_original is wrapped._sp_mcp_original
    assert not hasattr(pj.open._sp_mcp_original, "_sp_mcp_original")
    sinks.uninstall()
    assert not hasattr(pj.open, "_sp_mcp_original")
    assert not hasattr(bk.BakingParameters.__dict__["set"].__func__, "_sp_mcp_original")
    assert sinks.installed() == []
    bridge.server.close_plugin()  # the plugin uninstalls them when it stops, too
    sinks.install()
    bridge.server.close_plugin()
    assert sinks.installed() == []


def test_network_paths_are_never_looked_at(box, monkeypatch):
    """Even a stat of \\\\server\\share sends the Windows sign-in there: the checks must decide
    from the text alone."""
    looked = []
    real_stat, real_lstat = os.stat, os.lstat

    def watch(real):
        def stat(path, *args, **kwargs):
            if os.fspath(path)[:2] in ("\\\\", "//"):
                looked.append(path)
            return real(path, *args, **kwargs)
        return stat

    monkeypatch.setattr(os, "stat", watch(real_stat))
    monkeypatch.setattr(os, "lstat", watch(real_lstat))
    for value in ("\\\\server\\share\\x.png", "//server/share/x.png", "file://server/share/x.png"):
        refused(P.check_path, value, "write")
        refused(P.check_path, value, "read")
        refused(P.guard, "fill.set", {"channels": {"BaseColor": {"name": value}}}, Policy())
        P.looks_like_path(value)
    assert looked == []


# ---------------------------------------------------------------------------
# merged ops: background jobs, shader files
# ---------------------------------------------------------------------------


@pytest.fixture()
def jobs(bridge, monkeypatch):
    """jobs.start with its Qt timer replaced by a list the test runs by hand."""
    from substance_painter_mcp_bridge import eventops

    queue: list = []
    monkeypatch.setattr(eventops, "_schedule", queue.append)
    monkeypatch.setitem(bridge.registry._OPS, "test.where", lambda p: {
        "exec": bridge.policy.effective().exec_mode,
        "write_roots": bridge.policy.effective().write_roots})

    def run():
        while queue:
            queue.pop(0)()

    return eventops, run


def start(bridge, **params):
    return bridge.registry.dispatch("jobs.start", params)


def test_a_job_runs_under_the_connection_that_queued_it(bridge, box, jobs):
    """A job runs from a Qt timer after its request was answered, when no connection's
    session is active: it must not fall back to the plugin's looser base policy."""
    eventops, run = jobs
    BP, work = bridge.policy, str(box / "work")
    with BP.active(BP.Session(BP.base())):  # Painter's default base: full, no folder limits
        bridge.call("bridge.restrict", exec="off", write_roots=[work])
        job = start(bridge, kind="op", op="test.where")
    assert BP.current_session() is None
    run()
    done = bridge.call("jobs.status", id=job["id"])
    assert done["state"] == "done"
    assert done["result"] == {"exec": "off", "write_roots": (work,)}
    assert "_session" not in done


def test_a_job_is_refused_when_queued_if_its_op_would_be(bridge, box, jobs):
    BP, work = bridge.policy, str(box / "work")
    with BP.active(BP.Session(BP.base())):
        bridge.call("bridge.restrict", exec="off", write_roots=[work])
        with pytest.raises(bridge.registry.OpError) as info:
            start(bridge, kind="op", op="python.exec", params={"code": "result = 1"})
        assert info.value.kind == "exec_disabled"
        with pytest.raises(bridge.registry.OpError) as info:
            start(bridge, kind="export_maps",
                        params={"out_dir": str(box / "elsewhere")})
        assert info.value.kind == "path_denied"
        with pytest.raises(bridge.registry.OpError) as info:
            start(bridge, kind="op", op="ui.screenshot", params={"bogus": 1})
        assert info.value.kind == "bad_params"


def test_a_job_cannot_reload_the_plugin(bridge, jobs):
    with pytest.raises(bridge.registry.OpError) as info:
        start(bridge, kind="op", op="bridge.reload")
    assert info.value.kind == "bad_params"


def test_shader_files_are_checked_by_action_and_as_the_op_opens_them(box):
    """shader.file expands "~" itself (unlike Painter's file functions), so "~/x" is checked
    as the file in the home folder that it really opens."""
    work, elsewhere = box / "work", box / "elsewhere"
    pol = Policy("full", None, (str(work),))
    P.guard("shader.file", {"action": "save", "path": str(work / "s.json")}, pol)
    refused(P.guard, "shader.file", {"action": "save", "path": str(elsewhere / "s.json")}, pol)
    P.guard("shader.file", {"action": "load", "path": str(elsewhere / "s.json")}, pol)
    refused(P.guard, "shader.file", {"action": "?", "path": str(elsewhere / "s.json")}, pol)
    # home dot-files are never written: checked literally, "~/.x.json" would be a folder
    # named "~" in the working folder and pass
    assert "dot-files" in refused(P.guard, "shader.file",
                                  {"action": "save", "path": "~/.x.json"}, Policy())
    (box / "home" / ".ssh").mkdir()
    refused(P.guard, "shader.file", {"action": "load", "path": "~/.ssh/s.json"}, Policy())


def test_an_older_plugin_has_the_op_a_job_runs_checked_too(monkeypatch, tmp_path):
    from test_bridge import FakeBridgeServer, ok

    from substance_painter_mcp import policy as SP
    from substance_painter_mcp import safety
    from substance_painter_mcp.bridge import BridgeError, PainterBridge

    def legacy(r):
        if r["op"] == "bridge.restrict":
            return {"id": r["id"], "ok": False, "error": {"kind": "unknown_op", "message": "?"}}
        return ok(r, {"op": r["op"]})

    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "systemp"))  # tmp_path is outside
    monkeypatch.setattr(safety, "POLICY", SP.Policy("restricted", None, (str(tmp_path / "w"),)))
    with FakeBridgeServer(legacy) as fake:
        bridge = PainterBridge(port=fake.port, timeout=5, restrictions=safety.restrict_params(),
                               precheck=safety.precheck)
        with pytest.raises(BridgeError) as e:
            bridge.call("jobs.start", {"kind": "op", "op": "python.exec",
                                       "params": {"code": "result = 1"}})
        assert e.value.kind == "unsupported"
        with pytest.raises(BridgeError) as e:
            bridge.call("jobs.start", {"kind": "export", "params": {"out_dir": str(tmp_path)}})
        assert e.value.kind == "path_denied"
        bridge.close()
    assert "jobs.start" not in [r["op"] for r in fake.requests]


def test_the_server_knows_every_job_kind_of_the_plugin(bridge):
    from substance_painter_mcp_bridge import eventops

    from substance_painter_mcp import safety

    for kind, op in eventops.KINDS.items():
        assert safety.JOB_KINDS.get(kind, "missing") == op, kind


# ---------------------------------------------------------------------------
# live check, Painter 12.2: a withheld Painter call surfaced as a plain AttributeError
# ---------------------------------------------------------------------------


def test_a_withheld_painter_call_is_reported_as_a_sandbox_refusal(bridge):
    BP = bridge.policy
    with BP.active(BP.Session(BP.Policy("restricted"))):
        with pytest.raises(bridge.registry.OpError) as info:
            bridge.call("python.exec", code="from substance_painter import project\n"
                                             "project.save_as('x.spp')")
        assert info.value.kind == "sandbox_refused"
        assert "save_as is not available in restricted mode" in str(info.value)
        # still an AttributeError inside: hasattr and except AttributeError work
        out = bridge.call("python.exec", code=(
            "from substance_painter import project\n"
            "try:\n    project.save_as\nexcept AttributeError as e:\n    caught = str(e)\n"
            "result = [hasattr(project, 'save_as'), 'restricted' in caught]"))
        assert out["result"] == [False, True]
        # a name that does not exist is a plain error from the code, not a refusal
        with pytest.raises(bridge.registry.OpError) as info:
            bridge.call("python.exec", code="from substance_painter import project\n"
                                             "project.no_such_function()")
        assert info.value.kind == "AttributeError" and "Traceback" in info.value.traceback
