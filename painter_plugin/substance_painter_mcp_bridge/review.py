"""Pure helpers (no Painter imports, unit-tested offline): layer-stack diff, bake preflight,
project audit. The ops in ops.py gather the facts from Painter; the judgement lives here."""
from __future__ import annotations

import re
from typing import Any

_FIELDS = ("name", "type", "visible", "opacity", "blending_mode", "has_mask")


def flatten(trees: dict[str, list[dict]]) -> dict[int, dict[str, Any]]:
    """{texture set: [deep node dicts]} -> {uid: summary with its path and position}."""
    out: dict[int, dict[str, Any]] = {}

    def walk(n, path, where, index):
        me = f"{path}/{n.get('name')}"
        entry = {k: n.get(k) for k in _FIELDS if k in n}
        entry.update(path=me, slot=where, index=index)
        out[n["uid"]] = entry
        for key in ("sub_layers", "content_effects", "mask_effects"):
            for i, c in enumerate(n.get(key) or []):
                walk(c, me, key, i)

    for ts, roots in trees.items():
        for i, n in enumerate(roots):
            walk(n, ts, "root", i)
    return out


def diff(before: dict[int, dict], after: dict[int, dict]) -> dict[str, Any]:
    """What an operation did to the layer stacks: nodes added, removed, changed."""
    added = [{"uid": u, **{k: v[k] for k in ("path", "type") if k in v}} for u, v in after.items() if u not in before]
    removed = [{"uid": u, **{k: v[k] for k in ("path", "type") if k in v}} for u, v in before.items()
               if u not in after]
    changed = []
    for u, a in after.items():
        b = before.get(u)
        if b is None:
            continue
        d = {k: [b.get(k), a.get(k)] for k in (*_FIELDS, "path", "index") if b.get(k) != a.get(k)}
        if "path" in d and "name" not in d and b["path"].rsplit("/", 1)[0] == a["path"].rsplit("/", 1)[0]:
            d.pop("path")
        if d:
            changed.append({"uid": u, "path": a["path"], "changes": d})
    return {"added": added, "removed": removed, "changed": changed,
            "summary": f"{len(added)} added, {len(removed)} removed, {len(changed)} changed"}


# ---------------------------------------------------------------------------------------------
def _local_path(url: str) -> str:
    """file:///C:/a%20b.fbx -> C:/a b.fbx ; plain paths pass through."""
    from urllib.parse import unquote, urlparse

    if "://" not in url:
        return url
    p = unquote(urlparse(url).path)
    return p[1:] if re.match(r"^/[A-Za-z]:", p) else p


def _prop(common: list[dict], *needles: str):
    for p in common:
        key = str(p.get("key", p.get("name", ""))).lower().replace("_", "").replace(" ", "")
        if any(n in key for n in needles):
            return p
    return None


#: bakers that read the high-poly mesh (or the low poly standing in for it)
_NEEDS_HIGH = {"Normal", "AO", "Curvature", "Thickness", "Height", "BentNormals", "ID", "Opacity"}


def preflight(ts_name: str, common: list[dict], enabled: list[str], baked: list[str], exists) -> dict[str, Any]:
    """Problems that would waste a bake, from one texture set's bake settings.

    ``common``: marshalled common parameters ([{"key", "value", ...}]); ``enabled``: baker
    names; ``baked``: mesh maps that already exist; ``exists``: path -> bool."""
    problems, warnings, facts = [], [], {}
    hp = _prop(common, "hipolymesh", "highpolymesh", "highdefinitionmesh")
    low_as_high = _prop(common, "lowashigh", "lowpolyashigh", "uselowpoly")
    use_low = bool(low_as_high and low_as_high.get("value"))
    paths = [p for p in re.split(r"[;\n]", str(hp.get("value") or "")) if p.strip()] if hp else []
    facts["high_poly"] = paths or ("low poly used as high poly" if use_low else None)
    need = sorted(set(enabled) & _NEEDS_HIGH)
    if not enabled:
        problems.append("no baker is enabled: the bake would produce nothing")
    for p in paths:
        if "://" not in p:
            problems.append(f"high-poly path is not a file:/// URL ({p}): Painter accepts it, reports success "
                            "and bakes nothing from it")
        elif not exists(_local_path(p)):
            problems.append(f"high-poly file not found: {_local_path(p)}")
    if not paths and not use_low and need:
        warnings.append(f"no high-poly mesh and 'use low poly as high poly' is off: {', '.join(need)} "
                        "will bake from the low poly's own normals only")
    cage = _prop(common, "cagemesh")
    if cage and cage.get("value"):
        for p in re.split(r"[;\n]", str(cage["value"])):
            if p.strip() and "://" in p and not exists(_local_path(p)):
                problems.append(f"cage file not found: {_local_path(p)}")
    for nm in ("maxfrontaldistance", "maxreardistance", "maxheight", "maxdepth"):
        d = _prop(common, nm)
        if d and isinstance(d.get("value"), (int, float)) and d["value"] <= 0 and paths:
            warnings.append(f"{d.get('key')} is {d['value']}: rays cannot reach the high poly")
    size = _prop(common, "outputsize", "size")
    if size is not None:
        facts["output_size"] = size.get("value")
    facts["enabled_bakers"] = sorted(enabled)
    facts["already_baked"] = sorted(baked)
    return {"texture_set": ts_name, "ok": not problems, "problems": problems, "warnings": warnings, **facts}


# ---------------------------------------------------------------------------------------------
_DEFAULT_NAME = re.compile(r"^(fill layer|layer|paint layer|folder|group|fill|paint|levels|filter|generator)"
                           r"(\s+\d+)?$", re.I)


def _layer_rows(trees: dict[str, list[dict]]) -> list[dict[str, Any]]:
    """Every layer (root or in a group; not effects) with its texture set, names from the
    root down, parent uid (None at the root) and node dict."""
    rows: list[dict[str, Any]] = []

    def walk(n, ts, names, parent):
        me = [*names, str(n.get("name"))]
        rows.append({"uid": n["uid"], "ts": ts, "names": me, "parent": parent, "node": n})
        for c in n.get("sub_layers") or []:
            walk(c, ts, me, n["uid"])

    for ts, roots in trees.items():
        for n in roots:
            walk(n, ts, [], None)
    return rows


#: how layer paths read in reports, as in layers.find / layers.inspect ("Group > Layer");
#: a name may itself hold "/" or ">", so each entry also carries its uid
PATH_SEP = " > "


def _where(row: dict[str, Any]) -> dict[str, Any]:
    return {"uid": row["uid"], "texture_set": row["ts"], "path": PATH_SEP.join(row["names"])}


def audit(trees: dict[str, list[dict]], project_resources: list[str], used_resources: list[str],
          own_prefix: str = "claude_") -> dict[str, Any]:
    """Things worth tidying before hand-off. Returns counts and the first few examples, each
    {"uid", "texture_set", "path": "Group > Layer"} (names may hold "/": the structure, not
    the path text, decides parents, empty groups and duplicates)."""
    rows = _layer_rows(trees)
    default_named = [_where(r) for r in rows if _DEFAULT_NAME.match(str(r["node"].get("name") or ""))]
    hidden = [_where(r) for r in rows if r["node"].get("visible") is False]
    zero = [_where(r) for r in rows if r["node"].get("opacity") == 0]
    empty_groups = [_where(r) for r in rows
                    if str(r["node"].get("type", "")).lower().startswith("group")
                    and not r["node"].get("sub_layers")]
    siblings: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        siblings.setdefault((r["ts"], r["parent"], r["names"][-1]), []).append(r)
    dup = [{"texture_set": same[0]["ts"], "group": PATH_SEP.join(same[0]["names"][:-1]) or None,
            "name": same[0]["names"][-1], "uids": [r["uid"] for r in same]}
           for same in siblings.values() if len(same) > 1]
    used = set(used_resources)
    unused = [r for r in project_resources if r not in used]
    own_unused = [r for r in unused if r.rsplit("/", 1)[-1].startswith(own_prefix)]

    def few(xs):
        return {"count": len(xs), "examples": xs[:8]} if xs else {"count": 0}

    out = {"layers": len(rows), "default_named_layers": few(default_named), "hidden_layers": few(hidden),
           "zero_opacity_layers": few(zero), "empty_groups": few(empty_groups),
           "duplicate_names_in_same_group": few(dup),
           "unused_project_resources": few(unused), "unused_mask_images_from_this_tool": len(own_unused)}
    if own_unused:
        out["cleanup"] = ("repainting leaves the replaced mask images embedded in the .spp; Painter has no "
                          "API to delete them. File > Clean removes unused resources (it also clears history).")
    return out
