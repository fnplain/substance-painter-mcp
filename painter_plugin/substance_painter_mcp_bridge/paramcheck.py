"""Which parameters does each op read? Worked out from the source, so a misspelt or
unsupported parameter is refused instead of silently ignored (a fill inserted at the root
because "parent_uid" is not a parameter, for example).

An op is checked only when every use of its ``params`` is a recognisable key read, in the op
itself or in module-level helpers it hands ``params`` to. Ops that pass ``params`` on to
another module, iterate over it or copy it are left unchecked.
"""
from __future__ import annotations

import ast


def _scan(fn: ast.FunctionDef, funcs: dict, seen: frozenset = frozenset()):
    """Keys read from the argument called ``params``; None when the use is open-ended."""
    keys: set[str] = set()
    handled: set[int] = set()

    def const(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    def is_params(node):
        return isinstance(node, ast.Name) and node.id == "params"

    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and is_params(f.value) and f.attr == "get" and node.args:
                k = const(node.args[0])
                if k is None:
                    return None
                keys.add(k)
                handled.add(id(f.value))
                continue
            if isinstance(f, ast.Name):
                at = [i for i, a in enumerate(node.args) if is_params(a)]
                if at and f.id == "require" and len(node.args) == 2 and const(node.args[1]) is not None:
                    keys.add(const(node.args[1]))
                    handled.add(id(node.args[0]))
                elif at and f.id in funcs and f.id not in seen and len(at) == 1:
                    callee = funcs[f.id]
                    names = [a.arg for a in callee.args.args]
                    if at[0] >= len(names) or names[at[0]] != "params":
                        return None
                    sub = _scan(callee, funcs, seen | {f.id})
                    if sub is None:
                        return None
                    keys |= sub
                    handled.add(id(node.args[at[0]]))
        elif isinstance(node, ast.Subscript) and is_params(node.value):
            k = const(node.slice)
            if k is None:
                return None
            keys.add(k)
            handled.add(id(node.value))
        elif isinstance(node, ast.Compare) and len(node.comparators) == 1 and is_params(node.comparators[0]) \
                and isinstance(node.ops[0], (ast.In, ast.NotIn)) and const(node.left) is not None:
            keys.add(const(node.left))
            handled.add(id(node.comparators[0]))
    for node in ast.walk(fn):
        if is_params(node) and isinstance(node.ctx, ast.Load) and id(node) not in handled:
            return None                      # some other use: cannot know what it reads
    return keys


def known_params(source: str) -> dict[str, frozenset | None]:
    """{op name: accepted parameter names, or None if the op cannot be checked}."""
    tree = ast.parse(source)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    out: dict[str, frozenset | None] = {}
    for fn in funcs.values():
        for dec in fn.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "op" and dec.args \
                    and isinstance(dec.args[0], ast.Constant):
                if not any(a.arg == "params" for a in fn.args.args):
                    out[dec.args[0].value] = None
                    continue
                keys = _scan(fn, funcs)
                out[dec.args[0].value] = None if keys is None else frozenset(keys)
    return out
