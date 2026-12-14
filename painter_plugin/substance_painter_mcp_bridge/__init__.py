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


#: Reload order (see reload_plugin). FIRST: the op table, framing, and the safety rules, so
#: everything reloaded after them uses the new ones. HELPERS: modules that import no ops
#: module, each after the helpers it imports. OP_MODULES: modules that register ops; they
#: import helpers from ops, so they come after it. tests/test_plugin_reload.py checks that
#: every module of the package is listed once and that HELPERS respects their imports.
FIRST = ("registry", "marshal", "framing", "policy", "sinks", "sandbox")
HELPERS = ("paramcheck", "painterlog", "scope", "stackwatch", "review", "pixels", "meshindex", "curves", "spexp",
           "imagehead", "exportcfg", "gltfpack", "projectsettings", "capture", "geometry", "visibility",
           "uvmask", "junctions", "native", "views", "panels", "nativestack", "surfacelayers")
OP_MODULES = ("stackops", "projectops", "wearops", "storeops", "eventops", "uipanel",
              "displayops", "exportops", "setops", "smartmat", "selftest")


def reload_plugin() -> None:
    """Reload the plugin's own submodules.

    Painter calls this (if present) between ``importlib.reload`` of the package
    and ``start_plugin``. It is needed because reloading a *package* only
    re-executes ``__init__.py`` — the submodules stay cached, so edits to
    ``ops.py`` (or any helper, such as the parameter check) would otherwise not
    take effect without restarting Painter.

    Order matters: ``registry`` first, since reloading it resets the op table
    that ``ops`` then repopulates on import. Then the safety rules, the helpers
    (each after the helpers it imports, so a ``from .x import y`` binds the new
    ``y``), ``ops``, the op modules, and ``server`` last.
    """
    import sys

    def loaded(names):
        return [m for m in (sys.modules.get(f"{__name__}.{n}") for n in names) if m is not None]

    # ops imports the op modules at its end; they import helpers from ops. Reload ops first
    # so a first upgrade (an op module not loaded yet) imports it fresh from the new ops, then
    # reload the op modules that were already loaded (registry.op replaces a re-registered op
    # from the same function, so this is safe either way).
    had = loaded(OP_MODULES)
    for module in (*loaded(FIRST), *loaded(HELPERS)):
        importlib.reload(module)
    from . import ops, server

    importlib.reload(ops)
    for module in had:
        importlib.reload(module)
    importlib.reload(server)

    # __init__ bound these from the *previous* server module object, so rebind
    # them to the freshly reloaded one.
    globals()["start_plugin"] = server.start_plugin
    globals()["close_plugin"] = server.close_plugin
