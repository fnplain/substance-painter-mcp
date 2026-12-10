"""Safe pixel access to QImages inside Painter.

Never read QImage memory directly (``bytes(img.constBits())``, ``bits()``, ``scanLine()``):
that preceded a Painter crash on its main thread (benchmark/ERRORS.md, round 2). Pixels
are copied through Qt's own PPM writer into a QByteArray instead: one owned copy,
3 bytes per pixel in R, G, B order. tests/test_regressions.py fails if a raw read returns.
"""
from __future__ import annotations


def parse_ppm(data: bytes) -> tuple[int, int, bytes]:
    """(width, height, rgb bytes) of a binary PPM (P6, maxval 255)."""
    toks, i, n = [], 0, len(data)
    while len(toks) < 4:
        while i < n and data[i:i + 1].isspace():
            i += 1
        if i < n and data[i:i + 1] == b"#":
            while i < n and data[i:i + 1] not in (b"\n", b"\r"):
                i += 1
            continue
        j = i
        while j < n and not data[j:j + 1].isspace():
            j += 1
        if j == i:
            raise ValueError("truncated PPM header")
        toks.append(data[i:j])
        i = j
    if toks[0] != b"P6" or int(toks[3]) != 255:
        raise ValueError(f"unsupported PPM {toks[0]!r} maxval {toks[3]!r}")
    w, h = int(toks[1]), int(toks[2])
    body = data[i + 1:i + 1 + w * h * 3]
    if len(body) != w * h * 3:
        raise ValueError("truncated PPM body")
    return w, h, body


def rgb_bytes(img) -> tuple[bytes, int]:
    """(rgb bytes, bytes per line) for a QImage; pixel (x, y) starts at y * bpl + 3 * x."""
    from PySide6 import QtCore

    ba = QtCore.QByteArray()
    buf = QtCore.QBuffer(ba)
    buf.open(QtCore.QIODevice.WriteOnly)
    ok = img.save(buf, "PPM")
    buf.close()
    if not ok:
        raise RuntimeError("could not copy image pixels (PPM writer refused)")
    w, h, body = parse_ppm(bytes(ba.data()))
    if (w, h) != (img.width(), img.height()):
        raise RuntimeError("image size changed while copying pixels")
    return body, 3 * w
