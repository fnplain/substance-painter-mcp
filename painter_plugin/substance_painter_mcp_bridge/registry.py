"""Operation registry for the bridge.

Ops are plain functions taking a ``params`` dict and returning a JSON-safe
value. They are registered by name and dispatched by :func:`dispatch`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

Op = Callable[[dict[str, Any]], Any]

_OPS: dict[str, Op] = {}


class OpError(Exception):
    """Raised by an op to report a caller-facing failure.

    Distinguished from unexpected exceptions so the client can tell "you asked
    for something impossible" apart from "the bridge broke".
    """

    def __init__(self, message: str, kind: str = "op_error"):
        super().__init__(message)
        self.kind = kind


def op(name: str) -> Callable[[Op], Op]:
    """Register a function as the handler for ``name``."""

    def decorate(fn: Op) -> Op:
        if name in _OPS:
            raise RuntimeError(f"Duplicate op registration: {name}")
        _OPS[name] = fn
        return fn

    return decorate


def dispatch(name: str, params: dict[str, Any]) -> Any:
    """Run the op registered as ``name``."""
    handler = _OPS.get(name)
    if handler is None:
        raise OpError(f"Unknown op {name!r}. Known ops: {', '.join(op_names())}", kind="unknown_op")
    return handler(params or {})


def op_names() -> list[str]:
    return sorted(_OPS)


def require(params: dict[str, Any], key: str) -> Any:
    """Fetch a required parameter or raise a caller-facing error."""
    if key not in params:
        raise OpError(f"Missing required parameter {key!r}", kind="bad_params")
    return params[key]
