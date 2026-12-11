"""Texture-map roles from file or key names, and the text matching used to rank results."""
from __future__ import annotations

import re
from pathlib import Path

#: role -> name tokens (lower case, separators removed) that mean it, most specific first.
ROLE_TOKENS: list[tuple[str, tuple[str, ...]]] = [
    ("normal_gl", ("norgl", "normalgl", "nrmgl", "normalopengl")),
    ("normal_dx", ("nordx", "normaldx", "nrmdx", "normaldirectx")),
    ("arm", ("arm",)),
    ("ao", ("ao", "ambientocclusion", "occlusion")),
    ("basecolor", ("basecolor", "albedo", "diffuse", "diff", "color", "col")),
    ("roughness", ("roughness", "rough", "rgh")),
    ("metallic", ("metalness", "metallic", "metal", "mtl")),
    ("height", ("displacement", "disp", "height")),
    ("opacity", ("opacity", "alpha")),
    ("emissive", ("emission", "emissive")),
    ("normal_gl", ("normal", "nor", "nrm")),  # unmarked normals: assume OpenGL (Painter's default)
]

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff", ".exr", ".hdr", ".webp", ".bmp"}

#: Painter fill channel for each role (``painter_set_fill`` names).
ROLE_CHANNEL = {
    "basecolor": "BaseColor",
    "roughness": "Roughness",
    "metallic": "Metallic",
    "normal": "Normal",
    "height": "Height",
    "ao": "AO",
    "opacity": "Opacity",
    "emissive": "Emissive",
}


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def role_of(name: str, asset_id: str = "") -> str | None:
    """The map role of a file or files-key name, or None (previews, bump, specular, ...).

    ``rusty_painted_metal_nor_gl_2k.jpg`` -> normal_gl, ``Metal027_2K-JPG_Roughness.jpg`` ->
    roughness, Poly Haven keys ``Diffuse`` / ``nor_gl`` / ``Rough`` / ``arm`` likewise."""
    stem = Path(name).stem if "." in name else name
    low = stem.lower()
    if asset_id and low.startswith(asset_id.lower()):
        low = low[len(asset_id):]
    if any(t in low for t in ("preview", "thumb", "_sq_", "spec", "bump", "gloss", "idmask")):
        return None
    # drop resolution / format tokens: 2k, 4K-JPG, 1024
    low = re.sub(r"(?<![a-z])\d+k(-(jpg|png|exr|hdr))?(?![a-z])", " ", low)
    tokens = [t for t in re.split(r"[^a-z0-9]+", low) if t]
    joined = "".join(tokens)
    # look at the last tokens first: the role is a suffix in every naming scheme seen
    for n in (2, 1, 3):
        tail = "".join(tokens[-n:]) if tokens else ""
        for role, names in ROLE_TOKENS:
            if tail in names:
                return role
    for role, names in ROLE_TOKENS:  # CamelCase without separators: WoodFloorRoughness
        for nm in names:
            if len(nm) >= 5 and joined.endswith(nm) and joined != nm:
                return role
    return None


# ---------------------------------------------------------------------------
# text matching
# ---------------------------------------------------------------------------

STOP = {"a", "an", "the", "of", "and", "with", "for", "on", "in", "material", "texture",
        "surface", "pbr", "like", "some", "very", "bit", "slightly"}

SYNONYMS = {
    "rusty": "rust", "rusted": "rust", "oxidized": "rust", "corroded": "rust",
    "metallic": "metal", "steel": "metal", "iron": "metal", "aluminium": "metal",
    "aluminum": "metal", "painted": "paint", "paints": "paint", "chipped": "chip",
    "chips": "chip", "scratched": "scratch", "scratches": "scratch", "worn": "wear",
    "weathered": "wear", "used": "wear", "old": "wear", "dirty": "dirt", "grime": "dirt",
    "grimy": "dirt", "wooden": "wood", "planks": "plank", "bricks": "brick", "tiles": "tile",
    "tiled": "tile", "stones": "stone", "rocky": "rock", "rocks": "rock", "leathery": "leather",
    "fabrics": "fabric", "cloth": "fabric", "textile": "fabric", "concrete": "concrete",
    "plastics": "plastic", "rubbery": "rubber", "glossy": "gloss", "shiny": "gloss",
    "matte": "matte", "camo": "camouflage", "carbonfiber": "carbon", "carbonfibre": "carbon",
}


def terms(text: str) -> list[str]:
    out = []
    for w in re.split(r"[^a-z0-9]+", text.lower()):
        if not w or w in STOP or w.isdigit():
            continue
        w = SYNONYMS.get(w, w)
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def score(query: str, name: str, tags: list[str] | tuple[str, ...] = (), extra: str = "") -> float:
    """0..1: share of the query's terms found in the name (full weight) or the tags and
    category text (half weight), plus a little for an exact name match."""
    q = list(dict.fromkeys(terms(query)))
    if not q:
        return 0.0
    name_t = set(terms(name.replace("_", " ")))
    other_t = set(terms(" ".join(tags) + " " + extra))
    got = 0.0
    for t in q:
        if t in name_t or any(n.startswith(t) for n in name_t if len(t) >= 4):
            got += 1.0
        elif t in other_t or any(o.startswith(t) for o in other_t if len(t) >= 4):
            got += 0.6
    s = got / len(q)
    if _squash(query) and _squash(query) == _squash(name):
        s += 0.1
    return round(min(1.0, s), 4)
