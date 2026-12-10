"""Protocol tests for the bridge client.

These run against a fake NDJSON server rather than Substance Painter, so the
framing, error mapping and reconnect behaviour can be tested without the
application installed.
"""

from __future__ import annotations

import json
import socket
import threading

import pytest

from substance_painter_mcp.bridge import BridgeError, NotConnectedError, PainterBridge


class FakeBridgeServer:
    """Minimal newline-delimited JSON server mimicking the Painter plugin."""

    def __init__(self, handler):
        self.handler = handler
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.requests = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._running = True

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._running = False
        self.sock.close()

    def _serve(self):
        while self._running:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn, conn.makefile("rb") as reader:
            for line in reader:
                if not line.strip():
                    continue
                request = json.loads(line.decode())
                self.requests.append(request)
                response = self.handler(request)
                if response is None:  # simulate the server hanging up
                    return
                conn.sendall(json.dumps(response).encode() + b"\n")


def ok(request, result):
    return {"id": request["id"], "ok": True, "result": result}


def test_call_returns_result():
    with FakeBridgeServer(lambda r: ok(r, {"pong": True})) as server:
        bridge = PainterBridge(port=server.port, timeout=5)
        assert bridge.call("bridge.ping") == {"pong": True}
        assert server.requests[0]["op"] == "bridge.ping"
        bridge.close()


def test_params_are_forwarded():
    with FakeBridgeServer(lambda r: ok(r, r["params"])) as server:
        bridge = PainterBridge(port=server.port, timeout=5)
        assert bridge.call("layers.get", {"uid": 7}) == {"uid": 7}
        bridge.close()


def test_error_response_raises_bridge_error():
    def handler(request):
        return {
            "id": request["id"],
            "ok": False,
            "error": {"kind": "no_project", "message": "No project is open."},
        }

    with FakeBridgeServer(handler) as server:
        bridge = PainterBridge(port=server.port, timeout=5)
        with pytest.raises(BridgeError) as excinfo:
            bridge.call("project.info")
        assert excinfo.value.kind == "no_project"
        bridge.close()


def test_ids_increment_across_calls():
    with FakeBridgeServer(lambda r: ok(r, None)) as server:
        bridge = PainterBridge(port=server.port, timeout=5)
        bridge.call("a")
        bridge.call("b")
        assert [r["id"] for r in server.requests] == [1, 2]
        bridge.close()


def test_unreachable_bridge_raises_not_connected():
    # Port 1 is reserved and nothing will be listening on it.
    bridge = PainterBridge(port=1, timeout=2)
    with pytest.raises(NotConnectedError):
        bridge.call("bridge.ping")


def test_reconnects_after_server_hangs_up():
    """A Painter plugin reload drops the socket; the next call must recover."""
    state = {"first": True}

    def handler(request):
        if state["first"]:
            state["first"] = False
            return None  # close without responding, like a reloaded plugin
        return ok(request, {"recovered": True})

    with FakeBridgeServer(handler) as server:
        bridge = PainterBridge(port=server.port, timeout=5)
        assert bridge.call("bridge.ping") == {"recovered": True}
        bridge.close()


def test_is_available_is_false_when_unreachable():
    assert PainterBridge(port=1, timeout=2).is_available() is False
