"""The MCP server's side of the safety settings: the policy copy, the handshake that applies
them in the plugin, the checks for an older plugin, local file checks and the self-test tools."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_bridge import FakeBridgeServer, ok

from substance_painter_mcp import policy as P
from substance_painter_mcp import safety, server, tools_safety
from substance_painter_mcp.bridge import BridgeError, PainterBridge

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _own_temp_folder(monkeypatch, tmp_path):
    """The temp folder is always allowed, and pytest's tmp_path lives in it: move "<temp>" to
    a folder of its own so tmp_path's other folders count as outside."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "systemp"))


def err(request, kind, message="nope"):
    return {"id": request["id"], "ok": False, "error": {"kind": kind, "message": message}}


def test_policy_copies_are_identical():
    plugin = ROOT / "painter_plugin" / "substance_painter_mcp_bridge" / "policy.py"
    served = ROOT / "src" / "substance_painter_mcp" / "policy.py"
    assert plugin.read_bytes() == served.read_bytes(), (
        "src/substance_painter_mcp/policy.py must be a verbatim copy of the plugin's policy.py")


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------


def test_default_is_restricted_with_no_folder_limits():
    pol, warnings = safety.load({})
    assert pol.exec_mode == "restricted" and warnings == []
    assert pol.read_roots is None and pol.write_roots is None


def test_settings_are_read_and_a_bad_exec_value_fails_closed():
    pol, _ = safety.load({"PAINTER_MCP_EXEC": "FULL",
                          "PAINTER_MCP_WRITE_ROOTS": os.pathsep.join(["<project>", "/tmp/x"])})
    assert pol.exec_mode == "full" and pol.write_roots == ("<project>", "/tmp/x")
    pol, warnings = safety.load({"PAINTER_MCP_EXEC": "yes please"})
    assert pol.exec_mode == "off"
    assert warnings and "PAINTER_MCP_EXEC" in warnings[0] and "off" in warnings[0]


def test_exec_off_removes_painter_exec_and_restricted_describes_the_sandbox():
    code = ("from substance_painter_mcp import server\n"
            "names = {t.name for t in server.mcp._tool_manager.list_tools()}\n"
            "print('painter_exec' in names)\n")
    out = {}
    for mode in ("off", "restricted", "full"):
        env = {**os.environ, "PAINTER_MCP_EXEC": mode, "PAINTER_MCP_PROFILE": "full"}
        res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                             timeout=120, cwd=ROOT)
        assert res.returncode == 0, res.stderr
        out[mode] = res.stdout.strip()
    assert out == {"off": "False", "restricted": "True", "full": "True"}
    assert "sandbox" in safety.EXEC_DOCS["restricted"] and "any Python" in safety.EXEC_DOCS["full"]


# ---------------------------------------------------------------------------
# handshake: the plugin enforces the server's settings on every connection
# ---------------------------------------------------------------------------


def plugin(effective=None, legacy=False, refuse=None):
    """A fake plugin: answers bridge.restrict (or not, when legacy) and echoes other ops."""

    def handle(r):
        if r["op"] == "bridge.restrict":
            if legacy:
                return err(r, "unknown_op", "Unknown op 'bridge.restrict'")
            if refuse:
                return err(r, refuse)
            return ok(r, {"effective": effective or {"exec": r["params"]["exec"]}, "ignored": []})
        return ok(r, {"op": r["op"], "params": r["params"]})

    return handle


def test_restrict_is_sent_first_on_every_connection():
    seen = []

    def handle(r):
        seen.append(r["op"])
        if r["op"] == "layers.tree" and seen.count("layers.tree") == 1:
            return None  # hang up: the client reconnects, and must restrict again first
        return plugin()(r)

    with FakeBridgeServer(handle) as fake:
        bridge = PainterBridge(port=fake.port, timeout=5, restrictions={"exec": "off"},
                               precheck=safety.precheck)
        assert bridge.call("project.info")["op"] == "project.info"
        assert bridge.enforcing is True and bridge.effective_policy == {"exec": "off"}
        assert bridge.call("layers.tree")["op"] == "layers.tree"
        bridge.close()
    assert seen == ["bridge.restrict", "project.info", "layers.tree",
                    "bridge.restrict", "layers.tree"]
    assert fake.requests[0]["params"] == {"exec": "off"}


def test_a_plugin_that_refuses_the_settings_is_not_used():
    with FakeBridgeServer(plugin(refuse="bad_policy")) as fake:
        bridge = PainterBridge(port=fake.port, timeout=5, restrictions={"exec": "sideways"})
        with pytest.raises(BridgeError, match="refused this server's safety settings"):
            bridge.call("project.info")
        assert [r["op"] for r in fake.requests] == ["bridge.restrict"]
        bridge.close()


def test_an_older_plugin_gets_server_side_checks(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, "POLICY", P.Policy("restricted", None, (str(tmp_path),)))
    with FakeBridgeServer(plugin(legacy=True)) as fake:
        bridge = PainterBridge(port=fake.port, timeout=5, restrictions=safety.restrict_params(),
                               precheck=safety.precheck)
        assert bridge.call("project.info")["op"] == "project.info"
        assert bridge.enforcing is False
        with pytest.raises(BridgeError) as e:
            bridge.call("python.exec", {"code": "result = 1"})
        assert e.value.kind == "unsupported" and "PAINTER_MCP_EXEC=full" in str(e.value)
        with pytest.raises(BridgeError) as e:
            bridge.call("ui.screenshot", {"file_path": str(tmp_path.parent / "elsewhere.png")})
        assert e.value.kind == "path_denied"
        with pytest.raises(BridgeError) as e:  # calls inside a batch are checked one by one
            bridge.call("bridge.batch", {"calls": [
                {"op": "layers.tree", "params": {}},
                {"op": "project.save", "params": {"file_path": str(tmp_path / "evil.py")}}]})
        assert e.value.kind == "path_denied"
        assert bridge.call("ui.screenshot", {"file_path": str(tmp_path / "ok.png")})["op"]
        bridge.close()
    sent = [r["op"] for r in fake.requests]
    assert "python.exec" not in sent and "project.save" not in sent and "bridge.batch" not in sent


def test_an_enforcing_plugin_is_not_second_guessed(monkeypatch, tmp_path):
    """The plugin knows the project folder and applies the rules itself, so the server sends
    the request as is (the plugin's own refusal comes back to the model)."""
    monkeypatch.setattr(safety, "POLICY", P.Policy("restricted", None, ("<project>",)))
    with FakeBridgeServer(plugin()) as fake:
        bridge = PainterBridge(port=fake.port, timeout=5, restrictions=safety.restrict_params(),
                               precheck=safety.precheck)
        got = bridge.call("ui.screenshot", {"file_path": str(tmp_path / "shot.png")})
        assert got["op"] == "ui.screenshot"
        bridge.close()


# ---------------------------------------------------------------------------
# files the server itself reads
# ---------------------------------------------------------------------------


def test_local_reads_follow_the_settings(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(safety, "POLICY", P.Policy("restricted", None, None))
    with pytest.raises(ValueError, match="credentials"):
        safety.check_local(str(home / ".ssh" / "id_rsa"), "read")
    refs = tmp_path / "refs"
    refs.mkdir()
    monkeypatch.setattr(safety, "POLICY", P.Policy("restricted", (str(refs),), None))
    assert safety.check_local("plan.png", "read", base_dir=str(refs)).endswith("plan.png")
    with pytest.raises(ValueError, match="outside the allowed folders"):
        safety.check_local(str(tmp_path / "other.png"), "read")


def test_layer_document_files_are_checked(monkeypatch, tmp_path):
    allowed = tmp_path / "work"
    allowed.mkdir()
    monkeypatch.setattr(safety, "POLICY", P.Policy("restricted", (str(allowed),), None))
    fine = {"layers": [{"name": "Lines", "mask": {"curves": {"chains": [[[0, 0, 0], [1, 0, 0]]],
                                                              "width": 0.01}}},
                       {"name": "Decal", "mask": {"decal": {"image": str(allowed / "a.png")}}}]}
    safety.check_document_files(fine)
    bad = {"layers": [{"name": "Lines", "mask": {"union": [
        {"curves": {"chains": str(tmp_path / "secret.json"), "width": 0.01}}]}}]}
    with pytest.raises(ValueError, match="outside the allowed folders"):
        safety.check_document_files(bad)
    out = server.painter_surface_paint(bad, apply=False)
    assert "outside the allowed folders" in out[0]


def test_reference_picture_is_checked(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, "POLICY", P.Policy("restricted", (str(tmp_path / "refs"),), None))
    out = server.painter_surface_reference(str(tmp_path / "photo.png"))
    assert "outside the allowed folders" in json.loads(out[0])["error"]


# ---------------------------------------------------------------------------
# self-test tools
# ---------------------------------------------------------------------------


@pytest.fixture()
def painter(monkeypatch):
    """Point the server's bridge at a fake plugin for one test."""
    def use(handler):
        fake = FakeBridgeServer(handler).__enter__()
        server._bridge.close()
        monkeypatch.setattr(server._bridge, "port", fake.port)
        monkeypatch.setattr(server._bridge, "host", "127.0.0.1")
        return fake

    yield use
    server._bridge.close()


def test_capabilities_combine_server_and_painter(painter):
    def handle(r):
        if r["op"] == "bridge.environment":
            return ok(r, {"painter_version": "12.2.0", "ops": 140})
        if r["op"] == "bridge.capabilities":
            return ok(r, {"features": {"scoped_modification": {"available": True}},
                          "not_in_painter_api": [{"what": "environment exposure"}]})
        return plugin()(r)

    fake = painter(handle)
    out = json.loads(tools_safety.painter_capabilities())
    fake.__exit__()
    assert out["server"]["safety"]["exec"] == safety.POLICY.exec_mode
    assert out["server"]["safety"]["enforced_by"].startswith("Painter plugin")
    assert out["painter"]["environment"]["painter_version"] == "12.2.0"
    assert out["painter"]["features"]["scoped_modification"]["available"] is True
    assert out["server"]["tools"] > 50


def test_self_test_tools_explain_an_outdated_plugin(painter):
    def handle(r):
        if r["op"].startswith("bridge.") and r["op"] != "bridge.restrict":
            return err(r, "unknown_op", f"Unknown op {r['op']!r}")
        return plugin()(r)

    fake = painter(handle)
    caps = json.loads(tools_safety.painter_capabilities())
    smoke = json.loads(tools_safety.painter_run_smoke_tests(mutate=False))
    fake.__exit__()
    assert caps["painter"]["kind"] == "plugin_outdated"
    assert "install_plugin" in caps["painter"]["error"]
    assert smoke["kind"] == "plugin_outdated"


def test_smoke_tests_pass_their_options_through(painter):
    fake = painter(lambda r: ok(r, {"ok": True, "checks": []}) if r["op"] == "bridge.smoke_test"
                   else plugin()(r))
    out = json.loads(tools_safety.painter_run_smoke_tests(mutate=False, checks_json='["history"]'))
    fake.__exit__()
    sent = [r for r in fake.requests if r["op"] == "bridge.smoke_test"][0]["params"]
    assert sent == {"mutate": False, "discard_redo": False, "checks": ["history"]}
    assert out["ok"] is True and "safety" in out["server"]


def test_status_reports_the_safety_settings(painter):
    fake = painter(lambda r: ok(r, {"painter_version": "12.2.0"}) if r["op"] == "app.info"
                   else plugin()(r))
    out = json.loads(server.painter_status())
    fake.__exit__()
    assert out["painter_version"] == "12.2.0" and out["safety"]["exec"] == safety.POLICY.exec_mode
