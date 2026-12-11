# Security

## Reporting a problem

Please report security problems privately, not in a public issue. Use the
**Report a vulnerability** button on this repository's **Security** tab (GitHub private
vulnerability reporting). Say what an attacker can do, and give the steps to reproduce it.

This is a small hobby project, so fixes go into `main`; there are no older release lines
to patch.

## What this software can do on your machine

Knowing this helps you judge a report, and run the tool safely.

* **The Painter plugin runs a local server with full control of Painter.** It listens on
  `127.0.0.1:60043` and has no password. Any program on your computer can connect to it,
  and the `python.exec` operation runs any Python code inside Painter, with your user's
  rights. Treat it like a terminal window that is left open while Painter runs.
* **Keep it on loopback.** `SP_MCP_BRIDGE_HOST` can make the plugin listen on another
  address. Never set it to `0.0.0.0` or a network address: anyone who can reach the port
  could then run code on your machine.
* **Web pages are kept out.** A page in your browser can send an HTTP request to a
  loopback port. The plugin closes any connection whose first line is not a JSON request,
  so a request's body is never read as a command (see
  `painter_plugin/substance_painter_mcp_bridge/framing.py`). A way around that is a
  security problem; please report it.
* **The MCP client drives everything.** Any AI client you connect can use every tool,
  including `painter_exec`. Text the client reads, such as a web page, a file or an
  asset's description, can try to steer it. Only connect clients you trust, and keep
  tool approval turned on in your client for `painter_exec`.

## In scope

* The MCP server in `src/`.
* The Painter plugin in `painter_plugin/`.
* The scripts in `scripts/` and the GitHub Actions workflows in `.github/`.

Bugs in Adobe Substance 3D Painter itself go to Adobe.
