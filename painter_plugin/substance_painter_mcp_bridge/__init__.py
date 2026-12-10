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
    from . import marshal, ops, projectops, registry, server, stackops

    # stackops / projectops register ops: reload them after the registry is emptied and
    # before ops (which imports them at its end and rebuilds the parameter check)
    for module in (registry, marshal, stackops, projectops, ops, server):
        importlib.reload(module)

    # __init__ bound these from the *previous* server module object, so rebind
    # them to the freshly reloaded one.
    globals()["start_plugin"] = server.start_plugin
    globals()["close_plugin"] = server.close_plugin
