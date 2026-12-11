"""painter-cli: drive Substance 3D Painter from a terminal or a script, no MCP client needed.

Every MCP tool, every bridge op and every saved workflow can be run from here. Painter must
be running with the bridge plugin loaded, as for the MCP server (both can be connected at
the same time).

usage:
  painter-cli status                                   is Painter reachable?
  painter-cli tools [TEXT] [--profile core|texturing]  the tools (names containing TEXT)
  painter-cli help TOOL                                a tool's description and arguments
  painter-cli TOOL [name=value ...]                    run a tool ("painter_" may be left out)
  painter-cli call TOOL [name=value ...] [--args JSON] the same, spelled out
  painter-cli ops                                      every bridge op
  painter-cli op OP [name=value ...] [--params JSON]   run a bridge op directly
  painter-cli run WORKFLOW [var=value ...] [--dry-run] [--trial] [--on-error stop|continue]
  painter-cli workflow list | show NAME | delete NAME | save NAME FILE | export NAME FILE
  painter-cli workflow parameterize NAME var=value ...
  painter-cli workflow record start NAME | stop [NAME] [var=value ...] | status | discard
  painter-cli workflow save-recent NAME [--last N] [var=value ...]

values: name=value is read as JSON when it parses (5, true, [1, 2], {"a": 1}) unless the
argument (or the workflow variable's default) is text; name:=value is always JSON;
name=@file.json reads a file, name=@- reads standard input, @@ is a literal @.
--args / --params / --vars take a JSON object (or @file).

options: --host H --port P (default 127.0.0.1:60043, or SP_MCP_BRIDGE_HOST / _PORT),
  --timeout SECONDS, --compact (one-line JSON), --out PATH (where images are written),
  --verbose (full workflow step results).

exit status: 0 done, 1 the tool, op or workflow reported an error (or "ok": false, e.g. a
  failed validation or dry run), 2 bad command line, 3 Painter not reachable.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NOT_CONNECTED = 0, 1, 2, 3

_VALUE_OPTS = {"--host", "--port", "--timeout", "--out", "--args", "--params", "--vars", "--on-error",
               "--profile", "--description", "--last"}
_FLAG_OPTS = {"--compact", "--dry-run", "--trial", "--verbose", "--json", "--include-reads", "--help",
              "-h", "--version"}
_COMMANDS = {"status", "tools", "help", "ops", "call", "op", "run", "workflow"}


class UsageError(Exception):
    pass


def split_argv(argv: list[str]) -> tuple[list[str], dict[str, Any]]:
    """Positional words and --options, wherever the options are."""
    pos: list[str] = []
    opts: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            pos.extend(argv[i + 1:])
            break
        name, eq, val = a.partition("=") if a.startswith("--") else (a, "", "")
        if name in _VALUE_OPTS:
            if not eq:
                i += 1
                if i >= len(argv):
                    raise UsageError(f"{name} needs a value")
                val = argv[i]
            opts[name] = val
        elif name in _FLAG_OPTS and not eq:
            opts[name] = True
        elif a.startswith("--"):
            raise UsageError(f"unknown option {a}")
        else:
            pos.append(a)
        i += 1
    return pos, opts


def _read_at(value: str) -> str:
    if value.startswith("@@"):
        return value[1:]
    if value == "@-":
        return sys.stdin.read().lstrip("\ufeff")
    if value.startswith("@"):
        from .workflow import check_file, read_text_file

        path = check_file(value[1:], "read")       # the server's safety settings, as for tools
        try:
            return read_text_file(path)
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read {value[1:]}: {exc}") from exc
    return value


def _types(prop: dict[str, Any] | None) -> set[str]:
    if not prop:
        return set()
    t = prop.get("type")
    out = {t} if isinstance(t, str) else set(t or [])
    for sub in [*(prop.get("anyOf") or []), *(prop.get("oneOf") or [])]:
        out |= _types(sub)
    return out


def coerce(text: str, prop: dict[str, Any] | None) -> Any:
    """name=value text -> the value: text for arguments that take text, else JSON when it parses."""
    if prop is not None and "string" in _types(prop):
        return text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def parse_pairs(words: list[str], props: dict[str, Any] | None = None) -> dict[str, Any]:
    """name=value words. ``props``: {name: JSON schema} deciding text or JSON per name;
    name:=value is always JSON."""
    out: dict[str, Any] = {}
    for w in words:
        if "=" not in w:
            raise UsageError(f"{w!r}: write name=value")
        k, v = w.split("=", 1)
        force_json = k.endswith(":")
        k = k.rstrip(":").strip()
        if not k:
            raise UsageError(f"{w!r}: the name is empty")
        text = _read_at(v)
        if force_json:
            try:
                out[k] = json.loads(text)
            except json.JSONDecodeError as exc:
                raise UsageError(f"{k}:= needs JSON: {exc}") from exc
        else:
            out[k] = coerce(text, (props or {}).get(k) if props is not None else None)
    return out


def variable_props(wf: dict[str, Any]) -> dict[str, Any]:
    """Text or JSON for each workflow variable, from its declared type or its default."""
    props: dict[str, Any] = {}
    for k, spec in (wf.get("variables") or {}).items():
        t = spec.get("type")
        if t in ("string", "str", "text") or isinstance(spec.get("default"), str):
            props[k] = {"type": "string"}
    return props


def _json_opt(opts: dict[str, Any], name: str) -> dict[str, Any]:
    if name not in opts:
        return {}
    try:
        got = json.loads(_read_at(opts[name]))
    except json.JSONDecodeError as exc:
        raise UsageError(f"{name} is not valid JSON: {exc}") from exc
    if not isinstance(got, dict):
        raise UsageError(f"{name} must be a JSON object")
    return got


class Cli:
    def __init__(self, opts: dict[str, Any]):
        self.opts = opts
        os.environ["PAINTER_MCP_PROFILE"] = "full"   # a terminal is not short of context
        from . import server
        from . import tools_workflow as T
        from . import workflow as W

        self.server, self.T, self.W = server, T, W
        b = server._bridge
        changed = False
        if opts.get("--host"):
            b.host, changed = opts["--host"], True
        if opts.get("--port"):
            try:
                b.port, changed = int(opts["--port"]), True
            except ValueError as exc:
                raise UsageError("--port must be a number") from exc
        if opts.get("--timeout"):
            try:
                b.timeout, changed = float(opts["--timeout"]), True
            except ValueError as exc:
                raise UsageError("--timeout must be a number of seconds") from exc
        if changed:
            b.close()

    # -- output ------------------------------------------------------------------

    def emit_json(self, obj: Any) -> None:
        enc = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "").replace("_", "")
        print(json.dumps(obj, indent=None if self.opts.get("--compact") else 2, default=str,
                         ensure_ascii=enc not in ("utf8", "utf8sig")))   # \u escapes, not "?"

    def emit(self, raw: Any, label: str = "result") -> int:
        W = self.W
        outcome = W.Outcome(raw)
        if isinstance(outcome.parsed, (dict, list)):
            self.emit_json(outcome.parsed)
        elif outcome.text is not None:
            print(outcome.text)
        self._save_images(raw, label)
        parsed = outcome.parsed if isinstance(outcome.parsed, dict) else {}
        if outcome.ok and parsed.get("ok") is not False:
            return EXIT_OK
        return EXIT_NOT_CONNECTED if parsed.get("kind") == "not_connected" else EXIT_ERROR

    def _save_images(self, raw: Any, label: str) -> None:
        if not isinstance(raw, (list, tuple)):
            return
        images = [x for x in raw if not isinstance(x, str) and (getattr(x, "data", None) or getattr(x, "path", None))]
        for i, img in enumerate(images):
            path = getattr(img, "path", None)
            data = getattr(img, "data", None)
            fmt = (getattr(img, "_format", None) or getattr(img, "format", None) or "png").lower()
            ext = "." + ("jpg" if fmt in ("jpeg", "jpg") else fmt)
            want = self.opts.get("--out")
            if want:
                target = self.W.check_file(want, "write")
                if len(images) > 1:
                    target = target.with_name(f"{target.stem}-{i + 1}{target.suffix or ext}")
                elif not target.suffix:
                    target = target.with_suffix(ext)
            else:
                d = Path(tempfile.gettempdir()) / "painter-cli"
                d.mkdir(parents=True, exist_ok=True)
                target = d / f"{label}-{time.strftime('%Y%m%d-%H%M%S')}-{i + 1}{ext}"
            if data:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            elif path:
                target = Path(path)
            print(f"image: {target}", file=sys.stderr)

    # -- running -----------------------------------------------------------------

    def resolve_tool(self, word: str) -> str:
        names = self.T.tool_names()
        for cand in (word, f"painter_{word}", f"asset_{word}"):
            if cand in names:
                return cand
        import difflib

        near = list(dict.fromkeys(difflib.get_close_matches(f"painter_{word}", names, n=3)
                                  + difflib.get_close_matches(word, names, n=3)))[:3]
        raise UsageError(f"no tool or command {word!r}" + (f"; did you mean {near}?" if near else
                                                           " (painter-cli tools lists them)"))

    def call_tool(self, name: str, args: dict[str, Any]) -> int:
        try:
            raw = asyncio.run(self.T.run_tool(name, args, None, source="cli"))
        except Exception as exc:  # noqa: BLE001 - ToolError (bad arguments) or a crash in the tool
            cause = exc.__cause__
            msg = str(exc) + (f": {cause}" if cause is not None and str(cause) not in str(exc) else "")
            self.emit_json({"error": msg})
            return EXIT_ERROR
        return self.emit(raw, name)

    def tool_props(self, name: str) -> dict[str, Any]:
        tool = self.T.find_tool(name)
        return (tool.parameters or {}).get("properties") or {}

    # -- commands ----------------------------------------------------------------

    def cmd_tool(self, name: str, words: list[str]) -> int:
        args = parse_pairs(words, self.tool_props(name))
        args.update(_json_opt(self.opts, "--args"))
        return self.call_tool(name, args)

    def cmd_tools(self, words: list[str]) -> int:
        from . import profiles

        text = (words[0] if words else "").lower()
        names = self.T.tool_names()
        prof = self.opts.get("--profile")
        if prof:
            if prof not in profiles.PROFILES:
                raise UsageError(f"--profile: {sorted(profiles.PROFILES)}")
            names = [n for n in names if n in profiles.PROFILES[prof]]
        rows = []
        for n in names:
            desc = (self.T.find_tool(n).description or "").strip().splitlines()
            first = desc[0] if desc else ""
            if text in n.lower() or text in first.lower():
                rows.append((n, first))
        if self.opts.get("--json"):
            self.emit_json([{"name": n, "summary": s} for n, s in rows])
        else:
            width = max((len(n) for n, _ in rows), default=0)
            for n, s in rows:
                print(f"{n.ljust(width)}  {s}")
        return EXIT_OK

    def cmd_help(self, words: list[str]) -> int:
        if not words:
            print(__doc__.strip())
            return EXIT_OK
        name = self.resolve_tool(words[0])
        tool = self.T.find_tool(name)
        schema = tool.parameters or {}
        required = set(schema.get("required") or [])
        if self.opts.get("--json"):
            self.emit_json({"name": name, "description": tool.description, "parameters": schema})
            return EXIT_OK
        print(name)
        print()
        print((tool.description or "").strip())
        print()
        print("arguments:")
        for k, prop in (schema.get("properties") or {}).items():
            types = "|".join(sorted(_types(prop))) or "any"
            extra = "required" if k in required else f"default {json.dumps(prop.get('default'))}"
            print(f"  {k}: {types} ({extra})")
        return EXIT_OK

    def cmd_op(self, words: list[str]) -> int:
        if not words:
            raise UsageError("op needs an op name (painter-cli ops lists them)")
        op = words[0]
        params = parse_pairs(words[1:])
        params.update(_json_opt(self.opts, "--params"))
        host = self.T._Host(None, "cli")
        from .bridge import BridgeError

        try:
            got = host.call_op(op, params, float(self.opts["--timeout"]) if self.opts.get("--timeout") else None, True)
        except BridgeError as exc:
            self.emit_json({"error": str(exc), "kind": exc.kind})
            return EXIT_NOT_CONNECTED if exc.kind == "not_connected" else EXIT_ERROR
        self.emit_json(got)
        return EXIT_OK

    def cmd_run(self, words: list[str]) -> int:
        if not words:
            raise UsageError("run needs a workflow name or file")
        try:
            wf, _ = self.W.load(words[0])
            props = variable_props(wf)
        except (ValueError, OSError):
            props = {}                            # the run reports the problem
        variables = parse_pairs(words[1:], props)
        variables.update(_json_opt(self.opts, "--vars"))
        args: dict[str, Any] = {"workflow": words[0], "vars_json": variables,
                                "dry_run": bool(self.opts.get("--dry-run")),
                                "trial": bool(self.opts.get("--trial")),
                                "verbose": bool(self.opts.get("--verbose"))}
        if self.opts.get("--on-error"):
            args["on_error"] = self.opts["--on-error"]
        return self.call_tool("painter_workflow_run", args)

    def cmd_workflow(self, words: list[str]) -> int:
        if not words:
            raise UsageError("workflow: list, show, run, delete, save, export, parameterize, record, save-recent")
        sub, rest = words[0], words[1:]
        lib = "painter_workflows"
        if sub == "list":
            return self.call_tool(lib, {"action": "list"})
        if sub == "run":
            return self.cmd_run(rest)
        if sub in ("show", "delete"):
            if len(rest) != 1:
                raise UsageError(f"workflow {sub} NAME")
            return self.call_tool(lib, {"action": sub, "name": rest[0]})
        if sub == "save":
            if len(rest) != 2:
                raise UsageError("workflow save NAME FILE")
            return self.call_tool(lib, {"action": "save", "name": rest[0], "workflow_json": _read_at("@" + rest[1])})
        if sub == "export":
            if len(rest) != 2:
                raise UsageError("workflow export NAME FILE")
            wf, _ = self.W.load(rest[0])
            target = self.W.check_file(rest[1], "write")
            try:
                target.write_text(json.dumps(wf, indent=1, ensure_ascii=False), encoding="utf-8")
            except OSError as exc:
                raise UsageError(f"cannot write {rest[1]}: {exc}") from exc
            self.emit_json({"exported": rest[0], "file": str(target)})
            return EXIT_OK
        if sub == "parameterize":
            if len(rest) < 2:
                raise UsageError("workflow parameterize NAME var=value ...")
            return self.call_tool(lib, {"action": "parameterize", "name": rest[0], "values_json": parse_pairs(rest[1:])})
        if sub == "save-recent":
            if not rest:
                raise UsageError("workflow save-recent NAME [--last N] [var=value ...]")
            args = {"action": "save_recent", "name": rest[0], "variables_json": parse_pairs(rest[1:])}
            if self.opts.get("--last"):
                try:
                    args["last"] = int(self.opts["--last"])
                except ValueError as exc:
                    raise UsageError("--last must be a number of calls") from exc
            if self.opts.get("--description"):
                args["description"] = self.opts["--description"]
            return self.call_tool("painter_workflow_record", args)
        if sub == "record":
            if not rest:
                raise UsageError("workflow record start NAME | stop [NAME] | status | discard")
            action, more = rest[0], rest[1:]
            args = {"action": action}
            if action == "start":
                if len(more) != 1:
                    raise UsageError("workflow record start NAME")
                args.update(name=more[0], include_reads=bool(self.opts.get("--include-reads")))
            elif action == "stop":
                names = [w for w in more if "=" not in w]
                if len(names) > 1:
                    raise UsageError("workflow record stop [NAME] [var=value ...]")
                if names:
                    args["name"] = names[0]
                args["variables_json"] = parse_pairs([w for w in more if "=" in w])
            elif action not in ("status", "discard"):
                raise UsageError("workflow record start | stop | status | discard")
            if self.opts.get("--description"):
                args["description"] = self.opts["--description"]
            return self.call_tool("painter_workflow_record", args)
        raise UsageError(f"workflow {sub}: list, show, run, delete, save, export, parameterize, record, save-recent")

    def dispatch(self, pos: list[str]) -> int:
        cmd, rest = pos[0], pos[1:]
        if cmd == "status":
            return self.call_tool("painter_status", {})
        if cmd == "ops":
            return self.call_tool("painter_list_ops", {})
        if cmd == "tools":
            return self.cmd_tools(rest)
        if cmd == "help":
            return self.cmd_help(rest)
        if cmd == "call":
            if not rest:
                raise UsageError("call needs a tool name")
            return self.cmd_tool(self.resolve_tool(rest[0]), rest[1:])
        if cmd == "op":
            return self.cmd_op(rest)
        if cmd == "run":
            return self.cmd_run(rest)
        if cmd == "workflow":
            return self.cmd_workflow(rest)
        return self.cmd_tool(self.resolve_tool(cmd), rest)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # a layer name the console cannot show
        except (AttributeError, ValueError):
            pass
    try:
        pos, opts = split_argv(argv)
        if opts.get("--version"):
            from . import __version__

            print(__version__)
            return EXIT_OK
        wants_help = bool(opts.get("--help") or opts.get("-h"))
        if not pos or (wants_help and pos[0] in _COMMANDS):
            print(__doc__.strip())
            return EXIT_OK if wants_help else EXIT_USAGE
        cli = Cli(opts)
        if wants_help:
            return cli.cmd_help([pos[0]])           # painter-cli set_fill --help
        return cli.dispatch(pos)
    except UsageError as exc:
        print(f"painter-cli: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (ValueError, OSError) as exc:          # WorkflowError and other reported problems
        print(json.dumps({"error": str(exc)}))
        return EXIT_ERROR
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
