"""Painter events and background jobs.

Events: every ``substance_painter.event`` class is recorded into a ring buffer with a
sequence number, so a client can poll "what happened since N" (project opened / saved,
bake started / progress / ended, export ended, shelf crawled, texture recomputed, ...).
Very frequent events (texture recomputes, camera moves, bake progress) are folded into
the previous record of the same type with a count, so they cannot flood the buffer.
Waiting is done by the MCP server polling ``events.poll``; nothing here ever blocks
Painter's main thread.

Jobs: ``jobs.start`` queues any bridge op to run on Painter's next idle moment and
returns a job id at once; ``jobs.status`` reports queued / running / done / failed with
the op's result or error. Bakes are asynchronous in Painter itself: a bake job follows
the bake queue and the bake events until every texture set has finished.

State lives on the ``substance_painter.event`` module so a plugin reload keeps the
history and swaps the handlers instead of connecting them twice.
"""
from __future__ import annotations

import inspect
import time
from collections import deque
from typing import Any, Callable

import substance_painter.event as spevent

from . import marshal
from .ops import _try
from .registry import OpError, dispatch, op, require

#: folded into the previous record of the same type when they repeat within FOLD_SECONDS
NOISY = {
    "TextureStateEvent", "LayerStacksModelDataChanged", "CameraPropertiesChanged",
    "EngineComputationsStatusChanged", "BakingProcessProgress", "BusyStatusChanged",
}
FOLD_SECONDS = 1.0
CAPACITY = 2000


def _state() -> dict[str, Any]:
    st = getattr(spevent, "_mcp_events", None)
    if st is None:
        st = {"log": deque(maxlen=CAPACITY), "seq": 0, "handlers": {}, "counts": {},
              "jobs": {}, "job_seq": 0}
        spevent._mcp_events = st
    return st


def event_classes() -> dict[str, type]:
    base = getattr(spevent, "Event", None)
    out = {}
    for name in dir(spevent):
        if name.startswith("_"):  # _DunamisEvent, _TestEvent ...: Painter's own internals
            continue
        c = getattr(spevent, name)
        if inspect.isclass(c) and base is not None and issubclass(c, base) and c is not base:
            out[name] = c
    return out


def _fields(evt: Any) -> dict[str, Any]:
    names = list(getattr(evt, "__dataclass_fields__", {}) or {})
    if not names:
        names = [a for a in vars(evt)] if hasattr(evt, "__dict__") else []
    out = {}
    for n in names:
        if n.startswith("_"):
            continue
        v = _try(lambda n=n: getattr(evt, n))
        if callable(v):
            continue
        out[n] = marshal.value(v)
    return out


def record(type_name: str, evt: Any, now: float | None = None) -> None:
    st = _state()
    now = time.time() if now is None else now
    st["counts"][type_name] = st["counts"].get(type_name, 0) + 1
    log = st["log"]
    if type_name in NOISY and log and log[-1]["type"] == type_name \
            and now - log[-1]["time"] <= FOLD_SECONDS:
        last = log[-1]
        last["count"] = last.get("count", 1) + 1
        last["time"] = now
        last["data"] = _fields(evt)
        return
    st["seq"] += 1
    log.append({"seq": st["seq"], "time": now, "type": type_name, "data": _fields(evt)})


def _handler(type_name: str) -> Callable[[Any], None]:
    def on_event(evt: Any) -> None:
        try:
            record(type_name, evt)
        except Exception:  # noqa: BLE001 - an event hook must never raise into Painter
            pass
        _on_event_jobs(type_name, evt)

    return on_event


def connect() -> list[str]:
    """(Re)connect one handler per event class; old handlers from a previous load go."""
    st = _state()
    for cls, fn in list(st["handlers"].values()):
        _try(lambda cls=cls, fn=fn: spevent.DISPATCHER.disconnect(cls, fn))
    st["handlers"].clear()
    for name, cls in event_classes().items():
        fn = _handler(name)
        connect_fn = getattr(spevent.DISPATCHER, "connect_strong", None) or spevent.DISPATCHER.connect
        connect_fn(cls, fn)
        st["handlers"][name] = (cls, fn)
    return sorted(st["handlers"])


@op("events.types")
def events_types(params: dict[str, Any]) -> dict[str, Any]:
    """Every event type this Painter has, its fields, and how often each was seen."""
    st = _state()
    if not st["handlers"]:
        connect()
    out = {}
    for name, cls in event_classes().items():
        out[name] = {"fields": list(getattr(cls, "__dataclass_fields__", {}) or {}),
                     "seen": st["counts"].get(name, 0),
                     "about": (cls.__doc__ or "").strip().split("\n")[0][:160]}
    return {"types": out, "last_seq": st["seq"]}


def _wanted(types: Any) -> set[str] | None:
    if types in (None, "*", "all", []):
        return None
    names = [types] if isinstance(types, str) else list(types)
    known = {n.lower(): n for n in event_classes()}
    out = set()
    for n in names:
        key = str(n).lower()
        stem = key.rstrip("eds") or key  # "bake" finds Baking*, "saved" finds ProjectSaved
        hits = [v for k, v in known.items() if k == key] or [v for k, v in known.items() if key in k] \
            or [v for k, v in known.items() if stem in k]
        if not hits:
            raise OpError(f"No event type matching {n!r}. Types: {', '.join(sorted(known.values()))}",
                          kind="bad_params")
        out.update(hits)
    return out


@op("events.poll")
def events_poll(params: dict[str, Any]) -> dict[str, Any]:
    """Events after sequence number ``since`` (default 0), optionally only ``types``
    (names or substrings, e.g. "bake", "export"), at most ``limit`` (default 100)."""
    st = _state()
    if not st["handlers"]:
        connect()
    since = int(params.get("since") or 0)
    wanted = _wanted(params.get("types"))
    limit = int(params.get("limit", 100))
    log = list(st["log"])
    rows = [dict(e) for e in log if e["seq"] > since and (wanted is None or e["type"] in wanted)]
    out = {"events": rows[:limit], "last_seq": st["seq"], "now": time.time()}
    if log and since and since < log[0]["seq"] - 1:
        out["missed"] = log[0]["seq"] - 1 - since  # older than the buffer keeps
    if limit > 0 and len(rows) > limit:
        out["more"] = True
        out["last_seq"] = rows[limit - 1]["seq"]
    return out


@op("events.clear")
def events_clear(params: dict[str, Any]) -> dict[str, Any]:
    st = _state()
    n = len(st["log"])
    st["log"].clear()
    return {"cleared": n, "last_seq": st["seq"]}


# ---------------------------------------------------------------------------
# background jobs
# ---------------------------------------------------------------------------


def _schedule(fn: Callable[[], None]) -> None:
    """Run ``fn`` on Painter's main thread after the current request has been answered."""
    from PySide6 import QtCore

    QtCore.QTimer.singleShot(0, fn)


#: kind -> (bridge op, fixed params). "op" runs any op named in the job's "op".
KINDS = {
    "export_engine": "export.profile",
    "export_textures": "export.textures",
    "export_maps": "export.maps",
    "export": "export.run",
    "export_mesh": "export.mesh",
    "project_file": "project.file",
    "bake": "baking.queue",
    "op": None,
}
NO_JOB_OPS = {"jobs.start", "jobs.status", "jobs.cancel", "events.poll", "bridge.reload"}


def _dispatch_as(session: Any, name: str, params: dict[str, Any]) -> Any:
    """Dispatch under the session of the connection that queued the job. A job runs from a
    Qt timer after that request has been answered, when no session is active, so without this
    it would run under the plugin's base policy and skip the connection's restrictions
    (exec mode, allowed folders) and the file checks in sinks.py."""
    from . import policy

    if session is None:
        return dispatch(name, params)
    with policy.active(session):
        return dispatch(name, params)


def _job_out(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    end = job.get("ended") or time.time()
    if job.get("started"):
        out["seconds"] = round(end - job["started"], 2)
    return out


def _run(job_id: int) -> None:
    st = _state()
    job = st["jobs"][job_id]
    if job["state"] != "queued":
        return
    job["state"], job["started"] = "running", time.time()
    outer, st["current_job"] = st.get("current_job"), job_id
    try:
        result = _dispatch_as(job.get("_session"), job["op"], job["_params"])
    except Exception as exc:  # noqa: BLE001 - the job reports the error instead
        job.update(state="failed", ended=time.time(),
                   error=str(exc), error_kind=getattr(exc, "kind", type(exc).__name__))
        return
    finally:
        st["current_job"] = outer
    if job["kind"] == "bake":
        job["result"] = result  # the bake runs on: finished by the bake events
        if not result.get("pending") and result.get("current") is None:
            job.update(state="done", ended=time.time())
        return
    job.update(state="done", ended=time.time(), result=result)


def _on_event_jobs(type_name: str, evt: Any) -> None:
    if type_name != "BakingProcessEnded":
        return
    st = _state()
    for job in st["jobs"].values():
        if job["kind"] != "bake" or job["state"] != "running":
            continue
        q = _try(lambda: dispatch("baking.queue", {})) or {}
        job["result"] = q
        job.setdefault("ended_sets", []).append(marshal.value(getattr(evt, "status", None)))
        if "cancel" in str(getattr(evt, "status", "")).lower() or (
            q.get("cancelled") and not q.get("pending")
        ):  # a cancelled queue ends with the set that was running
            job.update(state="cancelled", ended=time.time())
        elif not q.get("pending") and len(job["ended_sets"]) >= job.get("sets", 1):
            job.update(state="done", ended=time.time())


def pending_jobs() -> list[str]:
    """The jobs that are queued or running, as "job 3 (export.maps, queued)", leaving out the
    job whose op is asking (a job may close the project itself)."""
    st = _state()
    me = st.get("current_job")
    return [f"job {j['id']} ({j['op']}, {j['state']})"
            for j in sorted(st["jobs"].values(), key=lambda j: j["id"])
            if j["state"] in ("queued", "running") and j["id"] != me]


@op("jobs.start")
def jobs_start(params: dict[str, Any]) -> dict[str, Any]:
    """Queue a job and return its id at once. ``kind``: export_engine, export_textures,
    export_maps, export, export_mesh, project_file, bake (``params.texture_sets``), or op (with ``op``: any
    bridge op name). ``params``: that op's parameters."""
    st = _state()
    if not st["handlers"]:
        connect()
    kind = str(require(params, "kind"))
    if kind not in KINDS:
        raise OpError(f"Unknown job kind {kind!r}. Kinds: {', '.join(KINDS)}", kind="bad_params")
    op_name = KINDS[kind] or str(require(params, "op"))
    if op_name in NO_JOB_OPS or op_name.startswith("jobs."):
        raise OpError(f"{op_name} cannot run as a job.", kind="bad_params")
    from .registry import op_names

    if op_name not in op_names():
        raise OpError(f"No op {op_name!r}.", kind="unknown_op")
    job_params = dict(params.get("params") or {})
    from . import policy, registry

    session = policy.current_session()
    # refuse now what the job would be refused when it runs, under the same session
    registry.precheck(op_name, job_params)
    if kind == "bake":
        if any(j["kind"] == "bake" and j["state"] in ("queued", "running") for j in st["jobs"].values()):
            raise OpError("A bake job is already running.", kind="bake_in_progress")
        job_params.setdefault("texture_sets", "*")
    if job_params.get("dry_run"):
        return {"dry_run": True, "result": _dispatch_as(session, op_name, job_params)}
    st["job_seq"] += 1
    job_id = st["job_seq"]
    job = {"id": job_id, "kind": kind, "op": op_name, "state": "queued", "queued": time.time(),
           "_params": job_params, "_session": session}
    if kind == "bake":
        sets = job_params["texture_sets"]
        import substance_painter.textureset as textureset

        job["sets"] = len(textureset.all_texture_sets()) if sets in ("*", "all") else len(sets)
    st["jobs"][job_id] = job
    # keep the table small: drop the oldest finished jobs past 50
    finished = [j for j in st["jobs"].values() if j["state"] not in ("queued", "running")]
    for old in sorted(finished, key=lambda j: j["id"])[:-50]:
        st["jobs"].pop(old["id"], None)
    _schedule(lambda: _run(job_id))
    return _job_out(job)


@op("jobs.status")
def jobs_status(params: dict[str, Any]) -> dict[str, Any]:
    """One job (``id``) or, without an id, every job, newest first."""
    st = _state()
    if params.get("id") is not None:
        job = st["jobs"].get(int(params["id"]))
        if job is None:
            raise OpError(f"No job {params['id']}.", kind="unknown_job")
        if job["kind"] == "bake" and job["state"] == "running":
            q = _try(lambda: dispatch("baking.queue", {})) or {}
            job["progress"] = q
            if q and not q.get("running"):  # the queue ended without an event reaching us
                job.update(state="cancelled" if q.get("cancelled") else "done", ended=time.time())
        return _job_out(job)
    return {"jobs": [_job_out(j) for j in sorted(st["jobs"].values(), key=lambda j: -j["id"])]}


@op("jobs.cancel")
def jobs_cancel(params: dict[str, Any]) -> dict[str, Any]:
    """Cancel a queued job, or a running bake: the set Painter is baking finishes, the rest
    are skipped (``stop_running``: also ask Painter to stop that set)."""
    st = _state()
    job = st["jobs"].get(int(require(params, "id")))
    if job is None:
        raise OpError(f"No job {params['id']}.", kind="unknown_job")
    if job["state"] == "queued":
        job.update(state="cancelled", ended=time.time())
        return _job_out(job)
    if job["state"] == "running" and job["kind"] == "bake":
        dispatch("bake.run", {"cancel": True, "stop_running": bool(params.get("stop_running"))})
        return {**_job_out(job), "cancel_requested": True}
    raise OpError(f"Job {job['id']} is {job['state']}; only queued jobs and running bakes can be "
                  "cancelled.", kind="not_cancellable")


connect_on_load = _try(connect)
