"""The bridge drops any client whose line is not a JSON request object.

This is what stops a web page from reaching the bridge: a browser can send an HTTP request
to the loopback port, and its body may hold a JSON line, but the request line comes first
and is never JSON, so the connection closes before the body is read.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"
spec = importlib.util.spec_from_file_location("_bridge_framing", BRIDGE / "framing.py")
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)


def test_a_request_object_parses():
    req = F.parse_request(b'{"id": 1, "op": "project.info", "params": {}}\r')
    assert req == {"id": 1, "op": "project.info", "params": {}}


def test_a_browser_request_is_refused_on_its_first_line():
    body = b'{"id": 1, "op": "python.exec", "params": {"code": "print(1)"}}'
    http = (
        b"POST / HTTP/1.1\r\nHost: 127.0.0.1:60043\r\nContent-Type: text/plain\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body + b"\n"
    )
    first = http.split(b"\n", 1)[0]
    with pytest.raises(F.FramingError):
        F.parse_request(first)


@pytest.mark.parametrize("line", [
    b"GET / HTTP/1.1",
    b"Host: 127.0.0.1:60043",
    b"not json",
    b'["op", "python.exec"]',
    b'"just a string"',
    b"{broken json",
    b"\xff\xfe{}",
])
def test_anything_but_a_json_object_is_refused(line):
    with pytest.raises(F.FramingError):
        F.parse_request(line)
