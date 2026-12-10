"""Ops refuse parameters they do not read; the accepted names come from the bridge source."""
import ast
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "painter_plugin" / "substance_painter_mcp_bridge"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_bridge_{name}", BRIDGE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PC = _load("paramcheck")
KNOWN = PC.known_params((BRIDGE / "ops.py").read_text(encoding="utf-8"))


def test_keys_follow_helpers_and_open_ops_stay_unchecked():
    assert {"at", "uid", "stack", "texture_set", "name"} <= KNOWN["layers.insert_fill"]
    assert "parent_uid" not in KNOWN["layers.insert_fill"]
    assert KNOWN["history.undo"] == {"steps"}
    for name in ("surface.apply", "surface.build_native", "mask.lines", "paint.stroke"):
        assert KNOWN[name] is None, name      # params handed to another module: not checkable


def test_analysis_gives_up_on_open_ended_use():
    src = '''
@op("a")
def a(params):
    return helper(params) + params["x"]

def helper(params):
    return params.get("y") or require(params, "z") or ("w" in params)

@op("b")
def b(params):
    return dict(params)

@op("c")
def c(params):
    key = "k"
    return params.get(key)
'''
    k = PC.known_params(src)
    assert k == {"a": frozenset("xyzw"), "b": None, "c": None}


def test_dispatch_refuses_unknown_parameters():
    R = _load("registry")

    @R.op("t.echo")
    def echo(params):
        return params

    R.set_known_params({"t.echo": frozenset({"uid"})})
    assert R.dispatch("t.echo", {"uid": 1}) == {"uid": 1}
    with pytest.raises(R.OpError, match=r"Unknown parameter\(s\) \['parent_uid'\].*accepts: \['uid'\]"):
        R.dispatch("t.echo", {"uid": 1, "parent_uid": 2})
    R.set_known_params({})
    assert R.dispatch("t.echo", {"anything": 1}) == {"anything": 1}


def test_server_never_sends_a_parameter_the_bridge_would_refuse():
    """Every literal key the MCP server passes to a checked op must be accepted by it."""
    tree = ast.parse((ROOT / "src" / "substance_painter_mcp" / "server.py").read_text(encoding="utf-8"))
    checked = 0
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        # keys assigned as  params["k"] = ...  or in dict literals named params, per function
        keys_in_fn = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == "params" \
                            and isinstance(t.slice, ast.Constant):
                        keys_in_fn.add(t.slice.value)
                    if isinstance(t, ast.Name) and t.id == "params" and isinstance(node.value, ast.Dict):
                        keys_in_fn |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "params" \
                    and isinstance(node.value, ast.Dict):
                keys_in_fn |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str) and node.args[0].value in KNOWN):
                continue
            known = KNOWN[node.args[0].value]
            if known is None or len(node.args) < 2:
                continue
            arg = node.args[1]
            if isinstance(arg, ast.Dict):
                sent = {k.value for k in arg.keys if isinstance(k, ast.Constant)}
            elif isinstance(arg, ast.Name) and arg.id == "params":
                sent = keys_in_fn
            else:
                continue
            checked += 1
            assert sent <= known, (fn.name, node.args[0].value, sorted(sent - known))
    assert checked > 15
