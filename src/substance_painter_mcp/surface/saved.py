"""Keep the layer documents inside the Painter project (.spp metadata).

A painted layer is only an image in Painter; the document that made it (lines, text,
decals, wear settings) lives in the MCP server and is gone after a restart. Saving it in
the project's metadata lets any later session read it back, edit one layer and re-send it.

Lines drawn on views (traces) are stored as the 3D chains they resolved to, since the views
do not survive a restart. Files a document points to (chains JSON, decal images) are stored
once each under their own key, compressed and de-duplicated by content, and written back to
disk when the document is read.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import tempfile
import zlib

CONTEXT = "claude_surface"
FILE_PREFIX = "file:"
SAVED_PREFIX = "saved:"
_FILE_KEYS = {"chains": ("curves", "band", "rivets"), "image": ("decal",)}


def _round(x, nd=4):
    if isinstance(x, float):
        return round(x, nd)
    if isinstance(x, list):
        return [_round(v, nd) for v in x]
    if isinstance(x, dict):
        return {k: _round(v, nd) for k, v in x.items()}
    return x


def _walk(expr, base_dir, files):
    if isinstance(expr, list):
        return [_walk(e, base_dir, files) for e in expr]
    if not isinstance(expr, dict):
        return expr
    out = {}
    for k, v in expr.items():
        if k == "project" and isinstance(v, dict):          # back to the documented spelling
            v = dict(v)
            k, v = "reference", {"ref_id": v.pop("ref", None), **v}
        if isinstance(v, dict):
            v = dict(v)
            for field, ops in _FILE_KEYS.items():
                if k in ops and isinstance(v.get(field), str) and not v[field].startswith(SAVED_PREFIX):
                    path = v[field] if os.path.isabs(v[field]) else os.path.join(base_dir, v[field])
                    if os.path.isfile(path):
                        data = open(path, "rb").read()
                        key = hashlib.blake2b(data, digest_size=10).hexdigest() + os.path.splitext(path)[1]
                        files[key] = data
                        v[field] = SAVED_PREFIX + key
            if isinstance(v.get("chains"), list):
                v["chains"] = _round(v["chains"])
        out[k] = _walk(v, base_dir, files)
    return out


def storable(doc: dict, base_dir: str = ".") -> tuple[dict, dict[str, bytes]]:
    """(document to save, {file key: bytes}) for a resolved layer document."""
    files: dict[str, bytes] = {}
    out = {k: v for k, v in doc.items() if k != "layers"}
    out["layers"] = [_walk(copy.deepcopy(L), base_dir, files) for L in doc.get("layers", [])]
    return out, files


def merge(saved: dict | None, new: dict) -> dict:
    """Layers by name: a re-sent layer replaces the saved one in place, new layers go on top
    in the order sent. Document-level keys from ``new`` win."""
    if not saved:
        return new
    out = {**{k: v for k, v in saved.items() if k != "layers"}, **{k: v for k, v in new.items() if k != "layers"}}
    layers = list(saved.get("layers", []))
    index = {L.get("name"): i for i, L in enumerate(layers)}
    for L in new.get("layers", []):
        i = index.get(L.get("name"))
        if i is None:
            index[L.get("name")] = len(layers)
            layers.append(L)
        else:
            layers[i] = L
    out["layers"] = layers
    return out


def remove(saved: dict, names) -> tuple[dict, list[str]]:
    """(document without the layers called ``names``, the names that were in it)."""
    names = set(names)
    kept = [L for L in saved.get("layers", []) if L.get("name") not in names]
    gone = [L.get("name") for L in saved.get("layers", []) if L.get("name") in names]
    return {**saved, "layers": kept}, gone


def pack_file(data: bytes) -> str:
    return base64.b64encode(zlib.compress(data, 6)).decode("ascii")


def unpack_file(text: str) -> bytes:
    return zlib.decompress(base64.b64decode(text))


def referenced(doc) -> set[str]:
    """File keys a saved document points to."""
    found: set[str] = set()

    def walk(x):
        if isinstance(x, str) and x.startswith(SAVED_PREFIX):
            found.add(x[len(SAVED_PREFIX):])
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)

    walk(doc)
    return found


def restore(doc: dict, files: dict[str, str], out_dir: str | None = None) -> tuple[dict, list[str]]:
    """Write the saved files to disk and point the document at them. Returns (document,
    keys that were referenced but not found)."""
    out_dir = out_dir or os.path.join(tempfile.gettempdir(), "substance_painter_mcp_surface", "saved")
    os.makedirs(out_dir, exist_ok=True)
    missing = []
    paths = {}
    for key in referenced(doc):
        p = os.path.join(out_dir, os.path.basename(key))
        if not os.path.isfile(p):
            if key not in files:
                missing.append(key)
                continue
            with open(p, "wb") as fh:
                fh.write(unpack_file(files[key]))
        paths[key] = p

    def walk(x):
        if isinstance(x, str) and x.startswith(SAVED_PREFIX):
            return paths.get(x[len(SAVED_PREFIX):], x)
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return x

    return walk(doc), missing


def dumps(doc) -> str:
    return json.dumps(doc, separators=(",", ":"), default=float)
