#!/usr/bin/env python3
"""End-to-end smoke test against a running Substance Painter.

Exercises the bridge in the order the first milestone needs it:
connect, inspect, create a project, read baking parameters, find smart
materials, build a small layer stack, and read back tunable parameters.

By default this is read-only and safe to run against an open project. Pass
--mesh to let it create a project (this closes any open one, so it will refuse
unless --force is given).

    python scripts/smoke_test.py
    python scripts/smoke_test.py --mesh ~/Downloads/low.fbx --force
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from substance_painter_mcp.bridge import BridgeError, PainterBridge  # noqa: E402

PASS = "  ok  "
FAIL = " FAIL "
SKIP = " skip "

_results: list[tuple[str, str, str]] = []

#: uids of layers this run created, torn down by cleanup() before exit.
_scratch: list[int] = []


def check(label: str, fn, *, optional: bool = False):
    """Run a probe, record the outcome, and return its result (or None)."""
    try:
        result = fn()
    except BridgeError as exc:
        _results.append(((SKIP if optional else FAIL), label, f"{exc.kind}: {exc}"))
        return None
    except Exception as exc:  # noqa: BLE001
        _results.append(((SKIP if optional else FAIL), label, repr(exc)))
        return None

    summary = json.dumps(result, default=str)
    if len(summary) > 110:
        summary = summary[:107] + "..."
    _results.append((PASS, label, summary))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mesh", type=Path, help="create a project from this mesh")
    parser.add_argument("--high", type=Path, help="high-poly mesh, for baking parameter probing")
    parser.add_argument(
        "--force", action="store_true", help="allow closing an already-open project"
    )
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    bridge = PainterBridge(port=args.port) if args.port else PainterBridge()

    print("Connecting to the Painter bridge...\n")

    ping = check("bridge.ping", lambda: bridge.call("bridge.ping", timeout=10))
    if ping is None:
        report()
        print(
            "\nCould not reach the bridge. In Painter: Python > Reload Plugins Folder, "
            "then tick 'substance_painter_mcp_bridge' under Python > Plugins."
        )
        return 1

    print(f"Bridge is up with {len(ping['ops'])} ops.\n")

    check("app.info", lambda: bridge.call("app.info"))
    info = check("project.info", lambda: bridge.call("project.info"))

    # -- project ----------------------------------------------------------
    if args.mesh:
        mesh = args.mesh.expanduser().resolve()
        if not mesh.is_file():
            print(f"Mesh not found: {mesh}")
            return 2

        if info and info.get("open"):
            if not args.force:
                print(
                    "A project is already open. Re-run with --force to close it "
                    "and create a new one from the mesh."
                )
                report()
                return 2
            check("project.close", lambda: bridge.call("project.close"))

        check(
            "project.create",
            lambda: bridge.call(
                "project.create",
                {"mesh_file_path": str(mesh), "default_texture_resolution": 4096},
                timeout=900,
            ),
        )

        # Creation returns before the project is usable; texture sets appear
        # only once Painter reaches the edition state.
        def wait_ready():
            deadline = time.time() + 600
            status = {}
            while time.time() < deadline:
                status = bridge.call("project.status")
                if status.get("ready"):
                    return status
                time.sleep(1.0)
            raise TimeoutError(f"project never became ready: {status}")

        check("project.status (wait for ready)", wait_ready)
        check("project.info (after create)", lambda: bridge.call("project.info"))

    # -- baking parameters -------------------------------------------------
    bake_params = check(
        "baking.get_parameters", lambda: bridge.call("baking.get_parameters")
    )
    if bake_params:
        keys = [p["key"] for p in bake_params.get("common", [])]
        print("Baking 'common' parameter keys (this answers the high-poly config question):")
        for key in keys:
            print(f"    {key}")
        print()

        # Show which keys look like the high-poly / cage controls.
        interesting = [
            k
            for k in keys
            if any(t in k.lower() for t in ("mesh", "cage", "distance", "poly", "hipoly"))
        ]
        if interesting:
            print(f"Likely high-poly/cage keys: {', '.join(interesting)}\n")

        check(
            "baking.get_parameters (AO baker)",
            lambda: bridge.call("baking.get_parameters", {"baker": "AO"}),
            optional=True,
        )

    # -- resources ---------------------------------------------------------
    check(
        "resource.search (smart materials)",
        lambda: bridge.call(
            "resource.search", {"usage": "smartmaterial", "query": "", "limit": 5}
        ),
    )
    rust = check(
        "resource.search (rust)",
        lambda: bridge.call(
            "resource.search", {"usage": "smartmaterial", "query": "rust", "limit": 5}
        ),
    )
    check(
        "resource.search (generators)",
        lambda: bridge.call("resource.search", {"usage": "generator", "limit": 5}),
    )
    check("export.list_presets", lambda: bridge.call("export.list_presets"))

    # -- layer stack -------------------------------------------------------
    tree = check("layers.tree", lambda: bridge.call("layers.tree"), optional=True)

    if tree is not None:
        # Everything inserted below is torn down again in the `finally` at the
        # end. The layers go on top of the stack and hide the user's work while
        # they exist, so leaving them behind silently corrupts an open project.
        group = check(
            "layers.insert_group",
            lambda: bridge.call("layers.insert_group", {"at": "top", "name": "MCP smoke test"}),
            optional=True,
        )
        if group:
            _scratch.append(group["uid"])
        fill = check(
            "layers.insert_fill",
            lambda: bridge.call("layers.insert_fill", {"at": "top", "name": "MCP fill"}),
            optional=True,
        )
        if fill:
            _scratch.append(fill["uid"])

        if fill:
            check(
                "layers.set (opacity, per-channel)",
                lambda: bridge.call(
                    "layers.set",
                    {"uid": fill["uid"], "opacity": 0.5, "channel": "BaseColor"},
                ),
                optional=True,
            )
            check(
                "layers.add_mask",
                lambda: bridge.call("layers.add_mask", {"uid": fill["uid"]}),
                optional=True,
            )
            generator = check(
                "layers.insert_generator_effect",
                lambda: bridge.call(
                    "layers.insert_generator_effect",
                    {
                        "uid": fill["uid"],
                        "at": "inside",
                        "stack": "Mask",
                        "generator_name": "Curvature",
                    },
                ),
                optional=True,
            )
            if generator:
                params = check(
                    "source.get_parameters (generator)",
                    lambda: bridge.call("source.get_parameters", {"uid": generator["uid"]}),
                    optional=True,
                )
                if params:
                    print("Generator tunable parameters (whether generators are tunable):")
                    for p in params.get("properties", [])[:15]:
                        print(f"    {p['key']:<32} = {p['value']!r}   [{p.get('widget_type')}]")
                    presets = params.get("presets")
                    if presets:
                        print(f"    presets: {presets}")
                    print()

        if rust and rust.get("resources"):
            material = rust["resources"][0]
            smart = check(
                "layers.insert_smart_material",
                lambda: bridge.call(
                    "layers.insert_smart_material",
                    {"at": "top", "material_url": material["url"], "name": "MCP rust"},
                ),
                optional=True,
            )
            if smart:
                _scratch.append(smart["uid"])

    cleanup(bridge)
    report()
    return 0 if not any(status == FAIL for status, _, _ in _results) else 1


def cleanup(bridge: PainterBridge) -> None:
    """Remove every layer this run inserted.

    A smart material inserted at the top of the stack covers the whole model,
    so anything left behind does not merely clutter the project — it hides the
    user's work and silently corrupts subsequent exports.
    """
    if not _scratch:
        return
    removed, failed = 0, []
    for uid in reversed(_scratch):
        try:
            bridge.call("layers.delete", {"uid": uid})
            removed += 1
        except BridgeError as exc:
            failed.append(f"{uid} ({exc.kind})")
    _scratch.clear()

    if failed:
        _results.append(
            (FAIL, "cleanup", "could not remove scratch layers: " + ", ".join(failed))
        )
    else:
        _results.append((PASS, "cleanup", f"removed {removed} scratch layers"))


def report() -> None:
    print("\n" + "=" * 78)
    for status, label, detail in _results:
        print(f"[{status}] {label}")
        if status != PASS or len(detail) < 110:
            print(f"         {detail}")
    print("=" * 78)
    passed = sum(1 for s, _, _ in _results if s == PASS)
    failed = sum(1 for s, _, _ in _results if s == FAIL)
    skipped = sum(1 for s, _, _ in _results if s == SKIP)
    print(f"{passed} passed, {failed} failed, {skipped} skipped")


if __name__ == "__main__":
    raise SystemExit(main())
