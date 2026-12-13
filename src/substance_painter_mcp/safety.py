"""The MCP server's safety settings, and the checks it makes on its own side.

The rules themselves live in ``policy.py``, a verbatim copy of the Painter plugin's
``policy.py`` (a test keeps them identical), so both sides decide the same way.

Settings, in the MCP server's environment (your MCP client's config):

* ``PAINTER_MCP_EXEC``: ``restricted`` (default), ``full`` or ``off``. What ``painter_exec``,
  and ``python.exec`` through ``painter_call`` / ``painter_batch``, may run. ``off`` also
  removes ``painter_exec`` from the tool list.
* ``PAINTER_MCP_READ_ROOTS`` / ``PAINTER_MCP_WRITE_ROOTS``: folders (separated by ``;`` on
  Windows, ``:`` elsewhere) that file arguments must stay inside. ``<project>`` stands for
  the open project's folder. Unset: any folder, apart from the always-refused places
  (scripts and programs, Painter's Python folders, autostart folders, home dot-folders,
  system folders, credential folders).

How it is enforced: on every new connection the server sends these settings to the plugin
(``bridge.restrict``), and the plugin applies them to every op this connection runs,
including each call inside a batch. The plugin can only be tightened that way, never
loosened. A plugin installed before these settings existed cannot enforce them, so for it
the server checks each request itself (``precheck``) and refuses ``python.exec`` unless
the exec mode is ``full``. Files the server reads or writes itself (reference pictures,
layer documents, local assets) are checked here with ``check_local``.
"""
from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from typing import Any

from . import policy as P
from .bridge import BridgeError

ENV_PREFIX = "PAINTER_MCP_"
DEFAULT_EXEC = "restricted"


def load(env: Mapping[str, str] | None = None) -> tuple[P.Policy, list[str]]:
    """The server's policy from its environment, and warnings. A bad setting fails closed:
    exec off (or, for a bad folder list, nothing allowed outside the temp and data folders)."""
    env = os.environ if env is None else env
    try:
        return P.from_env(env, ENV_PREFIX, default_exec=DEFAULT_EXEC), []
    except P.PolicyError as exc:
        warning = f"{exc}. Until it is fixed, painter_exec is off."
        rest = {k: v for k, v in env.items() if k != ENV_PREFIX + "EXEC"}
        try:
            return P.from_env(rest, ENV_PREFIX, default_exec="off"), [warning]
        except P.PolicyError as exc2:
            return P.Policy("off", (), ()), [warning, f"{exc2}. File arguments are limited to the "
                                                      "temp folder and ~/.substance-painter-mcp."]


POLICY, WARNINGS = load()
for _w in WARNINGS:
    print(f"substance-painter-mcp: {_w}", file=sys.stderr)

# The open project's folder for the "<project>" root comes from P.project_dir_lookup, which
# the server sets (asked only when a root uses "<project>"; unknown leaves it out, so a check
# can only get stricter).


def restrict_params() -> dict[str, Any]:
    """What the server sends as ``bridge.restrict`` on every new connection."""
    return P.to_params(POLICY)


#: "$<i>.<field>": a batch call's parameter filled in from an earlier call's result
_BATCH_REFERENCE = re.compile(r"^\s*\$\d+")


def _batch_references(params: Any) -> bool:
    stack = [params]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if _BATCH_REFERENCE.match(node):
                return True
        elif isinstance(node, Mapping):
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


#: The op each jobs.start kind runs: the plugin's eventops.KINDS, and kinds newer plugins add
#: (a test checks every plugin kind is here).
#: Kind "op" runs the op named in the job's "op".
JOB_KINDS = {
    "export_engine": "export.profile",
    "export_textures": "export.textures",
    "export_maps": "export.maps",
    "project_file": "project.file",
    "bake": "baking.queue",
    "export": "export.run",
    "export_mesh": "export.mesh",
    "op": None,
}


def job_op(params: Mapping[str, Any]) -> str | None:
    """The op a jobs.start request would run, or None when it names none."""
    if not isinstance(params, Mapping):
        return None
    kind = params.get("kind")
    if not isinstance(kind, str) or kind not in JOB_KINDS:
        return None
    inner = JOB_KINDS[kind] or params.get("op")
    return inner if isinstance(inner, str) else None


def precheck(op: str, params: dict[str, Any]) -> None:
    """Checks for a plugin that cannot enforce the policy itself (installed before it existed).
    Raises BridgeError, so the refusal reaches the model like any bridge error."""
    if op == "python.exec" and POLICY.exec_mode == "restricted":
        raise BridgeError(
            "painter_exec runs in restricted mode, which needs the updated Painter plugin "
            "(its sandbox). Reinstall it (scripts/install_plugin.py) and reload it in Painter, "
            "or set PAINTER_MCP_EXEC=full to run unrestricted Python.", kind="unsupported")
    try:
        # project_dir "": asking Painter for its folder here would wait on the request
        # being checked, so "<project>" allows nothing for an old plugin
        P.guard(op, params, POLICY, project_dir="")
        if op == "bridge.batch":  # the old plugin does not guard the calls inside, so do it here
            for call in params.get("calls") or []:
                if isinstance(call, Mapping) and isinstance(call.get("op"), str):
                    if _batch_references(call.get("params")):
                        raise BridgeError(
                            "This Painter plugin is too old to check \"$<i>.<field>\" references "
                            "in a batch (the value is only known inside Painter). Reinstall the "
                            "plugin (scripts/install_plugin.py) and reload it in Painter, or make "
                            "the calls one by one.", kind="unsupported")
                    precheck(call["op"], dict(call.get("params") or {}))
        if op == "jobs.start":  # nor the op a job runs later
            inner = job_op(params)
            job_params = params.get("params")
            if inner:
                precheck(inner, dict(job_params) if isinstance(job_params, Mapping) else {})
    except P.PolicyError as exc:
        raise BridgeError(str(exc), kind=exc.kind) from exc


def check_local(path: str, access: str, base_dir: str | None = None) -> str:
    """Check a file the MCP server itself reads or writes; returns the real path. Raises
    ValueError (with the policy's explanation) when refused."""
    if base_dir and isinstance(path, str) and not os.path.isabs(path) \
            and not path.lower().startswith("file:"):
        path = os.path.join(base_dir, path)  # "~" stays literal, as open() takes it
    try:
        return P.check_path(path, access, POLICY)
    except P.PolicyError as exc:
        raise ValueError(str(exc)) from exc


#: Layer-document fields that name a file the surface engine reads (curves / band / rivets
#: "chains" files, decal "image", text "font"); inline data (lists, objects) is not a file.
DOCUMENT_FILE_FIELDS = ("chains", "image", "font")


def check_document_files(doc: Any, base_dir: str = ".") -> None:
    """Check every file a layer document points at (it is read, and kept in the project)."""
    if isinstance(doc, Mapping):
        for k, v in doc.items():
            if k in DOCUMENT_FILE_FIELDS and isinstance(v, str) and v.strip():
                check_local(v, "read", base_dir)
            else:
                check_document_files(v, base_dir)
    elif isinstance(doc, list):
        for v in doc:
            check_document_files(v, base_dir)


def describe(bridge: Any = None) -> dict[str, Any]:
    """The server's settings and how they are enforced, for status and capability reports."""
    out = POLICY.describe()
    enforcing = getattr(bridge, "enforcing", None)
    out["enforced_by"] = {True: "Painter plugin (every op, every batch call) and server",
                          False: "server only: the Painter plugin predates these settings; "
                                 "reinstall it so it enforces them too",
                          None: "not connected to Painter yet"}[enforcing]
    out["settings"] = {"exec": "PAINTER_MCP_EXEC", "read_roots": "PAINTER_MCP_READ_ROOTS",
                       "write_roots": "PAINTER_MCP_WRITE_ROOTS"}
    if getattr(bridge, "effective_policy", None):
        out["painter_effective"] = bridge.effective_policy
    if WARNINGS:
        out["warnings"] = list(WARNINGS)
    return out


EXEC_DOCS = {
    "restricted": """Run Python inside Substance Painter, in a sandbox (exec mode "restricted").

    Last resort for Painter API calls no tool covers. Assign to `result` to return a value;
    print() output comes back as "output". In scope: substance_painter and its modules
    project, layerstack, textureset, resource, baking, export, display, source, event,
    application, colormanagement, logging. Allowed imports: those, plus math, cmath, json, re,
    colorsys, itertools, functools, collections, statistics, random, datetime, fractions,
    decimal, and dataclasses (replace and is_dataclass only). Not allowed: other imports,
    files, processes, Qt, JavaScript, classes, generators, names or attributes starting with
    "_", str.format (use f-strings), type() (use isinstance() or type_name(obj), which gives
    the class name as a string), and Painter calls that take a file path (use the tools for
    those: they check the path). getattr(obj, "name"[, default]) works for the same names
    obj.name allows.

    You can set an object's properties, and the fields of Painter's parameter objects (such
    as projection parameters) to numbers, strings, enums, lists or other parameter objects:
        pr = node.get_projection_parameters()
        pr.uv_transformation.scale = [2.0, 2.0]
        node.set_projection_parameters(pr)
    A list or tuple is stored as a copy (changing yours afterwards does not change the
    field). You cannot add attributes, replace methods, or change classes and modules.

    Args:
        code: the Python to run.
        timeout: seconds before a runaway loop is stopped (at most 120).
    """,
    "full": """Execute Python inside Substance Painter (exec mode "full": any Python).

    Last resort for things no tool covers. Assign to a variable named `result`
    to return a value. The substance_painter modules are already in scope.

    Args:
        code: the Python to run.
        timeout: ignored in full mode.
    """,
}
