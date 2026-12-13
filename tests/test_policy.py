"""The safety policy: exec modes, always-on path guards, folder allowlists, per-connection
sessions, and the guard every bridge op passes through (see painter_plugin/.../policy.py)."""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "painter_plugin" / "substance_painter_mcp_bridge"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_policy_test_{name}", BRIDGE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod   # dataclasses look the module up while building the class
    spec.loader.exec_module(mod)
    return mod


P = _load("policy")
PC = _load("paramcheck")
Policy, PolicyError = P.Policy, P.PolicyError


@pytest.fixture()
def box(tmp_path, monkeypatch):
    """A home folder, a temp folder and a few other folders, all under tmp_path, so that
    "outside the allowlist" really is outside (pytest's tmp_path is itself in the temp folder)."""
    home = tmp_path / "home"
    temp = tmp_path / "systemp"
    for d in (home, temp, tmp_path / "work", tmp_path / "elsewhere"):
        d.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    for name in P.WINDOWS_SYSTEM_ENV:
        monkeypatch.delenv(name, raising=False)
    P.set_base(Policy())
    yield tmp_path
    P.set_base(Policy())


def refused(fn, *args, kind="path_denied", **kw):
    with pytest.raises(PolicyError) as info:
        fn(*args, **kw)
    assert info.value.kind == kind
    return str(info.value)


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------


def test_env_parsing(box):
    assert P.from_env({}, "X_") == Policy("full", None, None)
    assert P.from_env({}, "X_", default_exec="restricted").exec_mode == "restricted"
    assert P.from_env({"X_EXEC": " OFF "}, "X_").exec_mode == "off"
    assert P.from_env({"X_EXEC": ""}, "X_", default_exec="off").exec_mode == "off"
    roots = os.pathsep.join(["/a", " ", "", "/b "])
    got = P.from_env({"X_READ_ROOTS": roots, "X_WRITE_ROOTS": ""}, "X_")
    assert got.read_roots == ("/a", "/b") and got.write_roots is None
    msg = refused(P.from_env, {"X_EXEC": "sandbox"}, "X_", kind="bad_policy")
    assert "X_EXEC" in msg and all(m in msg for m in P.EXEC_MODES)
    with pytest.raises(PolicyError):
        Policy("everything")


def test_wire_format_round_trip_and_validation():
    p = Policy("restricted", ("<project>", "/a"), None)
    assert P.from_params(P.to_params(p)) == p
    # nothing asked: tightening with it changes nothing
    assert P.from_params({}) == Policy("full", None, None)
    assert P.from_params({"read_roots": "/a" + os.pathsep + "/b"}).read_roots == ("/a", "/b")
    refused(P.from_params, {"exec": "root"}, kind="bad_policy")
    refused(P.from_params, {"read_roots": [1]}, kind="bad_policy")
    refused(P.from_params, {"write_roots": {"a": 1}}, kind="bad_policy")


ROOT_SETS = [None, (), ("/a",), ("/a/b",), ("/a", "/c"), ("/c/d",), ("<project>",),
             ("<project>", "/a/b/c")]


@pytest.mark.parametrize("mine", ROOT_SETS)
@pytest.mark.parametrize("other", ROOT_SETS)
@pytest.mark.parametrize("m1", P.EXEC_MODES)
@pytest.mark.parametrize("m2", P.EXEC_MODES)
def test_tighten_never_loosens(mine, other, m1, m2):
    a, b = Policy(m1, mine, mine), Policy(m2, other, other)
    t = a.tighten(b)
    assert P.EXEC_MODES.index(t.exec_mode) == min(P.EXEC_MODES.index(m1), P.EXEC_MODES.index(m2))
    for got, have, asked in ((t.read_roots, mine, other), (t.write_roots, mine, other)):
        if have is None:
            assert got == asked
            continue
        assert got is not None
        for r in got:  # every root left is inside one this policy already had, and one asked for
            assert any(P._root_within(r, h) for h in have)
            if asked is not None:
                assert any(P._root_within(r, x) for x in asked)
    assert t.tighten(b) == t  # idempotent


def test_tighten_keeps_the_deeper_root_and_drops_disjoint():
    a = Policy("full", ("/a", "<project>"), None)
    assert a.tighten(Policy("full", ("/a/b", "/z"), None)).read_roots == ("/a/b",)
    assert a.tighten(Policy("full", ("/", "<project>"), None)).read_roots == ("/a", "<project>")
    assert a.tighten(Policy("full", ("/z",), None)).read_roots == ()
    assert a.tighten(Policy("full", None, ("/w",))).write_roots == ("/w",)


def test_describe_hides_the_home_folder(box):
    home = os.path.expanduser("~")
    d = Policy("restricted", (os.path.join(home, "Projects"), "<project>"), None).describe()
    assert d["exec"] == "restricted" and d["write_roots"] is None
    assert d["read_roots"] == ["~" + os.sep + "Projects", "<project>"]
    assert d["always_allowed"] == ["<temp>", "<mcp_home>"]
    assert home not in repr(d)
    summary = Policy("off", (), ("/a", "/b")).summary()
    assert summary == "exec: off; reads: 0 folders; writes: 2 folders"


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def test_normalization(box):
    work = box / "work"
    (work / "a b").mkdir()
    url = (work / "a b" / "x.png").as_uri()
    assert P.normalize(url) == os.path.realpath(work / "a b" / "x.png")
    assert P.normalize(str(work / "a b" / ".." / "y.png")) == os.path.realpath(work / "y.png")
    # "~" is not expanded: Painter, Qt and open() take it as a folder named "~"
    assert P.normalize("~/z.png") == os.path.realpath(os.path.join(os.getcwd(), "~", "z.png"))
    assert P.normalize("file:///C:/x/y.png").replace("\\", "/").endswith("C:/x/y.png")
    if hasattr(os, "symlink"):
        target = box / "home" / ".bashrc"
        target.write_text("")
        link = work / "innocent.png"
        os.symlink(target, link)
        msg = refused(P.check_path, str(link), "write")  # the link is followed to a home dot-file
        assert "dot-files" in msg


def test_allowlist_containment_has_no_prefix_bug(box):
    a = box / "work" / "a"
    pol = Policy("full", (str(a),), (str(a),))
    assert P.check_path(str(a / "x.png"), "read", pol) == os.path.realpath(a / "x.png")
    assert P.check_path(str(a), "write", pol)
    refused(P.check_path, str(box / "work" / "ab" / "x.png"), "read", pol)
    refused(P.check_path, str(box / "work" / "a.png"), "write", pol)


def test_allowlist_tokens_and_always_allowed_folders(box):
    work, elsewhere = box / "work", box / "elsewhere"
    pol = Policy("full", ("<project>",), ("<project>",))
    assert P.check_path(str(work / "t.fbx"), "read", pol, project_dir=str(work))
    refused(P.check_path, str(work / "t.fbx"), "read", pol)  # no project open: the token is skipped
    refused(P.check_path, str(elsewhere / "t.fbx"), "read", pol, project_dir=str(work))
    # the temp folder and ~/.substance-painter-mcp are always allowed
    assert P.check_path(os.path.join(tempfile.gettempdir(), "shot.png"), "write", pol)
    assert P.check_path(str(box / "home" / ".substance-painter-mcp" / "a.json"), "write", pol)
    pol2 = Policy("full", ("<temp>", "~/Projects"), None)
    assert P.check_path(str(box / "home" / "Projects" / "m.fbx"), "read", pol2)
    refused(P.check_path, "~/Projects/m.fbx", "read", pol2)  # a literal "~" folder: elsewhere
    msg = refused(P.check_path, str(elsewhere / "m.fbx"), "read", pol2)
    assert "PAINTER_MCP_READ_ROOTS" in msg and "SP_MCP_BRIDGE_READ_ROOTS" in msg
    assert "~" + os.sep + "Projects" in msg and str(box / "home") not in msg.split("refused")[1]
    msg = refused(P.check_path, str(elsewhere / "m.png"), "write", Policy("full", None, ()))
    assert "PAINTER_MCP_WRITE_ROOTS" in msg


@pytest.mark.parametrize("ext", sorted(P.EXECUTABLE_EXTENSIONS))
def test_scripts_and_programs_are_never_written(box, ext):
    refused(P.check_path, str(box / "work" / f"x{ext}"), "write")
    assert P.check_path(str(box / "work" / f"x{ext}"), "read")  # reading one is fine
    assert P.check_path(str(box / "work" / "x.png"), "write")


def test_places_that_run_code_are_never_written(box, monkeypatch):
    painter = box / "Documents" / "Adobe" / "Adobe Substance 3D Painter"
    for sub in ("python/plugins/evil/x.png", "python/startup/x.json", "python/modules/x.txt"):
        assert "Painter runs" in refused(P.check_path, str(painter / sub), "write")
    assert P.check_path(str(painter / "assets" / "textures" / "x.png"), "write")
    assert P.check_path(str(painter / "export" / "x.png"), "write")
    startup = box / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    startup = startup / "Startup"
    assert "log in" in refused(P.check_path, str(startup / "x.txt"), "write")
    home = box / "home"
    assert "log in" in refused(P.check_path, str(home / "Library/LaunchAgents/x.txt"), "write")
    assert "own code" in refused(P.check_path, str(BRIDGE / "notes.json"), "write")
    for dot in (".bashrc", ".profile", ".config/autostart/x.txt", ".ssh/authorized_keys"):
        refused(P.check_path, str(home / dot), "write")
    assert P.check_path(str(home / ".substance-painter-mcp/assets/x.png"), "write")
    assert P.check_path(str(home / "Documents/x.png"), "write")
    pf = box / "Program Files"
    monkeypatch.setenv("ProgramFiles", str(pf))
    assert "system folder" in refused(P.check_path, str(pf / "Adobe" / "x.png"), "write")
    if os.name != "nt":
        assert "system folder" in refused(P.check_path, "/etc/x.png", "write")
        assert "system folder" in refused(P.check_path, "/usr/local/x.png", "write")


def test_home_dot_rule_spares_a_temp_folder_inside_home(box, monkeypatch):
    temp = box / "home" / ".cache" / "tmp"
    temp.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    assert P.check_path(str(temp / "shot.png"), "write")


@pytest.mark.parametrize("rel", [".ssh/id_ed25519", ".aws/credentials", ".gnupg/x",
                                 ".netrc", ".config/gcloud/creds.json", ".git-credentials",
                                 ".kube/config"])
def test_credentials_are_never_read(box, rel):
    path = str(box / "home" / rel)
    assert "credentials" in refused(P.check_path, path, "read")
    refused(P.check_path, path, "write")


def test_check_path_rejects_non_paths(box):
    refused(P.check_path, "", "read")
    refused(P.check_path, None, "write")
    with pytest.raises(ValueError):
        P.check_path("/x", "delete")


def test_looks_like_path():
    yes = ["file:///C:/x.png", "~", "~/a", "C:\\x", "C:/x", "\\\\server\\share\\x",
           os.path.abspath(__file__)]
    no = ["/Body/Rust", "starter_assets/Metal Edge Wear", "resource://x", "https://x/y.png",
          "Metal Edge Wear", "~temp layer", ""]
    assert all(P.looks_like_path(v) for v in yes)
    assert not any(P.looks_like_path(v) for v in no)
    assert P.looks_like_path("x.png", "file") and P.looks_like_path("a/b", "image_path")
    assert not P.looks_like_path("base", "mesh") and not P.looks_like_path("x.png", "name")


# ---------------------------------------------------------------------------
# the guard
# ---------------------------------------------------------------------------


def _nest(key: str, value):
    """Params with ``value`` at a dotted key ("*" becomes a texture-set name; the first level
    is also wrapped in a list when the key has several levels, as the real ops send)."""
    parts = key.split(".")
    node = value
    for part in reversed(parts[1:]):
        node = {"Body" if part == "*" else part: node}
    if len(parts) > 1 and parts[0] == "layers":
        node = [node]
    return {parts[0]: node}


def _accesses(op, key):
    access = P.PATH_PARAMS[op][key]
    if not callable(access):
        return [({}, access)]
    actions = ("save_copy", "save_template", "export_mesh", "reload_mesh", "reload_status")
    samples = [{"action": a} for a in actions]
    return [(s, access(s)) for s in samples]


ENTRIES = [(op, key) for op, keys in P.PATH_PARAMS.items() for key in keys]


@pytest.mark.parametrize("op,key", ENTRIES)
def test_every_declared_path_param_is_checked_in_its_direction(box, op, key):
    readable, writable = box / "work" / "r", box / "work" / "w"
    pol = Policy("full", (str(readable),), (str(writable),))
    for extra, access in _accesses(op, key):
        assert access in ("read", "write", "both")
        for folder, ok in ((readable, access == "read"), (writable, access == "write"),
                           (box / "elsewhere", False)):
            params = {**extra, **_nest(key, str(folder / "f.bin"))}
            if ok:
                P.guard(op, params, pol)
            else:
                refused(P.guard, op, params, pol)


def test_nested_export_path_and_file_lists(box):
    work, out = box / "work", box / "elsewhere"
    pol = Policy("full", (str(work),), (str(work),))
    cfg = {"exportShaderParams": False, "exportPath": str(out),
           "exportList": [{"rootPath": "Body"}]}
    refused(P.guard, "export.textures", {"config": cfg}, pol)
    P.guard("export.textures", {"config": {**cfg, "exportPath": str(work / "tex")}}, pol)
    good, bad = (work / "hi.fbx").as_uri(), (out / "hi2.fbx").as_uri()
    P.guard("baking.set_parameters", {"common": {"HipolyMesh": good}}, pol)
    refused(P.guard, "baking.set_parameters", {"common": {"HipolyMesh": f"{good};{bad}"}}, pol)
    # a baker value that is a path is caught by the fallback even though it is not declared
    refused(P.guard, "baking.set_parameters", {"baker": {"Normal": {"CageFile": bad}}}, pol)
    P.guard("baking.set_parameters", {"baker": {"AO": {"Quality": "High", "Distance": 0.5}}}, pol)


def test_fallback_catches_undeclared_paths_but_not_names(box):
    work, out = box / "work", box / "elsewhere"
    pol = Policy("full", (str(work),), (str(work),))
    bitmap = {"channels": {"BaseColor": {"bitmap": str(out / "x.png")}}}
    refused(P.guard, "fill.set", bitmap, pol)
    P.guard("fill.set", {"channels": {"BaseColor": {"bitmap": str(work / "x.png")}}}, pol)
    P.guard("fill.set", {"uid": 3, "channels": {"BaseColor": "#ff0000"}, "name": "/Body/Rust",
                         "resource": "starter_assets/Metal Edge Wear", "url": "resource://a/b",
                         "material": {"file": "Grunge Map 003"}}, pol)
    recipe = {"recipe": {"layers": [{"fill": {"file": "../../x.png"}}]}}
    refused(P.guard, "stack.apply", recipe, pol)
    # python.exec's code is text, not a path
    P.guard("python.exec", {"code": str(out / "x.py")}, Policy("full", (), ()))


def test_undeclared_op_checks_both_directions_unless_the_name_says(box):
    readable = box / "work" / "r"
    pol = Policy("full", (str(readable),), None)
    path = str(readable / "m.fbx")
    refused(P.guard, "mystery.op", {"thing": path}, Policy("full", (str(readable),), ()))
    P.guard("mystery.op", {"thing": path}, pol)  # writes unrestricted, read allowed
    P.guard("mesh.import", {"thing": path}, Policy("full", (str(readable),), ()))  # reads only
    refused(P.guard, "mystery.export", {"thing": path}, Policy("full", (str(readable),), ()))
    secret = str(box / "home" / ".ssh" / "id_rsa")
    refused(P.guard, "mystery.op", {"thing": secret}, Policy())  # always-on guards apply


def test_exec_mode_off_refuses_python_exec_only():
    msg = refused(P.guard, "python.exec", {"code": "1"}, Policy("off"), kind="exec_disabled")
    assert "PAINTER_MCP_EXEC" in msg and "SP_MCP_BRIDGE_EXEC" in msg
    P.guard("python.exec", {"code": "1"}, Policy("restricted"))
    P.guard("layers.tree", {}, Policy("off"))
    for op in P.UNGUARDED:
        P.guard(op, {"read_roots": ["/etc/x.py"]}, Policy("off", (), ()))


def test_sessions_are_separate_and_nesting_restores(box):
    base = Policy("restricted")
    P.set_base(base)
    assert P.effective() == base and P.current_session() is None
    s1, s2 = P.Session(), P.Session(Policy("off"))
    assert s1.policy == base
    with P.active(s1):
        s1.policy = s1.policy.tighten(Policy("full", ("/a",), None))
        assert P.effective().read_roots == ("/a",)
        with P.active(s2):  # another connection served mid-op (Qt event loop)
            assert P.effective().exec_mode == "off" and P.current_session() is s2
        assert P.current_session() is s1 and P.effective().read_roots == ("/a",)
    assert P.effective() == base and P.base() == base


# ---------------------------------------------------------------------------
# the plugin: dispatch, ops, connections (fake Painter)
# ---------------------------------------------------------------------------


@pytest.fixture()
def bridge(box):
    import fake_painter as F

    F.install()
    from substance_painter_mcp_bridge import ops, registry, server

    # a real base class, so BridgeServer stays a class (PySide6 is a MagicMock in the fake)
    qobject = type("QObject", (), {"__init__": lambda self, parent=None: None})
    sys.modules["PySide6"].QtCore.QObject = qobject
    server = importlib.reload(server)
    from substance_painter_mcp_bridge import policy as BP

    server.configure_policy({})
    yield type("Bridge", (), {"registry": registry, "policy": BP, "server": server, "ops": ops,
                              "call": staticmethod(lambda op, **kw: registry.dispatch(op, kw))})
    registry.set_guard(None)
    BP.set_base(BP.Policy())


def test_configure_policy_fails_closed_and_installs_the_guard(bridge):
    s, BP = bridge.server, bridge.policy
    assert s.configure_policy({"SP_MCP_BRIDGE_EXEC": "yes please"}).exec_mode == "off"
    assert BP.base().exec_mode == "off"
    got = s.configure_policy({"SP_MCP_BRIDGE_EXEC": "restricted",
                              "SP_MCP_BRIDGE_WRITE_ROOTS": os.pathsep.join(["/a", "/b"])})
    assert got == BP.Policy("restricted", None, ("/a", "/b")) and BP.base() == got
    assert bridge.registry._GUARD is s._guard


def test_dispatch_refuses_through_the_guard(bridge, box):
    bridge.server.configure_policy({"SP_MCP_BRIDGE_WRITE_ROOTS": str(box / "work")})
    with pytest.raises(bridge.registry.OpError) as info:
        bridge.call("ui.screenshot", file_path=str(box / "elsewhere" / "s.png"))
    assert info.value.kind == "path_denied"
    with pytest.raises(bridge.registry.OpError) as info:
        bridge.call("project.save", file_path=str(box / "home" / ".bashrc"))
    assert info.value.kind == "path_denied"
    # unknown parameters are still reported first
    with pytest.raises(bridge.registry.OpError) as info:
        bridge.call("project.save", file_path=str(box / "home" / ".bashrc"), bogus=1)
    assert info.value.kind == "bad_params"


def test_batch_calls_are_guarded_after_substitution(bridge, box, monkeypatch):
    monkeypatch.setattr(bridge.ops, "_undo_stack", lambda: None)  # no history in the fake
    monkeypatch.setitem(bridge.registry._OPS, "test.echo", lambda p: dict(p))
    out = bridge.call("bridge.batch", calls=[
        # free text is not checked; the same text substituted into a path parameter is
        {"op": "test.echo", "params": {"text": str(box / "home" / ".bashrc")}},
        {"op": "ui.screenshot", "params": {"file_path": "$0.text"}},
    ])
    assert out["failed_at"] == 1 and "refused" in out["error"] and "dot-files" in out["error"]


def test_names_and_free_text_are_not_paths(box):
    pol = Policy("full", (), ())
    P.guard("layers.insert_fill", {"name": str(box / "work" / "x"), "texture_set": "Body"}, pol)
    P.guard("layers.edit", {"edits": [{"uid": 1, "name": "/tmp/x"}]}, pol)
    edits = {"edits": [{"uid": 1, "bitmap": str(box / "work" / "x.png")}]}
    refused(P.guard, "layers.edit", edits, pol)


def test_exec_off_refuses_python_exec_directly_and_in_a_batch(bridge, monkeypatch):
    monkeypatch.setattr(bridge.ops, "_undo_stack", lambda: None)  # no history in the fake
    bridge.server.configure_policy({"SP_MCP_BRIDGE_EXEC": "off"})
    with pytest.raises(bridge.registry.OpError) as info:
        bridge.call("python.exec", code="result = 1")
    assert info.value.kind == "exec_disabled"
    calls = [{"op": "python.exec", "params": {"code": "result = 1"}}]
    out = bridge.call("bridge.batch", calls=calls)
    assert out["failed_at"] == 0 and "turned off" in out["error"]


def test_full_exec_still_works_and_says_so(bridge):
    assert bridge.call("python.exec", code="result = 6 * 7") == {"result": 42, "mode": "full"}


def test_restricted_exec_goes_through_the_sandbox(bridge):
    BP = bridge.policy
    with BP.active(BP.Session(BP.Policy("restricted"))):
        try:
            out = bridge.call("python.exec", code="result = 6 * 7")
        except bridge.registry.OpError as exc:
            # sandbox.py is written separately; until it lands the op says what is missing
            assert exc.kind == "unsupported" and "sandbox" in str(exc)
            return
    assert out["result"] == 42 and out["mode"] == "restricted"
    with BP.active(BP.Session(BP.Policy("restricted"))):
        with pytest.raises(bridge.registry.OpError) as info:
            bridge.call("python.exec", code="import os\nresult = os.getcwd()")
    assert info.value.kind == "sandbox_refused"


def test_restrict_tightens_only_this_connection(bridge):
    BP, call = bridge.policy, bridge.call
    with pytest.raises(bridge.registry.OpError) as info:
        call("bridge.restrict", exec="off")
    assert info.value.kind == "bad_request"  # no connection: nothing to tighten
    mine, other = BP.Session(), BP.Session()
    with BP.active(mine):
        got = call("bridge.restrict", exec="restricted", write_roots=["<project>", "<temp>"])
        assert got["effective"]["exec"] == "restricted" and got["ignored"] == []
        assert got["effective"]["write_roots"] == ["<project>", "<temp>"]
        again = call("bridge.restrict", exec="full", write_roots=["<temp>", "/elsewhere"])
        assert again["effective"]["exec"] == "restricted"
        assert again["effective"]["write_roots"] == ["<temp>"]
        assert any("exec full" in i for i in again["ignored"])
        assert any("/elsewhere" in i for i in again["ignored"])
        assert call("bridge.policy")["effective"]["exec"] == "restricted"
        with pytest.raises(bridge.registry.OpError) as info:
            call("bridge.restrict", exec="root")
        assert info.value.kind == "bad_policy"
    with BP.active(other):
        base = BP.base().describe()
        got = call("bridge.policy")
        assert got["base"] == base and got["effective"] == base
        assert call("python.exec", code="result = 1")["mode"] == "full"
    assert BP.base().exec_mode == "full"


def test_each_socket_has_its_own_session(bridge):
    """BridgeServer keeps one session per socket and runs every request under it."""
    BP, srv = bridge.policy, bridge.server
    sent = []
    stub = type("Stub", (), {})()
    stub._sessions = {"a": BP.Session(), "b": BP.Session()}
    stub._send = lambda sock, payload: sent.append((sock, payload))
    handle = srv.BridgeServer._handle_request
    handle(stub, "a", {"id": 1, "op": "bridge.restrict", "params": {"exec": "off"}})
    handle(stub, "a", {"id": 2, "op": "python.exec", "params": {"code": "result = 1"}})
    handle(stub, "b", {"id": 3, "op": "python.exec", "params": {"code": "result = 1"}})
    by_id = {p["id"]: p for _, p in sent}
    assert by_id[1]["ok"] and by_id[1]["result"]["effective"]["exec"] == "off"
    assert not by_id[2]["ok"] and by_id[2]["error"]["kind"] == "exec_disabled"
    assert by_id[3]["ok"] and by_id[3]["result"]["result"] == 1
    assert BP.current_session() is None


@pytest.fixture()
def logged(bridge, monkeypatch):
    """What the bridge writes to Painter's log: [(level, message)]."""
    lines = []
    splog = bridge.server.splog
    for level in ("info", "warning", "error"):
        monkeypatch.setattr(splog, level, lambda msg, level=level: lines.append((level, msg)))
    return lines


def _answer(bridge, request, policy=None):
    """Run one request through BridgeServer._handle_request; the payload it sends."""
    BP = bridge.policy
    sent = []
    stub = type("Stub", (), {})()
    stub._sessions = {"s": BP.Session(policy or BP.base())}
    stub._send = lambda sock, payload: sent.append(payload)
    bridge.server.BridgeServer._handle_request(stub, "s", {"id": 1, **request})
    (payload,) = sent
    return payload


def test_caller_errors_are_not_logged_as_bridge_failures(bridge, logged, box, monkeypatch):
    """A refused or failing request from the caller is answered, not reported in red with a
    traceback in Painter's status bar; only a bug in an op is."""
    BP = bridge.policy
    restricted = BP.Policy("restricted")

    def exec_(code, policy=None):
        return _answer(bridge, {"op": "python.exec", "params": {"code": code}}, policy)

    # sandbox refusals: up front, a withheld name, a refused attribute store
    for code in ("import os", "from substance_painter import project\nproject.save_as('x')",
                 "from substance_painter import project\nproject.name = 1"):
        got = exec_(code, restricted)
        assert got["error"]["kind"] == "sandbox_refused", got
    # the caller's own code failing, in either mode: its type and traceback come back
    for policy in (restricted, BP.Policy("full")):
        got = exec_("x = 1\nresult = x / 0", policy)
        assert got["error"]["kind"] == "ZeroDivisionError"
        assert "Traceback" in got["error"]["traceback"] and "line 2" in got["error"]["traceback"]
    got = exec_("from substance_painter import project\nproject.no_such_function()", restricted)
    assert got["error"]["kind"] == "AttributeError"
    got = exec_("import substance_painter.project as p\np.no_such_function()", BP.Policy("full"))
    assert got["error"]["kind"] == "unsupported"   # Painter API this build lacks
    # bad parameters, unknown ops, a path refused by the policy, exec turned off
    assert _answer(bridge, {"op": "project.info", "params": {"bogus": 1}})["error"]["kind"] == (
        "bad_params")
    assert _answer(bridge, {"op": "no.such.op", "params": {}})["error"]["kind"] == "unknown_op"
    path = {"op": "ui.screenshot", "params": {"file_path": str(box / "home" / ".bashrc")}}
    assert _answer(bridge, path)["error"]["kind"] == "path_denied"
    assert exec_("result = 1", BP.Policy("off"))["error"]["kind"] == "exec_disabled"

    assert not [line for line in logged if line[0] != "info"], logged
    assert not [line for line in logged if "Traceback" in line[1] or "\n" in line[1]], logged
    refused = [msg for _, msg in logged if "refused" in msg]
    assert len(refused) == 5   # three sandbox refusals, the path, exec off: one line each
    assert any("'python.exec' (sandbox_refused)" in msg for msg in refused)
    assert any("'ui.screenshot' (path_denied)" in msg for msg in refused)

    # a bug in an op is still logged as an error, with its traceback
    def broken(params):
        raise KeyError("oops")
    monkeypatch.setitem(bridge.registry._OPS, "test.broken", broken)
    logged.clear()
    got = _answer(bridge, {"op": "test.broken", "params": {}})
    assert got["error"]["kind"] == "KeyError" and "Traceback" in got["error"]["traceback"]
    (level, message), = logged
    assert level == "error" and "op failed" in message and "Traceback" in message


def test_reload_is_scheduled_on_a_timer(bridge):
    timer = sys.modules["PySide6"].QtCore.QTimer
    timer.singleShot.reset_mock()
    assert bridge.call("bridge.reload") == {"scheduled": True}
    delay, fn = timer.singleShot.call_args.args
    assert delay == 200 and callable(fn)


def test_project_token_uses_the_open_project_folder(bridge, box, monkeypatch):
    import substance_painter.project as project

    work = box / "work"
    monkeypatch.setattr(project, "is_open", lambda: True, raising=False)
    monkeypatch.setattr(project, "file_path", lambda: str(work / "jet.spp"), raising=False)
    bridge.server.configure_policy({"SP_MCP_BRIDGE_WRITE_ROOTS": "<project>"})
    bridge.server._guard("ui.screenshot", {"file_path": str(work / "shot.png")})
    with pytest.raises(bridge.policy.PolicyError) as info:
        bridge.server._guard("ui.screenshot", {"file_path": str(box / "elsewhere" / "shot.png")})
    assert info.value.kind == "path_denied"


def test_ping_lists_features(bridge):
    feats = bridge.call("bridge.ping")["features"]
    assert {"restrict", "policy", "reload", "unsupported_errors"} <= set(feats)


def test_missing_painter_api_becomes_unsupported(bridge):
    reg = bridge.registry
    calls = {
        "test.missing_attr":
            lambda p: __import__("substance_painter.textureset").textureset.no_such_call(),
        "test.missing_module": lambda p: __import__("substance_painter.no_such_module"),
        "test.plain_bug": lambda p: object().no_such_attr,
        "test.other_import": lambda p: __import__("no_such_top_level_module_xyz"),
    }
    try:
        for name, fn in calls.items():
            reg._OPS[name] = fn
        for name, needs in (("test.missing_attr", "substance_painter.textureset.no_such_call"),
                            ("test.missing_module", "substance_painter.no_such_module")):
            with pytest.raises(reg.OpError) as info:
                reg.dispatch(name, {})
            assert info.value.kind == "unsupported"
            assert needs in str(info.value) and "Painter 12.2" in str(info.value)
        with pytest.raises(AttributeError):
            reg.dispatch("test.plain_bug", {})
        with pytest.raises(ImportError):
            reg.dispatch("test.other_import", {})
    finally:
        for name in calls:
            reg._OPS.pop(name, None)
    err = reg.unsupported("display.set_exposure", "an exposure API", "Painter 12.2 has none.")
    assert err.kind == "unsupported" and "Painter 12.2 has none." in str(err)


# ---------------------------------------------------------------------------
# completeness: every op parameter that names a file is declared
# ---------------------------------------------------------------------------

PATHLIKE = re.compile(r"path|file|dir|folder|image|report|chains", re.I)

#: parameters whose names look like paths but are not (each with the reason)
NOT_PATHS = {
    ("export.profile", "profile"): "engine name (unreal, unity_urp, ...)",
    ("mask.lines", "image_only"): "flag",
    ("bridge.probe_api", "path"): "dotted Python name under substance_painter, not a file",
    ("color.set", "profile"): "view transform or tone mapping name (ACES, sRGB, Raw)",
}

#: every module of the plugin, so a new ops module is checked without being listed here
OP_SOURCES = sorted(p.name for p in BRIDGE.glob("*.py"))


def test_every_path_like_op_parameter_is_declared():
    missing = []
    for name in OP_SOURCES:
        src = BRIDGE / name
        if not src.exists():
            continue
        for op, keys in PC.known_params(src.read_text(encoding="utf-8")).items():
            for key in keys or ():
                if not PATHLIKE.search(key) or (op, key) in NOT_PATHS:
                    continue
                declared = P.PATH_PARAMS.get(op, {})
                if not any(k == key or k.startswith(key + ".") for k in declared):
                    missing.append(f"{op}: {key}")
    assert not missing, ("declare these in policy.PATH_PARAMS (read / write), or add them to "
                         f"NOT_PATHS with a reason: {missing}")
