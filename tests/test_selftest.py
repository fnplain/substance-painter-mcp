"""Self-test and introspection ops (selftest.py) against the in-memory imitation of Painter,
with a fake QUndoStack (fake_painter.install_undo) standing in for the History panel's."""

from __future__ import annotations

import ast
import importlib
import json
import os
import platform
import re
import sys
import types

import fake_painter as F
import pytest

PKG = "substance_painter_mcp_bridge"


class FakePolicyError(Exception):
    def __init__(self, message, kind="path_denied"):
        super().__init__(message)
        self.kind = kind


def fake_policy(exec_mode="full", refuse_plugin_writes=True):
    """What selftest reads from policy.py: effective().describe() / summary(), check_path and
    PolicyError."""

    class Effective:
        def describe(self):
            return {
                "exec": exec_mode,
                "read_roots": None,
                "write_roots": ["~/textures"],
                "always_allowed": ["<temp>", "<mcp_home>"],
            }

        def summary(self):
            return f"exec: {exec_mode}; reads: any; writes: 1 folder"

    def check_path(value, access, policy=None, *, project_dir=None):
        if refuse_plugin_writes and access == "write" and value.endswith(".py"):
            raise FakePolicyError(
                f"Writing {value} is refused: files of type .py are programs or scripts."
            )
        return value

    return types.SimpleNamespace(
        effective=Effective, check_path=check_path, PolicyError=FakePolicyError
    )


@pytest.fixture()
def S(monkeypatch):
    F.install()
    st = importlib.import_module(f"{PKG}.selftest")
    ops = importlib.import_module(f"{PKG}.ops")
    registry = importlib.import_module(f"{PKG}.registry")

    class Api:
        selftest = st
        OpError = registry.OpError
        hist = None  # set by use_undo()

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

        @staticmethod
        def use_undo(mode="working"):
            Api.hist = F.install_undo(mode)
            monkeypatch.setattr(ops, "_undo_stack", lambda: Api.hist)
            return Api.hist

        @staticmethod
        def no_undo():
            monkeypatch.setattr(ops, "_undo_stack", lambda: None)

        @staticmethod
        def use_policy(pol):
            monkeypatch.setattr(st, "_policy", lambda: pol)

        @staticmethod
        def check(out, name):
            return next(c for c in out["checks"] if c["name"] == name)

    Api.use_undo()
    Api.use_policy(fake_policy())
    # a project with something in it, so "exactly as before" means something
    body = Api.call("layers.insert_fill", name="Base", texture_set="Body")["uid"]
    Api.call("layers.add_mask", uid=body, background="White")
    Api.call("layers.insert_paint", name="Details", texture_set="Body")
    Api.call("layers.insert_group", name="Wings group", texture_set="Wings")
    return Api


def state():
    """Everything an op could have changed: layer stacks, inserts made, scopes opened."""
    return F.fingerprint(), list(F.STATE["log"]), list(F.STATE["history"])


# ---------------------------------------------------------------------------
# bridge.environment
# ---------------------------------------------------------------------------


def test_environment_reports_versions_and_state_without_paths(S):
    env = S.call("bridge.environment")
    assert env["painter_version"] == "12.2.0" and env["painter_version_info"] == [12, 2, 0]
    assert env["python"] == platform.python_version() and env["python_bits"] in (32, 64)
    assert env["ops"] == len(importlib.import_module(f"{PKG}.registry").op_names())
    assert env["plugin_folder"] == PKG and "/" not in env["plugin_parent_folder"]
    assert env["project"] == {
        "open": True,
        "busy": False,
        "in_edition": True,
        "needs_saving": False,
    }
    assert env["pyside6"] is None and env["qt"] is None  # PySide6 is a MagicMock here: not leaked
    assert env["policy"] == "exec: full; reads: any; writes: 1 folder"
    text = json.dumps(env)  # JSON-safe
    assert str(F.BRIDGE) not in text and os.path.expanduser("~") not in text
    assert not re.search(r"[A-Za-z]:[\\/]|/home/|/Users/|/root\b|[\\/]painter_plugin[\\/]", text)


def test_environment_without_a_project(S, monkeypatch):
    monkeypatch.setattr(sys.modules["substance_painter.project"], "is_open", lambda: False)
    env = S.call("bridge.environment")
    assert env["project"]["open"] is False and "needs_saving" not in env["project"]


# ---------------------------------------------------------------------------
# bridge.probe_api
# ---------------------------------------------------------------------------


def test_probe_function_signature(S):
    out = S.call("bridge.probe_api", path="substance_painter.layerstack.insert_fill")
    assert out["exists"] and out["kind"] == "function" and out["signature"] == "(pos)"


def test_probe_class_with_members_and_enum(S):
    out = S.call(
        "bridge.probe_api", path="substance_painter.layerstack.InsertPosition", members=True
    )
    assert out["kind"] == "class"
    members = {m["name"]: m["kind"] for m in out["members"]}
    assert members == {
        "above_node": "function",
        "below_node": "function",
        "from_textureset_stack": "function",
        "inside_node": "function",
    }
    enum = S.call("bridge.probe_api", path="substance_painter.layerstack.BlendingMode")
    assert enum["kind"] == "enum" and "Multiply" in enum["values"]
    member = S.call("bridge.probe_api", path="substance_painter.layerstack.BlendingMode.Multiply")
    assert member["kind"] == "value" and member["value"] == "BlendingMode.Multiply"
    module = S.call("bridge.probe_api", path="substance_painter.layerstack", members=True, limit=5)
    assert module["kind"] == "module" and len(module["members"]) == 5 and module["truncated"]
    root = S.call("bridge.probe_api", members=True)  # default path: the package itself
    assert {"layerstack", "project", "js"} <= {m["name"] for m in root["members"]}


def test_probe_missing_path_names_the_nearest_parent(S):
    out = S.call("bridge.probe_api", path="substance_painter.layerstack.insert_fil")
    assert out["exists"] is False and out["nearest_parent"] == "substance_painter.layerstack"
    assert out["missing"] == "insert_fil" and out["did_you_mean"][0] == "insert_fill"
    deep = S.call("bridge.probe_api", path="substance_painter.no_such_module.thing")
    assert deep["exists"] is False and deep["nearest_parent"] == "substance_painter"
    assert deep["missing"] == "no_such_module"


@pytest.mark.parametrize(
    "path",
    [
        "os.path",
        f"{PKG}.ops",
        "substance_painterx.a",
        "substance_painter.__file__",
        "substance_painter..layerstack",
        "substance_painter.layerstack.insert fill",
    ],
)
def test_probe_refuses_paths_outside_painter(S, path):
    with pytest.raises(S.OpError) as err:
        S.call("bridge.probe_api", path=path)
    assert err.value.kind == "bad_params"


def test_probe_never_calls_the_target(S, monkeypatch):
    calls = []
    pj = sys.modules["substance_painter.project"]
    monkeypatch.setattr(pj, "reload_mesh", lambda *a, **k: calls.append(a))

    class Thing:
        @property
        def dangerous(self):
            calls.append("property read")
            return 1

    monkeypatch.setattr(pj, "THING", Thing(), raising=False)
    assert (
        S.call("bridge.probe_api", path="substance_painter.project.reload_mesh")["kind"]
        == "function"
    )
    assert (
        S.call("bridge.probe_api", path="substance_painter.project.THING.dangerous")["kind"]
        == "property"
    )
    assert S.call("bridge.probe_api", path="substance_painter.project.THING", members=True)[
        "members"
    ] == [{"name": "dangerous", "kind": "property"}]
    assert calls == []


# ---------------------------------------------------------------------------
# bridge.capabilities
# ---------------------------------------------------------------------------


def test_capabilities_lists_features_and_what_the_api_lacks_without_changing_anything(S, monkeypatch):
    # a Painter build without bake linking (the fake has it): reported missing, with the reason
    monkeypatch.delattr(sys.modules["substance_painter.baking"], "set_linked_group")
    before, count = state(), S.hist.count()
    caps = S.call("bridge.capabilities")
    assert state() == before and S.hist.count() == count
    f = caps["features"]
    for name in (
        "one_undo_step",
        "undo_stack",
        "javascript",
        "events",
        "async_bake",
        "linked_bake_settings",
        "mesh_reload",
        "mesh_export",
        "smart_material_export",
        "smart_mask_export",
        "udim_workflow",
        "geometry_masks",
        "tone_mapping",
        "color_lut",
    ):
        assert set(f[name]) >= {"available", "needs"}, name
        assert f[name]["available"] or f[name]["why"], name
    assert (
        f["one_undo_step"]["available"]
        and f["undo_stack"]["available"]
        and f["javascript"]["available"]
    )
    assert f["geometry_masks"] == {
        "available": True,
        "needs": "substance_painter.layerstack.GeometryMaskMeshParams",
        "gives": f["geometry_masks"]["gives"],
    }
    assert f["async_bake"]["available"]  # the fake has bake_async
    assert (
        not f["linked_bake_settings"]["available"]
        and "set_linked_group" in f["linked_bake_settings"]["why"]
    )  # removed above
    assert set(caps["available"]) | set(caps["missing"]) == set(f)
    lacks = {x["name"] for x in caps["not_in_painter_api"]}
    assert {
        "environment_exposure_and_rotation",
        "renderer_and_msaa_settings",
        "delete_unused_project_resources",
        "paint_strokes",
    } <= lacks
    assert "tablet events" in next(
        x["why"] for x in caps["not_in_painter_api"] if x["name"] == "paint_strokes"
    )
    assert caps["policy"]["present"] and caps["policy"]["exec"] == "full"
    assert caps["ops"] == len(importlib.import_module(f"{PKG}.registry").op_names())
    json.dumps(caps)


def test_capabilities_without_undo_stack_or_policy(S):
    S.no_undo()
    S.use_policy(None)
    caps = S.call("bridge.capabilities")
    assert (
        caps["features"]["undo_stack"]["available"] is False
        and caps["features"]["undo_stack"]["why"]
    )
    assert caps["policy"] == {"present": False, "note": "policy module not present"}


# ---------------------------------------------------------------------------
# bridge.verify_undo
# ---------------------------------------------------------------------------


def test_verify_undo_passes_and_leaves_nothing(S):
    before = F.fingerprint()
    out = S.call("bridge.verify_undo")
    assert out["ok"] and out["single_undo_step"] and out["undo_steps"] == 1
    assert out["history_entry"] == "Claude: undo check" and "left_over" not in out
    assert any("match the start exactly" in s for s in out["steps"])
    assert F.fingerprint() == before and S.hist.index() == 0
    assert S.call("bridge.verify_undo")["ok"]  # its own undone step is not a redo worth keeping


@pytest.mark.parametrize("mode", ["noop", "index_only"])
def test_verify_undo_reports_and_cleans_up_when_undo_does_not_revert(S, mode):
    S.use_undo(mode)
    before = F.fingerprint()
    out = S.call("bridge.verify_undo")
    assert out["ok"] is False
    uid = out["left_over"]["added"][0]["uid"]
    assert out["left_over"]["added"][0]["path"] == "Body/Claude undo check"
    assert out["cleanup"]["deleted"] == [uid] and out["cleanup"]["clean"]
    assert any(f"deleted the test layer(s) [{uid}] directly" in s for s in out["steps"])
    assert F.fingerprint() == before  # the test layer is gone all the same
    assert uid not in F.STATE["nodes"]


def test_verify_undo_refuses_without_undo_stack_or_project(S, monkeypatch):
    before = state()
    S.no_undo()
    with pytest.raises(S.OpError, match="undo stack is not reachable") as err:
        S.call("bridge.verify_undo")
    assert err.value.kind == "unsupported"
    monkeypatch.setattr(sys.modules["substance_painter.project"], "is_open", lambda: False)
    with pytest.raises(S.OpError, match="No project is open") as err:
        S.call("bridge.verify_undo")
    assert err.value.kind == "no_project"
    assert state() == before


def test_verify_undo_keeps_the_persons_redo_steps_unless_told(S):
    S.call("bridge.batch", calls=[{"op": "layers.insert_fill", "params": {"name": "mine"}}])
    S.hist.undo()  # the person undid their own step: it can still be redone
    before = state()
    with pytest.raises(S.OpError, match="1 undone step that can still be redone") as err:
        S.call("bridge.verify_undo")
    assert err.value.kind == "redo_pending" and state() == before and S.hist.canRedo()
    assert S.call("bridge.verify_undo", discard_redo=True)["ok"]


def test_verify_undo_refuses_while_busy(S, monkeypatch):
    monkeypatch.setattr(sys.modules["substance_painter.project"], "is_busy", lambda: True)
    with pytest.raises(S.OpError) as err:
        S.call("bridge.verify_undo")
    assert err.value.kind == "busy"


# ---------------------------------------------------------------------------
# bridge.smoke_test
# ---------------------------------------------------------------------------


def test_smoke_test_passes_end_to_end_and_leaves_the_stack_exactly_as_before(S):
    before, start = F.fingerprint(), S.hist.index()
    out = S.call("bridge.smoke_test")
    assert out["ok"], [c for c in out["checks"] if c["status"] != "pass"]
    assert (out["failed"], out["skipped"]) == (0, 0)
    names = [c["name"] for c in out["checks"]]
    assert names == [
        "environment",
        "project",
        "texture_sets",
        "layer_trees",
        "resource_search",
        "history",
        "display",
        "bake_preflight",
        "safety",
        *S.selftest.EDIT_STEPS,
        "edits.undo_restores",
    ]
    assert out["passed"] == len(names)
    for c in out["checks"]:
        assert set(c) >= {"name", "status", "seconds", "detail"} and isinstance(c["detail"], str)
    assert "BaseColor" in S.check(out, "edits.fill_colour")["detail"]
    assert "match the start exactly" in S.check(out, "edits.undo_restores")["detail"]
    # one undo step, undone; the layer stacks are exactly as before
    assert (
        out["edits"]["single_undo_step"] and out["edits"]["history_entry"] == "Claude: smoke test"
    )
    assert F.fingerprint() == before and S.hist.index() == start and S.hist.count() == start + 1
    assert out["history_index"] == {"before": start, "after": start}
    # Painter keeps the project marked as modified after the undo: said, not hidden
    assert out["needs_saving"] == {"before": False, "after": True}
    assert "marks the project as modified" in out["summary"]
    json.dumps(out)


def test_smoke_test_without_mutation_changes_nothing(S):
    before, count = state(), S.hist.count()
    out = S.call("bridge.smoke_test", mutate=False)
    assert out["ok"] and out["skipped"] == 1
    assert S.check(out, "edits") == {
        "name": "edits",
        "status": "skip",
        "seconds": 0,
        "detail": "mutate is false: no test edits were made",
    }
    assert not any(c["name"].startswith("edits.") for c in out["checks"])
    assert state() == before and S.hist.count() == count
    assert "1 skipped (mutate is false)" in out["summary"]


def test_a_failing_read_check_is_reported_and_the_others_still_run(S, monkeypatch):
    registry = importlib.import_module(f"{PKG}.registry")

    def boom(params):
        raise RuntimeError(
            f"display exploded in {F.BRIDGE / PKG / 'ops.py'}, {F.BRIDGE / 'x'} and "
            f"{os.path.expanduser('~/work/secret.spp')}"
        )

    monkeypatch.setitem(registry._OPS, "display.get", boom)
    before = F.fingerprint()
    out = S.call("bridge.smoke_test")
    display = S.check(out, "display")
    assert display["status"] == "fail" and "RuntimeError: display exploded" in display["detail"]
    assert (
        str(F.BRIDGE) not in display["detail"]
        and os.path.expanduser("~") + os.sep not in display["detail"]
    )
    assert (
        "<plugin>" in display["detail"]
        and "<plugins>" in display["detail"]
        and "~" in display["detail"]
    )
    assert out["ok"] is False and out["failed"] == 1 and out["passed"] == len(out["checks"]) - 1
    assert S.check(out, "bake_preflight")["status"] == "pass"  # after the failure
    assert S.check(out, "edits.undo_restores")["status"] == "pass"
    assert out["summary"].startswith("1 of ") and "(display)" in out["summary"]
    assert F.fingerprint() == before


def test_a_failing_edit_step_is_reported_and_still_undone(S, monkeypatch):
    registry = importlib.import_module(f"{PKG}.registry")

    def broken(params):
        raise registry.OpError("mask refused", kind="bad_node_type")

    monkeypatch.setitem(registry._OPS, "layers.add_mask", broken)
    before = F.fingerprint()
    out = S.call("bridge.smoke_test", checks=["edits"])
    assert S.check(out, "edits.add_mask") == {
        **S.check(out, "edits.add_mask"),
        "status": "fail",
        "detail": "bad_node_type: mask refused",
    }
    assert S.check(out, "edits.rename")["status"] == "pass"
    # the levels effect goes into the mask, which is missing: a failure, not a crash
    assert S.check(out, "edits.levels_effect")["status"] == "fail"
    assert S.check(out, "edits.undo_restores")["status"] == "pass"
    assert F.fingerprint() == before


def test_edits_skip_cleanly_without_undo_stack(S):
    S.no_undo()
    before = state()
    out = S.call("bridge.smoke_test")
    assert (
        S.check(out, "edits")["status"] == "skip"
        and "undo stack" in S.check(out, "edits")["detail"]
    )
    assert S.check(out, "history")["status"] == "skip"
    assert out["ok"] and state() == before


def test_smoke_test_without_a_project_skips_what_needs_one(S, monkeypatch):
    monkeypatch.setattr(sys.modules["substance_painter.project"], "is_open", lambda: False)
    out = S.call("bridge.smoke_test")
    assert out["ok"]
    for name in ("texture_sets", "layer_trees", "history", "display", "bake_preflight", "edits"):
        assert S.check(out, name)["status"] == "skip", name
    assert S.check(out, "project")["detail"].startswith("no project is open")


def test_check_selection_and_unknown_checks(S):
    out = S.call("bridge.smoke_test", checks=["environment", "safety"])
    assert [c["name"] for c in out["checks"]] == ["environment", "safety"]
    with pytest.raises(S.OpError, match="Unknown check") as err:
        S.call("bridge.smoke_test", checks=["environment", "everything"])
    assert err.value.kind == "bad_params"


# ---------------------------------------------------------------------------
# the safety check
# ---------------------------------------------------------------------------


def test_safety_skips_cleanly_when_the_policy_module_is_absent(S, monkeypatch):
    S.use_policy(None)
    out = S.call("bridge.smoke_test", checks=["safety"])
    assert out["checks"] == [
        {
            "name": "safety",
            "status": "skip",
            "seconds": out["checks"][0]["seconds"],
            "detail": "policy module not present",
        }
    ]
    assert out["ok"]
    # and the lazy import itself degrades to None when policy.py cannot be imported
    pkg = importlib.import_module(PKG)
    monkeypatch.delattr(pkg, "policy", raising=False)
    monkeypatch.setitem(sys.modules, f"{PKG}.policy", None)
    assert importlib.reload(S.selftest)._policy() is None


def test_safety_in_restricted_mode_confirms_python_exec_is_refused(S, monkeypatch):
    registry = importlib.import_module(f"{PKG}.registry")
    S.use_policy(fake_policy("restricted"))
    ran = []

    def refusing(params):
        raise registry.OpError("import of 'os' is not allowed", kind="exec_refused")

    monkeypatch.setitem(registry._OPS, "python.exec", refusing)
    out = S.call("bridge.smoke_test", checks=["safety"])
    safety = out["checks"][0]
    assert safety["status"] == "pass" and "refused (exec_refused)" in safety["detail"]
    assert "writing a .py file into the plugin's folder is refused" in safety["detail"]
    assert safety["data"]["policy"]["exec"] == "restricted"

    def running(params):
        ran.append(params["code"])
        return {"result": None}

    monkeypatch.setitem(registry._OPS, "python.exec", running)
    S.use_policy(fake_policy("restricted", refuse_plugin_writes=False))
    safety = S.call("bridge.smoke_test", checks=["safety"])["checks"][0]
    assert safety["status"] == "fail" and ran == ["import os"]
    assert "ran 'import os' although the exec mode is restricted" in safety["detail"]
    assert "allows writing a .py file into the plugin's own folder" in safety["detail"]


def test_safety_with_the_real_policy_module(S, monkeypatch):
    try:
        real = importlib.import_module(f"{PKG}.policy")
    except Exception as exc:  # noqa: BLE001 - written in parallel; absent is fine
        pytest.skip(f"policy module not importable: {exc}")
    S.use_policy(real)
    safety = S.call("bridge.smoke_test", checks=["safety"])["checks"][0]
    assert safety["status"] == "pass", safety
    assert str(F.BRIDGE) not in json.dumps(safety)


# ---------------------------------------------------------------------------
# plumbing
# ---------------------------------------------------------------------------


def test_every_op_is_checkable_by_paramcheck(S):
    from substance_painter_mcp_bridge import paramcheck

    known = paramcheck.known_params(open(S.selftest.__file__, encoding="utf-8").read())
    assert known == {
        "bridge.environment": frozenset(),
        "bridge.capabilities": frozenset(),
        "bridge.probe_api": {"path", "members", "limit"},
        "bridge.verify_undo": {"discard_redo"},
        "bridge.smoke_test": {"mutate", "checks", "discard_redo"},
    }


def test_selftest_source_stays_python_310_compatible():
    src = open(F.BRIDGE / PKG / "selftest.py", encoding="utf-8").read()
    ast.parse(src, feature_version=(3, 10))
    assert "C:\\Users" not in src and "/home/" not in src


def test_fake_undo_stack_undoes_and_redoes(S):
    start = F.fingerprint()
    S.call("bridge.batch", calls=[{"op": "layers.insert_fill", "params": {"name": "x"}}])
    edited = F.fingerprint()
    assert S.hist.undoText() == "Claude: batch" and edited != start
    S.hist.undo()
    assert F.fingerprint() == start and S.hist.redoText() == "Claude: batch"
    S.hist.redo()
    assert F.fingerprint() == edited
