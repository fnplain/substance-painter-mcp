"""Events and background jobs: react to what Painter does, and start long work without
holding the conversation (bakes, exports, saves).

Waiting happens here, by polling the bridge, never inside Painter.
"""
from __future__ import annotations

import json
import time
from typing import Any

from .bridge import BridgeError
from .server import _bridge, _json_arg, mcp


def _err(exc: Any) -> str:
    return json.dumps({"error": str(exc), **({"kind": exc.kind} if getattr(exc, "kind", None) else {})})


def _types(value: Any) -> Any:
    if value is None or isinstance(value, list):
        return value
    text = str(value).strip()
    if text.startswith("["):
        return json.loads(text)
    return [t.strip() for t in text.split(",") if t.strip()] or None


def _matches(event: dict[str, Any], match: dict[str, Any] | None) -> bool:
    """Every key in ``match`` equals (or, for strings, is contained in) the event's field."""
    if not match:
        return True
    data = event.get("data") or {}
    for k, want in match.items():
        got = data.get(k)
        if isinstance(want, str) and isinstance(got, str):
            if want.lower() not in got.lower():
                return False
        elif got != want:
            return False
    return True


def wait_for(call, types: Any, since: int | None, timeout: float, match: dict[str, Any] | None,
             interval: float = 0.25, clock=time.monotonic, sleep=time.sleep) -> dict[str, Any]:
    """Poll events.poll until an event of ``types`` matching ``match`` arrives after ``since``
    (default: now). Returns {"event", "waited"} or {"timeout": true, "last_seq"}."""
    t0 = clock()
    if since is None:
        since = call("events.poll", {"since": 0, "limit": 0})["last_seq"]
    seen = since
    while True:
        got = call("events.poll", {"since": seen, "types": types, "limit": 200})
        for e in got["events"]:
            if _matches(e, match):
                return {"event": e, "waited": round(clock() - t0, 2), "last_seq": got["last_seq"]}
        seen = got["last_seq"]
        if clock() - t0 >= timeout:
            return {"timeout": True, "waited": round(clock() - t0, 2), "last_seq": seen}
        sleep(interval)


@mcp.tool()
def painter_events(action: str = "poll", types: str | list[str] | None = None, since: int | None = None,
                   timeout: float = 60.0, match_json: str | dict[str, Any] | None = None,
                   limit: int = 100) -> str:
    """What has Painter done? Events since a point, or wait for one.

    action:
      poll   events after sequence number ``since`` (0 = everything kept, last 2000);
             returns events and last_seq to pass as ``since`` next time.
      wait   block until an event of ``types`` (matching ``match_json``) arrives after
             ``since`` (default: now), up to ``timeout`` seconds. E.g. types="BakingProcessEnded",
             types="ExportTexturesEnded", types="ProjectSaved", or "bake" / "export" substrings.
      types  every event type Painter 12 has, with fields and how often each was seen.
      clear  empty the kept history.
    Frequent events (texture recomputes, camera moves, bake progress) are folded into one
    record with a count. Types include ProjectOpened / Saved / Closed, BakingProcess*,
    ExportTextures*, ShelfCrawling*, ReloadResources*, BusyStatusChanged, TextureStateEvent,
    LayerStacksModelDataChanged, CameraPropertiesChanged.
    """
    try:
        names = _types(types)
        if action == "types":
            return json.dumps(_bridge.call("events.types", {}), indent=2, default=str)
        if action == "clear":
            return json.dumps(_bridge.call("events.clear", {}), indent=2)
        if action == "poll":
            return json.dumps(_bridge.call("events.poll", {"since": since or 0, "types": names,
                                                           "limit": limit}), indent=2, default=str)
        if action == "wait":
            match = _json_arg(match_json, "match_json") if match_json else None
            out = wait_for(lambda op, p: _bridge.call(op, p), names, since, float(timeout), match)
            return json.dumps(out, indent=2, default=str)
        return _err(f"Unknown action {action!r}: poll, wait, types, clear")
    except (BridgeError, ValueError) as exc:
        return _err(exc)


def wait_job(call, job_id: int, timeout: float, interval: float = 0.5, clock=time.monotonic,
             sleep=time.sleep) -> dict[str, Any]:
    t0 = clock()
    while True:
        job = call("jobs.status", {"id": job_id})
        if job["state"] not in ("queued", "running"):
            return job
        if clock() - t0 >= timeout:
            return {**job, "timeout": True}
        sleep(interval)


@mcp.tool()
def painter_jobs(action: str = "list", kind: str | None = None,
                 params_json: str | dict[str, Any] | None = None, op: str | None = None,
                 job_id: int | None = None, timeout: float = 600.0) -> str:
    """START LONG WORK IN THE BACKGROUND and check on it: bakes, exports, saves.

    action:
      start   queue a job, get its id at once. kind + params_json:
                bake            {"texture_sets": "*" or [names]}  (Painter bakes them in turn)
                export_engine   painter_export_engine's settings {"profile", "out_dir", ...}
                export_textures {"config": {...export config...}}
                export_maps     {"maps": [...], "size": 512}
                export          painter_export's settings {"preset", "out_dir", "texture_sets",
                                "size", "format", "bit_depth", "padding", "maps": [...], ...}
                export_mesh     {"path": ".../mesh.fbx", "mesh": "base", "textures": false}
                project_file    {"action": "save_copy", "path": ...}
                op              any bridge op: op="<name>", params_json its parameters
              {"dry_run": true} in params runs ops that support it straight away instead.
      status  one job (job_id) or all: queued / running / done / failed / cancelled, with
              the result or error and seconds taken. A running bake shows its queue.
      wait    until the job ends or ``timeout`` seconds pass.
      list    every job, newest first.
      cancel  a queued job, or a running bake (Painter stops the current set).
    Exports run inside Painter in one piece: Painter is busy until it ends, but the
    conversation is not held up. Use painter_events(action="wait", types="ExportTexturesEnded")
    or this tool's wait to know when it is done.
    """
    try:
        if action == "start":
            if not kind:
                return _err("start needs kind (bake, export, export_mesh, export_engine, "
                            "export_textures, export_maps, project_file, op)")
            p: dict[str, Any] = {"kind": kind,
                                 "params": _json_arg(params_json, "params_json") or {}}
            if op:
                p["op"] = op
            return json.dumps(_bridge.call("jobs.start", p), indent=2, default=str)
        if action in ("status", "list"):
            p = {"id": job_id} if (action == "status" and job_id is not None) else {}
            return json.dumps(_bridge.call("jobs.status", p), indent=2, default=str)
        if action == "wait":
            if job_id is None:
                return _err("wait needs job_id")
            return json.dumps(wait_job(lambda o, q: _bridge.call(o, q, timeout=max(60.0, timeout)),
                                       int(job_id), float(timeout)), indent=2, default=str)
        if action == "cancel":
            if job_id is None:
                return _err("cancel needs job_id")
            return json.dumps(_bridge.call("jobs.cancel", {"id": job_id}), indent=2, default=str)
        return _err(f"Unknown action {action!r}: start, status, wait, list, cancel")
    except (BridgeError, ValueError) as exc:
        return _err(exc)
