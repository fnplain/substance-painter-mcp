"""Find the right material, get it, put it on the model.

Search, download and staging work with Painter closed; applying needs Painter running (any
window state: no viewport is used). Registered on the FastMCP server from server.py.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

try:                                    # mcp 1.x
    from mcp.server.fastmcp import Context, Image
except ModuleNotFoundError:             # mcp 2.x renamed FastMCP to MCPServer
    from mcp.server.mcpserver import Context, Image

from . import safety
from .assets import fetch, local, net, sources
from .assets.maps import ROLE_CHANNEL
from .server import _call, _call_raw, mcp

SOURCES = ("local", "polyhaven", "ambientcg", "adobe")


def _err(msg: str, **extra: Any) -> str:
    return json.dumps({"error": msg, **extra}, indent=2)


def _painter_shelf(query: str, kind: str, limit: int) -> tuple[list[dict[str, Any]], str | None]:
    """Shelf resources in a running Painter (starter assets, downloaded Substance 3D Assets)."""
    usage = {"material": "basematerial", "substance": "basematerial", "smart_material": "smartmaterial",
             "smart_mask": "smartmask", "hdri": "environment"}.get(kind)
    if usage is None:
        return [], None
    got, err = _call_raw("resource.search", {"query": "", "usage": usage, "limit": 5000}, timeout=15)
    if got is None:
        return [], "painter not reachable"
    shelves, _ = _call_raw("resource.shelves", {}, timeout=10)
    if shelves:
        local.remember_shelves(shelves.get("shelves") or [])
    from .assets.maps import score

    out = []
    for r in got.get("resources") or []:
        name = str(r.get("name", ""))
        s = score(query, name.split("/")[-1], [], f"{r.get('context', '')} {name}")
        if s >= 0.5:
            out.append({"id": f"painter:{r.get('url')}", "source": "painter shelf",
                        "name": name.split("/")[-1], "kind": "smart_material" if usage == "smartmaterial"
                        else ("hdri" if usage == "environment" else "substance"),
                        "url": r.get("url"), "shelf": r.get("context"), "score": s, "license": "yours"})
    out.sort(key=lambda c: -c["score"])
    return out[:limit], None


@mcp.tool()
def asset_search(query: str, kind: str = "material", sources_csv: str = "local,polyhaven,ambientcg,adobe",
                 limit: int = 12, preview: bool = True, refresh_local: bool = False) -> list:
    """Find materials (or HDRIs, decals, smart materials) for a described surface, across
    what you already own and free CC0 libraries. Works with Painter closed.

    Args:
        query: what the surface is, in plain words: "worn olive drab painted metal",
            "dark scratched carbon fibre", "concrete floor with stains".
        kind: material | substance (.sbsar only) | hdri | decal | smart_material | smart_mask.
        sources_csv: any of local, polyhaven, ambientcg, adobe. "local" covers Painter's
            library folders (Substance 3D Assets downloaded in Painter land there), the cache of
            earlier downloads, .sbsar files in Downloads, and Painter's shelf when it is running.
            "adobe" returns a search link into Adobe's catalogue (it has no API).
        limit: candidates in the result (best first, across sources).
        preview: also return a numbered contact sheet of thumbnails, to look at before choosing.

    Then: asset_download(id) to fetch one (CC0 sources), asset_apply(id) to put it on the model.
    Prefer what is already local, and look at the sheet rather than trusting names.
    """
    wanted = [s.strip().lower() for s in sources_csv.split(",") if s.strip()]
    bad = [s for s in wanted if s not in SOURCES]
    if bad or kind not in sources.KINDS:
        return [_err(f"sources are {', '.join(SOURCES)}; kind is one of {', '.join(sources.KINDS)}")]
    found: list[dict[str, Any]] = []
    problems: dict[str, str] = {}
    out: dict[str, Any] = {"query": query, "kind": kind}
    if "local" in wanted:
        found += local.search(query, kind, limit, refresh_local)
        shelf, note = _painter_shelf(query, kind, limit)
        found += shelf
        if note:
            out["painter_shelf"] = note + " (files on disk were still searched)"
    for name, fn in (("polyhaven", sources.polyhaven_search), ("ambientcg", sources.ambientcg_search)):
        if name in wanted:
            try:
                found += fn(query, kind, limit)
            except net.NetError as exc:
                problems[name] = str(exc)
    # local first on ties: it is already here and already licensed
    found.sort(key=lambda c: (-c.get("score", 0), c.get("source") not in ("local", "painter shelf")))
    seen: set[str] = set()
    ranked = []
    for c in found:
        if c["id"] in seen:
            continue
        seen.add(c["id"])
        ranked.append(c)
    ranked = ranked[:limit]
    for i, c in enumerate(ranked):
        c["n"] = i + 1
        c.pop("description", None)
    out["candidates"] = ranked
    if "adobe" in wanted:
        out["adobe_substance_3d_assets"] = sources.adobe_link(query, kind)
    if problems:
        out["unreachable"] = problems
    if any(c["source"] == "polyhaven" for c in ranked):
        out["credit"] = sources.PH_CREDIT
    result: list = [json.dumps(out, indent=2, default=str)]
    if preview and ranked:
        from .assets.sheet import contact_sheet

        img = contact_sheet(ranked)
        if img:
            result.append(Image(data=img, format="jpeg"))
    return result


@mcp.tool()
def asset_download(asset_id: str, resolution: str = "2k", file_format: str = "auto",
                   to_painter_library: bool = False, max_mb: float = 600) -> str:
    """Download a CC0 asset (polyhaven:<slug> or ambientcg:<id>) into the local cache, with
    sizes and checksums verified. Works with Painter closed.

    Args:
        asset_id: an id from asset_search.
        resolution: 1k, 2k, 4k, 8k (nearest available at or below; 2k suits most props).
        file_format: auto (jpg maps, png height, .sbsar when ambientCG has one), png, exr, sbsar.
        to_painter_library: also copy it into Painter's user library (materials/, textures/,
            environments/) so it is on the shelf next time Painter starts.
        max_mb: refuse downloads bigger than this.
    Free sources only: Adobe Substance 3D Assets are downloaded in Painter's Assets window
    or on Adobe's site; nothing here buys or spends anything.
    """
    try:
        man = fetch.fetch(asset_id, resolution, file_format, max_mb)
        if to_painter_library:
            man["painter_library"] = fetch.stage_to_painter_library(man)
    except (net.NetError, ValueError, OSError) as exc:
        return _err(str(exc))
    return json.dumps(man, indent=2, default=str)


def _manifest_for(asset: str, resolution: str) -> dict[str, Any]:
    if asset.startswith("local:"):
        asset = asset[len("local:"):]
    p = Path(asset)
    if p.is_absolute() or asset.startswith("~") or p.exists():
        safety.check_local(asset, "read")  # a file the person names: the safety settings apply
    if p.name == "asset.json" and p.is_file():
        return json.loads(p.read_text("utf-8"))
    if p.is_file():
        ext = p.suffix.lower()
        if ext == ".sbsar":
            return {"id": f"local:{p}", "kind": "substance", "name": p.stem, "sbsar": str(p), "maps": {}}
        if ext == ".spsm":
            return {"id": f"local:{p}", "kind": "smart_material", "name": p.stem, "spsm": str(p), "maps": {}}
        if ext in (".hdr", ".exr"):
            return {"id": f"local:{p}", "kind": "hdri", "name": p.stem, "hdri": str(p), "maps": {}}
        raise ValueError(f"don't know how to apply a {ext} file")
    m = local.find_manifest(asset)
    if m is not None:
        return json.loads(m.read_text("utf-8"))
    return fetch.fetch(asset, resolution)


@mcp.tool()
def asset_apply(asset: str, texture_set: str = "*", layer_name: str | None = None,
                projection: str = "Triplanar", scale: float | None = None, tile_m: float | None = None,
                position: str = "top", normal_format: str = "OpenGL",
                include_height: bool = False, include_ao: bool = False,
                resolution: str = "2k", wait: bool = True) -> str:
    """Put a found asset on the model as a fill layer (one per texture set), downloading it
    first if needed. Needs Painter running with a project open.

    Args:
        asset: an id from asset_search (polyhaven:..., ambientcg:..., local:<path>,
            painter:<resource url>), or a path to a .sbsar / .spsm / .hdr / .exr / asset.json.
        texture_set: "*" for every texture set, or one name.
        layer_name: defaults to the asset's name.
        projection: Triplanar (no UV seams; default), UV, Planar, ...
        scale: repeats across the model (Painter: 1 = one tile over the whole mesh). Leave
            empty to work it out from the model's size and the material's real tile size.
        tile_m: the material's real-world tile size in metres (painter_store_item's
            "Physical size", e.g. 1.2). Unknown: 2 m is assumed and the result says so.
        position: "top" (default), "bottom" (under everything, so existing layers such as
            markings stay visible), "above:<uid>" or "below:<uid>" (one texture set).
        wait: wait until Painter has finished computing the material before returning.
        normal_format: the project's normal format, OpenGL (Painter's default) or DirectX;
            picks the matching normal map.
        include_height / include_ao: scanned height and AO maps are off by default (they
            add relief and darkening on top of the mesh's own); turn on when wanted. The
            texture set needs the channel (painter_set_channel).
    Smart materials go on top of the active texture set, with the warnings of
    painter_insert_smart_material (mesh-dependent content, mesh size); HDRIs become the viewport
    environment. Edge wear and dirt go on top with painter_add_effect / generators.
    """
    if asset.startswith("painter:"):
        url = asset[len("painter:"):]
        kind = "smart_material" if "smart" in url.lower() else "substance"
        man: dict[str, Any] = {"id": asset, "kind": kind, "name": url.rsplit("/", 1)[-1].split("?")[0],
                               "painter_url": url, "maps": {}}
    else:
        try:
            man = _manifest_for(asset, resolution)
        except (net.NetError, ValueError, OSError) as exc:
            return _err(str(exc))
    info, err = _call_raw("project.info", {}, timeout=15)
    if info is None:
        return _err("Painter is not reachable, so nothing was applied. The asset is downloaded "
                    "and ready; start Painter, open the project and call asset_apply again.",
                    asset=man.get("id"), files=man.get("maps") or man.get("sbsar") or man.get("hdri"))
    if not info.get("open"):
        return _err("No project is open in Painter.")
    name = layer_name or str(man.get("name") or "Material")
    proj: dict[str, Any] = {"mode": projection}
    scale_basis = _auto_scale(scale, tile_m if tile_m else man.get("tile_m"))
    if scale_basis["scale"] != 1.0:
        proj["scale"] = scale_basis["scale"]
    try:
        where = _parse_position(position)
    except ValueError as exc:
        return _err(str(exc))

    kind = man.get("kind")
    if kind == "hdri":
        got, err = _call_raw("resource.import", {"file_path": man["hdri"], "usage": "ENVIRONMENT"}, timeout=300)
        if got is None:
            return err
        return _call("display.set", {"environment": got.get("url")})
    if kind == "smart_material":
        url = man.get("painter_url")
        if not url:
            got, err = _call_raw("resource.import", {"file_path": man["spsm"], "usage": "SMART_MATERIAL"}, timeout=300)
            if got is None:
                return err
            url = got.get("url")
        return _call("layers.insert_smart_material", {"material_url": url, "at": "top", "name": name})

    sets = [t["name"] for t in info.get("texture_sets") or []]
    if texture_set not in ("*", "all"):
        if texture_set not in sets:
            return _err(f"no texture set {texture_set!r}; have {sets}")
        sets = [texture_set]
    if where.get("uid") is not None and len(sets) != 1:
        return _err("position above:/below:<uid> needs texture_set set to that layer's texture set")

    fill: dict[str, Any] = {"projection": proj}
    notes: list[str] = []
    if kind == "substance":
        url = man.get("painter_url")
        if not url:
            got, err = _call_raw("resource.import", {"file_path": man["sbsar"], "usage": "BASE_MATERIAL"}, timeout=300)
            if got is None:
                return err
            url = got.get("url")
        fill["material"] = url
    else:
        maps = dict(man.get("maps") or {})
        nkey = "normal_gl" if normal_format.lower().startswith("opengl") else "normal_dx"
        other = "normal_dx" if nkey == "normal_gl" else "normal_gl"
        if nkey in maps:
            maps["normal"] = maps[nkey]
        elif other in maps:
            notes.append(f"only a {other} normal map exists; it was skipped (green channel would "
                         "be inverted). Download the other format or flip it.")
        wanted = ["basecolor", "roughness", "metallic", "normal"]
        if include_height:
            wanted.append("height")
        if include_ao:
            wanted.append("ao")
        channels: dict[str, Any] = {}
        for role in wanted:
            if role not in maps:
                continue
            got, err = _call_raw("resource.import", {"file_path": maps[role], "usage": "TEXTURE"}, timeout=300)
            if got is None:
                return err
            channels[ROLE_CHANNEL[role]] = {"url": got.get("url")}
        if "BaseColor" not in channels:
            return _err("this asset has no base colour map", maps=list(maps))
        if "Metallic" not in channels:
            channels["Metallic"] = 0  # a dielectric; keeps a metal base layer from showing through
        if "arm" in maps and "Roughness" not in channels:
            notes.append("roughness is only packed in the ARM map; set Roughness by hand")
        fill["channels"] = channels

    applied = []
    for ts in sets:
        at = _insert_at(where, ts)
        calls = [{"op": "layers.insert_fill", "params": {**at, "texture_set": ts, "name": name}},
                 {"op": "fill.set", "params": {"uid": "$0.uid", **fill}}]
        got, err = _call_raw("bridge.batch", {"calls": calls, "name": f"Claude: {name}"}, timeout=300)
        if got is None:
            return err
        if got.get("error") or got.get("failed_at") is not None:
            return json.dumps({"texture_set": ts, **got}, indent=2, default=str)
        applied.append({"texture_set": ts, "uid": (got.get("results") or [{}])[0].get("uid"),
                        "position": at.get("at") if at.get("at") == "top" else f"{at['at']} layer {at['uid']}"})
    out = {"applied": applied, "asset": man.get("id"), "layer": name, "projection": proj,
           "scale_basis": scale_basis}
    if any(a["position"] != "top" for a in applied):
        notes.append("Layers above it still cover it where they are opaque (live: paint layers hid "
                     "the material's colour and roughness, its normal detail showed through).")
    missing = _missing_channels(sets, kind)
    if missing:
        notes.append("Not used, because the texture set has no such channel: "
                     + "; ".join(f"{ts}: {', '.join(chs)}" for ts, chs in missing.items())
                     + ". Add a channel with painter_set_channel to use the material's output there.")
    if wait:
        out["computed"] = _wait_computed()
        if not out["computed"].get("idle"):
            notes.append("Painter was still computing the material when this returned; a screenshot "
                         "now may show the old look (painter_wait_idle).")
    if man.get("license"):
        out["license"] = man["license"]
    if notes:
        out["notes"] = notes
    return json.dumps(out, indent=2, default=str)


DEFAULT_TILE_M = 2.0     # typical scanned-material tile when the real size is unknown
MESH_UNIT_M = 0.01       # Painter meshes are usually in centimetres (a 1862-unit jet is 18.6 m)


def _auto_scale(scale: float | None, tile_m: float | None) -> dict[str, Any]:
    """Painter's triplanar scale 1 puts one tile over the whole mesh (seen live: a 1.2 m panel
    material stretched over an 18 m jet). Repeats = model size / real tile size."""
    if scale:
        return {"scale": float(scale), "from": "given"}
    scene, _ = _call_raw("surface.scene", {}, timeout=30)
    dims = (scene or {}).get("dimensions") or []
    if not dims:
        return {"scale": 1.0, "from": "default", "note": "model size unknown; pass scale"}
    size_m = max(dims) * MESH_UNIT_M
    tile = float(tile_m) if tile_m else DEFAULT_TILE_M
    reps = max(0.1, min(round(size_m / tile, 1), 200.0))
    out: dict[str, Any] = {"scale": reps, "from": "model size / tile size",
                           "model_size_m": round(size_m, 2), "tile_m": tile,
                           "assumes": "mesh in centimetres"}
    if not tile_m:
        out["assumes"] += f"; tile size unknown, {DEFAULT_TILE_M} m assumed"
    return out


def _parse_position(position: str) -> dict[str, Any]:
    p = (position or "top").strip().lower()
    if p in ("top", "bottom"):
        return {"at": p}
    for at in ("above", "below"):
        if p.startswith(at + ":"):
            try:
                return {"at": at, "uid": int(p.split(":", 1)[1])}
            except ValueError:
                break
    raise ValueError('position: "top", "bottom", "above:<uid>" or "below:<uid>"')


def _insert_at(where: dict[str, Any], ts: str) -> dict[str, Any]:
    if where["at"] == "bottom":
        tree, _ = _call_raw("layers.tree", {"texture_set": ts, "deep": False}, timeout=30)
        roots = (tree or {}).get("layers") or []
        # root layers come top first (stack recipes rely on it); an empty stack has no bottom
        return {"at": "below", "uid": roots[-1]["uid"]} if roots else {"at": "top"}
    return dict(where)


def _missing_channels(sets: list[str], kind: Any) -> dict[str, list[str]]:
    """Channels a material commonly outputs that these texture sets lack (seen live: an
    .sbsar's height and AO were dropped without a word)."""
    want = {"BaseColor", "Roughness", "Metallic", "Normal"} | ({"Height", "AO"} if kind == "substance" else set())
    names = {"Metallic": {"Metallic", "BaseMetalness"}, "Roughness": {"Roughness", "SpecularRoughness"},
             "AO": {"AO", "AmbientOcclusion"}}
    got, _ = _call_raw("textureset.list", {}, timeout=30)
    out: dict[str, list[str]] = {}
    for t in (got or {}).get("texture_sets") or []:
        if t.get("name") not in sets:
            continue
        have = {c.get("channel") for st in t.get("stacks") or [] for c in st.get("channels") or []}
        lack = sorted(w for w in want if not (names.get(w, {w}) & have))
        if lack:
            out[t["name"]] = lack
    return out


def _wait_computed(quiet_s: float = 1.5, max_s: float = 180.0) -> dict[str, Any]:
    import time

    t0 = time.time()
    state: dict[str, Any] = {}
    while time.time() - t0 < max_s:
        state, _ = _call_raw("project.idle", {}, timeout=15)
        state = state or {}
        since = state.get("since_texture_update")
        if not state.get("busy") and (since is None or since >= quiet_s):
            return {"idle": True, "waited_s": round(time.time() - t0, 1)}
        time.sleep(0.5)
    return {"idle": False, "waited_s": round(time.time() - t0, 1)}


@mcp.tool()
def asset_library(action: str = "folders") -> str:
    """Where assets live, without Painter.

    action:
      folders     the folders searched as "local", Painter's user library, the download cache.
      downloaded  assets downloaded by asset_download (id, kind, resolution, folder).
    """
    if action == "folders":
        return json.dumps({"searched": [{"label": lb, "path": str(p), "packed_only": o}
                                        for lb, p, o in local.roots()],
                           "painter_user_library": str(local.painter_user_library()),
                           "download_cache": str(net.cache_dir())}, indent=2)
    if action == "downloaded":
        items = [i for i in local.index(refresh=True) if i.get("where") == "downloaded"]
        return json.dumps({"count": len(items), "assets": items}, indent=2, default=str)
    return _err("action: folders, downloaded")


# ---------------------------------------------------------------------------
# Painter's built-in Substance 3D Assets store (Adobe's own page, signed in as the person)
# ---------------------------------------------------------------------------

_STORE_DOWN = ("Painter is not reachable. The Substance 3D Assets store is driven through "
               "Painter's own Assets window, so Painter must be running (it can stay in the background).")


def _with_picture(got: dict[str, Any] | None, err: str | None) -> list:
    if got is None:
        return [_err(err or _STORE_DOWN)]
    pic = got.pop("picture_jpeg_b64", None)
    out: list = [json.dumps(got, indent=2)]
    if pic:
        import base64

        out.append(Image(data=base64.b64decode(pic), format="jpeg"))
    return out


@mcp.tool()
def painter_store_status(open_window: bool = False, probe: bool = False) -> str:
    """Is Painter's Substance 3D Assets store usable: window there, page loaded, signed in?
    Also lists downloads it started this session. Nothing on the page is touched.

    Args:
        open_window: open the Assets window for the check if it is closed (closed again after).
        probe: also report how the window is built (widgets / web view), for troubleshooting.
    """
    got, err = _call_raw("store.status", {"open": open_window}, timeout=60)
    if got is None:
        return _err(err or _STORE_DOWN)
    downloads, _ = _call_raw("store.downloads", {}, timeout=10)
    got["downloads"] = (downloads or {}).get("downloads", [])
    if probe:
        got["window_structure"], _ = _call_raw("ui.assets_panel_probe", {}, timeout=30)
    return json.dumps(got, indent=2, default=str)


@mcp.tool()
def painter_store_search(query: str, kind: str = "material", category: str = "", limit: int = 24,
                         picture: bool = True, keep_window_open: bool = False) -> list:
    """Search Adobe's Substance 3D Assets store inside Painter (your signed-in Assets window),
    by relevance, and return the results with a picture of the results grid so you can pick
    by look. Nothing is downloaded. Painter must be running; it can stay in the background.

    Args:
        query: plain words, as a person would type them: "worn painted metal".
        kind: material (default), decal, atlas, hdri, model, any.
        category: optional store category: Ceramic, Concrete - Asphalt, Fabric, Ground,
            Leather, Marble - Granite, Metal, Organic, Paint, Paper, Plaster,
            Plastic - Rubber, Stone, Terracotta, Translucent, Wood.
        limit: results to list (the picture shows the first rows).
        picture: include a JPEG of the results grid.
        keep_window_open: leave the Assets window open afterwards (default: as it was).

    Next: painter_store_item(asset_id) for one result's details, then ask the person before
    painter_store_download. Free alternatives: asset_search (works with Painter closed).
    """
    params = {"query": query, "kind": kind, "limit": limit, "picture": picture, "keep_open": keep_window_open}
    if category:
        params["category"] = category
    got, err = _call_raw("store.search", params, timeout=90)
    return _with_picture(got, err)


@mcp.tool()
def painter_store_item(asset_id: str, picture: bool = True, keep_window_open: bool = False) -> list:
    """Open one Substance 3D Assets store item in Painter's Assets window and read it: title,
    category, keywords, technique, format, size, the Download button's label and any price or
    credit wording, plus a picture of its preview. Returns a `quote` that
    painter_store_download needs. Nothing is clicked or downloaded.

    Before downloading, show the person the title, the picture and `download_button` /
    `spend_texts`, and ask. Downloads can use the person's Adobe credits or plan allowance.
    """
    got, err = _call_raw("store.asset",
                         {"asset_id": asset_id, "picture": picture, "keep_open": keep_window_open}, timeout=60)
    out = _with_picture(got, err)
    if got is not None:
        got_note = ("Ask the person before downloading: name the item and what the button says"
                    + (f" and the cost shown ({', '.join(got.get('spend_texts') or [])})" if got.get("shows_cost") else "")
                    + ". Then call painter_store_download with this quote.")
        out.insert(1, got_note)
    return out


STORE_DOWNLOADS_ENV = "PAINTER_MCP_STORE_DOWNLOADS"   # ask (default) | confirm | off
STORE_SPEND_ENV = "PAINTER_MCP_STORE_SPEND"           # confirm (default) | never


def _store_setting(name: str, allowed: tuple[str, ...], default: str) -> str:
    import os

    value = (os.environ.get(name) or default).strip().lower()
    return value if value in allowed else allowed[-1]  # unknown values fall to the strictest


async def _person_ok(ctx: Context | None, item: dict[str, Any]) -> bool | None:
    """Ask the person directly through the MCP client (elicitation): their answer, not the
    model's. True/False is their answer; None means the client cannot ask."""
    if ctx is None:
        return None
    try:
        from mcp import types

        if not ctx.session.check_client_capability(types.ClientCapabilities(elicitation=types.ElicitationCapability())):
            return None
    except Exception:  # noqa: BLE001
        return None
    from pydantic import BaseModel, Field

    title = item.get("title") or item["asset_id"]
    if item.get("cost"):
        class ConfirmSpend(BaseModel):
            spend: bool = Field(False, description=f"Yes, spend {item['cost']} on this item")

        schema: Any = ConfirmSpend
        field = "spend"
        msg = (f"Spend {item['cost']} on \"{title}\" from Adobe Substance 3D Assets? Painter's Assets "
               f"window shows this cost on the item (button: {item.get('button') or 'Download'}). "
               "Nothing is spent unless you tick yes.")
    else:
        class Confirm(BaseModel):
            download: bool = Field(False, description="Yes, download this item")

        schema, field = Confirm, "download"
        msg = (f"Download \"{title}\" from Adobe Substance 3D Assets into Painter? Button: "
               f"{item.get('button') or 'Download'}. The page shows no price or credit cost.")
    try:
        res = await ctx.elicit(msg, schema=schema)
    except Exception:  # noqa: BLE001
        return None
    return res.action == "accept" and bool(getattr(res.data, field, False))


@mcp.tool()
async def painter_store_download(asset_id: str, quote: str, person_approved: bool = False,
                                 wait_s: int = 90, ctx: Context | None = None) -> str:
    """Download one Substance 3D Assets store item through Painter's own Assets window, by
    pressing the item's Download button once. Painter's own downloader saves it to your
    library; the result says where, ready for asset_apply.

    The person decides, not the model: when the MCP client can show a confirmation prompt,
    the person is asked there and their answer decides. An item that shows a price or credits
    is only downloaded after the person accepts that cost in such a prompt; without one it is
    refused (they can buy it in Painter's Assets window themselves).

    Args:
        asset_id: the 40-character id from painter_store_search.
        quote: the `quote` from painter_store_item for this item (the page is read again and
            must still match, so what the person agreed to is what gets downloaded).
        person_approved: only for free items on a client without confirmation prompts, and
            only if the person's settings allow it: set true when the person explicitly agreed
            to this item in the conversation.
        wait_s: how long to wait for the download to finish.
    """
    from .bridge import grant_store_download

    mode = _store_setting(STORE_DOWNLOADS_ENV, ("ask", "confirm", "off"), "ask")
    spend = _store_setting(STORE_SPEND_ENV, ("confirm", "never"), "confirm")
    if mode == "off":
        return _err(f"Store downloads are turned off ({STORE_DOWNLOADS_ENV}=off).")
    item, err = _call_raw("store.asset", {"asset_id": asset_id, "picture": False}, timeout=60)
    if item is None:
        return _err(err or _STORE_DOWN)
    if item.get("quote") != quote:
        return _err("This item's page no longer matches what was shown (or the quote is from another item). "
                    "Show it to the person again with painter_store_item.",
                    now={k: item.get(k) for k in ("title", "download_button", "spend_texts", "quote")})
    paid = bool(item.get("shows_cost"))
    cost = ", ".join(item.get("spend_texts") or []) or (str(item.get("download_button")) if paid else "")
    if paid and spend == "never":
        return _err(f"This item shows a cost ({cost}) and spending is turned off "
                    f"({STORE_SPEND_ENV}=never). Nothing was downloaded.")
    asked = await _person_ok(ctx, {"asset_id": asset_id, "title": item.get("title"),
                                   "button": item.get("download_button"), "cost": cost if paid else ""})
    if asked is False:
        return _err("The person declined this download. Nothing was downloaded.")
    if asked is None:
        if paid:
            return _err(f"This item shows a cost ({cost}). Spending needs the person's own answer in a "
                        "confirmation prompt, and this MCP client cannot show one, so nothing was "
                        "downloaded. They can download it themselves in Painter's Assets window.")
        if mode == "confirm":
            return _err(f"Not downloaded: {STORE_DOWNLOADS_ENV}=confirm needs the person's answer in a "
                        "confirmation prompt, and this MCP client cannot show one.")
        if not person_approved:
            return _err("Not downloaded: ask the person first (name, picture, what the button says), then "
                        "call again with person_approved=true.")
    grant_store_download(asset_id, item["quote"], allow_spend=paid,
                         by="confirmation prompt" if asked else "conversation (free item)")
    got, err = _call_raw("store.download", {"asset_id": asset_id, "quote": item["quote"],
                                            "allow_spend": paid, "wait_s": wait_s},
                         timeout=wait_s + 90)
    if got is None:
        return _err(err or _STORE_DOWN)
    got.pop("picture_jpeg_b64", None)
    got["approved_by"] = "confirmation prompt" if asked else "conversation (free item)"
    dl = got.get("download") or {}
    if dl.get("finished") and dl.get("state") == "DownloadCompleted" and dl.get("file"):
        # live: Painter saves into a temp folder, then imports the file into its "your_assets"
        # shelf by itself; the shelf resource is the lasting location
        shelf = _find_on_shelf(Path(dl["file"]).stem, item.get("title"))
        got["status"] = "downloaded"
        got["shelf_resource"] = shelf
        tile = _tile_m((item.get("details") or {}).get("Physical size", ""))
        got["tile_m"] = tile
        tile_arg = f", tile_m={tile}" if tile else ""
        got["next"] = (f'asset_apply(asset="painter:{shelf}"{tile_arg}) puts it on the model.' if shelf else
                       "Painter has not listed it on its shelf yet; painter_store_status shows the "
                       "download, and asset_search(sources_csv='local') finds it once indexed.")
    elif dl and not dl.get("finished"):
        got["status"] = "still downloading"
        got["next"] = ("Painter's own downloader is still fetching it "
                       f"({dl.get('received', 0):,} of {dl.get('total', 0):,} bytes). Check painter_store_status "
                       "later; do not press Download again.")
    elif dl:
        got["status"] = "failed"
    else:
        got["status"] = "not started"
    return json.dumps(got, indent=2, default=str)


def _find_on_shelf(stem: str, title: str | None = None, wait_s: float = 15.0) -> str | None:
    """The shelf URL Painter gave a just-downloaded store file (it imports it a few seconds
    later). Live: Painter's search matches display words, so "worn_painted_metal_panels"
    finds nothing while "Worn Painted Metal Panels" finds it."""
    import time

    queries = [q for q in (title, stem.replace("_", " "), stem) if q]
    end = time.time() + wait_s
    while True:
        for q in queries:
            got, _ = _call_raw("resource.search", {"query": q, "limit": 20}, timeout=15)
            for r in (got or {}).get("resources") or []:
                url = str(r.get("url") or "")
                if f"/{stem}" in url or str(r.get("name", "")).split("/")[-1] == stem:
                    return url
        if time.time() >= end:
            return None
        time.sleep(1.5)


def _tile_m(physical: str) -> float | None:
    """'1.2 m x 1.2 m x 4.51 cm' -> 1.2 (the larger of the first two sizes, in metres)."""
    import re

    sizes = []
    for num, unit in re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*(mm|cm|m)\b", physical or "")[:2]:
        sizes.append(float(num) * {"mm": 0.001, "cm": 0.01, "m": 1.0}[unit])
    return round(max(sizes), 3) if sizes else None
