"""One undo step and one texture recompute for a group of layer-stack edits.

``layerstack.ScopedModification`` (Painter 9.1+) groups every edit made inside it into a
single history entry and defers the engine's texture computation to the end of the block.
Without it, installing N layers costs N recomputes and N Ctrl+Z presses.
"""
from __future__ import annotations

import contextlib

_depth = 0
#: bridge.batch calls running now: counted apart from ``_depth``, which only grows when a
#: ScopedModification opens (a batch with ``scoped`` false, or on a Painter without the
#: class, opens none)
_batch = 0


@contextlib.contextmanager
def modification(name: str, enabled: bool = True):
    """Re-entrant: only the outermost block opens a scope. Falls back to a plain block on
    Painter versions without ScopedModification, or with ``enabled=False``."""
    global _depth
    cls = None
    if enabled and _depth == 0:
        try:
            import substance_painter.layerstack as ls

            cls = getattr(ls, "ScopedModification", None)
        except Exception:  # noqa: BLE001
            cls = None
    if cls is None:
        yield False
        return
    _depth += 1
    try:
        with cls(str(name)):
            yield True
    finally:
        _depth -= 1


@contextlib.contextmanager
def batch():
    """Marks a bridge.batch as running, scoped or not (see ``in_batch``)."""
    global _batch
    _batch += 1
    try:
        yield
    finally:
        _batch -= 1


def in_batch() -> bool:
    """Whether the current op runs inside bridge.batch or an open modification scope."""
    return bool(_batch or _depth)
