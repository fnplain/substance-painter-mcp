"""Events ring buffer, background jobs, and the server-side waiting, against the fake Painter."""
from __future__ import annotations

import sys
from pathlib import Path

import fake_painter as F
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


@pytest.fixture()
def P():
    F.install()
    from substance_painter_mcp_bridge import eventops, registry

    ev = sys.modules["substance_painter.event"]
    queue: list = []
    eventops._schedule = queue.append  # run jobs when the test says so

    class Api:
        OpError = registry.OpError
        jobs = queue
        E = ev

        @staticmethod
        def call(_op, **params):
            return registry.dispatch(_op, params)

        @staticmethod
        def fire(name, **fields):
            ev.DISPATCHER.fire(getattr(ev, name)(**fields))

        @staticmethod
        def run_jobs():
            while queue:
                queue.pop(0)()

    Api.call("events.types")  # connects the handlers
    return Api


def test_types_hide_painter_internals_and_count(P):
    P.fire("ProjectSaved")
    t = P.call("events.types")["types"]
    assert "ProjectSaved" in t and "_TestEvent" not in t
    assert t["ProjectSaved"]["seen"] == 1
    assert t["ExportTexturesEnded"]["fields"] == ["status", "message", "textures"]


def test_poll_since_and_filter_by_substring(P):
    P.fire("ProjectSaved")
    P.fire("BakingProcessEnded", status="Success")
    P.fire("ExportTexturesEnded", status="Success", message="", textures={"Body": ["a.png"]})
    out = P.call("events.poll", since=1, types=["bake", "export"])
    assert [e["type"] for e in out["events"]] == ["BakingProcessEnded", "ExportTexturesEnded"]
    assert out["events"][0]["data"] == {"status": "Success"}
    assert out["events"][1]["data"]["textures"] == {"Body": ["a.png"]}
    assert out["last_seq"] == 3
    with pytest.raises(P.OpError, match="No event type matching"):
        P.call("events.poll", types=["volcano"])


def test_noisy_events_fold_into_one_record(P):
    for i in range(50):
        P.fire("TextureStateEvent", action="update", stack_id=i)
    P.fire("ProjectSaved")
    rows = P.call("events.poll")["events"]
    assert [(e["type"], e.get("count")) for e in rows] == [("TextureStateEvent", 50), ("ProjectSaved", None)]
    assert rows[0]["data"]["stack_id"] == 49


def test_reconnect_on_reload_does_not_double_count(P):
    from substance_painter_mcp_bridge import eventops

    eventops.connect()
    eventops.connect()
    P.fire("ProjectSaved")
    assert len(P.call("events.poll")["events"]) == 1


def test_poll_limit_zero_just_reports_the_cursor(P):
    P.fire("ProjectSaved")
    out = P.call("events.poll", limit=0)
    assert out["events"] == [] and out["last_seq"] == 1 and "more" not in out


def test_job_runs_after_the_answer_and_reports_result(P):
    job = P.call("jobs.start", kind="op", op="app.info")
    assert job["state"] == "queued" and P.jobs
    P.run_jobs()
    done = P.call("jobs.status", id=job["id"])
    assert done["state"] == "done" and done["result"]["painter_version"] == "12.2.0"
    assert "_params" not in done


def test_failed_job_keeps_the_error(P):
    job = P.call("jobs.start", kind="export_engine", params={"profile": "unreal"})
    P.run_jobs()
    st = P.call("jobs.status", id=job["id"])
    assert st["state"] == "failed" and "out_dir" in st["error"]


def test_job_refusals(P):
    with pytest.raises(P.OpError, match="Unknown job kind"):
        P.call("jobs.start", kind="teleport")
    with pytest.raises(P.OpError, match="cannot run as a job"):
        P.call("jobs.start", kind="op", op="jobs.status")
    with pytest.raises(P.OpError, match="No op"):
        P.call("jobs.start", kind="op", op="nope.nothing")


def test_cancel_queued_job(P):
    job = P.call("jobs.start", kind="op", op="app.info")
    assert P.call("jobs.cancel", id=job["id"])["state"] == "cancelled"
    P.run_jobs()
    assert P.call("jobs.status", id=job["id"])["state"] == "cancelled"


def test_bake_job_follows_the_queue_until_every_set_ends(P):
    job = P.call("jobs.start", kind="bake")
    P.run_jobs()
    st = P.call("jobs.status", id=job["id"])
    assert st["state"] == "running" and st["sets"] == 2
    assert ("bake", "Body") in F.STATE["log"]
    with pytest.raises(P.OpError, match="already running"):
        P.call("jobs.start", kind="bake")
    P.fire("BakingProcessEnded", status="Success")  # Body done, Wings starts
    assert P.call("jobs.status", id=job["id"])["state"] == "running"
    assert ("bake", "Wings") in F.STATE["log"]
    P.fire("BakingProcessEnded", status="Success")
    st = P.call("jobs.status", id=job["id"])
    assert st["state"] == "done" and st["ended_sets"] == ["Success", "Success"]


def test_cancel_running_bake_skips_the_rest(P):
    from substance_painter_mcp_bridge import setops

    job = P.call("jobs.start", kind="bake")
    P.run_jobs()
    stop = setops._q["stop"]
    out = P.call("jobs.cancel", id=job["id"])
    # the set Painter is baking finishes (a stop sent too early wedged Painter 12.2's bake)
    assert out["cancel_requested"] and not stop.stopped and setops._q["pending"] == []
    P.fire("BakingProcessEnded", status="Success")
    st = P.call("jobs.status", id=job["id"])
    assert st["state"] == "cancelled" and ("bake", "Wings") not in F.STATE["log"]


def test_cancel_with_stop_running_stops_painter_once_the_bake_runs(P):
    from substance_painter_mcp_bridge import setops

    job = P.call("jobs.start", kind="bake")
    P.run_jobs()
    stop = setops._q["stop"]
    P.call("jobs.cancel", id=job["id"], stop_running=True)
    assert not stop.stopped  # held: Painter has not said the bake started
    P.fire("BakingProcessProgress", progress=0.2)
    assert stop.stopped
    P.fire("BakingProcessEnded", status="Cancel")
    assert P.call("jobs.status", id=job["id"])["state"] == "cancelled"


# ------------------------------------------------------------------ server-side waiting


def test_wait_for_polls_until_a_matching_event():
    from substance_painter_mcp.tools_events import wait_for

    feed = [[], [{"seq": 5, "type": "ExportTexturesEnded", "data": {"status": "Error"}}],
            [{"seq": 6, "type": "ExportTexturesEnded", "data": {"status": "Success"}}]]
    calls = []

    def call(op, p):
        calls.append(p)
        if p.get("limit") == 0:
            return {"events": [], "last_seq": 4}
        ev = feed.pop(0) if feed else []
        return {"events": ev, "last_seq": ev[-1]["seq"] if ev else 4}

    t = iter(range(100))
    out = wait_for(call, ["export"], None, 30, {"status": "success"}, clock=lambda: next(t), sleep=lambda s: None)
    assert out["event"]["seq"] == 6 and calls[1]["since"] == 4


def test_wait_for_times_out():
    from substance_painter_mcp.tools_events import wait_for

    t = iter(range(100))
    out = wait_for(lambda op, p: {"events": [], "last_seq": 9}, None, 3, 5, None,
                   clock=lambda: next(t), sleep=lambda s: None)
    assert out["timeout"] and out["last_seq"] == 9


def test_wait_job_returns_when_finished():
    from substance_painter_mcp.tools_events import wait_job

    states = iter(["queued", "running", "done"])
    out = wait_job(lambda op, p: {"id": 1, "state": next(states)}, 1, 60, sleep=lambda s: None)
    assert out["state"] == "done"
