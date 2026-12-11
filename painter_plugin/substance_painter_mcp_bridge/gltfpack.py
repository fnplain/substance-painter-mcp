"""glTF output that is ready to use: textures wired into the materials Painter exported, and
the whole asset packed into one .glb (no Painter imports: unit-tested offline).

Painter's ``export_mesh`` writes geometry and materials but no textures, and has no .glb
output. :func:`wire_textures` points each material at the maps exported for its texture
set (base colour, occlusion-roughness-metallic, normal, emissive); :func:`pack_glb` folds the
.gltf, its buffers and its images into a single binary file.
"""
from __future__ import annotations

import base64
import json
import os
import re
import struct
from typing import Any

MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
#: glTF slot -> file suffix written by the "gltf" export profile
SLOTS = {"baseColor": "baseColor", "orm": "occlusionRoughnessMetallic", "normal": "normal",
         "emissive": "emissive"}


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def match_materials(materials: list[str],
                    texture_sets: list[str]) -> tuple[dict[int, str], list[str], list[str]]:
    """Material index -> texture set, by exact name, then case and punctuation folded, then
    (one of each) by elimination. Returns (matches, unmatched materials, unused sets)."""
    out: dict[int, str] = {}
    left = list(texture_sets)
    for fold in (lambda s: s, lambda s: s.lower(), _key):
        for i, m in enumerate(materials):
            if i in out:
                continue
            hits = [t for t in left if fold(t) == fold(m)]
            if len(hits) == 1:
                out[i] = hits[0]
                left.remove(hits[0])
    rest = [i for i in range(len(materials)) if i not in out]
    if len(rest) == 1 and len(left) == 1:
        out[rest[0]] = left.pop()
        rest = []
    return out, [materials[i] for i in rest], left


def wire_textures(gltf: dict[str, Any], sets: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Point the glTF's materials at texture files.

    ``sets``: {texture set: {"baseColor": uri, "orm": uri, "normal": uri, "emissive": uri,
    "alpha": bool, "ao": bool, "roughness": bool}} (missing slots are skipped). Changes
    ``gltf`` in place and returns a report: {"wired": {material: [slots]}, "unmatched_materials",
    "unused_texture_sets"}."""
    materials = gltf.setdefault("materials", [])
    names = [m.get("name") or f"material_{i}" for i, m in enumerate(materials)]
    matches, unmatched, unused = match_materials(names, list(sets))
    images = gltf.setdefault("images", [])
    textures = gltf.setdefault("textures", [])
    samplers = gltf.setdefault("samplers", [])
    if not samplers:
        samplers.append({"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497})

    def texture(uri: str) -> int:
        img = next((i for i, im in enumerate(images) if im.get("uri") == uri), None)
        if img is None:
            images.append({"uri": uri})
            img = len(images) - 1
        tex = next((i for i, t in enumerate(textures) if t.get("source") == img), None)
        if tex is None:
            textures.append({"sampler": 0, "source": img})
            tex = len(textures) - 1
        return tex

    wired: dict[str, list[str]] = {}
    for mi, ts in sorted(matches.items()):
        mat, info, slots = materials[mi], sets[ts], []
        pbr = mat.setdefault("pbrMetallicRoughness", {})
        if info.get("baseColor"):
            pbr["baseColorTexture"] = {"index": texture(info["baseColor"])}
            pbr["baseColorFactor"] = [1.0, 1.0, 1.0, 1.0]
            slots.append("baseColor")
            if info.get("alpha"):
                mat["alphaMode"] = "BLEND"
        if info.get("orm") and info.get("roughness", True):
            pbr["metallicRoughnessTexture"] = {"index": texture(info["orm"])}
            pbr["metallicFactor"], pbr["roughnessFactor"] = 1.0, 1.0
            slots.append("metallicRoughness")
        if info.get("orm") and info.get("ao", True):
            mat["occlusionTexture"] = {"index": texture(info["orm"])}
            slots.append("occlusion")
        if info.get("normal"):
            mat["normalTexture"] = {"index": texture(info["normal"])}
            slots.append("normal")
        if info.get("emissive"):
            mat["emissiveTexture"] = {"index": texture(info["emissive"])}
            mat["emissiveFactor"] = [1.0, 1.0, 1.0]
            slots.append("emissive")
        wired[names[mi]] = slots
    for key in ("images", "textures", "samplers"):
        if not gltf[key]:
            del gltf[key]
    return {"wired": wired, "unmatched_materials": unmatched, "unused_texture_sets": unused}


def _uri_bytes(uri: str, base_dir: str) -> bytes:
    if uri.startswith("data:"):
        head, _, data = uri.partition(",")
        return base64.b64decode(data) if ";base64" in head else data.encode()
    from urllib.parse import unquote

    path = os.path.join(base_dir, unquote(uri))
    with open(path, "rb") as fh:
        return fh.read()


def _pad(b: bytearray, fill: bytes = b"\0") -> None:
    while len(b) % 4:
        b += fill


def pack_glb(gltf: dict[str, Any], base_dir: str) -> bytes:
    """One binary glTF from a .gltf document whose buffers and images are files (or data
    URIs) relative to ``base_dir``."""
    doc = json.loads(json.dumps(gltf))           # leave the caller's copy alone
    blob = bytearray()
    offsets = []
    for buf in doc.get("buffers", []):
        _pad(blob)
        offsets.append(len(blob))
        data = _uri_bytes(buf["uri"], base_dir) if buf.get("uri") else b""
        blob += data[: buf.get("byteLength", len(data))]
    for view in doc.get("bufferViews", []):
        view["byteOffset"] = view.get("byteOffset", 0) + offsets[view.get("buffer", 0)]
        view["buffer"] = 0
    for img in doc.get("images", []):
        uri = img.pop("uri", None)
        if uri is None:
            continue
        ext = os.path.splitext(uri.split("?")[0])[1].lower()
        mime = img.get("mimeType") or MIME.get(ext)
        if uri.startswith("data:"):
            mime = mime or uri[5:].split(";")[0]
        if mime not in MIME.values():
            raise ValueError(f"glTF images must be PNG or JPEG; {uri} is not")
        data = _uri_bytes(uri, base_dir)
        _pad(blob)
        doc.setdefault("bufferViews", []).append(
            {"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)})
        blob += data
        img["bufferView"] = len(doc["bufferViews"]) - 1
        img["mimeType"] = mime
    _pad(blob)
    if blob:
        doc["buffers"] = [{"byteLength": len(blob)}]
    else:
        doc.pop("buffers", None)
    js = bytearray(json.dumps(doc, separators=(",", ":")).encode("utf-8"))
    _pad(js, b" ")
    out = bytearray(struct.pack("<4sII", b"glTF", 2, 0))
    out += struct.pack("<I4s", len(js), b"JSON") + js
    if blob:
        out += struct.pack("<I4s", len(blob), b"BIN\0") + blob
    struct.pack_into("<I", out, 8, len(out))
    return bytes(out)


def read_glb(data: bytes) -> tuple[dict[str, Any], bytes]:
    """(JSON document, BIN chunk) of a .glb; used to check what was written."""
    magic, version, length = struct.unpack_from("<4sII", data)
    if magic != b"glTF" or version != 2 or length != len(data):
        raise ValueError("not a glTF 2.0 binary")
    n, kind = struct.unpack_from("<I4s", data, 12)
    if kind != b"JSON":
        raise ValueError("first chunk is not JSON")
    doc = json.loads(data[20:20 + n])
    rest = 20 + n
    blob = b""
    if rest < len(data):
        m, kind = struct.unpack_from("<I4s", data, rest)
        if kind == b"BIN\0":
            blob = data[rest + 8: rest + 8 + m]
    return doc, blob


def referenced_files(gltf: dict[str, Any]) -> list[str]:
    """Relative file URIs a .gltf needs next to it (buffers and images)."""
    out = []
    for key in ("buffers", "images"):
        for item in gltf.get(key, []):
            uri = item.get("uri")
            if uri and not uri.startswith("data:") and uri not in out:
                out.append(uri)
    return out
