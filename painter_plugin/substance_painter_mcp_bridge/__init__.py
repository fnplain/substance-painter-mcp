"""Substance 3D Painter plugin exposing a local TCP bridge for the MCP server.

Painter discovers plugins by importing every module in its ``python/plugins``
directory and calling ``start_plugin`` on import and ``close_plugin`` on
shutdown or reload.

Note that modules in ``plugins/`` are *optional components*: Painter lists them
but does not start them until they are enabled once under Python > Plugins.
Modules in ``startup/`` load automatically instead.

The bridge deliberately runs as a Qt server on Painter's own event loop rather
than a background thread: the ``substance_painter`` API is only safe to call
from the main/UI thread, so handling requests in Qt slots means every handler
already runs where the API expects to be called. No cross-thread marshalling,
no temp-file result passing.
"""

import importlib

from .server import close_plugin, start_plugin

__all__ = ["start_plugin", "close_plugin", "reload_plugin"]


def reload_plugin() -> None:
    """Reload the plugin's own submodules.

    Painter calls this (if present) between ``importlib.reload`` of the package
    and ``start_plugin``. It is needed because reloading a *package* only
    re-executes ``__init__.py`` — the submodules stay cached, so edits to
    ``ops.py`` would otherwise not take effect without restarting Painter.

    Order matters: ``registry`` first, since reloading it resets the op table
    that ``ops`` then repopulates on import.
    """
    import sys

    from . import (
        exportcfg,
        framing,
        gltfpack,
        marshal,
        ops,
        policy,
        projectsettings,
        registry,
        server,
        sinks,
        spexp,
    )

    # ops imports stackops / projectops at its end; they import helpers from ops. Reload ops
    # first so a first upgrade (no stackops loaded yet) imports them fresh from the new ops,
    # then reload them if they were already loaded (registry.op replaces a re-registered op
    # from the same function, so this is safe either way). policy and sandbox go before ops,
    # so python.exec and the guard use the new rules; sinks (checks on Painter's own file
    # functions) right after policy; selftest registers ops, so it goes after.
    sandbox = sys.modules.get(f"{__name__}.sandbox")
    had = {name: sys.modules.get(f"{__name__}.{name}")
           for name in ("stackops", "projectops", "wearops", "storeops", "eventops", "uipanel",
                        "displayops", "exportops", "setops", "curves", "selftest")}
    first = [registry, marshal, framing, policy, sinks]
    first += [sandbox] if sandbox is not None else []
    for module in (*first, spexp, exportcfg, gltfpack, projectsettings, ops):
        importlib.reload(module)
    for module in had.values():
        if module is not None:
            importlib.reload(module)
    importlib.reload(server)

    # __init__ bound these from the *previous* server module object, so rebind
    # them to the freshly reloaded one.
    globals()["start_plugin"] = server.start_plugin
    globals()["close_plugin"] = server.close_plugin
