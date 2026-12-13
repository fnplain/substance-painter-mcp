# Security

## Reporting a problem

Please report security problems privately, not in a public issue. Use the
**Report a vulnerability** button on this repository's **Security** tab (GitHub private
vulnerability reporting). Say what an attacker can do, and give the steps to reproduce it.

This is a small hobby project, so fixes go into `main`; there are no older release lines
to patch.

## What this software can do on your machine

Knowing this helps you judge a report, and run the tool safely.

* **The Painter plugin runs a local server that controls Painter.** It listens on
  `127.0.0.1:60043` and has no password. Any program on your computer can connect to it.
  Such a program already runs as you, so the settings below are mainly about what an AI
  client may do, though the plugin's own floor applies to every client.
* **Keep it on loopback.** `SP_MCP_BRIDGE_HOST` can make the plugin listen on another
  address. Never set it to `0.0.0.0` or a network address: anyone who can reach the port
  could then drive Painter, and run code if the exec mode allows it.
* **Web pages are kept out.** A page in your browser can send an HTTP request to a
  loopback port. The plugin closes any connection whose first line is not a JSON request,
  so a request's body is never read as a command (see
  `painter_plugin/substance_painter_mcp_bridge/framing.py`).
* **Python inside Painter is restricted by default.** `painter_exec` (and `python.exec`
  through `painter_call` or `painter_batch`) runs in a sandbox: Painter's Python API and a
  few harmless standard modules, no other imports, no files, no processes, no Qt, no
  Painter JavaScript, no Python internals, and no Painter calls that take a file path.
  Code can set properties that Painter's objects define and the fields of Painter's
  parameter objects (dataclasses from `substance_painter`, such as projection
  parameters), and only to plain data, stored as a copy (a class counts as Painter's only
  when it is the class Painter's module holds, not because it claims that module's name).
  It cannot add attributes, replace methods, or change classes and modules. `getattr` follows the same name rules as `obj.name`. `type()`
  is not available, because it would hand out classes the sandbox withholds; `type_name()`
  returns the class name as a string instead.
  The sandbox is a strong guard, not a proof: code can still freeze Painter with a very
  long computation, and objects returned by Painter's API are real objects. If you need a
  hard guarantee, turn exec off.
* **File arguments are checked.** Every path a tool or op reads or writes goes through the
  same rules, inside Painter, for every op, every call in a batch and every background
  job (`painter_jobs`), which runs under the settings of the connection that started it
  and is refused when queued if its op would be. Some places are
  always refused: writing scripts or programs (`.py`, `.exe`, `.bat`, `.js`, `.sh` and
  similar), writing into Painter's Python folders, the plugin's own folder, autostart
  folders, dot-files and dot-folders in your home folder, or system folders, and reading
  or writing credential folders such as `~/.ssh` and `~/.aws`. On top of that you can
  limit reads and writes to folders you choose. A path is checked as Painter will use it:
  `~` is not expanded (Painter opens a folder literally named `~`), a relative path is
  resolved against Painter's working folder, links are followed, and on macOS and Windows
  names are compared without regard to case. Painter's own file functions (import, open,
  save, export, bake meshes) check the file again at the moment they use it, so a path an
  op builds on the way is covered too, and names that Painter turns into file names (shelf
  imports, smart materials) may not contain `/`, `\`, `:` or `..`.
* **Network paths are refused.** Opening `\\server\share\...` (or `//server/...`,
  `file://server/...`) sends your Windows sign-in to that computer, so such paths are
  refused unless one of your allowed folders is on that share. Administrative shares such as
  `\\localhost\C$` are always refused.
* **The MCP client drives everything.** Text the client reads, such as a web page, a file,
  a layer name or an asset's description, can try to steer it. Only connect clients you
  trust, and keep tool approval on in your client for `painter_exec` and for tools that
  save or export.

## Safety settings

In the MCP server's environment (the `env` block of your MCP client's config):

| Setting | Values |
| -- | -- |
| `PAINTER_MCP_EXEC` | `restricted` (default), `full` (any Python, as before) or `off` (no Python; `painter_exec` is not offered) |
| `PAINTER_MCP_READ_ROOTS` | Folders file arguments may be read from, separated by `;` on Windows and `:` elsewhere. Unset: any folder outside the always-refused places |
| `PAINTER_MCP_WRITE_ROOTS` | The same for writes |

Folder lists may use `<project>` (the open project's folder) and `~` (your home folder;
only in these settings, not in file arguments). The temp folder and
`~/.substance-painter-mcp` are always allowed, because the bridge keeps screenshots,
read-backs and downloads there. A bad value fails closed: exec turns off.

The server sends these settings to the plugin first on every connection, and the plugin
applies them. A connection can tighten its settings but never loosen them, so a model
cannot talk its way out of them through `painter_call`. To set a floor for every client,
including other MCP servers or scripts, set the same settings in Painter's own
environment as `SP_MCP_BRIDGE_EXEC`, `SP_MCP_BRIDGE_READ_ROOTS` and
`SP_MCP_BRIDGE_WRITE_ROOTS`, then restart Painter (on Windows, for example
`setx SP_MCP_BRIDGE_EXEC off`).

A plugin reload (`scripts/reload_plugin.py`) waits until no request is running, so a
request never finishes under a freshly loaded plugin's defaults; `bridge.reload` is not
available through `painter_call` or `painter_batch`.

A plugin installed before these settings existed cannot enforce them. The server then
checks each request itself (including each call in a batch and the op a job runs),
refuses `python.exec` unless the exec mode is `full`, and
refuses batches that fill a parameter from an earlier call (`"$0.name"`), since only
Painter knows that value; `painter_status` says which case applies. Reinstall the plugin
to get the full checks.

`painter_run_smoke_tests` includes a safety check that confirms the rules are in force
without writing anything.

* **Spending Adobe credits needs the person, not the model.** A store item that shows a
  price or credits is downloaded only after the person accepts that cost in the MCP
  client's confirmation prompt, and the bridge client refuses `store.download` without a
  one-time permit from that flow. Set `SP_MCP_BRIDGE_STORE_SPEND=never` (or
  `SP_MCP_BRIDGE_STORE_DOWNLOADS=off`) in Painter's environment for a floor that no client
  can loosen. The default `restricted` exec mode cannot reach the store page;
  `PAINTER_MCP_EXEC=full` can, so keep it off if you rely on this. A way for the model to
  spend credits without the person's answer is a security problem; please report it. Details: docs/REFERENCE.md, "Store downloads and
  credits".

## In scope

* The MCP server in `src/`.
* The Painter plugin in `painter_plugin/`.
* The scripts in `scripts/` and the GitHub Actions workflows in `.github/`.
* A way around the restricted sandbox (`sandbox.py`), the file rules (`policy.py`), or the
  rule that a connection cannot loosen its settings. Please include the code or the
  request that gets through.

Bugs in Adobe Substance 3D Painter itself go to Adobe.
