"""Record what is done in Painter as a named workflow, and replay it (MCP tools).

The engine is in ``workflow.py``; this module connects it to the server: it watches every
tool call (so recording needs no cooperation from the tools), runs workflow steps through
the same tools a client would call (also tools hidden by PAINTER_MCP_PROFILE), and is what
painter-cli uses to run tools without an MCP client.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

try:                                    # mcp 1.x
    from mcp.server.fastmcp import Context
except ModuleNotFoundError:             # mcp 2.x
    from mcp.server.mcpserver import Context

from . import profiles
from . import workflow as W
from .server import _bridge, _json_arg, mcp


def _op_call(op: str, params: dict[str, Any], timeout: float | None = None) -> Any:
    return _bridge.call(op, params, timeout=timeout)


RECORDER = W.Recorder(op_call=_op_call)


def find_tool(name: str) -> Any:
    """A registered tool, including one a profile took off the list the model sees."""
    return mcp._tool_manager.get_tool(name) or profiles.HIDDEN.get(name)


def tool_names() -> list[str]:
    return sorted({t.name for t in mcp._tool_manager.list_tools()} | set(profiles.HIDDEN))


def validate_args(tool: Any, args: dict[str, Any]) -> list[str]:
    """The tool's own argument check (pydantic), as readable messages."""
    meta = tool.fn_metadata
    try:
        if hasattr(meta, "validate_arguments"):           # mcp 2.x
            meta.validate_arguments(args)
        else:                                             # mcp 1.x
            meta.arg_model.model_validate(meta.pre_parse_json(args))
    except Exception as exc:  # noqa: BLE001 - pydantic.ValidationError, reported as text
        errors = getattr(exc, "errors", None)
        if callable(errors):
            return [f"{tool.name}: {'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg')}"
                    for e in errors()]
        return [f"{tool.name}: {exc}"]
    return []


async def run_tool(name: str, args: dict[str, Any], context: Any = None, *, record: bool = True,
                   source: str = "mcp", tag: str | None = None) -> Any:
    """Run a tool by name, as a client call would (argument checks included), and record it
    when a recording is on. Returns the tool's own return value."""
    tool = find_tool(name)
    if tool is None:
        raise W.WorkflowError(f"no tool {name!r}")
    pre = RECORDER.before("tool", name, args) if record else None
    try:
        raw = await tool.run(args, context)
    except Exception as exc:
        RECORDER.after("tool", name, args, None, pre, source, error=str(exc) or type(exc).__name__, tag=tag)
        raise
    RECORDER.after("tool", name, args, raw, pre, source, tag=tag)
    return raw


class _Host:
    """The engine's view of this server. Calls of one run carry one tag, so a rolled-back run
    can be taken out of the journal and the recording."""

    def __init__(self, context: Any, source: str):
        self.context = context
        self.source = source
        self.tag = uuid.uuid4().hex[:12]

    def forget_run(self) -> None:
        RECORDER.forget(self.tag)

    def schema(self, tool: str) -> dict[str, Any] | None:
        t = find_tool(tool)
        return t.parameters if t is not None else None

    def validate_args(self, tool: str, args: dict[str, Any]) -> list[str]:
        t = find_tool(tool)
        return validate_args(t, args) if t is not None else [f"no tool {tool!r}"]

    async def call_tool(self, tool: str, args: dict[str, Any], record: bool) -> Any:
        return await run_tool(tool, args, self.context, record=record, source=self.source, tag=self.tag)

    def call_op(self, op: str, params: dict[str, Any], timeout: float | None, record: bool) -> Any:
        pre = RECORDER.before("op", op, params) if record else None
        try:
            got = _bridge.call(op, params, timeout=timeout)
        except Exception as exc:
            RECORDER.after("op", op, params, None, pre, self.source, error=str(exc), tag=self.tag)
            raise
        RECORDER.after("op", op, params, got, pre, self.source, tag=self.tag)
        return got

    def tool_names(self) -> list[str]:
        return tool_names()


def install(server: Any = mcp) -> None:
    """Watch every tool call a client makes, for the journal and a running recording."""
    tm = server._tool_manager
    if getattr(tm, "_painter_workflow_hook", False):
        return
    original = tm.call_tool

    async def call_tool(name: str, arguments: dict[str, Any], *a: Any, **kw: Any) -> Any:
        args = arguments or {}
        pre = RECORDER.before("tool", name, args)
        try:
            result = await original(name, arguments, *a, **kw)
        except Exception as exc:
            RECORDER.after("tool", name, args, None, pre, error=str(exc) or type(exc).__name__)
            raise
        RECORDER.after("tool", name, args, result, pre)
        return result

    tm.call_tool = call_tool
    tm._painter_workflow_hook = True


def _dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str, ensure_ascii=False)


def _err(msg: str, **extra: Any) -> str:
    return _dumps({"error": msg, **extra})


def _summary(rec: dict[str, Any]) -> dict[str, Any]:
    args = json.dumps(rec.get("args") or {}, default=str)
    out = {"call": rec.get("tool") or f"op {rec.get('op')}", "args": args if len(args) < 160 else args[:157] + "..."}
    if not rec.get("ok"):
        out["failed"] = rec.get("error")
    return out


def _layer_index() -> W.LayerIndex | None:
    try:
        return W.LayerIndex(_bridge.call("layers.snapshot", {}, timeout=60))
    except Exception:  # noqa: BLE001 - Painter closed: uids stay numbers
        return None


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------


@mcp.tool()
def painter_workflow_record(action: str = "status", name: str | None = None, description: str | None = None,
                            variables_json: str | dict[str, Any] | None = None, last: int | None = None,
                            include_reads: bool = False) -> str:
    """RECORD what is done in Painter as a named, replayable WORKFLOW (a JSON file).

    action:
      start        begin recording ``name``: every call that changes something is kept. Looks
                   (layer_tree, screenshot, capture_views, wait_idle, apply=false / dry_run
                   calls, self-tests) are not, unless include_reads, except a view a kept call
                   draws on. Kept on disk, so it survives a server restart and also takes
                   painter-cli calls.
      stop         save the recording as workflow ``name`` (default: the name given at start).
      status       the recording so far, and the last calls made (also when not recording),
                   numbered back from the newest.
      discard      drop the recording.
      save_recent  save the last ``last`` calls (numbered as in status) as workflow ``name``
                   without having started a recording ("save what we just did").
    variables_json: {"texture_set": "Body"} turns those recorded values into ${texture_set}
      variables (default: the recorded value), so a replay can target something else.
    Layers made inside the workflow are referred to by step (${s1.uid}); layers that existed
    before by path (${layer:Body/Rust}), so the workflow also works in other projects with
    the same layer names. Failed calls are left out (an error, "apply_error" or "ok": false in
    the answer counts). Replay with painter_workflow_run.
    """
    try:
        variables = _json_arg(variables_json, "variables_json") or {}
        if not isinstance(variables, dict):
            return _err("variables_json must be an object {\"name\": recorded value}")
        if action == "start":
            if not name:
                return _err("start needs a name")
            state = RECORDER.start(name, description or "", include_reads)
            return _dumps({"recording": state["name"], "started": state["started"],
                           "hint": "work as usual, then painter_workflow_record(action=\"stop\")"})
        if action == "status":
            cur = RECORDER.active()
            out: dict[str, Any] = {"recording": None}
            if cur is not None:
                reads = cur.get("include_reads")
                out = {"recording": cur.get("name"), "started": cur.get("started"),
                       "calls": [_summary(r) for r in RECORDER.steps() if reads or not r.get("look")]}
            recent = [r for r in RECORDER.recent() if not r.get("look")][-15:]
            out["recent_calls"] = [{"n": len(recent) - i, **_summary(r)} for i, r in enumerate(recent)]
            if not RECORDER.journal_on():
                out["journal"] = "off (PAINTER_MCP_JOURNAL=0)"
            out["folder"] = str(W.workflow_dir())
            return _dumps(out)
        if action == "discard":
            cur = RECORDER.discard()
            return _dumps({"discarded": cur.get("name") if cur else None,
                           "calls": len(cur.get("steps", [])) if cur else 0})
        if action == "stop":
            cur = RECORDER.active()
            if cur is None:
                return _err("nothing is being recorded (painter_workflow_record action=start)")
            wf_name = name or cur.get("name")
            wf, notes = W.build(RECORDER.steps(), wf_name, description or cur.get("description", ""),
                                variables, _layer_index(), include_reads=bool(cur.get("include_reads")))
        elif action == "save_recent":
            if not name:
                return _err("save_recent needs a name")
            recs = RECORDER.recent()
            if last is not None:
                if int(last) < 1:
                    return _err("last counts calls back from the newest (1 or more), as in status")
                recs = W.last_calls(recs, int(last))
            if not any(r.get("ok") and not r.get("look") for r in recs):
                return _err("no changing call succeeded" + (" in that range" if last else " yet"))
            wf_name = name
            wf, notes = W.build(recs, name, description or "", variables, _layer_index())
        else:
            return _err("action: start, stop, status, discard or save_recent")
        if not wf["steps"]:
            return _err("nothing to save: no changing call succeeded", **notes)
        existed = W.workflow_file(wf_name).exists()
        f = W.save(wf_name, wf)
        if action == "stop":
            RECORDER.discard()                   # only once the workflow is safely saved
        return _dumps({"saved": wf_name, "file": str(f), "replaced": existed, **notes,
                       "variables": {k: v.get("default") for k, v in wf["variables"].items()},
                       "steps": [{"id": s["id"], "call": s.get("tool") or s.get("op")} for s in wf["steps"]],
                       "hint": "painter_workflow_run(dry_run=true) shows every step filled in"})
    except (ValueError, OSError) as exc:  # WorkflowError, JSON that does not parse, a folder problem
        return _err(str(exc))


@mcp.tool()
async def painter_workflow_run(workflow: str | dict[str, Any], vars_json: str | dict[str, Any] | None = None,
                               dry_run: bool = False, trial: bool = False, on_error: str = "rollback",
                               verbose: bool = False, ctx: Context | None = None) -> str:
    """REPLAY a workflow: a saved name, a .json path, or the workflow JSON itself.

    vars_json: values for its ${variables}, e.g. {"texture_set": "Wings", "amount": 0.6};
      variables not given keep their defaults.
    dry_run: check it without changing anything: each step with its arguments filled in
      (values only a run knows shown as <s1.uid>), argument types, and ${layer:...} paths
      against the open project when Painter is reachable.
    trial: run it for real, report what changed in the layer stacks, then undo all of it and
      check that nothing was left behind. Steps whose effect is outside Painter's undo history
      (export, bake, save, downloads, project settings, batches holding such calls) are
      skipped and listed; camera, brush, symmetry and selection changes run and are listed
      as not put back.
    on_error: "rollback" (default: undo what the run did and check the layer stacks are back),
      "stop" (keep it) or "continue".
    verbose: full step results instead of shortened ones.
    Before anything runs, tool names, argument names, variables and step references are
    checked. Each step is its own undo step; the answer says how many the run added
    (painter_undo reverts the run).
    """
    try:
        provided = _json_arg(vars_json, "vars_json") or {}
        if not isinstance(provided, dict):
            return _err("vars_json must be an object {\"variable\": value}")
    except ValueError as exc:
        return _err(str(exc))
    try:
        report = await W.run(_Host(ctx, "mcp" if ctx is not None else "cli"), workflow, provided,
                             dry_run=dry_run, trial=trial, on_error=on_error, verbose=verbose)
    except Exception as exc:  # noqa: BLE001 - report, never crash the server
        return _err(f"the workflow run stopped unexpectedly: {exc}")
    return _dumps(report)


@mcp.tool()
def painter_workflows(action: str = "list", name: str | None = None,
                      workflow_json: str | dict[str, Any] | None = None,
                      values_json: str | dict[str, Any] | None = None) -> str:
    """The WORKFLOW LIBRARY (~/.substance-painter-mcp/workflows, or $PAINTER_MCP_WORKFLOWS).

    action: "list"; "show" ``name``; "save" ``name`` + workflow_json (new or edited);
    "delete" ``name``; "parameterize" ``name`` + values_json {"var": recorded value}: every
    place holding that value becomes ${var} (also inside longer texts such as layer paths).

    Format: {"description": "...", "variables": {"texture_set": "Body"},
     "steps": [{"id": "s1", "tool": "painter_insert_layer",
                "args": {"name": "Rust", "texture_set": "${texture_set}"}},
               {"tool": "painter_set_fill", "args": {"uid": "${s1.uid}", "channels_json": {...}}},
               {"op": "layers.set", "params": {"uid": "${layer:Body/Base}", "opacity": 0.5}},
               {"workflow": "edge wear", "vars": {"texture_set": "${texture_set}"}},
               {"tool": "painter_set_resolution", "args": {"size": 2048, "texture_set": "${ts}"},
                "foreach": {"ts": "*"}}]}
    ${s1.uid} is a field of step s1's result (a number indexes a list: ${s1.results.0.uid});
    ${layer:Body/Group/Rust} the uid of an existing layer; foreach runs a step once per value
    ("*" = every texture set); "optional": true lets a step fail; $${ is a literal ${.
    """
    try:
        if action == "list":
            return _dumps({"folder": str(W.workflow_dir()), "workflows": W.list_workflows()})
        if not name:
            return _err(f"{action} needs a name")
        if action == "show":
            wf, f = W.load(name)
            return _dumps({"file": str(f) if f else None, "workflow": wf})
        if action == "save":
            if workflow_json is None:
                return _err("save needs workflow_json")
            wf = _json_arg(workflow_json, "workflow_json")
            existed = W.workflow_file(name).exists()
            wf = W.normalize(wf)
            wf.setdefault("created", W.now_iso())
            f = W.save(name, wf)
            return _dumps({"saved": name, "file": str(f), "replaced": existed, "steps": len(wf["steps"]),
                           "variables": {k: v.get("default") for k, v in wf["variables"].items()}})
        if action == "delete":
            return _dumps({"deleted": W.delete(name), "name": name})
        if action == "parameterize":
            values = _json_arg(values_json, "values_json")
            if not isinstance(values, dict) or not values:
                return _err("parameterize needs values_json {\"variable\": recorded value}")
            wf, f = W.load(name)
            wf, counts = W.parameterize(wf, values)
            W.save_to(W.check_file(f, "write"), wf) if f is not None else W.save(name, wf)
            unused = [k for k, n in counts.items() if not n]
            out: dict[str, Any] = {"saved": wf.get("name") or name, "replaced": counts,
                                   "variables": {k: v.get("default") for k, v in wf["variables"].items()}}
            if unused:
                out["warning"] = f"no step holds the value of {unused}"
            return _dumps(out)
        return _err("action: list, show, save, delete or parameterize")
    except (ValueError, OSError) as exc:  # WorkflowError, JSON that does not parse, a folder problem
        return _err(str(exc))


install(mcp)
