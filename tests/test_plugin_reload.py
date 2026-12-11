"""The plugin's reload (Painter's reload_plugin, scripts/reload_plugin.py, bridge.reload):
every module of the package is reloaded, each after the modules it imports, so no edit is
left out. Live on Painter 12.2, a reload that skipped paramcheck kept an old parameter check
that refused python.exec's "timeout"."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import fake_painter as F
import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"


def _init_lists() -> dict[str, tuple[str, ...]]:
    tree = ast.parse((BRIDGE / "__init__.py").read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("FIRST", "HELPERS", "OP_MODULES"):
                out[name] = tuple(ast.literal_eval(node.value))
    return out


def _top_level_imports(name: str) -> set[str]:
    """Package modules ``name`` imports when it is executed (not inside functions)."""
    tree = ast.parse((BRIDGE / f"{name}.py").read_text(encoding="utf-8"))
    found: set[str] = set()
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue  # runs later, against whatever is loaded then
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                found.add(node.module.split(".")[0])
            else:
                found.update(a.name for a in node.names)
        stack.extend(ast.iter_child_nodes(node))
    return found


LISTS = _init_lists()
MODULES = sorted(p.stem for p in BRIDGE.glob("*.py") if p.stem != "__init__")


def test_every_module_is_reloaded_exactly_once():
    listed = [*LISTS["FIRST"], *LISTS["HELPERS"], *LISTS["OP_MODULES"], "ops", "server"]
    assert sorted(listed) == MODULES, (
        "add new plugin modules to FIRST, HELPERS or OP_MODULES in __init__.py: "
        f"missing {sorted(set(MODULES) - set(listed))}, extra or repeated "
        f"{sorted(n for n in set(listed) if listed.count(n) > 1 or n not in MODULES)}")


@pytest.mark.parametrize("group", ["FIRST", "HELPERS", "OP_MODULES"])
def test_each_module_is_reloaded_after_what_it_imports(group):
    first, helpers, op_modules = LISTS["FIRST"], LISTS["HELPERS"], LISTS["OP_MODULES"]
    order = {"FIRST": first, "HELPERS": first + helpers,
             "OP_MODULES": first + helpers + ("ops",) + op_modules}[group]
    late = []
    for name in LISTS[group]:
        before = set(order[:order.index(name)])
        for dep in sorted(_top_level_imports(name) - {name}):
            if dep in MODULES and dep not in before:
                late.append(f"{name} imports {dep}")
    assert not late, (f"reorder {group} in __init__.py (a module must follow what it "
                      f"imports): {late}")


def test_a_reload_replaces_a_stale_parameter_check():
    F.install()
    import substance_painter_mcp_bridge as pkg
    from substance_painter_mcp_bridge import paramcheck, registry

    real = paramcheck.known_params
    paramcheck.known_params = lambda source: {"python.exec": frozenset({"code"})}  # an old one
    try:
        pkg.reload_plugin()
    finally:
        stale = paramcheck.known_params is not real and paramcheck.known_params(
            "") == {"python.exec": frozenset({"code"})}
        if stale:
            paramcheck.known_params = real
    reg = sys.modules["substance_painter_mcp_bridge.registry"]
    assert not stale, "reload_plugin did not reload paramcheck"
    assert "timeout" in reg._KNOWN["python.exec"]
    del registry
