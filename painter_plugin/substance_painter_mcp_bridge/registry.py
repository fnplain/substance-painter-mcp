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
    for something impossible" apart from "the bridge broke": the bridge does not
    log an OpError as a failure. ``traceback`` is sent to the client when set
    (an error raised by the caller's own python.exec code).
    """

    def __init__(self, message: str, kind: str = "op_error", traceback: str = ""):
        super().__init__(message)
        self.kind = kind
        self.traceback = traceback


def op(name: str) -> Callable[[Op], Op]:
    """Register a function as the handler for ``name``."""

    def decorate(fn: Op) -> Op:
        prev = _OPS.get(name)
        if prev is not None and (prev.__module__, prev.__qualname__) != (fn.__module__, fn.__qualname__):
            raise RuntimeError(f"Duplicate op registration: {name}")
        _OPS[name] = fn
        return fn

    return decorate


def dispatch(name: str, params: dict[str, Any]) -> Any:
    """Run the op registered as ``name``: unknown ops and parameters are refused, then the
    guard (see ``policy.py``) checks exec mode and file paths, then the handler runs. A
    handler that reaches for Painter API this build lacks fails with kind "unsupported"."""
    handler = _OPS.get(name)
    if handler is None:
        raise OpError(f"Unknown op {name!r}. Known ops: {', '.join(op_names())}", kind="unknown_op")
    params = params or {}
    precheck(name, params)
    try:
        if _WATCH is not None:
            return _WATCH(name, params, lambda: handler(params))
        return handler(params)
    except (AttributeError, ImportError) as exc:
        missing = _missing_painter_api(exc)
        if missing is None:
            raise
        raise unsupported(name, missing) from exc


def precheck(name: str, params: dict[str, Any]) -> None:
    """The checks dispatch runs before an op's handler (unknown parameters, then the guard),
    without running it: for ops that run another op later, such as jobs.start."""
    if name not in _OPS:
        raise OpError(f"Unknown op {name!r}. Known ops: {', '.join(op_names())}", kind="unknown_op")
    known = _KNOWN.get(name)
    if known is not None and isinstance(params, dict):
        unknown = sorted(k for k in params if k not in known)
        if unknown:
            raise OpError(f"Unknown parameter(s) {unknown} for {name!r}. It accepts: {sorted(known) or 'none'}",
                          kind="bad_params")
    if _GUARD is not None:
        try:
            _GUARD(name, params)
        except OpError:
            raise
        except Exception as exc:  # noqa: BLE001 - PolicyError, duck-typed (policy.py may be reloaded)
            if hasattr(exc, "kind"):
                raise OpError(str(exc), kind=exc.kind) from exc
            raise


#: guard(op, params) run before every op; raises to refuse (see policy.guard). Kept across
#: importlib.reload, so ops dispatched while the plugin reloads are never left unguarded.
_GUARD: Callable[[str, dict[str, Any]], None] | None = globals().get("_GUARD")


def set_guard(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
    global _GUARD
    _GUARD = fn


#: watch(op, params, run) wraps every handler call: it reports layer-stack nodes an op removed
#: without meaning to (see stackwatch.py). Kept across importlib.reload like _GUARD.
_WATCH: Callable[[str, dict[str, Any], Callable[[], Any]], Any] | None = globals().get("_WATCH")


def set_watch(fn: Callable[[str, dict[str, Any], Callable[[], Any]], Any] | None) -> None:
    global _WATCH
    _WATCH = fn


def _painter_version() -> str:
    try:
        import substance_painter.application as application

        v = application.version()
        return f"Painter {v}" if v else ""
    except Exception:  # noqa: BLE001
        return ""


def unsupported(op_name: str, needs: str, why: str = "") -> OpError:
    """The error an op raises when this Painter build lacks the API it needs."""
    version = _painter_version()
    msg = f"{op_name} needs {needs}, which this Painter build does not have"
    msg += f" ({version})." if version else "."
    if why:
        msg += f" {why}"
    return OpError(msg, kind="unsupported")


def _missing_painter_api(exc: BaseException) -> str | None:
    """The dotted name of the Painter API an AttributeError / ImportError is about, or None
    when the error has nothing to do with a missing Painter API."""
    if isinstance(exc, ImportError):
        name = getattr(exc, "name", None) or ""
        if not name.lstrip("_").startswith("substance_painter"):
            return None
        part = getattr(exc, "name_from", None)  # "from x import y" (3.12+)
        return f"{name}.{part}" if part else name
    obj = getattr(exc, "obj", None)
    attr = getattr(exc, "name", None)
    if obj is None or not attr:
        return None
    if isinstance(obj, type):
        owner = getattr(obj, "__module__", "") or ""
        label = f"{owner}.{obj.__qualname__}"
    elif type(obj).__name__ == "module":
        owner = getattr(obj, "__name__", "") or ""
        label = owner
    else:
        return None  # an attribute missing on an instance is a bug or bad input, not the build
    if not owner.lstrip("_").startswith("substance_painter"):
        return None
    return f"{label}.{attr}"


#: op name -> accepted parameter names (see paramcheck); ops absent or None are not checked.
#: Kept across importlib.reload like _GUARD (ops.py refills it when it is reloaded).
_KNOWN: dict[str, Any] = globals().get("_KNOWN", {})


def set_known_params(known: dict[str, Any]) -> None:
    _KNOWN.clear()
    _KNOWN.update(known)


def op_names() -> list[str]:
    return sorted(_OPS)


def require(params: dict[str, Any], key: str) -> Any:
    """Fetch a required parameter or raise a caller-facing error."""
    if key not in params:
        raise OpError(f"Missing required parameter {key!r}", kind="bad_params")
    return params[key]
