"""Images of one layer (bridge op export.layer): mask statistics, and a layer's own colour and
alpha recovered from its renders over black and over white.

Matting must happen in linear space. Painter blends linear values, and a colour channel is
written sRGB-encoded; matting the encoded values under-estimates coverage (a 50 % layer of
black over white encodes to 0.735, which reads as 26 % coverage). ``matte`` decodes first.

A mask is carried into the export through a grey channel (usually Height), and Painter does
not write every channel as is: Height is signed, so a mask of 0 comes out as mid-grey 0.5. The
bridge therefore also exports the same path fed a uniform black and a uniform white mask, and
``calibrate`` / ``decode`` map the written values back (any affine encoding, measured each time,
so the statistics are right whatever the channel does).

numpy and Pillow come with the "surface" extra; without them the tool returns the files and
says the statistics need them.
"""
from __future__ import annotations

import os
import struct
import zlib
from typing import Any

import numpy as np

#: a texel is inside a UV island when its alpha is above this (transparent padding)
ISLAND = 0.5


def srgb_to_linear(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float64)
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)


def linear_to_srgb(v: np.ndarray) -> np.ndarray:
    v = np.clip(np.asarray(v, dtype=np.float64), 0.0, 1.0)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * v ** (1 / 2.4) - 0.055)


def matte(on_black: np.ndarray, on_white: np.ndarray, srgb: bool) -> tuple[np.ndarray, np.ndarray]:
    """A layer's alpha and straight (unpremultiplied) colour from its renders over black and
    over white, values in 0..1, shape (H, W) or (H, W, C).

    Over black a layer gives a*c, over white a*c + (1 - a), so a = 1 - (white - black) and
    c = black / a, all in linear values: ``srgb`` decodes the inputs first and encodes the
    colour again. Several components are averaged for alpha. Returns (alpha (H, W), colour
    shaped like the input; 0 where alpha is 0)."""
    b = np.asarray(on_black, dtype=np.float64)
    w = np.asarray(on_white, dtype=np.float64)
    if b.shape != w.shape:
        raise ValueError(f"the two renders differ in size: {b.shape} and {w.shape}")
    if srgb:
        b, w = srgb_to_linear(b), srgb_to_linear(w)
    diff = w - b
    alpha = np.clip(1.0 - (diff.mean(axis=-1) if diff.ndim == 3 else diff), 0.0, 1.0)
    a = alpha[..., None] if b.ndim == 3 else alpha
    colour = np.where(a > 1e-4, np.clip(b / np.maximum(a, 1e-4), 0.0, 1.0), 0.0)
    if srgb:
        colour = linear_to_srgb(colour)
    return alpha, colour


def mask_stats(value: np.ndarray, islands: np.ndarray | None = None,
               step: float = 0.5 / 255) -> dict[str, Any]:
    """Coverage of a mask over the UV islands (``islands``: boolean, None = every texel):
    mean value, share of texels above 0.5, min, max, and ``uniform`` (max - min within
    ``step``, the precision of the values: every texel holds the same value)."""
    v = np.asarray(value, dtype=np.float64)
    inside = v[islands] if islands is not None and islands.any() else v.ravel()
    if inside.size == 0:
        return {"texels": 0}
    lo, hi = float(inside.min()), float(inside.max())
    return {"coverage": round(float(inside.mean()), 4),
            "painted_fraction": round(float((inside > 0.5).mean()), 4),
            "min": round(lo, 4), "max": round(hi, 4), "uniform": hi - lo <= step,
            "texels": int(inside.size)}


_PNG = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _png_ihdr(data: bytes) -> tuple[int, int] | None:
    """(bit depth, colour type) of PNG bytes, or None for another format."""
    if data[:8] != _PNG or data[12:16] != b"IHDR":
        return None
    return data[24], data[25]


def _with_ihdr(data: bytes, depth: int, ctype: int) -> bytes:
    """The same PNG with another bit depth / colour type in its header (CRC renewed)."""
    ihdr = bytearray(data[16:29])
    ihdr[8], ihdr[9] = depth, ctype
    return data[:8] + _chunk(b"IHDR", bytes(ihdr)) + data[33:]


def _read_la16(data: bytes) -> tuple[np.ndarray, np.ndarray]:
    """A 16-bit grey + alpha PNG at full precision. Pillow reads that type at 8 bit only, but
    its rows are byte for byte those of an 8-bit RGBA PNG of the same width (4 bytes a texel,
    so PNG's row filters see the same neighbours): read it as one, then join the byte pairs."""
    import io

    from PIL import Image

    with Image.open(io.BytesIO(_with_ihdr(data, 8, 6))) as im:
        im.load()
        b = np.asarray(im.convert("RGBA"), dtype=np.uint16)
    grey = (b[..., 0] * 256 + b[..., 1]) / 65535.0
    alpha = (b[..., 2] * 256 + b[..., 3]) / 65535.0
    return grey, alpha


def _write_la16(path: str, grey: np.ndarray, alpha: np.ndarray) -> None:
    """Write a 16-bit grey + alpha PNG (the reverse of _read_la16)."""
    import io

    from PIL import Image

    g = np.round(np.clip(grey, 0, 1) * 65535).astype(np.uint16)
    a = np.round(np.clip(alpha, 0, 1) * 65535).astype(np.uint16)
    rgba = np.dstack([g >> 8, g & 255, a >> 8, a & 255]).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(rgba, "RGBA").save(buf, format="PNG")
    with open(path, "wb") as fh:
        fh.write(_with_ihdr(buf.getvalue(), 16, 4))


def read_grey(path: str) -> tuple[np.ndarray, np.ndarray | None]:
    """(grey values in 0..1, alpha in 0..1 or None) of an image file Pillow can open. 16-bit
    grey, with or without alpha, keeps its precision."""
    from PIL import Image

    with open(path, "rb") as fh:
        head = fh.read(33)
    if _png_ihdr(head) == (16, 4):
        with open(path, "rb") as fh:
            return _read_la16(fh.read())
    with Image.open(path) as im:
        im.load()
        if im.mode in ("I;16", "I;16B", "I;16L", "I"):
            arr = np.asarray(im, dtype=np.float64)
            return np.clip(arr / 65535.0, 0, 1), None
        if im.mode == "F":
            return np.asarray(im, dtype=np.float64), None
        alpha = (np.asarray(im.getchannel("A"), dtype=np.float64) / 255.0
                 if "A" in im.getbands() else None)
        return np.asarray(im.convert("L"), dtype=np.float64) / 255.0, alpha


def _bits(path: str) -> int:
    """8 or 16: the precision of a grey file's values."""
    with open(path, "rb") as fh:
        ih = _png_ihdr(fh.read(33))
    return 16 if ih and ih[0] == 16 else 8


#: the written values of a uniform reference may spread this much (an 8-bit step) and still
#: count as uniform; more means something under the probe leaks into the channel
REF_SPREAD = 1.5 / 255
#: black and white references closer than this: the probe did not carry the mask at all
REF_MIN_RANGE = 0.05


def _island_values(files: list[str]) -> np.ndarray:
    vals = []
    for p in files:
        v, a = read_grey(p)
        inside = (a > ISLAND) if a is not None else np.ones(v.shape, bool)
        vals.append(v[inside] if inside.any() else v.ravel())
    return np.concatenate(vals) if vals else np.zeros(0)


def calibrate(black: list[str], white: list[str]) -> dict[str, Any]:
    """The encoding of the probe channel, measured from the exports of a uniform black (0) and a
    uniform white (1) mask through the same path: {"black": written value of 0, "white": of 1,
    "identity": written as is, "ok"} or {"ok": False, "problem": why}."""
    b, w = _island_values(black), _island_values(white)
    if not b.size or not w.size:
        return {"ok": False, "problem": "the reference exports are missing or empty"}
    out: dict[str, Any] = {"black": round(float(np.median(b)), 6),
                           "white": round(float(np.median(w)), 6)}
    spread = max(float(np.percentile(b, 99) - np.percentile(b, 1)),
                 float(np.percentile(w, 99) - np.percentile(w, 1)))
    if spread > REF_SPREAD:
        return {**out, "ok": False,
                "problem": f"a uniform reference mask was not written uniformly (spread {spread:.4f}): "
                           "layers under the probe leak into the channel"}
    if out["white"] - out["black"] < REF_MIN_RANGE:
        return {**out, "ok": False,
                "problem": "a black and a white reference mask were written alike: the probe "
                           "channel did not carry the mask"}
    out["identity"] = abs(out["black"]) <= 0.5 / 255 and abs(out["white"] - 1) <= 0.5 / 255
    out["ok"] = True
    return out


def decode(raw: np.ndarray, cal: dict[str, Any]) -> np.ndarray:
    """Mask values back from the written ones, with a calibration from ``calibrate``."""
    b, w = float(cal["black"]), float(cal["white"])
    return np.clip((np.asarray(raw, dtype=np.float64) - b) / (w - b), 0.0, 1.0)


def mask_report(files: list[str], calibration: dict[str, Any] | None = None) -> dict[str, Any]:
    """Statistics of a mask written by export.layer (one file per UV tile, merged).
    ``calibration``: {"black": [files], "white": [files]}, the reference exports; without it the
    written values are taken as is and the result says it is not calibrated."""
    cal = None
    if calibration:
        try:
            cal = calibrate(calibration.get("black") or [], calibration.get("white") or [])
        except Exception as exc:  # noqa: BLE001 - unreadable references: uncalibrated
            cal = {"ok": False, "problem": f"could not read the reference exports: {exc}"}
    values, islands = [], []
    for p in files:
        v, a = read_grey(p)
        values.append(v.ravel())
        islands.append((a > ISLAND).ravel() if a is not None else np.ones(v.size, bool))
    raw = np.concatenate(values) if values else np.zeros(0)
    step = 0.5 / 255
    if files:
        step = max(step, 1.0 / (2 ** min(_bits(p) for p in files) - 1))
    if cal and cal["ok"]:
        value = decode(raw, cal)
        step /= cal["white"] - cal["black"]
    else:
        value = raw
    out = mask_stats(value, np.concatenate(islands) if islands else None, step)
    out["step"] = round(step, 6)
    if cal is None:
        out["calibrated"] = False
        out["warning"] = ("no reference exports: the values are the file's as written, and the "
                          "channel carrying the mask may encode them (Height writes 0 as 0.5)")
    elif not cal["ok"]:
        out["calibrated"] = False
        out["warning"] = f"calibration failed, the values are the file's as written: {cal['problem']}"
        out["encoding"] = cal
    else:
        out["calibrated"] = True
        out["encoding"] = {k: cal[k] for k in ("black", "white", "identity")}
    if not any(i.size and not i.all() for i in islands):
        out["note"] = "no UV-island alpha in the file: statistics cover every texel"
    return out


def decode_files(files: list[str], cal: dict[str, Any]) -> list[str]:
    """Rewrite mask PNGs with decoded values (same bit depth, alpha kept). Returns the files
    rewritten; other formats are left as written."""
    from PIL import Image

    done = []
    for p in files:
        with open(p, "rb") as fh:
            ih = _png_ihdr(fh.read(33))
        if ih is None or ih[1] not in (0, 4):
            continue
        v, a = read_grey(p)
        m = decode(v, cal)
        if ih[0] == 16 and a is not None:
            _write_la16(p, m, a)
        elif ih[0] == 16:
            Image.fromarray(np.round(m * 65535).astype(np.uint16), "I;16").save(p)
        else:
            g8 = np.round(m * 255).astype(np.uint8)
            if a is not None:
                Image.fromarray(np.dstack([g8, np.round(a * 255).astype(np.uint8)]), "LA").save(p)
            else:
                Image.fromarray(g8, "L").save(p)
        done.append(p)
    return done


def read_colour(path: str) -> tuple[np.ndarray, np.ndarray | None]:
    """(RGB or grey values in 0..1, alpha or None) of an 8-bit render."""
    from PIL import Image

    with Image.open(path) as im:
        im.load()
        bands = im.getbands()
        alpha = (np.asarray(im.getchannel("A"), dtype=np.float64) / 255.0
                 if "A" in bands else None)
        if set(bands) <= {"L", "A"}:
            return np.asarray(im.convert("L"), dtype=np.float64) / 255.0, alpha
        return np.asarray(im.convert("RGB"), dtype=np.float64) / 255.0, alpha


def channel_levels(black: list[str], white: list[str], srgb: bool) -> dict[str, Any]:
    """How a channel writes 0 and 1, from renders of the matte alone (export.layer part
    "content", ``ref_black`` / ``ref_white``): linear values per component (after sRGB decoding
    for a colour channel). {"black", "white" (lists), "identity", "ok"} or {"ok": False,
    "problem"}."""
    levels = []
    for files in (black, white):
        vals = []
        for p in files:
            v, a = read_colour(p)
            inside = (a > ISLAND) if a is not None else np.ones(v.shape[:2], bool)
            vals.append(v[inside] if inside.any() else v.reshape(-1, *v.shape[2:]))
        if not vals:
            return {"ok": False, "problem": "the reference renders are missing"}
        v = np.concatenate(vals)
        v = v.reshape(len(v), -1)
        spread = float((np.percentile(v, 99, axis=0) - np.percentile(v, 1, axis=0)).max())
        if spread > REF_SPREAD:
            return {"ok": False, "problem": f"the matte alone was not written uniformly (spread "
                                            f"{spread:.4f}): something else shows in the channel"}
        med = np.median(v, axis=0)
        levels.append(srgb_to_linear(med) if srgb else med)
    b, w = levels
    out = {"black": [round(float(x), 4) for x in b], "white": [round(float(x), 4) for x in w]}
    if float((w - b).min()) < REF_MIN_RANGE:
        return {**out, "ok": False, "problem": "black and white mattes were written alike: the "
                                               "channel does not show the matte"}
    out["identity"] = bool(np.abs(b).max() <= 0.5 / 255 and np.abs(w - 1).max() <= 0.5 / 255)
    out["ok"] = True
    return out


def content_report(channels: list[dict[str, Any]], out_dir: str, stem: str) -> dict[str, Any]:
    """Matte each channel's black / white renders (export.layer part="content") into PNGs with
    straight alpha in ``out_dir``: RGBA for colour channels, grey + alpha otherwise. The renders
    are first mapped through the channel's measured levels (``ref_black`` / ``ref_white``, the
    matte alone), so a channel that writes 0 and 1 as other values (Height: 0 as 0.5) mattes
    right. Returns {"files": [...], "channels": {name: stats}}."""
    from PIL import Image

    os.makedirs(out_dir, exist_ok=True)
    files, stats = [], {}
    for c in channels:
        blacks, whites = sorted(c.get("black") or []), sorted(c.get("white") or [])
        if not blacks or len(blacks) != len(whites):
            stats[c["channel"]] = {"error": "the renders over black and white are missing"}
            continue
        srgb = c.get("encoding") == "srgb"
        if c.get("ref_black") and c.get("ref_white"):
            try:
                cal = channel_levels(c["ref_black"], c["ref_white"], srgb)
            except Exception as exc:  # noqa: BLE001 - unreadable references: uncalibrated
                cal = {"ok": False, "problem": f"could not read the reference renders: {exc}"}
        else:
            cal = {"ok": False, "problem": "no reference renders (they failed, or an older "
                                           "plugin): the written values are taken as 0..1"}
        alphas, isles = [], []
        for pb, pw in zip(blacks, whites, strict=True):
            b, ab = read_colour(pb)
            w, _ = read_colour(pw)
            if srgb:
                b, w = srgb_to_linear(b), srgb_to_linear(w)
            if cal["ok"] and not cal["identity"]:
                lo, hi = np.asarray(cal["black"]), np.asarray(cal["white"])
                if b.ndim == 2:
                    lo, hi = lo.mean(), hi.mean()
                b, w = (np.clip((x - lo) / (hi - lo), 0.0, 1.0) for x in (b, w))
            alpha, colour = matte(b, w, False)
            if srgb:
                colour = linear_to_srgb(colour)
            inside = ab > ISLAND if ab is not None else np.ones(alpha.shape, bool)
            alpha = np.where(inside, alpha, 0.0)
            a8 = np.round(alpha * 255).astype(np.uint8)
            c8 = np.round(np.clip(colour, 0, 1) * 255).astype(np.uint8)
            if c8.ndim == 3:
                img = Image.fromarray(np.dstack([c8, a8]), "RGBA")
            else:
                img = Image.fromarray(np.dstack([c8, a8]), "LA")
            name = os.path.basename(pb).replace("_on_black", "")
            name = os.path.splitext(name)[0] + ".png"
            path = os.path.join(out_dir, name)
            img.save(path)
            files.append(path)
            alphas.append(alpha[inside])
            isles.append(inside)
        a = np.concatenate(alphas) if alphas else np.zeros(0)
        st: dict[str, Any] = ({"coverage": round(float(a.mean()), 4),
                               "covered_fraction": round(float((a > 0.5).mean()), 4),
                               "alpha_min": round(float(a.min()), 4),
                               "alpha_max": round(float(a.max()), 4)} if a.size else {"texels": 0})
        st["calibrated"] = bool(cal["ok"])
        if cal["ok"]:
            lo, hi = cal["black"], cal["white"]
            st["encoding"] = {"black": round(sum(lo) / len(lo), 4),
                              "white": round(sum(hi) / len(hi), 4), "identity": cal["identity"]}
        else:
            st["warning"] = f"not calibrated: {cal['problem']}"
        stats[c["channel"]] = st
    return {"files": files, "channels": stats}
