# Workflows and painter-cli

Record what was done in Painter as a named workflow, replay it on another texture set or
project, and run any tool, bridge op or workflow from a terminal with `painter-cli`.

Checked **live** in Painter 12.2: a recording replayed on another texture set (an existing
layer found by its path there), a dry run, a trial run that left the history index and the
layer stacks exactly as before, a failing run rolled back, and `painter-cli` against the
running bridge (and exit status 3 with Painter closed). Also covered by the test suite.

Rollback and trial go by Painter's undo index, not the number of history entries: after an
undo Painter keeps the undone entries for redo, so the count stays higher than the index.
One call can be more than one history entry (setting opacity on every channel is two), so
`undo_steps` can be higher than the number of steps.

## Recording

Three tools:

| Tool | What it does |
| -- | -- |
| `painter_workflow_record` | `start` a recording, `stop` and save it, `status`, `discard`, or `save_recent` (save the last few calls without having started a recording) |
| `painter_workflow_run` | Replay a workflow: by name, by `.json` path or as JSON, with variables, a dry run, a trial run, and rollback on error |
| `painter_workflows` | The library: `list`, `show`, `save`, `delete`, `parameterize` |

A typical conversation:

```
painter_workflow_record(action="start", name="rusty trim")
painter_insert_layer(name="Rust", texture_set="Body", ...)
painter_add_wear("rust", ...)
painter_set_layer(uid=..., opacity=0.6)
painter_workflow_record(action="stop", variables_json={"texture_set": "Body"})
painter_workflow_run(workflow="rusty trim", vars_json={"texture_set": "Wings"})
```

What goes into a recording:

* Only calls that change something. Looks (`painter_layer_tree`, `painter_screenshot`,
  `painter_capture_views`, `painter_wait_idle`, ...), dry runs (`dry_run=true`,
  `painter_surface_paint` with `apply=false`) and self-checks (`painter_run_smoke_tests`,
  `painter_verify_undo`, `painter_inspect_layer` with `probe_mask`) are left out unless the
  recording was started with `include_reads=true`; a view that a kept call draws on
  (`painter_capture_views` before `painter_draw`) is kept, so the replay has it. Failed
  calls are left out: an error, an `apply_error` or `"ok": false` in the answer counts.
  Running or editing workflows is never recorded; a workflow run inside a
  recording is recorded as the steps it ran, and a run that was rolled back leaves nothing.
* Calls from the MCP client and from `painter-cli` both count: the recording lives on disk
  (in the workflow folder), so it also survives a server restart.
* Layers made during the recording are referred to by the step that made them
  (`${s1.uid}`). Layers that existed before are referred to by their path, read when the
  call was made (`${layer:Body/Metal/Rust}`), so the workflow also works in another
  project with the same layer names. When a path cannot be read the uid is kept and the
  answer lists it under `fixed_uids`.
* Background jobs are linked the same way: `painter_jobs(action="wait", job_id=...)` after
  a `start` becomes `${s3.id}`. `painter_events(action="wait")` keeps its types and match
  but drops `since`, since event numbers belong to one Painter session.

**Without a recording.** The server keeps a journal of the last 200 changing calls (and of
the views captured, for the calls that draw on them) in the workflow folder,
`.journal.jsonl`. `painter_workflow_record(action="status")` lists the changing calls
numbered back from the newest, and `action="save_recent", name=..., last=N` saves the last
N as a workflow. `PAINTER_MCP_JOURNAL=0` turns the journal off; a recording still works.

**Variables.** `variables_json={"texture_set": "Body"}` (on `stop` or `save_recent`), or
`painter_workflows(action="parameterize", values_json=...)` later, turns every place holding
that recorded value into `${texture_set}`, also inside longer texts such as layer paths,
with the recorded value as the default. A number given as text ("1001") also finds the
number, and the other way round.

## Replaying

`painter_workflow_run(workflow, vars_json, dry_run, trial, on_error, verbose)`

* **Checks first.** Before anything runs: tool names (with suggestions), argument names,
  required arguments, variables without a value, `${...}` references to steps that do not
  exist or run later, include cycles. Nothing runs when one of these is wrong.
* **Dry run** (`dry_run=true`): every step with its arguments filled in and checked against
  the tool's schema. Values only a run can know are shown as `<s1.uid>`. With Painter
  reachable, `${layer:...}` paths and `foreach: "*"` are checked against the open project
  (a path that an earlier step will make is not a problem). Nothing changes.
* **Trial** (`trial=true`): runs it for real, reports what changed in the layer stacks,
  then undoes it and checks nothing was left behind. Steps whose effect is outside Painter's
  undo history are skipped and listed: export, bake, save, open, downloads, project and
  texture set settings, shaders, colour management and display settings, `painter_exec`,
  background jobs, event waits, and batches or raw ops that hold such calls. Camera, brush,
  symmetry and selection changes run (later paint steps need them), and are listed as not
  put back.
* **Errors** (`on_error`): `rollback` (default) undoes what the run did and checks the layer
  stacks are back as they were; `stop` keeps what ran; `continue` carries on. A step marked
  `"optional": true` may fail without stopping the run.
* **Undo.** Each step is one undo step. The answer says how many the run added
  (`undo_steps`), so `painter_undo(steps=N)` reverts the whole run.

The answer has `ok`, `ran`, each step (`id`, the tool, its filled-in arguments, a shortened
result or the error, seconds), and when it applies `failed_at`, `error`, `rolled_back`,
`undo_steps`, `not_undone` (what an undo does not put back), `warnings` and `hint`.

## The format

A workflow is a JSON file in the library folder (`~/.substance-painter-mcp/workflows`, or
`$PAINTER_MCP_WORKFLOWS`), one file per workflow, or any `.json` file passed by path.

```json
{
  "format": "substance-painter-mcp/workflow",
  "version": 1,
  "name": "rusty trim",
  "description": "Rust and edge wear on one texture set",
  "variables": {
    "texture_set": {"default": "Body", "description": "where to put it"},
    "amount": 0.4
  },
  "steps": [
    {"id": "rust", "tool": "painter_insert_layer",
     "args": {"name": "Rust", "texture_set": "${texture_set}"}},
    {"tool": "painter_add_wear", "args": {"kind": "edge_wear", "amount": "${amount}",
                                          "texture_sets": "${texture_set}"}},
    {"tool": "painter_set_layer", "args": {"uid": "${rust.uid}", "opacity": 0.6}},
    {"op": "layers.set", "params": {"uid": "${layer:${texture_set}/Base}", "visible": false}},
    {"workflow": "panel lines", "vars": {"texture_set": "${texture_set}"}},
    {"tool": "painter_set_resolution", "args": {"size": 2048, "texture_set": "${ts}"},
     "foreach": {"ts": "*"}, "optional": true}
  ]
}
```

Steps:

| Key | Meaning |
| -- | -- |
| `tool` + `args` | An MCP tool and its arguments (any tool, also ones a profile hides) |
| `op` + `params` | A bridge op (as `painter_call` runs it); `timeout` in seconds |
| `workflow` + `vars` | Another workflow, by name or path, with its variables (up to 8 deep) |
| `id` | Name of the step for references (default `s1`, `s2`, ... by position) |
| `foreach` | `{"name": [values]}`, a `${...}` list, a comma-separated text, or `"*"` for every texture set; the step runs once per value and its result is the list of results |
| `optional` | The step may fail without stopping the run |
| `note` | Free text, shown in the run report |

Placeholders, in any argument value, also inside JSON-text arguments:

| Placeholder | Value |
| -- | -- |
| `${name}` | A variable, or a `foreach` value |
| `${s1}`, `${s1.uid}`, `${s1.results.0.uid}` | A step's result, or a field of it (numbers index lists); for an included workflow, `${step.inner_step.field}` |
| `${layer:Body/Group/Rust}` | The uid of the layer at that path; `#2` picks the second of several with the same path. Placeholders nest: `${layer:${texture_set}/Rust}` |
| `${workflow_name}`, `${workflow_dir}` | The running workflow's name and its folder |
| `$${` | A literal `${` |

A value that is one placeholder keeps its type (a number stays a number); inside longer text
it is written out.

Variables: `"name": default` or `{"default", "description", "required", "type", "example",
"choices"}`. A variable without a default must be given.

## painter-cli

Installed with the package (`pip install -e .`). It talks to the same bridge plugin as the
MCP server, and both can be connected at once. It sees every tool (as the `full` profile).

```bash
painter-cli status                                   # is Painter reachable?
painter-cli tools wear                               # tools whose name contains "wear"
painter-cli help add_wear                            # description and arguments
painter-cli layer_tree                               # "painter_" may be left out
painter-cli insert_layer name=Rust texture_set=Body
painter-cli set_layer uid=812 opacity=0.5
painter-cli op layers.find --params '{"name": "Rust"}'
painter-cli run "rusty trim" texture_set=Wings --dry-run
painter-cli run my_workflow.json amount=0.6 --trial
painter-cli workflow record start "lid grime"
painter-cli workflow record stop texture_set=Body
painter-cli workflow save-recent "last three" --last 3
painter-cli workflow export "rusty trim" rusty.json
```

* `name=value` is read as JSON when it parses (`5`, `true`, `[1, 2]`, `{"a": 1}`), except
  for arguments (and workflow variables) that take text, so `label=2024` stays text.
  `name:=value` is always JSON. `name=@file.json` reads a file, `name=@-` standard input,
  `@@` is a literal `@`.
* Output is JSON (`--compact` for one line). Images a tool returns are written to files
  (`--out PATH`, default a temporary folder) and their paths printed on standard error.
* `--host`, `--port`, `--timeout` override the bridge address (default `127.0.0.1:60043`,
  or `SP_MCP_BRIDGE_HOST` / `SP_MCP_BRIDGE_PORT`).
* Exit status: 0 done; 1 the tool, op or workflow reported an error, or answered
  `"ok": false` (a failed validation or dry run); 2 bad command line; 3 Painter not
  reachable. Scripts can rely on it: `painter-cli run checks --dry-run && painter-cli run checks`.

## Settings

| Variable | Default | Meaning |
| -- | -- | -- |
| `PAINTER_MCP_WORKFLOWS` | `~/.substance-painter-mcp/workflows` | Workflow library, running recording and journal |
| `PAINTER_MCP_JOURNAL` | `1` | `0` turns off the journal of recent calls |

Files named by path (a workflow file, an included workflow, `name=@file`, `--out`,
`workflow export`) go through the same file checks as the tools' own file arguments. The
library folder itself is always allowed.

## Limits

* A replay is only as portable as its references: `${layer:...}` paths need the same layer
  names, and a uid that could not be turned into a path only works in the recorded project.
* Rollback and trial rely on Painter's undo history. Calls outside it (exports, bakes,
  saves, settings, `painter_exec`) are not undone; the answer lists them under `not_undone`.
* Trial runs skip those calls, so a later step that needs their result is skipped too.
