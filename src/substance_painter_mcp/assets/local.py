"""What is already on this machine, found without Painter running.

Roots, in order: Painter's user library (``<Documents>/Adobe/Adobe Substance 3D Painter/assets``,
where Painter's Substance 3D Assets window downloads to by default), the shelf folders Painter
reported the last time it was reachable, ``SP_MCP_LIBRARY_DIRS`` (os.pathsep separated),
``.sbsar`` / ``.spsm`` files in Downloads (where the Adobe website saves them), and this
server's download cache.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from . import net
from .maps import score

PAINTER_DIR = "Adobe Substance 3D Painter"
EXT_KIND = {".sbsar": "substance", ".spsm": "smart_material", ".spmsk": "smart_mask"}
MAX_FILES = 40000
MAX_DEPTH = 7

#: Painter user-library sub-folders by resource kind (Painter assigns usage by folder).
SHELF_FOLDER = {"substance": "materials", "material": "materials", "texture": "textures",
                "hdri": "environments", "smart_material": "smart-materials",
                "smart_mask": "smart-masks", "generator": "generators", "filter": "effects"}


def documents_dirs() -> list[Path]:
    out: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as k:
                out.append(Path(os.path.expandvars(winreg.QueryValueEx(k, "Personal")[0])))
        except OSError:
            pass
        out.append(Path.home() / "OneDrive" / "Documents")
    out.append(Path.home() / "Documents")
    return out


def painter_user_library() -> Path:
    """Painter's own user library folder (the "Your assets" shelf)."""
    env = os.environ.get("SP_MCP_PAINTER_LIBRARY")
    if env:
        return Path(env).expanduser()
    for d in documents_dirs():
        p = d / "Adobe" / PAINTER_DIR / "assets"
        if p.is_dir():
            return p
    return documents_dirs()[0] / "Adobe" / PAINTER_DIR / "assets"


def shelf_subfolder(library: Path, kind: str) -> Path:
    """The existing sub-folder for a kind, matched case-insensitively; lower case if new."""
    name = SHELF_FOLDER.get(kind, "materials")
    if library.is_dir():
        for child in library.iterdir():
            if child.is_dir() and child.name.lower() == name:
                return child
    return library / name


def _shelves_file() -> Path:
    return net.cache_dir() / "painter_shelves.json"


def remember_shelves(shelves: list[dict[str, Any]]) -> None:
    """Keep the shelf folders Painter reports, so they are searched while Painter is closed."""
    paths = [s.get("path") for s in shelves if isinstance(s, dict) and s.get("path")]
    if paths:
        _shelves_file().write_text(json.dumps({"paths": paths, "saved": time.time()}), "utf-8")


def roots() -> list[tuple[str, Path, bool]]:
    """(label, folder, sbsar_and_spsm_only)."""
    out: list[tuple[str, Path, bool]] = [("painter library", painter_user_library(), False)]
    try:
        for p in json.loads(_shelves_file().read_text("utf-8")).get("paths", []):
            out.append(("painter shelf", Path(p), False))
    except (OSError, ValueError):
        pass
    for p in filter(None, os.environ.get("SP_MCP_LIBRARY_DIRS", "").split(os.pathsep)):
        out.append(("extra", Path(p).expanduser(), False))
    out.append(("downloads", Path.home() / "Downloads", True))
    out.append(("cache", net.cache_dir(), False))
    seen: set[str] = set()
    uniq = []
    for label, p, only in out:
        key = os.path.normcase(str(p.resolve())) if p.exists() else str(p)
        if key not in seen and p.is_dir():
            seen.add(key)
            uniq.append((label, p, only))
    return uniq


def _kind_for(path: Path, ext: str) -> str | None:
    if ext in EXT_KIND:
        if ext == ".sbsar":
            parts = {x.lower() for x in path.parts[-4:-1]}
            if parts & {"generators", "generator"}:
                return "generator"
            if parts & {"effects", "filters", "filter"}:
                return "filter"
        return EXT_KIND[ext]
    if ext in (".hdr", ".exr") and any(x.lower() == "environments" for x in path.parts[-4:-1]):
        return "hdri"
    return None


_INDEX: dict[str, Any] = {"at": 0.0, "items": []}


def index(refresh: bool = False) -> list[dict[str, Any]]:
    """Every usable file under the roots (cached for ten minutes)."""
    if not refresh and _INDEX["items"] and time.time() - _INDEX["at"] < 600:
        return _INDEX["items"]
    items: list[dict[str, Any]] = []
    manifests: list[Path] = []
    count = 0
    for label, root, only_packed in roots():
        stack = [(root, 0)]
        while stack and count < MAX_FILES:
            folder, depth = stack.pop()
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            for e in entries:
                if e.name.startswith((".", "_")):
                    continue
                if e.is_dir(follow_symlinks=False):
                    if depth < MAX_DEPTH and not (only_packed and depth >= 2):
                        stack.append((Path(e.path), depth + 1))
                    continue
                count += 1
                p = Path(e.path)
                if e.name == "asset.json":
                    manifests.append(p)
                    continue
                if label == "cache":  # downloads are listed once, from their manifests
                    continue
                ext = p.suffix.lower()
                if only_packed and ext not in (".sbsar", ".spsm"):
                    continue
                kind = _kind_for(p, ext)
                if kind is None:
                    continue
                items.append({"id": f"local:{p}", "source": "local", "name": p.stem.replace("_", " "),
                              "kind": kind, "path": str(p), "where": label,
                              "folder": " ".join(p.parts[-3:-1])})
    for m in manifests:
        try:
            man = json.loads(m.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        items.append({"id": man.get("id"), "source": "local", "name": man.get("name"),
                      "kind": man.get("kind"), "path": str(m), "where": "downloaded",
                      "tags": man.get("tags") or [], "origin": man.get("source"),
                      "resolution": man.get("resolution"), "thumbnail": man.get("thumbnail")})
    _INDEX.update(at=time.time(), items=items)
    return items


def search(query: str, kind: str = "material", limit: int = 20, refresh: bool = False) -> list[dict[str, Any]]:
    ok_kinds = {"material": {"material", "substance", "smart_material"},
                "substance": {"substance"}, "hdri": {"hdri"}, "decal": {"material", "substance"},
                "smart_material": {"smart_material"}, "smart_mask": {"smart_mask"}}.get(kind)
    out = []
    for it in index(refresh):
        if ok_kinds is not None and it.get("kind") not in ok_kinds:
            continue
        s = score(query, it.get("name") or "", it.get("tags") or [], it.get("folder") or "")
        if s >= 0.5:
            out.append({**it, "score": s, "license": "yours"})
    out.sort(key=lambda c: -c["score"])
    return out[:limit]


def find_manifest(asset_id: str) -> Path | None:
    """The newest download manifest of a source asset id ("polyhaven:<slug>")."""
    src, _, aid = asset_id.partition(":")
    base = net.cache_dir() / src / aid
    found = sorted(base.glob("*/asset.json"), key=lambda p: p.stat().st_mtime) if base.is_dir() else []
    return found[-1] if found else None
