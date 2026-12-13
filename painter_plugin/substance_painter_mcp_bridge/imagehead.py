"""What a written texture file really holds, read from its header (no Painter, no Pillow).

Used after an export to check that each file has the bit depth that was asked for: Painter
does not say when it writes another depth, and Pillow is no help in checking, because it
opens a 16-bit RGB or RGBA PNG as 8-bit "RGB" / "RGBA" (only grey 16-bit PNGs keep their
depth there).
"""
from __future__ import annotations

import os
import struct
from typing import Any

_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _png(head: bytes) -> dict[str, Any] | None:
    # signature (8), IHDR length (4), "IHDR", width, height, bit depth, colour type
    if len(head) < 26 or head[12:16] != b"IHDR":
        return None
    depth, ctype = head[24], head[25]
    if ctype not in _PNG_CHANNELS:
        return None
    return {"format": "png", "bit_depth": str(depth), "channels": _PNG_CHANNELS[ctype],
            "palette": ctype == 3}


def _tiff(path: str, head: bytes) -> dict[str, Any] | None:
    end = {b"II": "<", b"MM": ">"}.get(head[:2])
    if end is None:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(struct.unpack(end + "I", head[4:8])[0])
            (count,) = struct.unpack(end + "H", fh.read(2))
            tags: dict[int, tuple[int, int, bytes]] = {}
            for _ in range(min(count, 512)):
                tag, typ, n, raw = struct.unpack(end + "HHI4s", fh.read(12))
                tags[tag] = (typ, n, raw)
            def first(tag: int, default: int) -> int:
                if tag not in tags:
                    return default
                typ, n, raw = tags[tag]
                size = 2 if typ == 3 else 4
                if n * size > 4:                         # values stored elsewhere
                    fh.seek(struct.unpack(end + "I", raw)[0])
                    raw = fh.read(size)
                return struct.unpack(end + ("H" if size == 2 else "I"), raw[:size])[0]
            bits = first(258, 1)
            fmt = first(339, 1)                         # SampleFormat: 3 = IEEE float
            spp = first(277, 1)
    except (OSError, struct.error):
        return None
    return {"format": "tiff", "bit_depth": f"{bits}f" if fmt == 3 else str(bits), "channels": spp}


def _exr(path: str) -> dict[str, Any] | None:
    """The pixel type of the channels in an OpenEXR header (0 uint, 1 half, 2 float)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(65536)
    except OSError:
        return None
    i, types = 8, []
    while i < len(data) and data[i] != 0:
        j = data.index(b"\0", i)
        name = data[i:j]
        k = data.index(b"\0", j + 1)
        typ = data[j + 1:k]
        (size,) = struct.unpack("<i", data[k + 1:k + 5])
        value = data[k + 5:k + 5 + size]
        if name == b"channels" and typ == b"chlist":
            p = 0
            while p < len(value) and value[p] != 0:
                q = value.index(b"\0", p)
                types.append(struct.unpack("<i", value[q + 1:q + 5])[0])
                p = q + 1 + 16
            break
        i = k + 5 + size
    if not types:
        return None
    depth = {0: "32", 1: "16f", 2: "32f"}.get(max(types))
    return {"format": "exr", "bit_depth": depth, "channels": len(types)} if depth else None


def read(path: str) -> dict[str, Any] | None:
    """{"format", "bit_depth" ("8", "16", "16f", "32f"), "channels"} of a PNG, TIFF or EXR
    file, or None when the file is another format or its header cannot be read."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
    except OSError:
        return None
    try:
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return _png(head)
        if head[:4] in (b"II*\0", b"MM\0*"):
            return _tiff(path, head)
        if head.startswith(b"\x76\x2f\x31\x01"):
            return _exr(path)
    except (ValueError, IndexError, struct.error):
        return None
    return None


def check(files: list[tuple[str, str | None]]) -> dict[str, Any]:
    """Compare written files with the bit depth asked for each ([(path, asked or None)]).

    Returns {"checked": n, "mismatches": [{"file", "asked", "written"}], "warnings": [...],
    "note": ...}: a file is only compared when its header can be read and a depth was asked."""
    checked, bad, colour16 = 0, [], False
    for path, asked in files:
        got = read(path)
        if got is None:
            continue
        if got["format"] == "png" and got["bit_depth"] == "16" and got["channels"] >= 3:
            colour16 = True
        if not asked:
            continue
        checked += 1
        if str(asked) != got["bit_depth"]:
            bad.append({"file": path, "asked": str(asked), "written": got["bit_depth"]})
    out: dict[str, Any] = {"checked": checked, "mismatches": bad}
    if bad:
        names = ", ".join(f"{os.path.basename(b['file'])} ({b['written']} bit, asked "
                          f"{b['asked']})" for b in bad[:8])
        more = f" and {len(bad) - 8} more" if len(bad) > 8 else ""
        out["warnings"] = [f"Painter wrote {len(bad)} file(s) at another bit depth than asked: "
                           f"{names}{more}."]
    if colour16:
        out["note"] = ("16-bit colour PNGs: Pillow opens them as 8-bit 'RGB' / 'RGBA'; read them "
                       "with OpenCV (IMREAD_UNCHANGED) or imageio to keep 16 bits.")
    return out
