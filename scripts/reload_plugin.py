#!/usr/bin/env python3
"""Hot-reload the bridge plugin inside a running Substance Painter.

Saves a Painter restart during development. Reinstall the plugin files first
(or install with --link so they are already in place), then run this.

The reload is scheduled on a Qt timer rather than run inline: reloading tears
down the very TCP server that is handling this request, so it has to happen
after the response has been sent.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from substance_painter_mcp.bridge import BridgeError, PainterBridge  # noqa: E402

RELOAD_SNIPPET = """
from PySide6 import QtCore
import importlib, substance_painter_plugins

def _reload():
    module = importlib.import_module("substance_painter_mcp_bridge")
    substance_painter_plugins.reload_plugin(module)

QtCore.QTimer.singleShot(200, _reload)
result = "scheduled"
"""


def main() -> int:
    bridge = PainterBridge()
    try:
        before = len(bridge.call("bridge.ping", timeout=10)["ops"])
    except BridgeError as exc:
        print(f"Bridge not reachable: {exc}")
        return 1

    bridge.call("python.exec", {"code": RELOAD_SNIPPET})
    bridge.close()
    print(f"Reload scheduled (was {before} ops). Waiting for the bridge to come back...")

    deadline = time.time() + 30
    while time.time() < deadline:
        time.sleep(1.0)
        probe = PainterBridge()
        try:
            after = len(probe.call("bridge.ping", timeout=5)["ops"])
        except BridgeError:
            continue
        finally:
            probe.close()
        print(f"Bridge is back with {after} ops.")
        return 0

    print("Bridge did not come back within 30s - check Painter's log window.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
