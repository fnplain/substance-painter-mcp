"""Download a chosen asset into the cache, describe it in ``asset.json``, and optionally copy
it into Painter's user library so it is on the shelf the next time Painter starts.

None of this needs Painter. The manifest is what ``asset_apply`` reads:

    {"id": "polyhaven:rusty_painted_metal", "source": "polyhaven", "kind": "material",
     "name": "...", "license": "CC0", "page": "...", "resolution": "2k",
     "maps": {"basecolor": "/abs/..._diff_2k.jpg", "roughness": ..., "normal_gl": ...},
     "sbsar": null, "hdri": null}
"""
from __future__ import annotations

import json
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any

from . import local, net, sources
from .maps import IMAGE_EXTS, role_of


def _safe_extract(zip_path: Path, dest: Path) -> list[Path]:
    """Extract images only, flat, refusing absolute paths and '..' (zip-slip)."""
    out = []
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = Path(info.filename)
            if info.is_dir() or name.is_absolute() or ".." in name.parts:
                continue
            if name.suffix.lower() not in IMAGE_EXTS:
                continue
            target = dest / name.name
            with z.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(target)
    return out


def _write_manifest(folder: Path, man: dict[str, Any]) -> Path:
    man["downloaded_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    p = folder / "asset.json"
    p.write_text(json.dumps(man, indent=2), "utf-8")
    local._INDEX["at"] = 0.0  # the next local search sees it
    return p


def fetch(asset_id: str, resolution: str = "2k", file_format: str = "auto",
          max_mb: float = 600, kind: str | None = None) -> dict[str, Any]:
    """Download ``polyhaven:<slug>`` or ``ambientcg:<id>``. Returns the manifest (with
    ``manifest_path``). A finished earlier download at the same resolution is reused."""
    src, _, aid = asset_id.partition(":")
    if not aid:
        raise ValueError("asset id looks like 'polyhaven:<slug>' or 'ambientcg:<id>'")
    max_bytes = int(max_mb * 1024 * 1024)
    folder = net.cache_dir() / src / aid / resolution.lower()
    existing = folder / "asset.json"
    if existing.is_file():
        man = json.loads(existing.read_text("utf-8"))
        if all(Path(p).is_file() for p in list((man.get("maps") or {}).values())
               + [man.get("sbsar"), man.get("hdri")] if p):
            return {**man, "manifest_path": str(existing), "reused": True}

    if src == "polyhaven":
        kind = kind or _ph_kind(aid)
        files = net.get_json(f"{sources.PH_API}/files/{aid}")
        chosen = sources.ph_choose_files(files, kind, resolution, file_format, aid)
        if not chosen:
            raise net.NetError(f"Poly Haven lists no usable files for {aid}")
        if kind == "material" and "basecolor" not in chosen:
            raise net.NetError(f"{aid} has no base colour map; not a material")
        total = sum(int(f.get("size") or 0) for f in chosen.values())
        if total > max_bytes:
            raise net.NetError(f"{aid} at {resolution} is {total / 1e6:.0f} MB in all, above "
                               f"max_mb={max_mb:.0f}; pick a lower resolution or raise max_mb")
        paths = {role: str(net.download(f["url"], folder / f["name"], f.get("size"), f.get("md5"),
                                        max_bytes)) for role, f in chosen.items()}
        meta = sources.ph_catalogue(kind).get(aid, {})
        man = {"id": asset_id, "source": src, "kind": kind, "name": meta.get("name") or aid,
               "tags": meta.get("tags") or [], "license": "CC0", "credit": sources.PH_CREDIT,
               "page": f"https://polyhaven.com/a/{aid}", "thumbnail": meta.get("thumbnail_url"),
               "resolution": next(iter(chosen.values())).get("resolution", resolution),
               "maps": {r: p for r, p in paths.items() if r != "hdri"},
               "hdri": paths.get("hdri"), "sbsar": None}
        if "normal_gl" in man["maps"] or "normal_dx" in man["maps"]:
            man["normal_format"] = "OpenGL" if "normal_gl" in man["maps"] else "DirectX"
    elif src == "ambientcg":
        asset = sources.acg_details(aid)
        d = sources.acg_choose_download(asset, resolution, file_format)
        url, ext = d["url"], d.get("extension", "")
        name = url.split("file=")[-1].rsplit("/", 1)[-1] or f"{aid}.{ext}"
        got = net.download(url, folder / name, d.get("size"), None, max_bytes)
        thumbs = asset.get("thumbnails") or {}
        man = {"id": asset_id, "source": src, "name": aid, "tags": asset.get("tags") or [],
               "license": "CC0", "page": f"https://ambientcg.com/view?id={aid}",
               "thumbnail": thumbs.get("256-JPG-242424") or thumbs.get("256-PNG"),
               "resolution": str(d.get("attributes", resolution)).split("-")[0].lower(),
               "maps": {}, "sbsar": None, "hdri": None}
        if ext == "sbsar":
            man.update(kind="substance", sbsar=str(got))
        elif ext == "zip":
            maps: dict[str, str] = {}
            hdri = None
            for f in _safe_extract(got, folder):
                if f.suffix.lower() in (".hdr", ".exr") and (kind == "hdri" or "hdri" in str(d.get("attributes", "")).lower()):
                    hdri = str(f)
                    continue
                role = role_of(f.name, aid)
                if role and role not in maps:
                    maps[role] = str(f)
            got.unlink(missing_ok=True)
            man.update(kind="hdri" if hdri and not maps else "material", maps=maps, hdri=hdri)
            if "normal_gl" in maps or "normal_dx" in maps:
                man["normal_format"] = "OpenGL" if "normal_gl" in maps else "DirectX"
        elif ext in ("hdr", "exr"):
            man.update(kind="hdri", hdri=str(got))
        else:
            raise net.NetError(f"unexpected ambientCG download type {ext!r}")
    else:
        raise ValueError(f"cannot download from {src!r}: only polyhaven and ambientcg have "
                         "public download APIs (Adobe assets download inside Painter or on the website)")
    path = _write_manifest(folder, man)
    return {**man, "manifest_path": str(path)}


def _ph_kind(slug: str) -> str:
    for kind in ("material", "hdri"):
        try:
            if slug in sources.ph_catalogue(kind):
                return kind
        except net.NetError:
            raise
    raise net.NetError(f"Poly Haven has no texture or HDRI called {slug!r}")


def stage_to_painter_library(man: dict[str, Any], library: Path | None = None) -> dict[str, Any]:
    """Copy a downloaded asset into Painter's user library folders (materials/, textures/,
    environments/). Painter reads these when it starts; nothing here needs Painter running."""
    library = library or local.painter_user_library()
    copied: list[str] = []

    def put(src: str, kind: str, sub: str | None = None) -> None:
        folder = local.shelf_subfolder(library, kind)
        if sub:
            folder = folder / sub
        folder.mkdir(parents=True, exist_ok=True)
        dst = folder / Path(src).name
        if not dst.exists() or dst.stat().st_size != Path(src).stat().st_size:
            shutil.copy2(src, dst)
        copied.append(str(dst))

    if man.get("sbsar"):
        put(man["sbsar"], "substance")
    if man.get("hdri"):
        put(man["hdri"], "hdri")
    safe_id = str(man.get("id", "asset")).replace(":", "_")
    for p in (man.get("maps") or {}).values():
        put(p, "texture", safe_id)
    return {"library": str(library), "copied": copied,
            "note": "Painter picks these up when it next starts (or when its shelf rescans)."}
