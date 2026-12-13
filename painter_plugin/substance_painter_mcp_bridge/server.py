"""Qt TCP server hosting the bridge inside Substance 3D Painter.

Wire protocol is newline-delimited JSON, one object per line, in both
directions:

    request   {"id": 1, "op": "project.info", "params": {}}
    response  {"id": 1, "ok": true, "result": {...}}
    error     {"id": 1, "ok": false, "error": {"kind": "...", "message": "..."}}

Newline framing keeps the client trivial and is safe because ``json.dumps``
escapes newlines inside strings, so a serialised response never contains a raw
newline of its own.

A line that is not a JSON object closes the connection (see ``framing.py``): a web
page can reach this loopback port with an HTTP request, and its body must never be
read as a request.

Every connection gets its own ``policy.Session``: it starts at the plugin's base policy
(``SP_MCP_BRIDGE_EXEC`` / ``_READ_ROOTS`` / ``_WRITE_ROOTS``) and the client can only tighten
it (``bridge.restrict``). Each request runs under its connection's session, and the guard
in ``registry.dispatch`` checks exec mode and file paths against it.
"""

from __future__ import annotations

import json
import os
import traceback
from typing import Any

import substance_painter.logging as splog
from PySide6 import QtCore, QtNetwork

from . import (
    ops,  # noqa: F401  (import registers the ops)
    policy,
    registry,
    sinks,
)
from .framing import FramingError, parse_request
from .registry import OpError, dispatch, op_names

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 60043

#: Guard against a malformed or hostile client buffering us out of memory.
MAX_LINE_BYTES = 32 * 1024 * 1024

_LOG_CHANNEL = "substance-painter-mcp"

_server: BridgeServer | None = None


def _log(message: str) -> None:
    splog.info(f"[{_LOG_CHANNEL}] {message}")


def _log_warning(message: str) -> None:
    splog.warning(f"[{_LOG_CHANNEL}] {message}")


def _log_error(message: str) -> None:
    splog.error(f"[{_LOG_CHANNEL}] {message}")


#: OpError kinds that refuse a request on safety grounds. They get one info line in Painter's
#: log (no traceback), so the person at Painter can see what was refused. Every other OpError
#: (bad parameters, unknown names, the caller's own python.exec code failing, Painter
#: reporting that it could not do something) is the caller's to handle and is not logged.
#: Only exceptions that are not OpErrors (a bug in an op) are logged as errors, with the
#: traceback.
REFUSAL_KINDS = frozenset({"sandbox_refused", "path_denied", "exec_disabled", "bad_policy"})


def _first_line(text: str, limit: int = 300) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[:limit] + "..."


class BridgeServer(QtCore.QObject):
    """Accepts loopback connections and dispatches ops on the main thread."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, parent=None):
        super().__init__(parent)
        self._host = host
        self._port = port
        self._server = QtNetwork.QTcpServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        self._buffers: dict[QtNetwork.QTcpSocket, bytearray] = {}
        self._sessions: dict[QtNetwork.QTcpSocket, policy.Session] = {}

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        address = QtNetwork.QHostAddress(self._host)
        if not self._server.listen(address, self._port):
            raise RuntimeError(
                f"Could not listen on {self._host}:{self._port}: "
                f"{self._server.errorString()}"
            )
        _log(f"listening on {self._host}:{self._port} ({len(op_names())} ops)")

    def stop(self) -> None:
        for socket in list(self._buffers):
            socket.disconnectFromHost()
            socket.deleteLater()
        self._buffers.clear()
        self._sessions.clear()
        if self._server.isListening():
            self._server.close()
        _log("stopped")

    # -- connection handling ----------------------------------------------

    def _on_new_connection(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            self._buffers[socket] = bytearray()
            self._sessions[socket] = policy.Session(policy.base())
            socket.readyRead.connect(lambda s=socket: self._on_ready_read(s))
            socket.disconnected.connect(lambda s=socket: self._on_disconnected(s))
            _log("client connected")

    def _on_disconnected(self, socket: QtNetwork.QTcpSocket) -> None:
        self._buffers.pop(socket, None)
        self._sessions.pop(socket, None)
        socket.deleteLater()
        _log("client disconnected")

    def _on_ready_read(self, socket: QtNetwork.QTcpSocket) -> None:
        buffer = self._buffers.get(socket)
        if buffer is None:
            return
        buffer.extend(bytes(socket.readAll()))

        while True:
            newline = buffer.find(b"\n")
            if newline == -1:
                if len(buffer) > MAX_LINE_BYTES:
                    _log_warning("request exceeded max line size; dropping client")
                    socket.disconnectFromHost()
                break
            line = bytes(buffer[:newline])
            del buffer[: newline + 1]
            if not line.strip():
                continue
            try:
                request = parse_request(line)
            except FramingError as exc:
                # Not one of our clients (likely an HTTP request from a web page): answer,
                # then drop it before any later line, such as a request body, is read.
                _log_warning(f"dropping client: {exc}")
                self._send(socket, {"id": None, "ok": False,
                                    "error": {"kind": "bad_request", "message": str(exc)}})
                buffer.clear()
                socket.disconnectFromHost()
                break
            self._handle_request(socket, request)

    # -- dispatch ----------------------------------------------------------

    def _handle_request(self, socket: QtNetwork.QTcpSocket, request: dict[str, Any]) -> None:
        request_id: Any = None
        try:
            request_id = request.get("id")
            name = request.get("op")
            if not isinstance(name, str):
                raise OpError("Request field 'op' must be a string", kind="bad_request")
            params = request.get("params") or {}
            if not isinstance(params, dict):
                raise OpError("Request field 'params' must be an object", kind="bad_request")

            session = self._sessions.get(socket) or policy.Session(policy.base())
            with policy.active(session):
                result = dispatch(name, params)
            self._send(socket, {"id": request_id, "ok": True, "result": result})

        except OpError as exc:
            error: dict[str, Any] = {"kind": exc.kind, "message": str(exc)}
            if getattr(exc, "traceback", ""):
                error["traceback"] = exc.traceback
            if exc.kind in REFUSAL_KINDS:
                _log(f"refused {request.get('op')!r} ({exc.kind}): {_first_line(str(exc))}")
            self._send(socket, {"id": request_id, "ok": False, "error": error})
        except Exception as exc:  # noqa: BLE001 - a bad op must not kill the bridge
            detail = traceback.format_exc()
            _log_error(f"op failed: {detail}")
            self._send(
                socket,
                {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "kind": type(exc).__name__,
                        "message": str(exc),
                        "traceback": detail,
                    },
                },
            )

    def _send(self, socket: QtNetwork.QTcpSocket, payload: dict[str, Any]) -> None:
        if socket.state() != QtNetwork.QAbstractSocket.SocketState.ConnectedState:
            return
        try:
            data = json.dumps(payload, default=str).encode("utf-8")
        except (TypeError, ValueError) as exc:
            data = json.dumps(
                {
                    "id": payload.get("id"),
                    "ok": False,
                    "error": {
                        "kind": "unserialisable_result",
                        "message": f"Result could not be encoded as JSON: {exc}",
                    },
                }
            ).encode("utf-8")
        socket.write(data + b"\n")
        socket.flush()


# -- Painter plugin entry points -------------------------------------------


def _project_dir() -> str | None:
    """The open project's folder, for the "<project>" allowlist token. None for a project
    never saved: Painter reports a project made from a template as being at the template's
    path, and that folder (Painter's own templates) must not become writable."""
    try:
        path = ops.saved_project_path()
        if path:
            return os.path.dirname(os.path.abspath(path))
    except Exception:  # noqa: BLE001
        pass
    return None


def _guard(op_name: str, params: dict[str, Any]) -> None:
    # the "<project>" folder comes from policy.project_dir_lookup (_project_dir), only when a
    # root uses it
    policy.guard(op_name, params, policy.effective())


def configure_policy(env=None) -> policy.Policy:
    """Base policy from Painter's environment; a bad setting fails closed (exec off)."""
    env = os.environ if env is None else env
    try:
        base = policy.from_env(env, "SP_MCP_BRIDGE_", default_exec="full")
    except policy.PolicyError as exc:
        _log_error(f"{exc}; python.exec is turned off until it is fixed")
        try:
            base = policy.from_env({k: v for k, v in env.items() if not k.endswith("EXEC")},
                                   "SP_MCP_BRIDGE_", default_exec="off")
        except policy.PolicyError:
            base = policy.Policy("off")
    policy.set_base(base)
    policy.project_dir_lookup = _project_dir
    registry.set_guard(_guard)
    try:
        sinks.install()
    except Exception as exc:  # noqa: BLE001 - the op-level guard still applies
        _log_error(f"could not install the file checks on Painter's API: {exc}")
    skipped = sinks.skipped()
    _log(f"policy: {base.summary()}; file checks on {len(sinks.installed())} Painter functions"
         + (f" (not available: {', '.join(skipped)})" if skipped else ""))
    return base


def start_plugin() -> None:
    """Called by Painter when the plugin is loaded or reloaded."""
    global _server
    if _server is not None:
        close_plugin()

    configure_policy()
    host = os.environ.get("SP_MCP_BRIDGE_HOST", DEFAULT_HOST)
    port = int(os.environ.get("SP_MCP_BRIDGE_PORT", DEFAULT_PORT))

    server = BridgeServer(host, port)
    try:
        server.start()
    except RuntimeError as exc:
        _log_error(str(exc))
        raise
    ops.connect_events()
    _server = server


def close_plugin() -> None:
    """Called by Painter when the plugin is unloaded or reloaded."""
    global _server
    ops.disconnect_events()
    sinks.uninstall()
    if _server is None:
        return
    _server.stop()
    _server.deleteLater()
    _server = None


if __name__ == "__main__":
    start_plugin()
