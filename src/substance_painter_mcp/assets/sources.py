"""Online sources with public APIs (Poly Haven, ambientCG) and the Adobe catalogue link.

Every search returns "candidates", plain dicts:

    {"id": "polyhaven:rusty_painted_metal", "source": "polyhaven", "name": "Rusty Painted Metal",
     "kind": "material", "tags": [...], "category": "...", "score": 0.81,
     "thumbnail": "https://...", "page": "https://...", "license": "CC0", "formats": [...]}
"""
from __future__ import annotations

import urllib.parse
from typing import Any

from . import net
from .maps import role_of, score, terms

KINDS = ("material", "hdri", "decal", "substance", "smart_material", "smart_mask", "any")

# ---------------------------------------------------------------------------
# Poly Haven  (https://api.polyhaven.com, CC0, API free for any use with a credit line)
# ---------------------------------------------------------------------------

PH_API = "https://api.polyhaven.com"
PH_TYPE = {"material": "textures", "hdri": "hdris"}
PH_CREDIT = "Powered by Poly Haven (polyhaven.com)"


def _res_key(r: str) -> int:
    try:
        return int(str(r).lower().rstrip("k"))
    except ValueError:
        return 0


def ph_catalogue(kind: str) -> dict[str, Any]:
    """slug -> metadata for one asset type, cached on disk for a day."""
    return net.get_json(f"{PH_API}/assets", {"type": PH_TYPE[kind]}, cache_seconds=86400)


def ph_candidate(slug: str, meta: dict[str, Any], kind: str, s: float) -> dict[str, Any]:
    mx = meta.get("max_resolution") or []
    return {
        "id": f"polyhaven:{slug}",
        "source": "polyhaven",
        "name": meta.get("name") or slug,
        "kind": kind,
        "tags": list(meta.get("tags") or [])[:12],
        "category": meta.get("category") or ", ".join(meta.get("categories") or []),
        "description": meta.get("description"),
        "score": s,
        "thumbnail": meta.get("thumbnail_url"),
        "page": f"https://polyhaven.com/a/{slug}",
        "license": "CC0",
        "max_resolution": f"{round(mx[0] / 1024)}k" if mx else None,
        "credit": PH_CREDIT,
    }


def polyhaven_search(query: str, kind: str = "material", limit: int = 10) -> list[dict[str, Any]]:
    if kind not in PH_TYPE:
        return []
    cat = ph_catalogue(kind)
    ranked: list[tuple[str, float]] = []
    try:
        found = net.get_json(f"{PH_API}/search", {"q": query.strip().lower()[:100],
                                                  "t": PH_TYPE[kind], "limit": max(limit * 2, 20)})
        # the semantic ranking is the order; blend in our own term match so names that
        # literally say what was asked for stay on top
        n = max(20, len(found.get("results") or []))
        for i, r in enumerate(found.get("results") or []):
            slug = r.get("slug")
            if slug in cat:
                m = cat[slug]
                own = score(query, m.get("name", slug), m.get("tags") or [], m.get("category") or "")
                ranked.append((slug, round(0.4 * (1 - i / n) + 0.6 * own, 4)))
    except net.NetError:
        for slug, m in cat.items():
            s = score(query, m.get("name", slug), m.get("tags") or [],
                      (m.get("category") or "") + " " + " ".join(m.get("categories") or []))
            if s > 0:
                ranked.append((slug, s))
    ranked.sort(key=lambda t: -t[1])
    return [ph_candidate(slug, cat[slug], kind, s) for slug, s in ranked[:limit]]


def ph_choose_files(files: dict[str, Any], kind: str, resolution: str = "2k",
                    file_format: str = "auto", asset_id: str = "") -> dict[str, dict[str, Any]]:
    """role -> {url, md5, size, name} at the requested resolution (or the nearest below it,
    else the smallest above). Texture formats: "auto" = jpg, png for height; or "png"/"exr"."""
    want = _res_key(resolution)

    def pick_res(by_res: dict[str, Any]) -> str | None:
        keys = sorted(by_res, key=_res_key)
        if not keys:
            return None
        below = [k for k in keys if _res_key(k) <= want]
        return below[-1] if below else keys[0]

    out: dict[str, dict[str, Any]] = {}
    if kind == "hdri":
        block = files.get("hdri") or {}
        r = pick_res(block)
        if r:
            for fmt in ("hdr", "exr"):
                f = (block[r] or {}).get(fmt)
                if f:
                    out["hdri"] = {**f, "name": f["url"].rsplit("/", 1)[-1], "resolution": r}
                    break
        return out
    for key, by_res in files.items():
        role = role_of(key, asset_id)
        if role is None or not isinstance(by_res, dict):
            continue
        r = pick_res(by_res)
        if r is None:
            continue
        options = by_res[r] or {}
        if file_format != "auto":
            order = [file_format, "png", "jpg", "exr"]
        elif role == "height":
            order = ["png", "jpg", "exr"]
        else:
            order = ["jpg", "png", "exr"]
        for fmt in order:
            f = options.get(fmt)
            if isinstance(f, dict) and f.get("url"):
                if role not in out:
                    out[role] = {"url": f["url"], "md5": f.get("md5"), "size": f.get("size"),
                                 "name": f["url"].rsplit("/", 1)[-1], "resolution": r}
                break
    return out


# ---------------------------------------------------------------------------
# ambientCG  (https://ambientcg.com/api/v3, CC0)
# ---------------------------------------------------------------------------

ACG_API = "https://ambientcg.com/api/v3/assets"
ACG_TYPE = {"material": "material,substance", "substance": "substance", "hdri": "hdri",
            "decal": "decal,atlas"}
ACG_INCLUDE = "downloads,tags,thumbnails,maps"


def acg_candidate(a: dict[str, Any], kind: str, s: float) -> dict[str, Any]:
    downloads = a.get("downloads") or []
    thumbs = a.get("thumbnails") or {}
    is_sbsar = any(d.get("extension") == "sbsar" for d in downloads)
    return {
        "id": f"ambientcg:{a['id']}",
        "source": "ambientcg",
        "name": a.get("title") or a.get("displayName") or a["id"],
        "kind": "substance" if is_sbsar else kind,
        "tags": list(a.get("tags") or [])[:12],
        "maps": a.get("maps") or [],
        "score": s,
        "thumbnail": thumbs.get("256-JPG-242424") or thumbs.get("256-PNG") or next(iter(thumbs.values()), None),
        "page": f"https://ambientcg.com/view?id={urllib.parse.quote(a['id'])}",
        "license": "CC0",
        "formats": sorted({d.get("attributes", "") for d in downloads})[:12],
    }


def ambientcg_search(query: str, kind: str = "material", limit: int = 10) -> list[dict[str, Any]]:
    """ambientCG's ``q`` needs every word to match, so a long description is relaxed by
    dropping leading words ("worn painted metal" -> "painted metal" -> "metal")."""
    if kind not in ACG_TYPE:
        return []
    words = terms(query) or [query.strip()]
    seen: dict[str, dict[str, Any]] = {}
    attempts = [words[i:] for i in range(len(words))][:3]
    for n, ws in enumerate(attempts):
        found = net.get_json(ACG_API, {"type": ACG_TYPE[kind], "q": " ".join(ws), "sort": "popular",
                                       "limit": max(limit, 10), "include": ACG_INCLUDE},
                             cache_seconds=3600)
        for a in found.get("assets") or []:
            if a.get("id") in seen:
                continue
            own = score(query, a.get("id", ""), a.get("tags") or [])
            seen[a["id"]] = acg_candidate(a, kind, round(own * (1 - 0.15 * n), 4))
        if len(seen) >= limit:
            break
    out = sorted(seen.values(), key=lambda c: -c["score"])
    return out[:limit]


def acg_details(asset_id: str) -> dict[str, Any]:
    found = net.get_json(ACG_API, {"id": asset_id, "include": ACG_INCLUDE}, cache_seconds=3600)
    for a in found.get("assets") or []:
        if a.get("id") == asset_id:
            return a
    raise net.NetError(f"ambientCG has no asset {asset_id!r}")


def acg_choose_download(asset: dict[str, Any], resolution: str = "2k",
                        file_format: str = "auto") -> dict[str, Any]:
    """The download entry to fetch: the .sbsar for substances, else a zip of maps at the
    requested resolution (nearest below, else the smallest above) and format."""
    downloads = asset.get("downloads") or []
    for d in downloads:
        if d.get("extension") == "sbsar" and file_format in ("auto", "sbsar"):
            return d
    want = _res_key(resolution)
    fmts = {"auto": ["JPG", "PNG", "HDR", "EXR"], "jpg": ["JPG"], "png": ["PNG"],
            "exr": ["EXR"], "hdr": ["HDR", "EXR"]}.get(file_format, [file_format.upper()])
    best = None
    for fmt in fmts:
        options = []
        for d in downloads:
            parts = str(d.get("attributes", "")).upper().split("-")
            if len(parts) >= 2 and parts[1] == fmt and parts[0].endswith("K"):
                options.append((_res_key(parts[0]), d))
        if options:
            options.sort(key=lambda t: t[0])
            below = [o for o in options if o[0] <= want]
            best = (below[-1] if below else options[0])[1]
            break
    if best is None:
        raise net.NetError(f"no {file_format} download at any resolution for {asset.get('id')}; "
                           f"available: {[d.get('attributes') for d in downloads]}")
    return best


# ---------------------------------------------------------------------------
# Adobe Substance 3D Assets: link only (no public API; terms rule out automated access)
# ---------------------------------------------------------------------------

ADOBE_SEARCH = "https://substance3d.adobe.com/assets/allassets"


def adobe_link(query: str, kind: str = "material") -> dict[str, Any]:
    params = {"q": query.strip(), "sort": "-searchScore"}
    if kind in ("material", "substance"):
        params = {"assetType": "SubstanceMaterial", **params}
    return {
        "source": "adobe",
        "search_url": f"{ADOBE_SEARCH}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}",
        "how_to_get": (
            "With Painter running: painter_store_search with the same words searches this store "
            "inside Painter's own Assets window, painter_store_item shows one item and its cost, "
            "and painter_store_download fetches it once the person agrees. Collection and "
            "Texturing plans have unmetered access (no credits); other plans may show a cost: "
            "ask the person before anything that costs credits. Without Painter: open the link "
            "and press Download, then asset_search(sources='local') finds the .sbsar."),
        "why_no_direct_download": (
            "Adobe publishes no API for the asset library, and its General Terms (6.6) allow "
            "access only through interfaces Adobe provides, so this server does not log in to or "
            "call Adobe's private endpoints; it uses Painter's own Assets window instead."),
    }
