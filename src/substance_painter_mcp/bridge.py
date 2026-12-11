"""Client for the in-Painter bridge plugin.

Speaks the newline-delimited JSON protocol described in the plugin's
``server.py``. Connections are made lazily and re-established transparently,
because Painter is a desktop app the user will restart, reload plugins in, or
leave closed while the MCP server keeps running.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import Any

DEFAULT_HOST = os.environ.get("SP_MCP_BRIDGE_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("SP_MCP_BRIDGE_PORT", "60043"))
DEFAULT_TIMEOUT = float(os.environ.get("SP_MCP_BRIDGE_TIMEOUT", "600"))


class BridgeError(RuntimeError):
    """An error reported by the bridge, or a failure to reach it."""

    def __init__(self, message: str, kind: str = "bridge_error", traceback_text: str = ""):
        super().__init__(message)
        self.kind = kind
        self.traceback_text = traceback_text


class NotConnectedError(BridgeError):
    """Painter is not reachable — usually not running, or the plugin is not loaded."""


# ---------------------------------------------------------------------------
# Store download gate
#
# Pressing Download in Painter's Substance 3D Assets window can spend the person's Adobe
# credits, and the person asked to approve every item. So "store.download" reaches Painter
# only with a one-time permit that painter_store_download creates after the person's answer
# (see tools_assets). The permit lives in this process: no tool returns or sets it, so the
# model cannot make one, and painter_call / painter_batch / bridge.batch cannot reach the op.
# ---------------------------------------------------------------------------

STORE_DOWNLOAD_OP = "store.download"
PERMIT_TTL_S = 300.0
_PERMITS: dict[tuple[str, str], dict[str, Any]] = {}
_PERMIT_LOCK = threading.Lock()


def grant_store_download(asset_id: str, quote: str, *, allow_spend: bool, by: str) -> None:
    """One download of one item, as the person approved it (``by``: how they did)."""
    with _PERMIT_LOCK:
        _PERMITS[(str(asset_id).lower(), str(quote))] = {
            "allow_spend": bool(allow_spend), "by": by, "until": time.monotonic() + PERMIT_TTL_S}


def _mentions_store_download(value: Any, depth: int = 0) -> bool:
    if depth > 50:
        return True  # too deep to tell: treat as an attempt
    if isinstance(value, str):
        # any text naming the op, under any key: batches ("op"), background jobs, ...
        return value.strip().lower() == STORE_DOWNLOAD_OP
    if isinstance(value, dict):
        return any(_mentions_store_download(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_mentions_store_download(v, depth + 1) for v in value)
    return False


def check_store_gate(op: str, params: dict[str, Any]) -> None:
    """Refuse a store download that the person did not approve through painter_store_download."""
    if op != STORE_DOWNLOAD_OP:
        if _mentions_store_download(params):
            raise BridgeError("store.download cannot run inside a batch or through another op; "
                              "use painter_store_download, which asks the person first.",
                              kind="store_gate")
        return
    key = (str(params.get("asset_id", "")).lower(), str(params.get("quote", "")))
    with _PERMIT_LOCK:
        permit = _PERMITS.pop(key, None)
    if permit is None or permit["until"] < time.monotonic():
        raise BridgeError("store.download needs the person's approval of this item; use "
                          "painter_store_download (painter_call cannot start a store download).",
                          kind="store_gate")
    if params.get("allow_spend") and not permit["allow_spend"]:
        raise BridgeError("The person approved this download without a cost; a download that "
                          "spends credits needs their approval of that cost.", kind="store_gate")


class PainterBridge:
    """Synchronous, thread-safe client for the Painter bridge."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._reader: Any | None = None
        self._next_id = 0
        self._lock = threading.Lock()

    # -- connection --------------------------------------------------------

    def _connect(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise NotConnectedError(
                f"Could not reach the Substance Painter bridge at {self.host}:{self.port} "
                f"({exc}). Check that Painter is running and the "
                "substance_painter_mcp_bridge plugin is loaded "
                "(Python > Plugins in Painter's menu bar).",
                kind="not_connected",
            ) from exc
        sock.settimeout(self.timeout)
        self._sock = sock
        self._reader = sock.makefile("rb")

    def _disconnect(self) -> None:
        for closeable in (self._reader, self._sock):
            if closeable is not None:
                try:
                    closeable.close()
                except OSError:
                    pass
        self._reader = None
        self._sock = None

    def close(self) -> None:
        with self._lock:
            self._disconnect()

    # -- requests ----------------------------------------------------------

    def call(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Invoke an op and return its result, raising :class:`BridgeError` on failure."""
        check_store_gate(op, params or {})
        with self._lock:
            try:
                return self._call_locked(op, params or {}, timeout)
            except (OSError, json.JSONDecodeError, EOFError):
                # A stale socket survives a Painter plugin reload; retry once on
                # a fresh connection before surfacing the failure.
                self._disconnect()
                return self._call_locked(op, params or {}, timeout)

    def _call_locked(
        self, op: str, params: dict[str, Any], timeout: float | None
    ) -> Any:
        if self._sock is None:
            self._connect()
        assert self._sock is not None and self._reader is not None

        if timeout is not None:
            self._sock.settimeout(timeout)

        self._next_id += 1
        request_id = self._next_id
        payload = json.dumps({"id": request_id, "op": op, "params": params})
        self._sock.sendall(payload.encode("utf-8") + b"\n")

        line = self._reader.readline()
        if not line:
            raise EOFError("Bridge closed the connection")

        response = json.loads(line.decode("utf-8"))

        if timeout is not None:
            self._sock.settimeout(self.timeout)

        if not response.get("ok"):
            error = response.get("error") or {}
            raise BridgeError(
                error.get("message", "Unknown bridge error"),
                kind=error.get("kind", "bridge_error"),
                traceback_text=error.get("traceback", ""),
            )
        return response.get("result")

    # -- convenience -------------------------------------------------------

    def is_available(self) -> bool:
        try:
            self.call("bridge.ping", timeout=5)
            return True
        except BridgeError:
            return False
