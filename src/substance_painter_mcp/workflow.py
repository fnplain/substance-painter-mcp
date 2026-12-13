"""Workflows: tool calls recorded into a named JSON file, replayed later with other values.

Pure logic with no MCP import, so it is tested offline: the file format, ``${...}``
placeholders, the recorder (what was called, which layers it made) and the replay engine
(dry run, trial run, rollback). ``tools_workflow`` connects it to the MCP server and
``cli`` to the terminal.

A workflow file::

    {"format": "substance-painter-mcp/workflow", "version": 1,
     "name": "rusty metal", "description": "...",
     "variables": {"texture_set": "Body", "amount": {"default": 0.4, "description": "..."}},
     "steps": [
        {"id": "s1", "tool": "painter_insert_layer", "args": {"name": "Rust",
                                                              "texture_set": "${texture_set}"}},
        {"id": "s2", "tool": "painter_set_fill", "args": {"uid": "${s1.uid}"}},
        {"id": "s3", "op": "layers.set", "params": {"uid": "${layer:Body/Base}", "opacity": 0.5}},
        {"id": "s4", "workflow": "edge wear", "vars": {"texture_set": "${texture_set}"}},
        {"id": "s5", "tool": "painter_set_resolution", "args": {"size": 2048,
                     "texture_set": "${ts}"}, "foreach": {"ts": "*"}}]}

Placeholders: ``${name}`` a variable; ``${s1.uid}`` a field of step s1's result (``.`` walks
into objects, a number indexes a list); ``${layer:Body/Group/Rust}`` the uid of an existing
layer by its path (``#2`` picks the second of several with the same path). A string that is
only a placeholder takes the value's own type (a number stays a number); inside a longer
string the value is written as text. ``$${`` is a literal ``${``.
"""
from __future__ import annotations

import copy
import datetime
import difflib
import json
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

FORMAT = "substance-painter-mcp/workflow"
VERSION = 1

#: never recorded: running or editing workflows is not part of a workflow
WORKFLOW_TOOLS = frozenset({"painter_workflow_record", "painter_workflow_run", "painter_workflows"})

#: Every tool is in exactly one of WORKFLOW_TOOLS, READ_ONLY_TOOLS, CHECK_TOOLS, EDIT_TOOLS and
#: ARG_TOOLS (tests check this against the registered tools, so a new tool cannot slip through).

#: tools that only look; not recorded unless a recording asks for reads (or a later call uses a
#: view or reference id one of them made)
READ_ONLY_TOOLS = frozenset({
    "painter_status", "painter_list_ops", "painter_project_info", "painter_search_resources",
    "painter_get_baking_parameters", "painter_layer_tree", "painter_capture_views",
    "painter_screenshot", "painter_get_parameters", "painter_list_export_presets",
    "painter_get_brush", "painter_surface_lookup", "painter_get_camera", "painter_pick",
    "painter_surface_view", "painter_surface_readback", "painter_surface_pick",
    "painter_find_layers", "painter_history", "painter_texture_sets",
    "painter_bake_preflight", "painter_audit", "painter_validate", "painter_store_status",
    "painter_store_search", "painter_store_item", "asset_search", "asset_library",
    "painter_id_map_colors", "painter_wait_idle",
    "painter_capabilities", "painter_probe_api",
})

#: checks that edit Painter only to undo it again (self-tests, mask probes): not part of a task,
#: so recorded like reads, but not read-only (a trial skips them, see OUTSIDE_HISTORY)
CHECK_TOOLS = frozenset({"painter_run_smoke_tests", "painter_verify_undo"})

#: tools whose kind depends on their arguments (is_read_only / is_look decide)
ARG_TOOLS = frozenset({
    "painter_baking_status", "painter_inspect_layer", "painter_stack_recipe", "painter_assets",
    "painter_texture_set_tools", "painter_channels", "painter_display", "painter_project_file",
    "painter_call", "painter_events", "painter_jobs", "painter_export_presets", "painter_shader",
    "painter_color_management", "painter_viewport_settings", "painter_symmetry", "painter_selection",
    "painter_surface_paint", "painter_surface_document",
})

#: tools that change something (a dry_run=true call of any of them only looks)
EDIT_TOOLS = frozenset({
    "asset_apply", "asset_download", "painter_add_effect", "painter_add_mask", "painter_add_reference",
    "painter_add_wear", "painter_apply_preset", "painter_bake", "painter_bake_sets", "painter_batch",
    "painter_create_project", "painter_delete_layer", "painter_draw", "painter_exec", "painter_export",
    "painter_export_engine", "painter_export_layer", "painter_export_mesh", "painter_export_textures",
    "painter_import_resource", "painter_insert_generator", "painter_insert_layer",
    "painter_insert_smart_material", "painter_line_mask", "painter_open_project", "painter_paint_path",
    "painter_paint_stroke", "painter_save_project", "painter_scale_projections",
    "painter_set_baking_parameters", "painter_set_brush", "painter_set_camera", "painter_set_channel",
    "painter_set_fill", "painter_set_fill_source", "painter_set_layer", "painter_set_parameters",
    "painter_set_resolution", "painter_store_download", "painter_surface_build", "painter_surface_load",
    "painter_surface_reference", "painter_surface_reference_lines", "painter_undo",
})

#: bridge ops that only look (for painter_call and op steps)
READ_ONLY_OPS = frozenset({
    "app.info", "bridge.ping", "project.info", "project.status", "project.idle",
    "project.validate", "project.audit", "layers.tree", "layers.find", "layers.inspect",
    "layers.snapshot", "history.list", "textureset.list", "stack.capture", "paint.viewport",
    "paint.surface_lookup", "paint.get_brush", "surface.scene", "color.convert",
    "channels.usage",
})
_READ_OP_VERBS = ("list", "info", "get", "tree", "find", "inspect", "snapshot", "status", "ping",
                  "search", "preflight", "audit")

#: steps a trial run skips: their effect is outside Painter's undo history
OUTSIDE_HISTORY = {
    "painter_save_project": "saves the project file",
    "painter_open_project": "opens another project",
    "painter_create_project": "creates a project",
    "painter_export_textures": "writes texture files",
    "painter_export_engine": "writes texture files",
    "painter_export": "writes texture files",
    "painter_export_mesh": "writes mesh files",
    "painter_export_layer": "writes image files (and marks the project modified)",
    "painter_export_presets": "writes or removes export presets",
    "painter_bake": "bakes mesh maps",
    "painter_bake_sets": "bakes mesh maps",
    "painter_set_baking_parameters": "changes bake settings",
    "painter_project_file": "writes, reloads, closes or annotates project files",
    "painter_import_resource": "imports a resource into the project",
    "painter_assets": "writes shelf files",
    "painter_set_resolution": "changes a texture set's size",
    "painter_set_channel": "changes a texture set's channels",
    "painter_texture_set_tools": "changes texture set settings",
    "painter_display": "changes viewport display settings",
    "painter_viewport_settings": "changes viewport display settings",
    "painter_color_management": "changes colour management settings",
    "painter_shader": "changes texture set shaders",
    "painter_exec": "runs arbitrary Python",
    "asset_download": "downloads files",
    "asset_apply": "imports resources into the project",
    "painter_store_download": "downloads from Adobe's store",
    "painter_run_smoke_tests": "runs the self-tests (a test edit, undone again)",
    "painter_verify_undo": "inserts a test layer and undoes it",
}
#: tools that only read when none of these arguments is given
_SETTINGS_TOOLS = {
    "painter_viewport_settings": ("settings_json", "renderer", "iray_settings_json"),
    "painter_symmetry": ("enabled", "mode", "axis", "offset", "count", "angle_span", "flip_u", "flip_v",
                         "display_json"),
    "painter_selection": ("uids_json", "part", "texture_set", "tool"),
    "painter_surface_document": ("remove_json",),
}
#: run in a trial (later paint steps need them) but not put back by an undo
NOT_RESTORED = {
    "painter_set_camera": "moves the viewport camera",
    "painter_set_brush": "changes the brush settings",
    "paint.set_camera": "moves the viewport camera",
    "paint.set_brush": "changes the brush settings",
    "painter_symmetry": "changes symmetry settings",
    "painter_selection": "changes the selection and the active tool",
    "symmetry.set": "changes symmetry settings",
    "selection.set": "changes the selection and the active tool",
    "display.channel_view": "changes the viewport's channel view",
}
#: op prefixes whose effect is in Painter's undo history (everything else counts as outside)
_UNDOABLE_OP_PREFIXES = ("layers.", "fill.", "effects.", "effect.", "stack.apply", "mask.",
                         "paint.", "surface.", "wear.", "history.", "instance.")

UID_KEY = re.compile(r"^(uid|uids|.+_uid|.+_uids|instance_of|above|below|inside)$")
#: string ids that the server hands out per session (views, registered references)
NAME_ID_KEYS = frozenset({"view_id", "ref_id"})
_STEP_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_STEP_KEYS = {"id", "tool", "args", "op", "params", "workflow", "vars", "note", "optional",
              "foreach", "timeout"}
_VAR_SPEC_KEYS = {"default", "description", "required", "type", "example", "choices"}
BUILTINS = ("workflow_dir", "workflow_name")
MAX_DEPTH = 8


class WorkflowError(ValueError):
    """A workflow that cannot be read, checked or resolved."""


class Pending(Exception):  # noqa: N818 - a control-flow signal, not an error
    """A placeholder whose value only exists once an earlier step has run (dry run)."""

    def __init__(self, expr: str):
        super().__init__(expr)
        self.expr = expr


class Skipped(Exception):  # noqa: N818
    """A placeholder pointing at a step that was skipped or failed."""

    def __init__(self, step: str, why: str):
        super().__init__(f"needs {step}, which {why}")
        self.step = step


class _NotRun:
    def __init__(self, why: str):
        self.why = why


class _Unknown:
    """A value only a real run knows (a dry run shows it as ``<expression>``)."""

    __slots__ = ("expr",)

    def __init__(self, expr: str):
        self.expr = expr

    def __str__(self) -> str:
        return f"<{self.expr}>"

    __repr__ = __str__


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------


def read_text_file(f: Path) -> str:
    """A text file as Windows tools write it too: UTF-8 with or without a BOM, or UTF-16
    (PowerShell 5's ``>``)."""
    data = f.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise WorkflowError(f"{f.name} is not UTF-8 or UTF-16 text") from exc


def workflow_dir() -> Path:
    """The library (also holds the running recording and the journal). The server's own
    data lives in ~/.substance-painter-mcp, like the asset cache."""
    d = Path(os.environ.get("PAINTER_MCP_WORKFLOWS") or Path.home() / ".substance-painter-mcp" / "workflows")
    d.mkdir(parents=True, exist_ok=True)
    return d


def check_file(path: Path | str, access: str) -> Path:
    """A file a caller named, outside the library: the server's safety settings decide
    (safety.check_local, where this server has it; it raises ValueError when refused)."""
    path = Path(path).expanduser()
    try:
        if path.resolve().is_relative_to(workflow_dir().resolve()):
            return path
    except OSError:
        pass
    try:
        from . import safety
    except ImportError:
        return path
    check = getattr(safety, "check_local", None)
    return Path(check(str(path), access)) if check else path


def safe_name(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9 _.-]", "_", str(name or "")).strip(" .")
    if not safe:
        raise WorkflowError("the workflow needs a name")
    return safe


def workflow_file(name: str) -> Path:
    return workflow_dir() / f"{safe_name(name)}.json"


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def list_workflows() -> list[dict[str, Any]]:
    out = []
    for f in sorted(workflow_dir().glob("*.json")):
        if f.name.startswith("."):
            continue
        try:
            wf = normalize(json.loads(read_text_file(f)))
        except (OSError, ValueError) as exc:
            out.append({"name": f.stem, "error": str(exc)})
            continue
        out.append({"name": f.stem, "description": wf.get("description", ""), "steps": len(wf["steps"]),
                    "variables": {k: v.get("default") for k, v in wf["variables"].items()},
                    "tools": sorted({s.get("tool") or s.get("op") or f"workflow:{s.get('workflow')}"
                                     for s in wf["steps"]})})
    return out


def save(name: str, wf: dict[str, Any]) -> Path:
    """Into the library under ``name`` (replacing a workflow of that name)."""
    wf = normalize(wf)
    wf["name"] = name
    return save_to(workflow_file(name), wf)


def save_to(f: Path, wf: dict[str, Any]) -> Path:
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(normalize(wf), indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)
    return f


def delete(name: str) -> bool:
    f = workflow_file(name)
    if f.exists():
        f.unlink()
        return True
    return False


def load(ref: Any) -> tuple[dict[str, Any], Path | None]:
    """A workflow from a library name, a file path, JSON text or a dict. Returns it and its file."""
    if isinstance(ref, (dict, list)):
        return normalize(copy.deepcopy(ref)), None
    if not isinstance(ref, str) or not ref.strip():
        raise WorkflowError("give a workflow name, a .json path or the workflow JSON")
    text = ref.strip()
    if text[0] in "{[":
        try:
            return normalize(json.loads(text)), None
        except json.JSONDecodeError as exc:
            raise WorkflowError(f"the workflow JSON does not parse: {exc}") from exc
    candidates = []
    if text.lower().endswith(".json") or os.sep in text or "/" in text:
        candidates.append(Path(text).expanduser())
    try:
        candidates.append(workflow_file(text))
    except WorkflowError:
        pass
    for f in candidates:
        if f.is_file():
            f = check_file(f, "read")           # the library's own files pass as they are
            try:
                wf = normalize(json.loads(read_text_file(f)))
            except json.JSONDecodeError as exc:
                raise WorkflowError(f"{f.name} is not valid JSON: {exc}") from exc
            wf.setdefault("name", f.stem)
            return wf, f
    names = [f.stem for f in workflow_dir().glob("*.json") if not f.name.startswith(".")]
    near = difflib.get_close_matches(text, names, n=3)
    raise WorkflowError(f"no workflow {text!r}" + (f"; did you mean {near}?" if near else
                                                    f"; saved workflows: {sorted(names)[:20]}"))


# ---------------------------------------------------------------------------
# the format
# ---------------------------------------------------------------------------


def _var_spec(value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and value and set(value) <= _VAR_SPEC_KEYS:
        spec = dict(value)
        if "default" not in spec:
            if spec.get("required") is False:
                spec["default"] = None
            else:
                spec["required"] = True
        return spec
    return {"default": value}


def normalize(wf: Any) -> dict[str, Any]:
    """Check the structure, fill in step ids, and return the canonical form (raises WorkflowError)."""
    if isinstance(wf, list):
        wf = {"steps": wf}
    if not isinstance(wf, dict):
        raise WorkflowError("a workflow is an object with \"steps\" (or a list of steps)")
    steps = wf.get("steps")
    if not isinstance(steps, list):
        raise WorkflowError("the workflow has no \"steps\" list")
    fmt = wf.get("format")
    if fmt not in (None, FORMAT):
        raise WorkflowError(f"format {fmt!r} is not a {FORMAT} file")
    if int(wf.get("version", VERSION) or VERSION) > VERSION:
        raise WorkflowError(f"workflow version {wf.get('version')} is newer than this server reads ({VERSION})")
    out: dict[str, Any] = {"format": FORMAT, "version": VERSION}
    for k in ("name", "description", "created"):
        if wf.get(k) is not None:
            out[k] = wf[k]
    raw_vars = wf.get("variables") or {}
    if not isinstance(raw_vars, dict):
        raise WorkflowError("\"variables\" must be an object {name: default}")
    variables = {}
    for k, v in raw_vars.items():
        if not _STEP_ID.match(str(k)) or "-" in str(k):
            raise WorkflowError(f"variable name {k!r}: letters, digits and _ only")
        if k in BUILTINS or k == "layer":
            raise WorkflowError(f"variable name {k!r} is reserved")
        variables[k] = _var_spec(v)
    out["variables"] = variables
    seen: set[str] = set()
    explicit = {str(st["id"]) for st in steps if isinstance(st, dict) and st.get("id") is not None}
    norm_steps = []
    for i, step in enumerate(steps):
        where = f"step {i + 1}"
        if not isinstance(step, dict):
            raise WorkflowError(f"{where} is not an object")
        unknown = set(step) - _STEP_KEYS
        if unknown:
            raise WorkflowError(f"{where}: unknown keys {sorted(unknown)} (allowed: {sorted(_STEP_KEYS)})")
        kinds = [k for k in ("tool", "op", "workflow") if step.get(k)]
        if len(kinds) != 1:
            raise WorkflowError(f"{where}: give exactly one of \"tool\", \"op\" or \"workflow\"")
        sid = step.get("id")
        if sid is None:
            n = i + 1
            while f"s{n}" in seen or f"s{n}" in explicit:
                n += 1
            sid = f"s{n}"
        sid = str(sid)
        if not _STEP_ID.match(sid):
            raise WorkflowError(f"{where}: id {sid!r} must start with a letter (letters, digits, _ and -)")
        if sid in seen:
            raise WorkflowError(f"{where}: id {sid!r} is used twice")
        if sid in variables or sid in BUILTINS or sid == "layer":
            raise WorkflowError(f"{where}: id {sid!r} is also a variable name")
        seen.add(sid)
        s: dict[str, Any] = {"id": sid}
        kind = kinds[0]
        s[kind] = str(step[kind])
        body_key = {"tool": "args", "op": "params", "workflow": "vars"}[kind]
        other = {"args", "params", "vars"} - {body_key}
        if any(step.get(k) is not None for k in other):
            raise WorkflowError(f"{where}: a \"{kind}\" step takes \"{body_key}\", not {sorted(other)}")
        body = step.get(body_key)
        if body is None:
            body = {}
        if isinstance(body, str):
            try:
                body = json.loads(body) if body.strip() else {}
            except json.JSONDecodeError as exc:
                raise WorkflowError(f"{where}: \"{body_key}\" is not valid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise WorkflowError(f"{where}: \"{body_key}\" must be an object")
        s[body_key] = body
        for k in ("note", "optional", "timeout"):
            if step.get(k) is not None:
                s[k] = step[k]
        fe = step.get("foreach")
        if fe is not None:
            if not (isinstance(fe, dict) and len(fe) == 1):
                raise WorkflowError(f"{where}: \"foreach\" is {{\"name\": [values] | \"${{var}}\" | \"*\"}}")
            (loop_var, values), = fe.items()
            if not _STEP_ID.match(loop_var) or "-" in loop_var or loop_var in seen or loop_var in BUILTINS:
                raise WorkflowError(f"{where}: foreach name {loop_var!r} is not usable")
            if not isinstance(values, (list, str)):
                raise WorkflowError(f"{where}: foreach values must be a list, a \"${{variable}}\" or \"*\"")
            s["foreach"] = {loop_var: values}
        norm_steps.append(s)
    out["steps"] = norm_steps
    return out


# ---------------------------------------------------------------------------
# placeholders
# ---------------------------------------------------------------------------


class _Ph:
    __slots__ = ("parts",)

    def __init__(self, parts: list[Any]):
        self.parts = parts


def parse_template(s: str) -> list[Any]:
    """Split a string into literal text and placeholders (which may nest)."""
    stack: list[list[Any]] = [[]]
    buf: list[str] = []
    i, n = 0, len(s)

    def flush():
        if buf:
            stack[-1].append("".join(buf))
            buf.clear()

    while i < n:
        if s.startswith("$${", i):
            buf.append("${")
            i += 3
        elif s.startswith("${", i):
            flush()
            stack.append([])
            i += 2
        elif s[i] == "}" and len(stack) > 1:
            flush()
            parts = stack.pop()
            stack[-1].append(_Ph(parts))
            i += 1
        else:
            buf.append(s[i])
            i += 1
    flush()
    if len(stack) > 1:
        raise WorkflowError(f"unclosed ${{ in {s[:80]!r} (write $${{ for a literal ${{)")
    return stack[0]


def escape(s: str) -> str:
    """Make a literal string safe to store: ``${`` becomes ``$${``."""
    return s.replace("${", "$${")


def _text(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, (bool, type(None), dict, list)):
        return json.dumps(v)
    return str(v)


def _expressions(parts: list[Any], out: list[str]) -> None:
    for p in parts:
        if isinstance(p, _Ph):
            _expressions(p.parts, out)
            out.append("".join(x if isinstance(x, str) else "${...}" for x in p.parts))


def _maybe_json(s: str) -> Any:
    t = s.strip()
    if not t or t[0] not in "[{":
        return None
    try:
        v = json.loads(t)
    except json.JSONDecodeError:
        return None
    return v if isinstance(v, (dict, list)) else None


def resolve(value: Any, lookup: Callable[[str], Any]) -> Any:
    """Fill every placeholder in ``value`` (nested dicts / lists / JSON text)."""
    if isinstance(value, dict):
        return {resolve(k, lookup) if isinstance(k, str) and "${" in k else k: resolve(v, lookup)
                for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, lookup) for v in value]
    if not isinstance(value, str) or "${" not in value:
        return value
    inner = _maybe_json(value)
    if inner is not None:
        return json.dumps(resolve(inner, lookup), default=str)
    parts = parse_template(value)

    def ev(ps: list[Any]) -> str:
        return "".join(p if isinstance(p, str) else _text(lookup(ev(p.parts))) for p in ps)

    if len(parts) == 1 and isinstance(parts[0], _Ph):
        return lookup(ev(parts[0].parts))
    return ev(parts)


def placeholders(value: Any) -> list[str]:
    """Every placeholder expression in ``value`` (nested ones as written, e.g. ``layer:${...}``)."""
    out: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                out += placeholders(k)
            out += placeholders(v)
    elif isinstance(value, list):
        for v in value:
            out += placeholders(v)
    elif isinstance(value, str) and "${" in value:
        inner = _maybe_json(value)
        if inner is not None:
            return placeholders(inner)
        _expressions(parse_template(value), out)
    return out


def navigate(value: Any, path: str, expr: str) -> Any:
    if not path or isinstance(value, _Unknown):
        return _Unknown(expr) if isinstance(value, _Unknown) else value
    for seg in path.split("."):
        if isinstance(value, list):
            try:
                value = value[int(seg)]
                continue
            except (ValueError, IndexError):
                raise WorkflowError(f"${{{expr}}}: no item {seg!r} in a list of {len(value)}") from None
        if isinstance(value, dict):
            if seg in value:
                value = value[seg]
                continue
            raise WorkflowError(f"${{{expr}}}: no {seg!r} here (keys: {sorted(map(str, value))[:20]})")
        raise WorkflowError(f"${{{expr}}}: cannot look up {seg!r} in {type(value).__name__} {_text(value)[:60]!r}")
    return value


# ---------------------------------------------------------------------------
# results, ids and layer paths
# ---------------------------------------------------------------------------


class Outcome:
    """A tool's raw return value made readable: parsed JSON, ok / error, images."""

    def __init__(self, raw: Any):
        self.images = 0
        self.text: str | None = None
        self.is_error = False
        self._read(raw)
        self.parsed: Any = None
        if self.text is not None:
            try:
                self.parsed = json.loads(self.text)
            except (json.JSONDecodeError, TypeError):
                self.parsed = self.text
        self.error: str | None = None
        if isinstance(self.parsed, dict) and self.parsed.get("error"):
            self.error = _text(self.parsed["error"])
        elif isinstance(self.parsed, dict) and self.parsed.get("apply_error"):
            # painter_surface_paint compiled the document but Painter did not take it
            self.error = "applying failed: " + _text(self.parsed["apply_error"])
        elif self.is_error:
            self.error = self.text or "the tool reported an error"
        self.ok = self.error is None

    def _read(self, raw: Any) -> None:
        if raw is None:
            return
        if isinstance(raw, str):
            self.text = raw
            return
        if isinstance(raw, (dict, int, float, bool)):
            self.text = json.dumps(raw, default=str)
            return
        content = getattr(raw, "content", None)
        if content is not None and not isinstance(raw, (list, tuple)):  # CallToolResult
            self.is_error = bool(getattr(raw, "is_error", False) or getattr(raw, "isError", False))
            raw = content
        if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], (dict, type(None))):
            raw = raw[0]                                           # (content, structured)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                text = item if isinstance(item, str) else getattr(item, "text", None)
                if isinstance(text, str):
                    if self.text is None:
                        self.text = text
                elif item is not None:
                    self.images += 1
            return
        self.text = str(raw)


def _kk(key: Any) -> str:
    k = str(key)
    return k[:-5] if k.endswith("_json") else k


def _id_kind(key: Any, value: Any) -> tuple[str, Any] | None:
    if key is None:
        return None
    k = _kk(key)
    if UID_KEY.match(k) and not isinstance(value, bool):
        if isinstance(value, int):
            return ("i", value)
        if isinstance(value, float) and value.is_integer():
            return ("i", int(value))
        if isinstance(value, str) and value.strip().isdigit():   # a uid sent as text
            return ("i", int(value))
        return None
    if isinstance(value, str) and value and k in NAME_ID_KEYS:
        return ("s", value)
    if k == "job_id" and isinstance(value, int) and not isinstance(value, bool):
        return ("j", value)
    return None


def _job_record(v: dict[str, Any]) -> bool:
    """A background job as painter_jobs reports it ({"id", "kind", "state", ...})."""
    return isinstance(v.get("id"), int) and not isinstance(v.get("id"), bool) \
        and isinstance(v.get("kind"), str) and isinstance(v.get("state"), str)


def harvest(parsed: Any) -> list[tuple[str, Any, str]]:
    """Ids in a result: [(kind, value, path)] in reading order (uids, view ids, reference ids)."""
    out: list[tuple[str, Any, str]] = []

    def walk(v: Any, path: list[str], key: Any) -> None:
        if isinstance(v, dict):
            if _job_record(v):
                out.append(("j", v["id"], ".".join([*path, "id"])))
            for k, x in v.items():
                walk(x, [*path, str(k)], k)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, [*path, str(i)], key)
        else:
            kind = _id_kind(key, v)
            if kind:
                out.append((kind[0], kind[1], ".".join(path)))

    walk(parsed, [], None)
    return out


def arg_ids(args: Any) -> list[tuple[str, Any]]:
    """Ids passed in arguments (also inside JSON-text arguments)."""
    out: list[tuple[str, Any]] = []

    def walk(v: Any, key: Any) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, k)
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif isinstance(v, str):
            inner = _maybe_json(v)
            if inner is not None:
                walk(inner, key)
            else:
                kind = _id_kind(key, v)
                if kind:
                    out.append(kind)
        else:
            kind = _id_kind(key, v)
            if kind:
                out.append(kind)

    walk(args, None)
    return out


class LayerIndex:
    """uid <-> path ("Body/Group/Rust") from a layers.snapshot answer."""

    def __init__(self, snapshot: dict[str, Any]):
        nodes = snapshot.get("nodes", snapshot) if isinstance(snapshot, dict) else {}
        self.paths: dict[int, str] = {}
        self.by_path: dict[str, list[int]] = {}
        for uid, node in nodes.items():
            try:
                u = int(uid)
            except (TypeError, ValueError):
                continue
            p = str((node or {}).get("path", ""))
            self.paths[u] = p
            self.by_path.setdefault(p, []).append(u)

    def path_of(self, uid: int) -> str | None:
        p = self.paths.get(uid)
        if p is None:
            return None
        same = self.by_path[p]
        return p if len(same) == 1 else f"{p}#{same.index(uid) + 1}"

    def uid_of(self, ref: str) -> int:
        """The uid at an exact path (``#k``: the k-th of several layers at that path)."""
        hits = self.by_path.get(ref) or (self.by_path.get(ref.strip()) if ref != ref.strip() else None)
        if hits and len(hits) == 1:
            return hits[0]
        if hits:
            raise WorkflowError(f"{len(hits)} layers are at {ref!r} (uids {hits}); add #1..#{len(hits)}")
        m = re.match(r"^(.*)#(\d+)$", ref)
        if m and m.group(1) in self.by_path:
            same = self.by_path[m.group(1)]
            k = int(m.group(2))
            if 1 <= k <= len(same):
                return same[k - 1]
            raise WorkflowError(f"only {len(same)} layers are at {m.group(1)!r}")
        near = difflib.get_close_matches(ref, list(self.by_path), n=4, cutoff=0.5)
        raise WorkflowError(f"no layer at {ref!r}" + (f"; close: {near}" if near else ""))


def is_read_only(tool: str, args: dict[str, Any] | None) -> bool:
    """True for calls that only look and change nothing (also not temporarily)."""
    args = args or {}
    if tool in WORKFLOW_TOOLS:
        return True
    if args.get("dry_run") is True:
        return True
    if tool in READ_ONLY_TOOLS:
        return True
    action = args.get("action")
    if tool == "painter_baking_status":     # cancel stops bakes
        return not args.get("cancel")
    if tool == "painter_inspect_layer":     # a mask probe makes temporary edits: see is_look
        return not args.get("probe_mask")
    if tool == "painter_surface_paint":     # apply=false only compiles and checks
        return args.get("apply") is False
    if tool == "painter_stack_recipe":
        return (action or "capture") in ("capture", "list")
    if tool == "painter_assets":
        return action == "shelves"
    if tool == "painter_texture_set_tools":
        return ((action == "active" and not args.get("texture_set"))
                or (action == "mesh_maps" and not args.get("export_dir"))
                or (action == "uv_tiles" and not args.get("names_json")))
    if tool == "painter_channels":
        action = action or "usage"
        return action in ("usage", "hidden") or (action == "view" and not args.get("view"))
    if tool == "painter_display":
        return not any(v is not None for v in args.values())
    if tool == "painter_project_file":
        return action == "metadata" and not args.get("metadata_json")
    if tool == "painter_call":
        return op_is_read_only(str(args.get("op") or ""))
    if tool == "painter_events":            # wait is kept: it orders the steps around it
        return (action or "poll") != "wait"
    if tool == "painter_jobs":
        if (action or "list") == "start":   # a dry run of the queued op runs at once and only looks
            params = _json_or(args.get("params_json"))
            return isinstance(params, dict) and params.get("dry_run") is True
        return (action or "list") in ("status", "list")
    if tool == "painter_export_presets":
        return (action or "list") in ("list", "show", "read")
    if tool == "painter_shader":
        return (action or "list") == "list" or (
            action in ("parameters", "params") and args.get("values_json") is None and not args.get("reset"))
    if tool == "painter_color_management":
        return args.get("convert_json") is not None or (args.get("profile") is None and args.get("picking") is None)
    if tool in _SETTINGS_TOOLS:
        return not any(args.get(k) is not None for k in _SETTINGS_TOOLS[tool])
    return False


def is_look(tool: str, args: dict[str, Any] | None) -> bool:
    """True for calls that are not part of the work itself, so a recording leaves them out
    unless it asks for reads: reads, and checks that edit only to undo it again (self-tests,
    painter_inspect_layer probe_mask)."""
    args = args or {}
    if is_read_only(tool, args) or tool in CHECK_TOOLS:
        return True
    return tool == "painter_inspect_layer" and bool(args.get("probe_mask"))


def op_is_read_only(op: str) -> bool:
    return op in READ_ONLY_OPS or op.rsplit(".", 1)[-1] in _READ_OP_VERBS


def outside_history(step: dict[str, Any], args: dict[str, Any] | None = None) -> str | None:
    """Why a step's effect would survive an undo (None when Painter's history covers it).
    Give the filled-in arguments: they decide for batches, raw ops and dry_run flags."""
    args = args if args is not None else step.get("args") or step.get("params") or {}
    tool = step.get("tool")
    if tool:
        if tool == "painter_stack_recipe":
            return "writes the recipe library" if args.get("action") in ("save", "delete") else None
        if tool == "painter_call":
            return _op_outside(str(args.get("op") or ""), _json_or(args.get("params_json")))
        if tool == "painter_batch":
            return _batch_outside(_json_or(args.get("calls_json")))
        if tool in ("painter_export_engine", "painter_export", "painter_line_mask") and args.get("dry_run") is True:
            return None
        if tool == "painter_jobs":
            if (args.get("action") or "list") != "start":
                return None                 # wait/cancel name a job: skipped with the start step
            params = _json_or(args.get("params_json"))
            if isinstance(params, dict) and params.get("dry_run") is True:
                return None
            return "starts background work in Painter (bake, export, save or an op)"
        if tool == "painter_events":
            return "waits for Painter events" if args.get("action") == "wait" else None
        if tool == "painter_surface_document":
            return "edits the layer document kept in the project" if args.get("remove_json") is not None else None
        if tool == "painter_baking_status":
            return "cancels bakes" if args.get("cancel") else None
        if tool == "painter_inspect_layer":
            return ("renders the mask through temporary edits (undone), writes temporary files "
                    "and marks the project modified") if args.get("probe_mask") else None
        return OUTSIDE_HISTORY.get(tool)
    if step.get("op"):
        return _op_outside(step["op"], args)
    return None


def not_restored(step: dict[str, Any], args: dict[str, Any] | None = None) -> str | None:
    """What a step changes that an undo does not put back, although a trial runs it."""
    args = args or {}
    if step.get("tool") == "painter_call":
        return NOT_RESTORED.get(str(args.get("op") or ""))
    if step.get("tool") == "painter_channels":   # hide / show / solo are one undo step
        return NOT_RESTORED["display.channel_view"] if args.get("action") == "view" else None
    return NOT_RESTORED.get(step.get("tool") or step.get("op") or "")


def _json_or(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def _batch_outside(calls: Any) -> str | None:
    if not isinstance(calls, list):
        return "a batch whose calls could not be read"
    for c in calls:
        op = str((c or {}).get("op") if isinstance(c, dict) else "")
        why = _op_outside(op, (c or {}).get("params") if isinstance(c, dict) else None)
        if why:
            return f"a call in the batch: {why}"
    return None


def _op_outside(op: str, params: Any = None) -> str | None:
    if op == "bridge.batch":
        return _batch_outside((params or {}).get("calls") if isinstance(params, dict) else None)
    if op in NOT_RESTORED or op_is_read_only(op) or op.startswith(_UNDOABLE_OP_PREFIXES):
        return None
    return f"op {op} may act outside the undo history"


# ---------------------------------------------------------------------------
# turning recorded calls into a workflow
# ---------------------------------------------------------------------------


def reported_failure(kind: str, name: str, args: dict[str, Any] | None, parsed: Any) -> str | None:
    """Why an answer that raised no error still means the call did not do its job: "ok": false
    from a call that changes something (or from a workflow run). A look answering "ok": false
    (painter_validate, painter_bake_preflight) has done its job: it found problems."""
    if not isinstance(parsed, dict) or parsed.get("ok") is not False:
        return None
    if kind == "op":
        if op_is_read_only(name):
            return None
    elif name not in WORKFLOW_TOOLS and is_look(name, args):
        return None
    if parsed.get("error"):
        return _text(parsed["error"])
    problems = parsed.get("problems") or []
    return "; ".join(map(str, problems))[:500] or "the call answered \"ok\": false"


def make_record(kind: str, name: str, args: dict[str, Any], outcome: Outcome | None,
                layer_paths: dict[int, str] | None = None, source: str = "mcp",
                error: str | None = None) -> dict[str, Any]:
    """One recorded call: what ran, whether it worked, and the ids its result named. A call
    failed when it raised, its answer holds an error (also "apply_error") or it changes
    something and answered "ok": false."""
    rec: dict[str, Any] = {kind: name, "args": copy.deepcopy(args or {}), "t": round(time.time(), 3),
                           "source": source}
    if error is None:
        if outcome is None:
            error = "failed"
        else:
            error = outcome.error or reported_failure(kind, name, args, outcome.parsed)
    if error is None:
        rec["ok"] = True
        rec["ids"] = [[k, v, p] for k, v, p in harvest(outcome.parsed)]
    else:
        rec["ok"] = False
        rec["error"] = error[:300]
    if layer_paths:
        rec["layer_paths"] = {str(k): v for k, v in layer_paths.items()}
    return rec


def _made_ids(records: list[dict[str, Any]], seen: set, made: set) -> dict[tuple[str, Any], str]:
    """The ids the calls made: first met in a result, not earlier in an argument or result
    (a tool that only echoes a uid it was given did not make that layer). Updates ``seen``
    and ``made``; returns {id: path in the result} for these calls."""
    out: dict[tuple[str, Any], str] = {}
    for rec in records:
        if not rec.get("ok"):
            continue
        for k in arg_ids(rec.get("args") or {}):
            seen.add(k)
        for kind, value, path in rec.get("ids") or []:
            key = (kind, value)
            if key not in seen:
                made.add(key)
                out.setdefault(key, path)
            seen.add(key)
    return out


def _kept(records: list[dict[str, Any]], include_reads: bool) -> list[dict[str, Any]]:
    """The calls a workflow is made of: those that worked, and of the looks (records marked
    "look") only those a later kept call needs, by using a view or reference id they made
    (painter_capture_views before painter_draw), unless reads are wanted."""
    kept: list[dict[str, Any]] = []
    wanted: set[tuple[str, Any]] = set()
    for rec in reversed(records):
        if not rec.get("ok"):
            continue
        if rec.get("look") and not include_reads:
            ids = [i for i in rec.get("ids") or [] if i[0] == "s"]
            if not {(k, v) for k, v, _ in ids} & wanted:
                continue
            rec = {**rec, "ids": ids}        # a look links its views, never the uids it read
        kept.append(rec)
        wanted.update(k for k in arg_ids(rec.get("args") or {}) if k[0] == "s")
    kept.reverse()
    return kept


def last_calls(records: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """The last ``n`` calls that are not looks (as painter_workflow_record status numbers
    them), with the looks before them (build keeps those a kept call needs)."""
    at = [i for i, r in enumerate(records) if not r.get("look")]
    if len(at) <= n:
        return list(records)
    first = at[-n]
    return [r for r in records[:first] if r.get("look")] + records[first:]


def build(records: list[dict[str, Any]], name: str, description: str = "",
          variables: dict[str, Any] | None = None, layer_index: LayerIndex | None = None,
          include_reads: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recorded calls -> (workflow, notes). Ids made by a step become ``${sN.path}``; uids
    of layers that existed before become ``${layer:path}`` when the path is known. Failed
    calls are left out, and so are looks unless ``include_reads`` or a kept call uses a
    view they made."""
    steps: list[dict[str, Any]] = []
    known: dict[tuple[str, Any], str] = {}
    seen: set[tuple[str, Any]] = set()
    unlinked: dict[int, str] = {}
    since_dropped: list[str] = []
    dropped = sum(1 for r in records if not r.get("ok") and not r.get("look"))
    for rec in _kept(records, include_reads):
        sid = f"s{len(steps) + 1}"
        paths = {int(k): v for k, v in (rec.get("layer_paths") or {}).items()}
        args = _link(rec.get("args") or {}, None, known, paths, layer_index, unlinked, sid)
        if rec.get("tool") == "painter_events" and args.get("action") == "wait" \
                and args.pop("since", None) is not None:
            since_dropped.append(sid)   # event numbers belong to one Painter session
        kind = "tool" if rec.get("tool") else "op"
        step = {"id": sid, kind: rec[kind], ("args" if kind == "tool" else "params"): args}
        steps.append(step)
        for key, path in _made_ids([rec], seen, set()).items():
            known.setdefault(key, f"{sid}.{path}" if path else sid)
    wf = normalize({"name": name, "description": description or "", "created": now_iso(), "steps": steps})
    notes: dict[str, Any] = {"steps": len(steps)}
    if dropped:
        notes["left_out_failed_calls"] = dropped
    if unlinked:
        notes["fixed_uids"] = [{"uid": u, "step": s} for u, s in sorted(unlinked.items())]
        notes["fixed_uids_hint"] = ("these layers existed before the recording and their path could not be read, "
                                    "so the workflow uses their uid: it only works in this project")
    if since_dropped:
        notes["event_waits"] = (f"{', '.join(since_dropped)}: left out 'since' (event numbers belong to one "
                                "Painter session), so each wait starts when its step runs")
    if any(s.get("tool") == "painter_undo" for s in steps):
        notes["undo_steps_inside"] = ("the workflow contains painter_undo calls; check with painter_workflows "
                                      "(show) that they only undo steps of the workflow")
    if variables:
        wf, counts = parameterize(wf, variables)
        notes["variables"] = counts
    return wf, notes


def _link(v: Any, key: Any, known: dict, paths: dict[int, str], index: LayerIndex | None,
          unlinked: dict[int, str], sid: str) -> Any:
    if isinstance(v, dict):
        return {k: _link(x, k, known, paths, index, unlinked, sid) for k, x in v.items()}
    if isinstance(v, list):
        return [_link(x, key, known, paths, index, unlinked, sid) for x in v]
    if isinstance(v, str):
        inner = _maybe_json(v)
        if inner is not None:
            new = _link(inner, key, known, paths, index, unlinked, sid)
            return v if new == inner else json.dumps(new)
        kind = _id_kind(key, v)
        if kind and kind in known:
            return "${" + known[kind] + "}"
        return escape(v)
    kind = _id_kind(key, v)
    if kind and kind[0] == "j" and kind in known:
        return "${" + known[kind] + "}"
    if kind and kind[0] == "i":
        if kind in known:
            return "${" + known[kind] + "}"
        path = paths.get(v) or (index.path_of(v) if index else None)
        if path and "{" not in path and "}" not in path:
            return "${layer:" + escape(path) + "}"
        unlinked.setdefault(v, sid)
    return v


def parameterize(wf: dict[str, Any], values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Replace literal values by ``${var}`` (whole values; texts of 3+ characters also inside
    longer strings, such as a texture set name inside a layer path). Declares each variable
    with the literal as its default. Returns the workflow and how many places changed.
    A number given as text ("1001") also finds the number, and the other way round."""
    wf = normalize(copy.deepcopy(wf))
    counts = {}
    for var, literal in values.items():
        if not _STEP_ID.match(str(var)) or "-" in str(var) or var in BUILTINS or var == "layer":
            raise WorkflowError(f"variable name {var!r}: letters, digits and _ only")
        if any(s["id"] == var for s in wf["steps"]):
            raise WorkflowError(f"{var!r} is a step id")
        n = _substitute(wf, var, literal)
        if not n:
            for alt in _other_forms(literal):
                n = _substitute(wf, var, alt)
                if n:
                    literal = alt
                    break
        wf["variables"].setdefault(var, {"default": literal})
        counts[var] = n
    return normalize(wf), counts


def _other_forms(literal: Any) -> list[Any]:
    if isinstance(literal, bool):
        return []
    if isinstance(literal, (int, float)):
        return [str(int(literal)) if float(literal).is_integer() else str(literal)]
    if isinstance(literal, str):
        try:
            v = json.loads(literal)
        except json.JSONDecodeError:
            return []
        return [v] if isinstance(v, (int, float, bool)) else []
    return []


def _substitute(wf: dict[str, Any], var: str, literal: Any) -> int:
    n = [0]
    token = "${" + var + "}"

    def sub(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, str):
            inner = _maybe_json(v)
            if inner is not None:
                new = sub(inner)
                return v if new == inner else json.dumps(new)
            if isinstance(literal, str):
                if v == escape(literal):
                    n[0] += 1
                    return token
                if len(literal) >= 3 and literal in v.replace("$${", "${"):
                    return _replace_in_text(v, literal, var, n)
            return v
        if type(v) is type(literal) and v == literal:
            n[0] += 1
            return token
        return v

    for step in wf["steps"]:
        for body in ("args", "params", "vars"):
            if body in step:
                step[body] = sub(step[body])
        if step.get("foreach"):
            step["foreach"] = {k: sub(x) for k, x in step["foreach"].items()}
    return n[0]


def _unparse(parts: list[Any]) -> str:
    return "".join(escape(p) if isinstance(p, str) else "${" + _unparse(p.parts) + "}" for p in parts)


def _replace_in_text(text: str, literal: str, var: str, n: list[int]) -> str:
    """``literal`` -> ``${var}`` in the plain text of a template and in the path of a
    ``${layer:...}``, never in other placeholders (``${s1.layers.0.uid}`` keeps its path) nor
    right after a ``$`` (``$${`` would read as a literal ``${``)."""
    def split(chunk: str) -> list[Any]:
        out: list[Any] = []
        pending = ""
        remaining = chunk
        while True:
            at = remaining.find(literal)
            if at < 0:
                break
            before = pending + remaining[:at]
            if before.endswith("$"):
                pending = before + literal          # no placeholder right after a $
            else:
                if before:
                    out.append(before)
                out.append(_Ph([var]))
                n[0] += 1
                pending = ""
            remaining = remaining[at + len(literal):]
        if pending + remaining:
            out.append(pending + remaining)
        return out

    def walk(parts: list[Any]) -> list[Any]:
        out: list[Any] = []
        for part in parts:
            if isinstance(part, str):
                out.extend(split(part))
                continue
            first = part.parts[0] if part.parts else None
            if isinstance(first, str) and first.lstrip().startswith("layer:"):
                cut = len(first) - len(first.lstrip()) + len("layer:")
                head, tail = first[:cut], first[cut:]
                out.append(_Ph([head, *walk([tail] if tail else []), *walk(part.parts[1:])]))
            else:
                out.append(part)
        return out

    return _unparse(walk(parse_template(text)))


# ---------------------------------------------------------------------------
# recorder: an explicit recording (kept on disk) and a journal of recent calls (memory)
# ---------------------------------------------------------------------------


class Recorder:
    """Sees every tool call. Keeps the last ``journal_size`` changing calls in a journal and,
    while a recording is on, the calls of the recording. Both are files in the workflow folder
    (appended line by line), so they survive a server restart and are shared with painter-cli.
    PAINTER_MCP_JOURNAL=0 turns the journal off. Nothing here may fail a tool call."""

    def __init__(self, op_call: Callable[..., Any] | None = None, journal_size: int = 200):
        self.op_call = op_call
        self.journal_size = journal_size
        self._lock = threading.Lock()

    @staticmethod
    def journal_on() -> bool:
        return (os.environ.get("PAINTER_MCP_JOURNAL") or "1").strip().lower() not in ("0", "false", "off", "no")

    # -- files -------------------------------------------------------------------

    @staticmethod
    def _path(name: str) -> Path:
        return workflow_dir() / name

    @staticmethod
    def _read_lines(f: Path) -> list[dict[str, Any]]:
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue                         # a line cut short by a crash
        return out

    @staticmethod
    def _append(f: Path, record: dict[str, Any]) -> None:
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    @staticmethod
    def _rewrite(f: Path, records: list[dict[str, Any]]) -> None:
        tmp = f.with_name(f"{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in records),
                       encoding="utf-8")
        os.replace(tmp, f)

    # -- the journal of recent calls ------------------------------------------------

    def recent(self) -> list[dict[str, Any]]:
        """The last changing calls, oldest first."""
        try:
            return self._read_lines(self._path(".journal.jsonl"))[-self.journal_size:]
        except OSError:
            return []

    def clear_journal(self) -> None:
        with self._lock:
            try:
                self._path(".journal.jsonl").unlink(missing_ok=True)
            except OSError:
                pass

    def _append_journal(self, record: dict[str, Any]) -> None:
        f = self._path(".journal.jsonl")
        self._append(f, record)
        if f.stat().st_size > 4_000_000:          # keep the newest calls only
            self._rewrite(f, self.recent())

    # -- the recording ----------------------------------------------------------------

    def active(self) -> dict[str, Any] | None:
        """The running recording's header (name, started, ...), or None."""
        try:
            f = self._path(".recording.json")
            if not f.exists():
                return None
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def steps(self) -> list[dict[str, Any]]:
        try:
            return self._read_lines(self._path(".recording.jsonl"))
        except OSError:
            return []

    def start(self, name: str, description: str = "", include_reads: bool = False) -> dict[str, Any]:
        with self._lock:
            cur = self.active()
            if cur is not None:
                raise WorkflowError(f"already recording {cur.get('name')!r} ({len(self.steps())} calls): "
                                    "stop or discard it first")
            safe_name(name)
            state = {"name": name, "description": description or "", "started": now_iso(),
                     "include_reads": bool(include_reads)}
            self._path(".recording.jsonl").unlink(missing_ok=True)
            f = self._path(".recording.json")
            tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, f)
            return state

    def discard(self) -> dict[str, Any] | None:
        """End the recording without saving it. Returns its header and calls."""
        with self._lock:
            cur = self.active()
            if cur is not None:
                cur = {**cur, "steps": self.steps()}
            for n in (".recording.json", ".recording.jsonl"):
                try:
                    self._path(n).unlink(missing_ok=True)
                except OSError:
                    pass
            return cur

    def forget(self, tag: str) -> int:
        """Drop the calls of one workflow run (after it was rolled back). Returns how many."""
        dropped = 0
        with self._lock:
            for n in (".recording.jsonl", ".journal.jsonl"):
                try:
                    f = self._path(n)
                    if not f.exists():
                        continue
                    recs = self._read_lines(f)
                    keep = [r for r in recs if r.get("run") != tag]
                    if len(keep) != len(recs):
                        dropped += len(recs) - len(keep)
                        self._rewrite(f, keep)
                except OSError:
                    continue
        return dropped

    # -- seeing calls --------------------------------------------------------------------

    def wants(self, kind: str, name: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any] | None, bool]:
        """(journal it, recording header, is a look) for a call about to run. A look is
        journalled and recorded too, but only kept when it made a view or reference id (a
        later call may draw on that view), unless the recording asks for reads."""
        if kind == "tool" and name in WORKFLOW_TOOLS:
            return False, None, False
        look = is_look(name, args) if kind == "tool" else op_is_read_only(name)
        return self.journal_on(), self.active(), look

    def before(self, kind: str, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Called before a call runs. Reads the path of the layers the call names while they
        still have it (the call may rename or move them), so a workflow saved from these calls
        can name a layer it did not make as ``${layer:path}``. For the journal that is every
        layer named (which calls end up in a saved workflow is only known later); a recording
        alone skips the layers it made itself. Looks only need it when reads are recorded."""
        try:
            journal, rec, look = self.wants(kind, name, args or {})
            if not journal and rec is None:
                return None
            reads = bool(rec is not None and rec.get("include_reads"))
            pre: dict[str, Any] = {"journal": journal, "recording": rec is not None, "look": look,
                                   "include_reads": reads}
            uids = [v for k, v in arg_ids(args or {}) if k == "i"]
            if uids and self.op_call is not None and (not look or reads):
                made: set = set()
                if rec is not None and not journal:
                    _made_ids(self.steps(), set(), made)
                wanted = [u for u in dict.fromkeys(uids) if ("i", u) not in made]
                if wanted:
                    try:
                        index = LayerIndex(self.op_call("layers.snapshot", {}, 30))
                        pre["layer_paths"] = {u: p for u in wanted if (p := index.path_of(u))}
                    except Exception:  # noqa: BLE001 - best effort; the uid stays a number
                        pass
            return pre
        except Exception:  # noqa: BLE001 - recording must never fail the call itself
            return None

    def after(self, kind: str, name: str, args: dict[str, Any], raw: Any, pre: dict[str, Any] | None,
              source: str = "mcp", error: str | None = None, tag: str | None = None) -> None:
        if pre is None:
            return
        try:
            outcome = Outcome(raw) if error is None else None
            record = make_record(kind, name, args or {}, outcome, pre.get("layer_paths"), source, error)
            if tag:
                record["run"] = tag
            journal, recording = pre.get("journal"), pre.get("recording")
            if pre.get("look"):
                record["look"] = True
                if not record["ok"]:
                    return                  # a failed look is never worth keeping
                names = [i for i in record.get("ids") or [] if i[0] == "s"]
                if not pre.get("include_reads"):
                    record["ids"] = names   # kept only for the views it made, not the uids it read
                if not names:
                    journal = False
                    recording = recording and pre.get("include_reads")
            with self._lock:
                if journal:
                    try:
                        self._append_journal(record)
                    except OSError:
                        pass
                if recording and self.active() is not None:
                    try:
                        self._append(self._path(".recording.jsonl"), record)
                    except OSError:
                        pass
        except Exception:  # noqa: BLE001 - recording must never fail the call itself
            pass


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


class Host(Protocol):
    """What the engine needs from the server (the MCP tools and the bridge). A host may also
    have ``forget_run()``: drop what this run added to the journal and recording (rollback)."""

    def schema(self, tool: str) -> dict[str, Any] | None: ...

    def validate_args(self, tool: str, args: dict[str, Any]) -> list[str]: ...

    def call_tool(self, tool: str, args: dict[str, Any], record: bool) -> Awaitable[Any]: ...

    def call_op(self, op: str, params: dict[str, Any], timeout: float | None, record: bool) -> Any: ...

    def tool_names(self) -> list[str]: ...


def _trim(parsed: Any, limit: int = 1500) -> Any:
    try:
        s = json.dumps(parsed, default=str)
    except (TypeError, ValueError):
        s = str(parsed)
    if len(s) <= limit:
        return parsed
    if isinstance(parsed, dict):
        small = {k: v for k, v in parsed.items() if isinstance(v, (int, float, bool, type(None)))
                 or (isinstance(v, str) and len(v) < 200)}
        return {**small, "_truncated": f"{len(s)} characters; keys: {list(parsed)[:30]}"}
    return {"_truncated": f"{len(s)} characters", "preview": s[:limit]}


def _display(v: Any) -> Any:
    if isinstance(v, _Unknown):
        return str(v)
    if isinstance(v, dict):
        return {k: _display(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_display(x) for x in v]
    return v


class _TrialSkip(Exception):  # noqa: N818
    pass


class Run:
    """One replay of a workflow (and the workflows it includes)."""

    def __init__(self, host: Host, *, dry_run: bool = False, trial: bool = False, on_error: str = "rollback",
                 verbose: bool = False, loader: Callable[[Any], tuple[dict, Path | None]] = load):
        if on_error not in ("rollback", "stop", "continue"):
            raise WorkflowError("on_error: rollback, stop or continue")
        self.host = host
        self.dry = dry_run
        self.trial = trial and not dry_run
        self.on_error = on_error
        self.verbose = verbose
        self.loader = loader
        self.report: list[dict[str, Any]] = []
        self.problems: list[str] = []
        self.warnings: list[str] = []
        self.not_undone: list[str] = []
        self.history_steps = 0          # successful steps that should have added to Painter's history
        self._layers: LayerIndex | None = None
        self._painter: bool | None = None
        self._changed = False           # dry run: an earlier step would change the layer stacks
        self._chain: list[str] = []     # included workflows, to catch a workflow including itself

    # -- Painter helpers -------------------------------------------------------

    def _op(self, op: str, params: dict[str, Any], timeout: float | None = 60) -> Any:
        return self.host.call_op(op, params, timeout, False)

    def painter_reachable(self) -> bool:
        if self._painter is None:
            try:
                self._op("bridge.ping", {}, 5)
                self._painter = True
            except Exception:  # noqa: BLE001
                self._painter = False
        return self._painter

    def layers(self) -> LayerIndex:
        if self._layers is None:
            self._layers = LayerIndex(self._op("layers.snapshot", {}, 120))
        return self._layers

    def history_index(self) -> int | None:
        try:
            return int(self._op("history.list", {"limit": 1}, 30)["index"])
        except Exception:  # noqa: BLE001
            return None

    def snapshot(self) -> dict[str, Any] | None:
        try:
            return self._op("layers.snapshot", {}, 120).get("nodes")
        except Exception:  # noqa: BLE001
            return None

    def left_over(self, before: dict[str, Any] | None) -> dict[str, Any] | None:
        """What still differs from ``before`` in the layer stacks (None: nothing, or unknown)."""
        if before is None:
            return None
        try:
            left = self._op("layers.snapshot", {"against": before}, 120)["changes"]
        except Exception as exc:  # noqa: BLE001
            return {"error": f"could not check: {exc}"}
        return left if any(v for k, v in left.items() if k != "summary") else None

    def undo_to(self, start: int | None) -> tuple[bool, int]:
        if start is None:
            return False, 0
        undone = 0
        for _ in range(40):
            idx = self.history_index()
            if idx is None:
                return False, undone
            if idx <= start:
                return idx == start, undone
            try:
                got = self._op("history.undo", {"steps": min(idx - start, 50)}, 300)
            except Exception:  # noqa: BLE001
                return False, undone
            n = int((got or {}).get("undo", 0))
            if n <= 0:
                return False, undone
            undone += n
        return False, undone

    # -- checking ---------------------------------------------------------------

    def check(self, wf: dict[str, Any], provided: dict[str, Any], depth: int = 0, where: str = "",
              chain: tuple[str, ...] = ()) -> dict[str, Any]:
        """Variables for this workflow; problems go to self.problems (also for included ones)."""
        variables: dict[str, Any] = {}
        for k, spec in wf["variables"].items():
            if k in provided:
                variables[k] = provided[k]
                choices = spec.get("choices")
                if isinstance(choices, list) and provided[k] not in choices and provided[k] is not None:
                    self.problems.append(f"{where}variable {k!r} is {provided[k]!r}; it takes one of {choices}")
            elif "default" in spec:
                variables[k] = spec["default"]
            else:
                self.problems.append(f"{where}variable {k!r} needs a value"
                                     + (f" ({spec['description']})" if spec.get("description") else ""))
        extra = sorted(set(provided) - set(wf["variables"]))
        if extra:
            used = {e.split(".")[0].strip() for s in wf["steps"] for e in placeholders(s)}
            for k in extra:
                if k in used:
                    variables[k] = provided[k]
                elif depth == 0:
                    self.warnings.append(f"{where}value for {k!r} is not used by the workflow")
        ids: list[str] = []
        names = set(variables) | set(BUILTINS)
        for step in wf["steps"]:
            tag = f"{where}{step['id']}"
            loop = set(step.get("foreach") or {})
            for expr in placeholders({k: v for k, v in step.items() if k in ("args", "params", "vars", "foreach")}):
                head = expr.split(".", 1)[0].strip()
                if expr.lstrip().startswith("layer:") or "${" in head:
                    continue
                if head in ids or head in names or head in loop:
                    continue
                if any(s["id"] == head for s in wf["steps"]):
                    self.problems.append(f"{tag}: ${{{expr}}} uses {head}, which runs later")
                else:
                    near = difflib.get_close_matches(head, [*ids, *names], n=2)
                    self.problems.append(f"{tag}: ${{{expr}}} is not a variable or an earlier step"
                                         + (f" (did you mean {near}?)" if near else ""))
            if step.get("tool"):
                schema = self.host.schema(step["tool"])
                if schema is None:
                    near = difflib.get_close_matches(step["tool"], self.host.tool_names(), n=2)
                    self.problems.append(f"{tag}: no tool {step['tool']!r}" + (f" (did you mean {near}?)" if near else ""))
                else:
                    props = schema.get("properties") or {}
                    unknown = sorted(set(step["args"]) - set(props))
                    if unknown:
                        self.problems.append(f"{tag}: {step['tool']} has no argument {unknown} "
                                             f"(it takes {sorted(props)})")
                    missing = sorted(set(schema.get("required") or []) - set(step["args"]))
                    if missing:
                        self.problems.append(f"{tag}: {step['tool']} needs {missing}")
            elif step.get("workflow"):
                if depth >= MAX_DEPTH:
                    self.problems.append(f"{tag}: workflows included more than {MAX_DEPTH} deep")
                else:
                    try:
                        sub, f = self.loader(step["workflow"])
                    except (ValueError, OSError) as exc:   # also a refused file
                        self.problems.append(f"{tag}: {exc}")
                    else:
                        ident = str(f) if f else step["workflow"]
                        if ident in chain:
                            self.problems.append(f"{tag}: {step['workflow']!r} includes itself")
                        else:
                            given = {k: v for k, v in step["vars"].items() if not placeholders(v)}
                            pending = {k for k, v in step["vars"].items() if placeholders(v)}
                            self.check(sub, {**given, **{k: None for k in pending}}, depth + 1, f"{tag}/",
                                       (*chain, ident))
            ids.append(step["id"])
        return variables

    # -- running ------------------------------------------------------------------

    async def execute(self, wf: dict[str, Any], provided: dict[str, Any], file: Path | None) -> dict[str, Any]:
        ident = str(file) if file else (wf.get("name") or "(inline)")
        variables = self.check(wf, provided, chain=(ident,))
        out: dict[str, Any] = {"workflow": wf.get("name") or "(inline)", "steps_total": len(wf["steps"])}
        if self.problems:
            out.update(ok=False, problems=self.problems, ran=0,
                       hint="nothing was run; fix the workflow (painter_workflows show / save) or the values")
            if self.warnings:
                out["warnings"] = self.warnings
            return out
        builtins = {"workflow_dir": str(file.parent) if file else os.getcwd(),
                    "workflow_name": wf.get("name") or ""}
        start = before = None
        if not self.dry:
            start = self.history_index()
            if self.trial or self.on_error == "rollback":
                before = self.snapshot() if start is not None else None
            if self.trial and before is None:
                out.update(ok=False, error="Trial refused: Painter's history or layer stacks are not reachable "
                                           "(is a project open?), so the run could not be undone and checked. "
                                           "Nothing was run.")
                return out
        self._chain = [ident]
        results: dict[str, Any] = {}
        failed = await self._steps(wf, {**variables, **builtins}, results, 0, "")
        out["ok"] = failed is None
        out["variables"] = variables
        out["steps"] = self.report
        if self.dry:
            out["dry_run"] = True
            out["painter_checked"] = bool(self._painter)
            if self.problems:
                out["ok"] = False
                out["problems"] = self.problems
            if not self._painter:
                out["note"] = ("Painter was not reached: ${layer:...} references and foreach \"*\" were not "
                               "checked against the open project")
            would_skip = [f"{r['id']} ({r['skip_in_trial']})" for r in self.report if r.get("skip_in_trial")]
            if would_skip:
                out["trial_would_skip"] = would_skip
            if self.warnings:
                out["warnings"] = self.warnings
            return out
        out["ran"] = sum(1 for r in self.report if r.get("ok"))
        if failed:
            out["failed_at"] = failed["id"]
            out["error"] = failed["error"]
        end = self.history_index()
        moved = start is not None and end is not None and end != start
        if self.trial:
            out["trial"] = True
            left = self.left_over(before)
            out["changes"] = left if left is not None else {"summary": "nothing changed in the layer stacks"}
            done, n = self.undo_to(start)
            out["undone"] = done
            out["undo_steps"] = n
            rest = self.left_over(before)
            if rest:
                out["left_behind"] = rest
                out["ok"] = False
            if not done or rest:
                out["hint"] = "the trial could not be undone fully: check Painter's history (painter_history)"
            else:
                out["hint"] = "nothing was kept: uids in the step results are no longer valid"
        elif failed and self.on_error == "rollback" and (out["ran"] or moved):
            done, n = self.undo_to(start)
            rest = self.left_over(before)
            out["rolled_back"] = done and not rest
            out["undo_steps"] = n
            if rest:
                out["left_behind"] = rest
            if done and not rest:
                out["hint"] = "everything that ran was undone: uids in the step results no longer exist"
                forget = getattr(self.host, "forget_run", None)
                if callable(forget):
                    forget()
            else:
                out["hint"] = ("could not undo everything automatically (history not reachable or full): "
                               "check Painter's history (painter_history) and undo there")
        else:
            if start is not None and end is not None:
                out["undo_steps"] = max(0, end - start)
                if end > start:
                    out["hint"] = f"painter_undo(steps={end - start}) reverts this run"
            if failed and not out["ran"] and not moved:
                out["hint"] = "nothing had run when it failed, so nothing changed"
        if self.history_steps and start is not None and end is not None and end == start and not self.trial \
                and "rolled_back" not in out:
            self.warnings.append("Painter's history did not grow during the run (its undo limit may be reached): "
                                 "painter_undo cannot be trusted to revert it")
        if self.not_undone and (self.trial or out.get("rolled_back") is not None):
            out["not_undone"] = self.not_undone
        if self.warnings:
            out["warnings"] = self.warnings
        return out

    def _lookup(self, wf: dict[str, Any], variables: dict[str, Any], results: dict[str, Any],
                loop_values: dict[str, Any]) -> Callable[[str], Any]:
        def lookup(expr: str) -> Any:
            e = expr.lstrip()
            if e.startswith("layer:"):
                ref = e[6:]
                if self.dry and not self.painter_reachable():
                    return _Unknown(e)
                try:
                    return self.layers().uid_of(ref)
                except WorkflowError:
                    if self.dry and self._changed:     # an earlier step may make it
                        return _Unknown(f"{e} (if an earlier step makes it)")
                    raise
            expr = expr.strip()
            head, _, rest = expr.partition(".")
            if head in loop_values:
                return navigate(loop_values[head], rest, expr)
            if any(s["id"] == head for s in wf["steps"]):
                if head not in results:
                    if self.dry:
                        return _Unknown(expr)
                    raise Pending(expr)
                val = results[head]
                if isinstance(val, _NotRun):
                    raise Skipped(head, val.why)
                return navigate(val, rest, expr)
            if head in variables:
                return navigate(variables[head], rest, expr)
            raise WorkflowError(f"${{{expr}}}: {head!r} is not a variable or a step")

        return lookup

    async def _steps(self, wf: dict[str, Any], variables: dict[str, Any], results: dict[str, Any],
                     depth: int, prefix: str) -> dict[str, Any] | None:
        loop_values: dict[str, Any] = {}
        lookup = self._lookup(wf, variables, results, loop_values)
        for step in wf["steps"]:
            sid = step["id"]
            tag = prefix + sid
            entry: dict[str, Any] = {"id": tag}
            for k in ("tool", "op", "workflow"):
                if step.get(k):
                    entry[k] = step[k]
            if step.get("note"):
                entry["note"] = step["note"]
            self.report.append(entry)
            iterations: list[dict[str, Any]] = [{}]
            if step.get("foreach"):
                (name, values), = step["foreach"].items()
                try:
                    values = self._foreach_values(values, lookup)
                except Skipped as exc:
                    entry["skipped"] = str(exc)
                    results[sid] = _NotRun(f"was skipped ({exc})")
                    continue
                except Exception as exc:  # noqa: BLE001 - WorkflowError, or Painter not answering
                    fail = self._fail(entry, sid, results, f"foreach: {exc}", step)
                    if fail:
                        return fail
                    continue
                if isinstance(values, _Unknown):
                    entry["foreach"] = {name: str(values)}
                    iterations = [{name: _Unknown(f"each of {values.expr}")}]
                else:
                    entry["foreach"] = {name: values}
                    iterations = [{name: v} for v in values]
            outs: list[Any] = []
            error = skipped = None
            t0 = time.time()
            for it in iterations:
                loop_values.clear()
                loop_values.update(it)
                try:
                    got, error = await self._one(step, lookup, entry, depth, tag + "/")
                except Skipped as exc:
                    skipped = str(exc)
                    break
                except _TrialSkip as exc:
                    skipped = f"not run in a trial: {exc}"
                    break
                if error:
                    break
                outs.append(got)
            loop_values.clear()
            if self.dry:
                if not (step.get("tool") and is_read_only(step["tool"], step["args"])) \
                        and not (step.get("op") and op_is_read_only(step["op"])):
                    self._changed = True
            else:
                entry["seconds"] = round(time.time() - t0, 2)
            if skipped:
                entry["skipped"] = skipped
                results[sid] = _NotRun(f"was skipped ({skipped})")
                continue
            if error:
                fail = self._fail(entry, sid, results, error, step)
                if fail:
                    return fail
                continue
            if self.dry:
                continue
            results[sid] = outs if step.get("foreach") else (outs[0] if outs else None)
            entry["ok"] = True
            if not step.get("workflow"):
                entry["result"] = results[sid] if self.verbose else _trim(results[sid])
        return None

    def _fail(self, entry: dict[str, Any], sid: str, results: dict[str, Any], error: str,
              step: dict[str, Any]) -> dict[str, Any] | None:
        entry["ok"] = False
        entry["error"] = error
        results[sid] = _NotRun(f"failed ({error[:120]})")
        if self.dry:
            self.problems.append(f"{entry['id']}: {error}")
            return None
        if step.get("optional"):
            entry["optional"] = True
            return None
        if self.on_error == "continue":
            return None
        return {"id": entry["id"], "error": error}

    def _foreach_values(self, values: Any, lookup: Callable[[str], Any]) -> list[Any] | _Unknown:
        if values == "*":
            if self.dry and not self.painter_reachable():
                return _Unknown("every texture set")
            got = self._op("textureset.list", {}, 60)
            return [t["name"] for t in got.get("texture_sets", [])]
        v = resolve(values, lookup)
        if isinstance(v, _Unknown):
            return v
        if isinstance(v, str):
            parsed = _maybe_json(v)
            v = parsed if isinstance(parsed, list) else [x.strip() for x in v.split(",") if x.strip()]
        if not isinstance(v, list):
            raise WorkflowError(f"foreach needs a list, got {_text(v)[:60]}")
        return v

    async def _one(self, step: dict[str, Any], lookup: Callable[[str], Any], entry: dict[str, Any],
                   depth: int, prefix: str) -> tuple[Any, str | None]:
        body_key = "args" if step.get("tool") else ("params" if step.get("op") else "vars")
        if self.dry:
            unknown = [False]

            def look(expr: str) -> Any:
                v = lookup(expr)
                if isinstance(v, _Unknown):
                    unknown[0] = True
                return v

            shown: dict[str, Any] = {}
            for k, v in step[body_key].items():
                try:
                    shown[k] = resolve(v, look)
                except Skipped:
                    raise
                except Exception as exc:  # noqa: BLE001 - a bad path, or Painter not answering
                    shown[k] = _Unknown(f"error: {exc}")
                    unknown[0] = True
                    self.problems.append(f"{entry['id']}: {exc}")
            entry.setdefault(body_key, _display(shown))       # foreach: the first round, as an example
            why = outside_history(step, shown)
            if why:
                entry["skip_in_trial"] = why
            if step.get("tool") and not unknown[0]:
                for msg in self.host.validate_args(step["tool"], shown):
                    self.problems.append(f"{entry['id']}: {msg}")
            if step.get("workflow") and "steps" not in entry:
                _, err = await self._include(step, shown, entry, depth, prefix)
                if err:
                    self.problems.append(f"{entry['id']}: {err}")
            return None, None
        try:
            args = resolve(step[body_key], lookup)
        except Skipped:
            raise
        except Exception as exc:  # noqa: BLE001 - WorkflowError, Pending, or Painter not answering
            return None, f"could not fill in the arguments: {exc}"
        if step.get("foreach"):
            entry.setdefault("calls", []).append(args if self.verbose else _trim(args, 600))
        else:
            entry[body_key] = args if self.verbose else _trim(args, 600)
        if step.get("workflow"):
            return await self._include(step, args, entry, depth, prefix)
        outside = outside_history(step, args)
        if self.trial and outside:
            raise _TrialSkip(outside)
        try:
            if step.get("tool"):
                outcome = Outcome(await self.host.call_tool(step["tool"], args, not self.trial))
            else:
                raw = self.host.call_op(step["op"], args, step.get("timeout"), not self.trial)
                outcome = Outcome(raw if isinstance(raw, str) else json.dumps(raw, default=str))
        except Exception as exc:  # noqa: BLE001 - a step failing is reported, not raised
            return None, str(exc) or type(exc).__name__
        finally:
            self._layers = None
        if outcome.images:
            entry["images"] = outcome.images
        if not outcome.ok:
            return None, outcome.error
        soft = reported_failure("tool" if step.get("tool") else "op", step.get("tool") or step["op"], args,
                                outcome.parsed)
        if soft:
            return None, soft
        reason = outside or not_restored(step, args)
        if reason and f"{entry['id']} ({reason})" not in self.not_undone:
            self.not_undone.append(f"{entry['id']} ({reason})")
        if not outside and not not_restored(step, args) and not (
                step.get("tool") and is_read_only(step["tool"], args)) and not (
                step.get("op") and op_is_read_only(step["op"])):
            self.history_steps += 1
        return outcome.parsed, None

    async def _include(self, step: dict[str, Any], given: dict[str, Any], entry: dict[str, Any],
                       depth: int, prefix: str) -> tuple[Any, str | None]:
        if depth + 1 > MAX_DEPTH:
            return None, f"workflows included more than {MAX_DEPTH} deep"
        try:
            sub, f = self.loader(step["workflow"])
        except (ValueError, OSError) as exc:
            return None, str(exc)
        ident = str(f) if f else step["workflow"]
        if ident in self._chain:
            return None, f"{step['workflow']!r} includes itself"
        variables = {}
        for k, spec in sub["variables"].items():
            if k in given:
                variables[k] = given[k]
            elif "default" in spec:
                variables[k] = spec["default"]
            else:
                return None, f"{step['workflow']}: variable {k!r} needs a value"
        variables.update({k: v for k, v in given.items() if k not in variables})
        variables.update({"workflow_dir": str(f.parent) if f else os.getcwd(), "workflow_name": sub.get("name", "")})
        results: dict[str, Any] = {}
        n_before = len(self.report)
        self._chain.append(ident)
        try:
            failed = await self._steps(sub, variables, results, depth + 1, prefix)
        finally:
            self._chain.pop()
        entry["steps"] = len(self.report) - n_before
        if failed:
            return None, f"{failed['id']}: {failed['error']}"
        return {k: v for k, v in results.items() if not isinstance(v, _NotRun)}, None


async def run(host: Host, ref: Any, provided: dict[str, Any] | None = None, *, dry_run: bool = False,
              trial: bool = False, on_error: str = "rollback", verbose: bool = False,
              loader: Callable[[Any], tuple[dict, Path | None]] = load) -> dict[str, Any]:
    """Load and replay a workflow. Never raises for a workflow problem: it is in the report."""
    try:
        wf, f = loader(ref)
        runner = Run(host, dry_run=dry_run, trial=trial, on_error=on_error, verbose=verbose, loader=loader)
    except (ValueError, OSError) as exc:      # WorkflowError, or a file the safety settings refuse
        return {"ok": False, "error": str(exc)}
    return await runner.execute(wf, dict(provided or {}), f)
