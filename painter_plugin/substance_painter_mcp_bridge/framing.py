"""Parse one request line from a bridge client, and decide when to drop the client.

Kept free of Qt and ``substance_painter`` imports so it can be tested outside Painter.

Why a bad line closes the connection: the bridge listens on loopback, and a web page in
the user's browser can send an HTTP request to ``http://127.0.0.1:<port>/``. The request
line and headers are not JSON, but its body could hold a JSON line, and a server that
skips bad lines and carries on would then run that body as a request (``python.exec``
runs any code). A real client only ever sends JSON objects, so the first line that is
not one ends the connection before anything after it is read.
"""

from __future__ import annotations

import json
from typing import Any


class FramingError(ValueError):
    """The line is not a JSON request object; the client must be dropped."""


def parse_request(line: bytes) -> dict[str, Any]:
    """Return the request object on ``line``, or raise :class:`FramingError`."""
    stripped = line.strip()
    if not stripped.startswith(b"{"):
        # An HTTP request line ("POST / HTTP/1.1") or anything else that is not ours.
        raise FramingError("request is not a JSON object; closing the connection")
    try:
        request = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FramingError(f"request is not valid JSON ({exc}); closing the connection") from exc
    if not isinstance(request, dict):
        raise FramingError("request is not a JSON object; closing the connection")
    return request
