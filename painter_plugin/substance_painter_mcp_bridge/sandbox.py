"""Restricted mode for ``python.exec``: run model-written Python with Painter's API only.

Threat model
------------
The code comes from a language model, which may have been steered by a prompt injection (a
layer name, a resource description, a web page it read). Treat it as written by someone
actively trying to escape. In restricted mode it may use Painter's Python API
(``substance_painter.*`` minus :data:`DENY`) and a few harmless standard-library modules
(:data:`ALLOWED_STDLIB`). It must not reach files, processes, the network, Qt
(``substance_painter.ui``), Painter's JavaScript bridge (``substance_painter.js``, which can
start programs) or Python's internals (frames, code objects, ``__subclasses__``, real module
objects), because from any of those everything else follows.

Defence in depth
----------------
1. **Validator** (:func:`check`). The AST is checked before anything runs. Only a whitelist of
   syntax is accepted (no classes, generator functions, async, ``match``, ``except*``, type
   statements). No attribute starting with ``_`` (``x.__class__``), none of the frame, code
   and format attributes in :data:`BLOCKED_ATTRIBUTES` (``str.format`` walks attributes named
   inside the format string). No name, argument, keyword or alias starting with ``__``. Imports
   only of :data:`ALLOWED_STDLIB` and ``substance_painter`` / its exposed submodules.
   Attribute assignment only as a plain ``obj.attr = value`` / ``obj.attr += value``.
2. **Namespace.** Modules are never handed out: every module is a read-only :func:`facade`
   exposing only public, non-module attributes (and, for Painter's modules, nothing that comes
   from the standard library, Qt or numpy, such as a module-level ``from subprocess import
   run``, and no class or object whose class derives from a refused module, such as a
   dispatcher subclassing ``QObject``). The import statement goes through a guarded
   ``__import__`` that returns facades and refuses everything else again at run time.
   Standard-library facades expose ``__all__`` only, minus helpers that take attribute names
   as strings (``functools.update_wrapper``) or evaluate strings as code
   (``functools.singledispatch`` evaluates string annotations).
3. **Builtins.** :data:`SAFE_BUILTINS` is a whitelist: no ``type``, ``object``, ``setattr``,
   ``eval``, ``open``, ``globals``... ``print`` writes to a captured buffer, never to stdout;
   ``getattr`` and ``type_name`` are the checked replacements described in 6.
4. **Checked values.** Facades only cover modules; what Painter's API returns is the real
   object. So every value that enters the code from outside passes a hidden checker first:
   the result of every call, every attribute and subscript read, every item a ``for`` loop,
   comprehension or ``f(*args)`` / ``f(**kwargs)`` takes from an iterable or mapping, every
   item of an unpacking assignment (``a, (b, *c) = x``, also as a loop or ``with`` target),
   every ``with ... as`` value, every named argument a function or lambda receives (Painter
   and builtins such as ``sorted(key=...)`` call them with values the code never read itself;
   ``*args`` / ``**kwargs`` items are checked when read) and what decorators make of a
   function. The checker refuses (:class:`SandboxError`, naming the line):
   modules; frames, code objects, tracebacks and cells; anything whose class has a class in
   its ``__mro__`` from a module in :data:`REFUSED_MODULES` (Qt and its bindings, ``os``,
   ``sys``, ``io``, ``subprocess``, sockets, threads, ``pickle``, ``ctypes``, ``importlib``,
   ``inspect``, ``gc``, numpy...); classes whose MRO or metaclass is from there, and ``type``,
   ``object``, ``super`` and the other class objects that build functions, classes or modules;
   functions, builtins and methods from there (``os.system`` is ``posix.system``), bound to an
   object or module from there, or builtins outside :data:`SAFE_BUILTINS` (``eval``, ``open``,
   ``getattr``...); and ``functools.partial`` / ``lru_cache`` wrappers, static and class
   methods and generators around any of those. Everything else is returned unchanged: builtin
   types, Painter's own types (``substance_painter``, ``_substance_painter``, pybind11), the
   allowed standard-library modules' types, the code's own functions. Containers are not
   walked; their items are checked when the code reads them.
5. **Rewrites and time limit.** Before compiling, the AST gets calls to hidden guards (names
   starting with ``__``, which user code cannot spell): the checker calls above, and a guard
   at the top of every loop body, function body, lambda, comprehension, ``except`` handler and
   ``finally`` block. The guards enforce the deadline, so catching the time-out (``except
   Exception``) cannot keep code running, and they refuse to run code from a run that has
   finished (callbacks registered with Painter fail instead of running unbounded later).
   ``except`` handlers also drop ``AttributeError.obj``, which could carry an object from
   inside a library. Attribute stores become calls that allow only properties the object's
   class defines: no new attributes, no replacing methods, never on classes, modules,
   functions or facades (so shared classes such as ``json.JSONDecoder``, which the bridge
   itself uses, cannot be monkeypatched). The one other store allowed is a declared field of
   a Painter value object (see :func:`_value_field`): an instance of a dataclass defined in
   the ``substance_painter`` package, such as ``layerstack.UVTransformationParams``, set to
   plain data (see :func:`_field_value_refusal`); lists and tuples are stored as fresh
   copies, so the code keeps no reference to them. A class counts as Painter's only when it
   is the object its module holds under its qualified name, not because its
   ``__module__`` says so (:func:`_at_home`). On top, :func:`run` traces the sandbox's
   own frames with :func:`sys.settrace` and raises :class:`SandboxTimeout` on the first line
   event past the deadline.
6. **Replacements.** ``getattr`` is a checked version (:func:`_safe_getattr`): the same
   names ``obj.name`` allows, the result checked. ``type`` stays out (it would hand out
   classes the facades withhold, such as ``resource.Shelf``); ``type_name(obj)`` gives the
   class's name as a string instead. ``dataclasses`` exposes only ``replace`` (for Painter
   value objects, with the same rules as a field store) and ``is_dataclass``.

Limits (honest)
---------------
* This is a strong guard, not a proof. CPython was not designed to contain hostile code, and a
  new escape may exist in a corner of the interpreter or of Painter's API.
* Denial of service from C-level work is **not** prevented: ``sum(range(10**12))``,
  ``10**10**8``, ``"x" * 10**11``, ``math.factorial(10**8)`` or a catastrophic regular
  expression run without line events, so the time limit fires only after they return, and
  memory is not limited at all. Painter can freeze or run out of memory.
* Objects returned by Painter's API are real objects: their public methods and attributes
  are reachable (each value read from them is checked as above). :data:`DENY` covers
  module-level functions that open or write files chosen by the caller. Painter's own methods
  that take a path (resource import, project open / save, export, ``BakingParameters.set``
  ...) are checked where they are used, by the bridge's point-of-use path policy, not here:
  this module's job is to keep modules, Qt and other foreign objects away from the code.
* What the checker does not see: results of operators (``a + b``, ``a < b``, ``a += b``,
  which call the operands' own methods; builtin types return builtin values), exceptions
  bound by ``except ... as e`` (their attributes and methods are checked when read), values
  library code passes to other library code (``sorted(items, key=len)`` hands the items to
  ``len``), and lazy iterators a library built around a foreign function (a ``map`` object
  Painter made over ``os.system`` would call it when iterated).
  Every check is by module name: an object of a class Painter defines with ``__module__``
  set to its own package passes, whatever it does. (Field stores go further: the class must
  be the one its module holds, see :func:`_at_home`.)
* Checking costs time: one extra Python call per call, attribute read, subscript and item
  taken from an iterable (each also a call event for the tracer). A tight loop of method
  calls runs about twice as long as without the checks; loops over ``range()`` and plain
  arithmetic are not affected.
* Shared mutable state reachable through the API can be changed with method calls and item
  assignment (``some_list.append``), and builtins or ``functools.partial`` objects (not
  guarded, since they are not sandbox code) can be registered as Painter callbacks; they can
  only call what restricted code could call anyway. The plain-data rule for fields of Painter
  value objects covers stores and ``dataclasses.replace``, not their constructors, which take
  any value the code holds (as every Painter call does), and not the methods and item
  stores of a list read back from a field (``pr.scale.append(x)``, ``pr.scale[0] = x``:
  the list is the field's own, as any mutable value Painter returns).
* The deadline is wall-clock time, including time spent inside Painter's API.
"""

from __future__ import annotations

import ast
import builtins
import dataclasses
import difflib
import functools
import importlib
import itertools
import math
import operator
import sys
import time
import types
import typing
import unicodedata
import warnings
from collections.abc import Iterable, Mapping
from typing import Any

__all__ = [
    "ALLOWED_STDLIB",
    "BLOCKED_ATTRIBUTES",
    "DENY",
    "FILENAME",
    "PAINTER_SUBMODULES",
    "REFUSED_MODULES",
    "RefusedName",
    "SAFE_BUILTINS",
    "SandboxError",
    "SandboxTimeout",
    "check",
    "facade",
    "painter_api",
    "run",
]

#: Filename of compiled restricted code; the tracer only follows frames with this filename.
FILENAME = "<mcp-restricted>"
# ``__name__`` of restricted code's globals, so the ``__module__`` of the functions it defines.
_RUN_MODULE = "mcp_restricted"

#: Submodules of ``substance_painter`` restricted code may use (when Painter has them).
#: Never ``js`` (JavaScript bridge, can start programs) or ``ui`` (Qt).
PAINTER_SUBMODULES: tuple[str, ...] = (
    "application", "async_utils", "baking", "colormanagement", "display", "event", "export",
    "layerstack", "logging", "project", "properties", "resource", "source", "textureset",
)

def _uses_file(effect: str, tool: str) -> str:
    return f"{effect} a file chosen by the caller; use {tool}, which checks the path"


_IMPORT_FILE = _uses_file("reads", "painter_import_resource (or painter_assets action "
                                   "import_to_shelf for a shelf)")
_SHELF = ("reads and writes shelf folders on disk; use painter_assets (actions shelves, "
          "import_to_shelf, save_smart_material, save_smart_mask), which checks the path")

#: Module short name -> {attribute: reason} that restricted code may not use.
DENY: dict[str, dict[str, str]] = {
    "project": {
        "create": _uses_file("reads", "painter_create_project"),
        "open": _uses_file("opens", "painter_open_project"),
        "close": "closes the project and can lose unsaved work",
        "save_as": _uses_file("writes", "painter_save_project (file_path)"),
        "save_as_copy": _uses_file("writes", "painter_project_file (action save_copy)"),
        "save_as_template": _uses_file("writes", "painter_project_file (action save_template)"),
        "reload_mesh": _uses_file("reads", "painter_project_file (action reload_mesh)"),
    },
    "application": {"close": "quits Painter and can lose unsaved work"},
    "export": {
        "export_project_textures": ("writes files chosen by the caller; use "
                                    "painter_export_textures, which checks the path"),
        "export_mesh": _uses_file("writes", "painter_project_file (action export_mesh)"),
    },
    "resource": {
        "import_project_resource": _IMPORT_FILE,
        "import_session_resource": _IMPORT_FILE,
        "Shelves": _SHELF,
        "Shelf": _SHELF,
    },
    "layerstack": {
        "export_as_smart_material": _uses_file("writes", "painter_assets (action "
                                                         "save_smart_material)"),
        "export_as_smart_mask": _uses_file("writes", "painter_assets (action save_smart_mask)"),
    },
}

_ROOT_DENY: dict[str, str] = {
    "js": "Painter's JavaScript bridge can start programs and write files",
    "ui": "Qt user-interface objects can reach files, processes and the network",
}

#: Standard-library modules restricted code may import (as read-only facades).
ALLOWED_STDLIB = frozenset({
    "math", "cmath", "json", "re", "colorsys", "itertools", "functools", "collections",
    "statistics", "random", "datetime", "fractions", "decimal", "dataclasses",
})

#: Top-level modules whose objects restricted code never gets, whatever hands them out: a
#: value is refused when its class, any class in its class's ``__mro__``, its metaclass, or
#: (for functions and methods) the module or object it belongs to comes from one of these.
#: The standard-library modules restricted code may import, ``enum``, ``abc``, ``typing``,
#: ``dataclasses``, ``numbers``, ``time``, ``copy`` and the like are not here: Painter's
#: classes derive from them and its values hold them.
REFUSED_MODULES = frozenset({
    # Qt and its bindings: QPixmap.save / load, QFile, QProcess, QNetworkAccessManager...
    "PySide6", "PySide2", "PySide", "shiboken6", "shiboken2", "Shiboken", "PyQt6", "PyQt5",
    "PyQt4", "sip",
    # the operating system, processes, signals, users
    "os", "posix", "nt", "posixpath", "ntpath", "genericpath", "sys", "subprocess",
    "_posixsubprocess", "signal", "_signal", "resource", "pty", "tty", "termios", "fcntl",
    "msvcrt", "winreg", "_winapi", "_overlapped", "winsound", "pwd", "grp", "mmap",
    "faulthandler", "atexit", "platform", "sysconfig", "site", "_sitebuiltins", "getpass",
    "syslog", "locale", "_locale",
    # threads and event loops
    "threading", "_thread", "multiprocessing", "_multiprocessing", "concurrent", "asyncio",
    "_asyncio", "queue", "_queue", "sched", "select", "selectors",
    # the network
    "socket", "_socket", "ssl", "_ssl", "urllib", "http", "ftplib", "smtplib", "poplib",
    "imaplib", "nntplib", "telnetlib", "socketserver", "xmlrpc", "wsgiref", "webbrowser",
    "mailbox",
    # files, archives, databases, serialisation
    "io", "_io", "pathlib", "shutil", "tempfile", "glob", "fileinput", "filecmp", "linecache",
    "tokenize", "codecs", "zipfile", "tarfile", "gzip", "bz2", "_bz2", "lzma", "_lzma",
    "zipimport", "sqlite3", "_sqlite3", "dbm", "_dbm", "_gdbm", "shelve", "configparser",
    "netrc", "mimetypes", "gettext", "wave", "aifc", "sunau", "chunk", "csv", "_csv", "logging",
    "xml", "_elementtree", "plistlib", "pickle", "_pickle", "pickletools", "marshal", "copyreg",
    # loading and running code, the interpreter's internals
    "importlib", "_frozen_importlib", "_frozen_importlib_external", "_imp", "imp", "pkgutil",
    "runpy", "code", "codeop", "compileall", "py_compile", "pydoc", "doctest", "unittest",
    "pdb", "bdb", "trace", "timeit", "profile", "cProfile", "_lsprof", "pstats", "dis",
    "inspect", "gc", "ctypes", "_ctypes", "cffi", "_cffi_backend", "traceback", "tracemalloc",
    "warnings", "_warnings", "string", "_string", "operator", "_operator", "weakref",
    "_weakref", "ensurepip", "venv", "idlelib", "tkinter", "_tkinter", "turtle", "curses",
    "_curses", "readline", "rlcompleter",
    # packages Painter bundles whose objects write files (ndarray.tofile, Image.save...)
    "numpy", "PIL", "scipy",
})

_STDLIB_DENY: dict[str, dict[str, str]] = {
    "functools": {
        "update_wrapper": "copies attributes named by the caller, private ones included",
        "wraps": "copies attributes named by the caller, private ones included",
        "singledispatch": "evaluates string type annotations as code, outside the validator",
        "singledispatchmethod": ("evaluates string type annotations as code, outside the "
                                 "validator"),
        "total_ordering": "adds methods to the class it is given; classes are read-only here",
    },
}

_FORMAT = ("str.format / format_map read attributes named inside the format string; "
           "use an f-string or %")
_INTERNALS = "reaches the interpreter's frames or code objects"

#: Attribute names refused by the validator (on top of every name starting with "_").
BLOCKED_ATTRIBUTES: dict[str, str] = {
    **{name: _INTERNALS for name in (
        "gi_frame", "gi_code", "gi_yieldfrom", "gi_running", "gi_suspended",
        "cr_frame", "cr_code", "cr_await", "cr_origin", "cr_running", "cr_suspended",
        "ag_frame", "ag_code", "ag_await", "ag_running",
        "f_back", "f_builtins", "f_code", "f_globals", "f_locals", "f_trace", "f_trace_lines",
        "f_trace_opcodes", "f_generator", "tb_frame", "tb_next", "co_code",
    )},
    "format": _FORMAT,
    "format_map": _FORMAT,
    "vformat": _FORMAT,
    "mro": "reaches class internals",
}

_SAFE_BUILTIN_NAMES = (
    "abs all any ascii bin bool bytes callable chr complex dict dir divmod enumerate filter "
    "float format frozenset hasattr hash hex id int isinstance issubclass iter len list map "
    "max min next oct ord pow range repr reversed round set slice sorted str sum tuple zip "
    "ArithmeticError AssertionError AttributeError Exception IndexError KeyError LookupError "
    "NameError NotImplementedError OverflowError RuntimeError StopIteration TypeError "
    "ValueError ZeroDivisionError"
).split()

#: Builtins restricted code gets. ``print`` (captured) and ``__import__`` (guarded) are added
#: per run by :func:`run`; the real ``print`` is deliberately not here.
SAFE_BUILTINS: Mapping[str, Any] = types.MappingProxyType({
    **{name: getattr(builtins, name) for name in _SAFE_BUILTIN_NAMES},
    "True": True, "False": False, "None": None,
})

# Builtins that are missing on purpose: refused by the validator for a clearer message when
# the code uses them without defining a name of its own.
_UNAVAILABLE_NAMES: dict[str, str] = {
    **dict.fromkeys(("eval", "exec", "compile", "breakpoint", "input", "help", "exit", "quit",
                     "copyright", "credits", "license", "memoryview", "classmethod",
                     "staticmethod", "property", "super", "object"),
                    "is not available in restricted mode"),
    "open": "is not available in restricted mode: no file access",
    "globals": "is not available in restricted mode",
    "locals": "is not available in restricted mode",
    "vars": "is not available in restricted mode",
    "setattr": "is not available in restricted mode: write obj.name = value",
    "delattr": "is not available in restricted mode",
    "type": ("is not available in restricted mode (it hands out classes): use isinstance(), "
             "or type_name(obj) for the class's name as a string"),
}

# Syntax the validator accepts; anything else (including syntax newer than this module) is
# refused.
_ALLOWED_SYNTAX = frozenset(
    node for node in (getattr(ast, name, None) for name in (
        "Module Expr Assign AugAssign AnnAssign Delete Pass Break Continue Return If For While "
        "With Raise Try Assert Import ImportFrom Global Nonlocal FunctionDef Lambda "
        "BoolOp NamedExpr BinOp UnaryOp IfExp Dict Set List Tuple ListComp SetComp DictComp "
        "GeneratorExp Compare Call FormattedValue JoinedStr Constant Attribute Subscript "
        "Starred Name Slice Load Store Del And Or Add Sub Mult MatMult Div Mod Pow LShift "
        "RShift BitOr BitXor BitAnd FloorDiv Invert Not UAdd USub Eq NotEq Lt LtE Gt GtE Is "
        "IsNot In NotIn comprehension ExceptHandler arguments arg keyword alias withitem"
    ).split()) if node is not None
)

_REFUSED_SYNTAX: dict[str, str] = {
    "ClassDef": "class definitions are not allowed in restricted mode",
    "AsyncFunctionDef": "async functions are not allowed in restricted mode",
    "Await": "await is not allowed in restricted mode",
    "AsyncFor": "async for is not allowed in restricted mode",
    "AsyncWith": "async with is not allowed in restricted mode",
    "Yield": ("generator functions (yield) are not allowed in restricted mode; build a list "
              "or use a generator expression"),
    "YieldFrom": ("generator functions (yield from) are not allowed in restricted mode; build "
                  "a list or use a generator expression"),
    "Match": ("match statements are not allowed in restricted mode (class patterns read "
              "attributes); use if/elif"),
    "TryStar": "except* is not allowed in restricted mode",
    "TypeAlias": "type statements are not allowed in restricted mode",
    "TemplateStr": "template strings (t-strings) are not allowed in restricted mode",
}

_MAX_PROBLEMS = 25

# Hidden helpers the rewriter calls. They start with "__", which user code cannot spell.
_GUARD = "__mcp_guard__"
_HANDLER = "__mcp_handler__"
_SETATTR = "__mcp_setattr__"
_AUGATTR = "__mcp_augattr__"
_CHECK = "__mcp_check__"
_ITER = "__mcp_iter__"
_UNPACK = "__mcp_unpack__"
_KWARGS = "__mcp_kwargs__"
# Hidden variables the rewriter binds (also unspellable): a "with" value before it is checked,
# and the value of a chained assignment with an unpacking target.
_WITH_VALUE = "__mcp_with_value__"
_ASSIGN_VALUE = "__mcp_assign_value__"

_INPLACE = {
    "Add": operator.iadd, "Sub": operator.isub, "Mult": operator.imul,
    "MatMult": operator.imatmul, "Div": operator.itruediv, "Mod": operator.imod,
    "Pow": operator.ipow, "LShift": operator.ilshift, "RShift": operator.irshift,
    "BitOr": operator.ior, "BitXor": operator.ixor, "BitAnd": operator.iand,
    "FloorDiv": operator.ifloordiv,
}

_monotonic = time.monotonic


class SandboxError(Exception):
    """Code refused before or while running in restricted mode.

    ``problems`` lists why, each naming its line ("line 3: import of 'os' is not allowed").
    ``output`` holds what the code printed before it was stopped (empty when refused up front).
    """

    def __init__(self, problems: Iterable[str] | str) -> None:
        if isinstance(problems, str):
            problems = [problems]
        self.problems: list[str] = [str(p) for p in problems]
        self.output: str = ""
        super().__init__("; ".join(self.problems) or "refused in restricted mode")


class SandboxTimeout(SandboxError):
    """The time limit passed while the code was running."""


class RefusedName(AttributeError):
    """A name restricted mode withholds on purpose (listed in :data:`DENY`, or private), or
    an attribute store it refuses, as opposed to a name that does not exist. Still an
    AttributeError, so ``hasattr`` and ``getattr(x, name, default)`` keep working; uncaught,
    python.exec reports it as "sandbox_refused"."""


# ---------------------------------------------------------------------------
# facades
# ---------------------------------------------------------------------------


class _Facade:
    """Read-only stand-in for a module. It keeps only the exposed attributes, never the module
    itself, and answers every other attribute (``__class__``, ``__name__``, ``__dict__``...)
    with AttributeError. ``__name__`` matters: ``from m import x`` falls back to
    ``sys.modules[m.__name__ + ".x"]`` when ``m.x`` is missing."""

    __slots__ = ("_sp_name", "_sp_exposed", "_sp_refused")

    def __getattribute__(self, attr: str) -> Any:
        exposed = object.__getattribute__(self, "_sp_exposed")
        try:
            return exposed[attr]
        except KeyError:
            pass
        name = object.__getattribute__(self, "_sp_name")
        raise _refusal(name, attr, exposed, object.__getattribute__(self, "_sp_refused"))

    def __setattr__(self, attr: str, value: Any) -> None:
        name = object.__getattribute__(self, "_sp_name")
        raise AttributeError(f"{name} is read-only in restricted mode", name=attr)

    def __delattr__(self, attr: str) -> None:
        name = object.__getattribute__(self, "_sp_name")
        raise AttributeError(f"{name} is read-only in restricted mode", name=attr)

    def __dir__(self) -> list[str]:
        return sorted(object.__getattribute__(self, "_sp_exposed"))

    def __repr__(self) -> str:
        return f"<restricted module {object.__getattribute__(self, '_sp_name')}>"


def _refusal(name: str, attr: str, exposed: Mapping[str, Any],
             refused: Mapping[str, str]) -> AttributeError:
    if attr in refused:
        return RefusedName(f"{name}.{attr} is not available in restricted mode: {refused[attr]}",
                           name=attr)
    if attr.startswith("_"):
        return RefusedName(f"{name}.{attr} is not available in restricted mode: private name",
                           name=attr)
    names = sorted(exposed)
    close = difflib.get_close_matches(attr, names, n=3)
    hint = f"; did you mean {', '.join(close)}?" if close else ""
    shown = ", ".join(names[:15]) + (", ..." if len(names) > 15 else "")
    message = (f"{name} has no attribute {attr!r} in restricted mode{hint} "
               f"(available: {shown or 'nothing'})")
    return AttributeError(message, name=attr)


_PLAIN_TYPES = frozenset({type(None), bool, int, float, complex, str, bytes, range})
_CONTAINER_TYPES = frozenset({tuple, list, set, frozenset, dict})
_ROUTINE_TYPES = (
    types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.MethodWrapperType,
    types.WrapperDescriptorType, types.MethodDescriptorType, types.ClassMethodDescriptorType,
)
# Where a Painter module's own imports come from. Anything defined there is hidden from
# Painter facades: it is either reachable through an allowed import or must not be reachable.
_FOREIGN_PACKAGES = frozenset(sys.stdlib_module_names) | REFUSED_MODULES


def _origins(value: Any) -> list[Any]:
    """Modules a value comes from: a class's own, a function's (or its owner's), else its
    type's."""
    if isinstance(value, type):
        return [value.__module__]
    if isinstance(value, _ROUTINE_TYPES):
        module = getattr(value, "__module__", None)
        if isinstance(module, str) and module:
            return [module]
        owner = getattr(value, "__self__", None)
        if isinstance(owner, types.ModuleType):
            return [owner.__name__]
        if isinstance(owner, type):
            return [owner.__module__]
        if owner is not None:
            return [type(owner).__module__]
        objclass = getattr(value, "__objclass__", None)
        return [objclass.__module__] if isinstance(objclass, type) else []
    return [type(value).__module__]


def _hidden_reason(value: Any, hide_foreign: bool, depth: int = 0) -> str | None:
    """Why a module attribute must not be exposed, or None."""
    if isinstance(value, types.ModuleType):
        return "it is a module (import what restricted mode allows instead)"
    if type(value) is _Facade or type(value) in _PLAIN_TYPES:
        return None
    if type(value) in _CONTAINER_TYPES:
        if depth >= 4 or len(value) > 10000:
            return "it is a container too large or too deep to check"
        items = [*value.keys(), *value.values()] if type(value) is dict else value
        for item in items:
            why = _hidden_reason(item, hide_foreign, depth + 1)
            if why:
                return f"it holds something that is not available ({why})"
        return None
    if hide_foreign:
        # Where the value itself was defined (a Painter module's own imports: the whole
        # standard library counts as foreign here) ...
        try:
            origins = _origins(value)
        except Exception:  # noqa: BLE001 - an object that cannot say where it is from stays hidden
            return "its origin cannot be checked"
        for origin in origins:
            if not isinstance(origin, str):
                continue
            if origin.partition(".")[0] in _FOREIGN_PACKAGES:
                return f"it comes from {origin!r}, not from Painter's API"
        # ... and everything the run-time checker looks at: every class in the MRO of the
        # value (or of its class), its metaclass, what a function is bound to. Only the
        # refused modules count here, so Painter's enum.Enum / abc.ABC subclasses stay.
        return _value_refusal(value)
    return None


def _read_only(value: Any) -> Any:
    if type(value) is dict:
        return types.MappingProxyType(value)
    if type(value) is list:
        return tuple(value)
    if type(value) is set:
        return frozenset(value)
    return value


def facade(obj: Any, *, name: str, deny: Mapping[str, str] | None = None,
           allow: Iterable[str] | None = None, hide_foreign: bool = False) -> object:
    """Read-only object exposing ``obj``'s public attributes, minus names starting with "_",
    attributes whose value is a module, names in ``deny`` ({name: reason}) and, if ``allow``
    is given, names not in it. ``hide_foreign`` also hides classes, functions and objects that
    come from the standard library, Qt or numpy (a Painter module's own imports, such as
    ``from subprocess import run``), and anything the run-time checker refuses: a class with
    any class from :data:`REFUSED_MODULES` in its ``__mro__`` (a Painter class deriving from
    ``QObject`` or ``threading.Thread``) or such a metaclass, an object of such a class, a
    function bound to one. Top-level dicts, lists and sets are exposed read-only.

    Accessing a refused name raises ``AttributeError("<name>.<attr> is not available in
    restricted mode: <reason>")``; a missing one lists some available names. setattr / delattr
    raise AttributeError, ``dir()`` lists only the exposed names, and the repr is
    ``<restricted module <name>>``. Values are read once, when the facade is made.
    """
    refused: dict[str, str] = dict(deny or {})
    allowed = None if allow is None else frozenset(allow)
    exposed: dict[str, Any] = {}
    try:
        names = dir(obj)
    except Exception:  # noqa: BLE001 - an object without a usable dir() exposes nothing
        names = []
    with warnings.catch_warnings():  # deprecated attributes warn when read
        warnings.simplefilter("ignore")
        for attr in names:
            if not isinstance(attr, str) or attr.startswith("_") or attr in refused:
                continue
            if allowed is not None and attr not in allowed:
                refused[attr] = "not part of its public API"
                continue
            try:
                value = getattr(obj, attr)
            except Exception:  # noqa: BLE001 - unreadable attributes are simply not exposed
                continue
            why = _hidden_reason(value, hide_foreign)
            if why:
                refused[attr] = why
            else:
                exposed[attr] = _read_only(value)
    made = object.__new__(_Facade)
    object.__setattr__(made, "_sp_name", str(name))
    object.__setattr__(made, "_sp_exposed", exposed)
    object.__setattr__(made, "_sp_refused", refused)
    return made


def painter_api(root: Any) -> dict[str, object]:
    """Facades for Painter's API from the real ``substance_painter`` package ``root``.

    Returns ``{"substance_painter": <facade whose attributes are the submodule facades>,
    "project": <facade>, "layerstack": <facade>, ...}`` for each of
    :data:`PAINTER_SUBMODULES` that Painter has, with :data:`DENY` applied. ``js``, ``ui``
    and any other submodule are never reachable.
    """
    root_name = getattr(root, "__name__", None)
    root_name = root_name if isinstance(root_name, str) else "substance_painter"
    subs: dict[str, object] = {}
    for short in PAINTER_SUBMODULES:
        module = _submodule(root, root_name, short)
        if module is not None:
            subs[short] = facade(module, name=f"substance_painter.{short}",
                                 deny=DENY.get(short), hide_foreign=True)
    top = facade(types.SimpleNamespace(**subs), name="substance_painter", deny=_ROOT_DENY)
    return {"substance_painter": top, **subs}


def _submodule(root: Any, root_name: str, short: str) -> Any:
    try:
        module = getattr(root, short, None)
    except Exception:  # noqa: BLE001
        module = None
    is_real_root = sys.modules.get(root_name) is root
    if module is None and is_real_root:  # imported elsewhere, not yet bound on the package
        module = sys.modules.get(f"{root_name}.{short}")
    if module is None and is_real_root and hasattr(root, "__path__"):
        try:  # a submodule Painter has but nothing imported yet
            module = importlib.import_module(f"{root_name}.{short}")
        except Exception:  # noqa: BLE001 - absent in this Painter version
            module = None
    return module


_STDLIB_FACADES: dict[str, object] = {}


def _stdlib_facade(name: str) -> object:
    made = _STDLIB_FACADES.get(name)
    if made is None and name == "dataclasses":
        # Not the module: dataclass() and make_dataclass() build or change classes (and
        # make_dataclass can claim any __module__), field() objects hold callables.
        made = facade(types.SimpleNamespace(replace=_safe_replace,
                                            is_dataclass=dataclasses.is_dataclass),
                      name=name, deny=_DATACLASSES_DENY)
        _STDLIB_FACADES[name] = made
    if made is None:
        module = importlib.import_module(name)
        public = getattr(module, "__all__", None)
        made = facade(module, name=name, deny=_STDLIB_DENY.get(name),
                      allow=None if public is None else [str(n) for n in public])
        _STDLIB_FACADES[name] = made
    return made


# ---------------------------------------------------------------------------
# checked values
# ---------------------------------------------------------------------------

# type.__mro__ / __module__ / __qualname__ read straight from the type, so a metaclass
# cannot answer for its classes.
_MRO = type.__dict__["__mro__"].__get__
_MODULE = type.__dict__["__module__"].__get__
_QUALNAME = type.__dict__["__qualname__"].__get__

_INSPECT = object()      # verdict: this type's instances are checked one by one
_MAX_CHECK_DEPTH = 8
_CACHE_LIMIT = 4096

#: Types whose instances are fine whatever the instance (filled as types are checked).
_SAFE_TYPES: set[type] = set()
_VERDICTS: dict[type, Any] = {}          # type -> None, _INSPECT or why its instances are refused
_CLASS_VERDICTS: dict[type, str | None] = {}   # class as a value -> None or why it is refused

_INTERNAL_TYPES = (types.FrameType, types.CodeType, types.TracebackType, types.CellType)
_FRAME_HOLDERS = {types.GeneratorType: "gi_frame", types.CoroutineType: "cr_frame",
                  types.AsyncGeneratorType: "ag_frame"}
_LRU_WRAPPER = type(functools.lru_cache(maxsize=None)(len))
_WRAPPER_TYPES = (functools.partial, functools.partialmethod, staticmethod, classmethod,
                  _LRU_WRAPPER)
_INSPECTED_TYPES = (type, *_ROUTINE_TYPES, *_FRAME_HOLDERS, *_WRAPPER_TYPES)
# Iterables whose items are always plain values: loops over them are not wrapped.
_PLAIN_ITERABLES = frozenset({range, str, bytes, bytearray})

_INTERNALS_WHY = ("it is part of the interpreter's internals (a frame, code object, "
                  "traceback or closure cell)")
_CLASS_WHY = "class objects that build functions, classes or modules are not available"
#: Builtin classes refused as values (their instances may be fine).
_REFUSED_CLASS_IDS: dict[int, str] = {
    id(klass): _CLASS_WHY for klass in (
        type, object, super, classmethod, staticmethod, property, memoryview,
        types.FunctionType, types.CodeType, types.FrameType, types.TracebackType,
        types.ModuleType, types.CellType, types.MethodType,
    )
}
_SAFE_BUILTIN_IDS = frozenset(id(value) for value in SAFE_BUILTINS.values())
# Objects of allowed modules refused anyway, by identity (kept alive by this tuple).
_REFUSED_OBJECT_LIST: tuple[tuple[Any, str], ...] = (
    *((getattr(functools, name), why) for name, why in _STDLIB_DENY["functools"].items()
      if hasattr(functools, name)),
    (typing.get_type_hints, "evaluates string annotations as code, outside the validator"),
    (dataclasses.dataclass, "adds methods to the class it is given; classes are read-only here"),
    (dataclasses.make_dataclass, "builds classes, which may claim any module"),
    (str.format, _FORMAT),
    (str.format_map, _FORMAT),
)
_REFUSED_OBJECTS = {id(obj): why for obj, why in _REFUSED_OBJECT_LIST}

_REFUSED_HINT = ("restricted code never gets modules, Qt objects, or objects that reach "
                 "files, processes, the network or the interpreter")


def _type_name(klass: Any) -> str:
    try:
        module, name = _MODULE(klass), _QUALNAME(klass)
    except Exception:  # noqa: BLE001 - only used in messages
        return "?"
    return name if module == "builtins" or not isinstance(module, str) else f"{module}.{name}"


def _describe(value: Any) -> str:
    """How refusals name a value: "class x.Y", "x.f()", "module", "a x.Y object"."""
    kind = type(value)
    try:
        if issubclass(kind, type):
            return f"class {_type_name(value)}"
        if issubclass(kind, types.ModuleType):
            name = getattr(value, "__name__", None)
            return f"module {name!r}" if isinstance(name, str) else "a module"
        if issubclass(kind, _ROUTINE_TYPES):
            name = getattr(value, "__qualname__", None)
            if isinstance(name, str):
                return f"{name}()"
    except Exception:  # noqa: BLE001 - only used in messages
        pass
    return f"a {_type_name(kind)} object"


def _root_refusal(module: Any) -> str | None:
    if not isinstance(module, str):
        return "it does not say which module it comes from"
    if module.partition(".")[0] in REFUSED_MODULES:
        return f"it comes from {module!r}"
    return None


def _mro_refusal(klass: type) -> str | None:
    """Why ``klass`` (or a class in its MRO) comes from a refused module, or None."""
    for base in _MRO(klass):
        try:
            module = _MODULE(base)
        except Exception:  # noqa: BLE001
            module = None
        if not isinstance(module, str):
            return f"class {_type_name(base)} does not say which module it comes from"
        if module.partition(".")[0] in REFUSED_MODULES:
            if base is klass:
                return f"class {_type_name(base)} comes from {module!r}"
            return (f"class {_type_name(klass)} derives from {_type_name(base)}, which comes "
                    f"from {module!r}")
    return None


def _type_verdict(kind: type) -> Any:
    """None (instances of ``kind`` are fine), _INSPECT, or why they are refused."""
    try:
        if issubclass(kind, types.ModuleType):
            return "modules are never handed out (import what restricted mode allows instead)"
        if kind in _INTERNAL_TYPES:
            return _INTERNALS_WHY
        why = _mro_refusal(kind)   # also the metaclass, when the value is a class
        if why:
            return why
        if issubclass(kind, _INSPECTED_TYPES):
            return _INSPECT
    except Exception:  # noqa: BLE001 - when in doubt, refuse
        return "its class cannot be checked"
    return None


def _verdict(kind: type) -> Any:
    try:
        return _VERDICTS[kind]
    except KeyError:
        pass
    except TypeError:   # a metaclass that makes its classes unhashable: no cache
        return _type_verdict(kind)
    verdict = _type_verdict(kind)
    if len(_VERDICTS) >= _CACHE_LIMIT:
        _VERDICTS.clear()
        _SAFE_TYPES.clear()
    _VERDICTS[kind] = verdict
    if verdict is None:
        _SAFE_TYPES.add(kind)
    return verdict


def _class_refusal(klass: type) -> str | None:
    """Why the class ``klass`` itself may not be handed to restricted code, or None."""
    try:
        return _CLASS_VERDICTS[klass]
    except KeyError:
        pass
    except Exception:  # noqa: BLE001 - unhashable: check without the cache
        return _class_verdict(klass)
    verdict = _class_verdict(klass)
    if len(_CLASS_VERDICTS) >= _CACHE_LIMIT:
        _CLASS_VERDICTS.clear()
    _CLASS_VERDICTS[klass] = verdict
    return verdict


def _class_verdict(klass: type) -> str | None:
    why = _REFUSED_CLASS_IDS.get(id(klass)) or _REFUSED_OBJECTS.get(id(klass))
    if why:
        return why
    try:
        why = _mro_refusal(klass)
        if why:
            return why
        mro = _MRO(klass)
        if type in mro:
            return "it is a metaclass: " + _CLASS_WHY
        if types.ModuleType in mro or any(internal in mro for internal in _INTERNAL_TYPES):
            return _CLASS_WHY
    except Exception:  # noqa: BLE001 - when in doubt, refuse
        return "the class cannot be checked"
    return None


def _routine_refusal(value: Any, kind: type, depth: int) -> str | None:
    """Functions, builtins, bound methods and method descriptors."""
    why = _REFUSED_OBJECTS.get(id(value))
    if why:
        return why
    if kind is types.FunctionType:   # plain Python function: where it was defined
        return _root_refusal(value.__module__)
    if kind is types.MethodType:     # bound method: the function and what it is bound to
        return (_value_refusal(value.__func__, depth + 1)
                or _owner_refusal(value, value.__self__, depth))
    module = getattr(value, "__module__", None)
    if module is not None:
        why = _root_refusal(module)
        if why:
            return why
    owner = getattr(value, "__self__", None)
    if owner is not None:
        why = _owner_refusal(value, owner, depth)
        if why:
            return why
    objclass = getattr(value, "__objclass__", None)
    if objclass is not None:
        why = _value_refusal(objclass, depth + 1)
        if why:
            return why
    if getattr(value, "__name__", None) in ("format", "format_map") and (
            isinstance(owner, str) or (isinstance(objclass, type) and issubclass(objclass, str))):
        return _FORMAT   # a str's own format method, bound or not
    return None


def _owner_refusal(value: Any, owner: Any, depth: int) -> str | None:
    """What a builtin or method is bound to: a module, a class or an object."""
    if issubclass(type(owner), types.ModuleType):
        why = _root_refusal(getattr(owner, "__name__", None))
        if why:
            return why
        if owner is builtins and id(value) not in _SAFE_BUILTIN_IDS:
            return "this builtin is not available in restricted mode"
        return None
    why = _value_refusal(owner, depth + 1)
    return f"it is bound to {_describe(owner)}: {why}" if why else None


def _value_refusal(value: Any, depth: int = 0) -> str | None:
    """Why ``value`` may not reach restricted code, or None."""
    kind = type(value)
    if kind in _SAFE_TYPES:
        return None
    verdict = _verdict(kind)
    if verdict is not _INSPECT:
        return verdict
    if depth >= _MAX_CHECK_DEPTH:
        return "it wraps other objects too deeply to check"
    try:
        if issubclass(kind, type):
            return _class_refusal(value)
        if kind in _FRAME_HOLDERS:   # a generator: where its code was defined
            frame = getattr(value, _FRAME_HOLDERS[kind], None)
            return None if frame is None else _root_refusal(frame.f_globals.get("__name__"))
        if issubclass(kind, (functools.partial, functools.partialmethod)):
            inner = value.func
        elif issubclass(kind, (staticmethod, classmethod)):
            inner = value.__func__
        elif issubclass(kind, _LRU_WRAPPER):
            inner = value.__wrapped__
        else:
            return _routine_refusal(value, kind, depth)
    except Exception:  # noqa: BLE001 - when in doubt, refuse
        return "it cannot be checked"
    why = _value_refusal(inner, depth + 1)
    return f"it wraps {_describe(inner)}: {why}" if why else None


def _restricted_line() -> Any:
    """Line of the innermost frame of restricted code, for messages."""
    try:
        frame = sys._getframe(1)
        while frame is not None:
            if frame.f_code.co_filename == FILENAME:
                return frame.f_lineno
            frame = frame.f_back
    except Exception:  # noqa: BLE001 - only used in messages
        pass
    return "?"


def _refused(value: Any, why: str) -> SandboxError:
    return SandboxError([f"line {_restricted_line()}: {_describe(value)} is not available in "
                         f"restricted mode: {why} ({_REFUSED_HINT})"])


#: Functions and long-lived builtins already found fine, by identity (bounded; the run-time
#: checks are hot: a method call in a loop checks a bound method each time).
_SAFE_ROUTINES: set[Any] = set()
_FORMAT_NAMES = frozenset({"format", "format_map"})
_FunctionType, _MethodType = types.FunctionType, types.MethodType
_BuiltinType = types.BuiltinFunctionType


def _check(value: Any) -> Any:
    """``value`` unchanged, or SandboxError when restricted code must not get it. The
    rewriter wraps every call, attribute read and subscript read in this."""
    kind = type(value)
    if kind in _SAFE_TYPES:
        return value
    # Fast paths, all equivalent to what _value_refusal says (no extra calls: each Python
    # call here is also a call event for run()'s tracer).
    try:
        if kind is _MethodType:       # obj.method: a known function bound to a plain object
            if type(value.__self__) in _SAFE_TYPES and value.__func__ in _SAFE_ROUTINES:
                return value
        elif kind is _BuiltinType:    # "x".upper, [].append: a builtin type's own method
            if (value.__module__ is None and type(value.__self__) in _SAFE_TYPES
                    and value.__name__ not in _FORMAT_NAMES):
                return value
            if value in _SAFE_ROUTINES:
                return value
        elif kind is _FunctionType and value in _SAFE_ROUTINES:
            return value
    except TypeError:                 # an unhashable __func__: the full check decides
        pass
    why = _value_refusal(value)
    if why:
        raise _refused(value, why)
    _remember(value.__func__ if kind is _MethodType else value)
    return value


def _remember(routine: Any) -> None:
    """Add a function or long-lived builtin that passed the full check to _SAFE_ROUTINES.
    Not the run's own functions (cheap to check, and they would keep its namespace alive)."""
    kind = type(routine)
    if kind is _FunctionType:
        if routine.__module__ == _RUN_MODULE:
            return
    elif kind is not _BuiltinType or (routine.__module__ is None
                                      and type(routine.__self__) in _SAFE_TYPES):
        return
    try:
        if len(_SAFE_ROUTINES) >= _CACHE_LIMIT:
            _SAFE_ROUTINES.clear()
        _SAFE_ROUTINES.add(routine)
    except TypeError:
        pass


def _check_all(values: Iterable[Any]) -> None:
    for value in values:
        if type(value) not in _SAFE_TYPES:
            _check(value)


def _unpack(shape: tuple[int, tuple[Any, ...], bool], value: Any) -> Any:
    """``value`` for an unpacking target, every item that lands in a name checked.

    ``shape`` is ``(index of the starred target or -1, entries, flat)``; an entry is None (a
    single target) or the shape of a nested target, ``flat`` says all entries are None. The
    starred target gets a list, unchecked like any container. On a count mismatch the raw
    items are returned and Python raises its usual ValueError before binding any of them.
    """
    star, entries, flat = shape
    count = len(entries)
    kind = type(value)
    if star < 0 and (kind is tuple or kind is list) and len(value) == count:
        items = value
    else:
        try:
            source = iter(value)
        except TypeError:
            return value   # Python says "cannot unpack non-iterable ..."
        if star < 0:
            items = list(itertools.islice(source, count + 1))
            if len(items) != count:
                return items
        else:
            items = list(source)
            if len(items) < count - 1:
                return items
            tail = count - star - 1
            middle = items[star:len(items) - tail]
            if entries[star] is not None:   # a, *[b, c] = ...: the starred list is unpacked
                middle = list(_unpack(entries[star], middle))
            head = [_unpack_entry(entry, item)
                    for entry, item in zip(entries[:star], items[:star], strict=True)]
            rest = [_unpack_entry(entry, item)
                    for entry, item in zip(entries[star + 1:], items[len(items) - tail:],
                                           strict=True)]
            return (*head, *middle, *rest)
    if flat:
        _check_all(items)
        return items
    return tuple(_unpack_entry(entry, item) for entry, item in zip(entries, items, strict=True))


def _unpack_entry(entry: Any, item: Any) -> Any:
    if entry is None:
        return item if type(item) in _SAFE_TYPES else _check(item)
    return _unpack(entry, item)


def _checked_iter(iterable: Any, shape: Any = None) -> Any:
    """What a ``for`` loop, comprehension or ``f(*args)`` iterates: the items checked (or
    unpacked as ``shape`` says) as they are taken."""
    if shape is None and type(iterable) in _PLAIN_ITERABLES:
        return iterable
    try:
        source = iter(iterable)
    except TypeError:
        return iterable   # Python raises its usual "... is not iterable"
    if shape is None:
        return map(_check, source)
    return map(functools.partial(_unpack, shape), source)


def _checked_kwargs(mapping: Any) -> Any:
    """What ``f(**mapping)`` passes: the values checked."""
    if type(mapping) is dict:
        _check_all(mapping.values())
        return mapping
    try:
        keys = mapping.keys
    except AttributeError:
        return mapping    # Python raises its usual "argument after ** must be a mapping"
    return {key: _check(mapping[key]) for key in keys()}


# ---------------------------------------------------------------------------
# validator
# ---------------------------------------------------------------------------


def _module_refusal(module: str) -> str | None:
    """Why ``import <module>`` is refused, or None."""
    if module in ALLOWED_STDLIB or module == "substance_painter":
        return None
    top, _, rest = module.partition(".")
    if top == "substance_painter":
        if rest in PAINTER_SUBMODULES:
            return None
        if rest in _ROOT_DENY:
            return f"import of {module!r} is not allowed: {_ROOT_DENY[rest]}"
        return (f"import of {module!r} is not allowed (substance_painter modules available: "
                f"{', '.join(PAINTER_SUBMODULES)})")
    return (f"import of {module!r} is not allowed (allowed: substance_painter and its API "
            f"modules, {', '.join(sorted(ALLOWED_STDLIB))})")


def _from_import_refusal(module: str, item: str) -> str | None:
    """Why ``from <module> import <item>`` is refused, or None (the module itself is fine)."""
    if item == "*":
        return f"'from {module} import *' is not allowed in restricted mode; name what you need"
    if item.startswith("_"):
        return f"{module}.{item} is not available in restricted mode: private name"
    if module == "substance_painter":
        if item in PAINTER_SUBMODULES:
            return None
        if item in _ROOT_DENY:
            return (f"substance_painter.{item} is not available in restricted mode: "
                    f"{_ROOT_DENY[item]}")
        return (f"substance_painter.{item} is not available in restricted mode (available: "
                f"{', '.join(PAINTER_SUBMODULES)})")
    short = module.partition(".")[2]
    if short in DENY and item in DENY[short]:
        return f"{module}.{item} is not available in restricted mode: {DENY[short][item]}"
    if module in ALLOWED_STDLIB:
        try:
            getattr(_stdlib_facade(module), item)
        except AttributeError as exc:
            return str(exc)
        except Exception:  # noqa: BLE001 - the import itself will report it
            return None
    return None


def _bound_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.alias):
            names.add((node.asname or node.name).partition(".")[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
    return names


class _Validator(ast.NodeVisitor):
    def __init__(self, bound: set[str]) -> None:
        self.problems: list[str] = []
        self.bound = bound
        self.line = 1
        self.attribute_stores: set[int] = set()  # ids of Attribute targets the rewriter handles

    def report(self, node: ast.AST, message: str) -> None:
        text = f"line {getattr(node, 'lineno', None) or self.line}: {message}"
        if text not in self.problems:
            self.problems.append(text)

    def visit(self, node: ast.AST) -> None:
        saved = self.line
        self.line = getattr(node, "lineno", None) or self.line
        kind = type(node).__name__
        if kind in _REFUSED_SYNTAX:
            self.report(node, _REFUSED_SYNTAX[kind])
        elif type(node) not in _ALLOWED_SYNTAX:
            self.report(node, f"{kind} syntax is not allowed in restricted mode")
        else:
            check = getattr(self, f"check_{kind}", None)
            if check is not None:
                check(node)
            self.generic_visit(node)
        self.line = saved

    def dunder(self, node: ast.AST, name: str | None, what: str) -> None:
        if name and name.startswith("__"):
            hint = " (not needed: the code runs as a script)" if name == "__name__" else ""
            self.report(node, f"{what} {name!r} is not allowed in restricted mode: names "
                              f"starting with '__' are reserved{hint}")

    def check_Name(self, node: ast.Name) -> None:
        self.dunder(node, node.id, "name")
        if (isinstance(node.ctx, ast.Load) and node.id in _UNAVAILABLE_NAMES
                and node.id not in self.bound):
            self.report(node, f"{node.id!r} {_UNAVAILABLE_NAMES[node.id]}")

    def check_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_"):
            self.report(node, f"attribute {node.attr!r} is not allowed in restricted mode: "
                              "names starting with '_' are private")
        elif node.attr in BLOCKED_ATTRIBUTES:
            self.report(node, f"attribute {node.attr!r} is not allowed in restricted mode: "
                              f"{BLOCKED_ATTRIBUTES[node.attr]}")
        if isinstance(node.ctx, ast.Del):
            self.report(node, "deleting attributes is not allowed in restricted mode")
        elif isinstance(node.ctx, ast.Store) and id(node) not in self.attribute_stores:
            self.report(node, "assigning to an attribute is only allowed as a plain statement "
                              "'obj.attr = value' or 'obj.attr += value' in restricted mode")

    def check_Assign(self, node: ast.Assign) -> None:
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Attribute):
            self.attribute_stores.add(id(node.targets[0]))

    def check_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Attribute):
            self.attribute_stores.add(id(node.target))

    def check_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.dunder(node, node.name, "function name")
        if getattr(node, "type_params", None):
            self.report(node, "type parameters are not allowed in restricted mode")

    def check_arg(self, node: ast.arg) -> None:
        self.dunder(node, node.arg, "argument")

    def check_keyword(self, node: ast.keyword) -> None:
        self.dunder(node, node.arg, "keyword argument")

    def check_Global(self, node: ast.Global) -> None:
        for name in node.names:
            self.dunder(node, name, "name")

    check_Nonlocal = check_Global

    def check_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self.dunder(node, node.name, "name")

    def check_comprehension(self, node: ast.comprehension) -> None:
        if node.is_async:
            self.report(node, "async comprehensions are not allowed in restricted mode")

    def check_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            why = _module_refusal(alias.name)
            if why:
                self.report(node, why)
            self.dunder(node, alias.asname, "import alias")

    def check_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            self.report(node, "relative imports are not allowed in restricted mode")
            return
        module = node.module or ""
        why = _module_refusal(module)
        if why:
            self.report(node, why)
            return
        for alias in node.names:
            why = _from_import_refusal(module, alias.name)
            if why:
                self.report(node, why)
            self.dunder(node, alias.asname, "import alias")


def _analyse(code: Any) -> tuple[ast.Module | None, list[str]]:
    if not isinstance(code, str):
        return None, [f"line 1: code must be a string, not {type(code).__name__}"]
    try:
        tree = ast.parse(code, filename=FILENAME, mode="exec")
    except SyntaxError as exc:
        return None, [f"line {exc.lineno or 1}: syntax error: {exc.msg}"]
    except (ValueError, RecursionError, MemoryError) as exc:
        return None, [f"line 1: the code could not be parsed: {exc}"]
    try:
        validator = _Validator(_bound_names(tree))
        validator.visit(tree)
    except RecursionError:
        return None, ["line 1: the code is nested too deeply"]
    problems = validator.problems
    if problems:
        if len(problems) > _MAX_PROBLEMS:
            problems = problems[:_MAX_PROBLEMS] + [f"... and {len(problems) - _MAX_PROBLEMS} "
                                                   "more problems"]
        return tree, problems
    try:  # the compiler finds what the parser does not ('return' outside a function, ...)
        compile(tree, FILENAME, "exec", dont_inherit=True)
    except SyntaxError as exc:
        return None, [f"line {exc.lineno or 1}: syntax error: {exc.msg}"]
    except (ValueError, RecursionError, MemoryError) as exc:
        return None, [f"line 1: the code could not be compiled: {exc}"]
    return tree, []


def check(code: str) -> list[str]:
    """Problems that keep ``code`` from running in restricted mode; [] means it may run.

    Each problem names its line ("line 3: import of 'os' is not allowed ..."). A syntax error
    gives one problem.
    """
    return _analyse(code)[1]


# ---------------------------------------------------------------------------
# rewriter
# ---------------------------------------------------------------------------


def _shape(target: ast.expr) -> tuple[int, tuple[Any, ...], bool] | None:
    """The :func:`_unpack` shape of an assignment target; None for a single target."""
    if not isinstance(target, (ast.Tuple, ast.List)):
        return None
    star, entries = -1, []
    for index, element in enumerate(target.elts):
        if isinstance(element, ast.Starred):
            star, element = index, element.value
        entries.append(_shape(element))
    return star, tuple(entries), all(entry is None for entry in entries)


class _Rewriter(ast.NodeTransformer):
    """Adds the hidden guard and checker calls and turns attribute stores into checked calls.
    Runs on a tree the validator accepted. Nodes it makes are not visited again."""

    @staticmethod
    def call(helper: str, args: list[ast.expr], where: ast.AST) -> ast.Call:
        node = ast.Call(func=ast.Name(id=helper, ctx=ast.Load()), args=args, keywords=[])
        return ast.copy_location(node, where)

    def statement(self, helper: str, where: ast.AST, args: list[ast.expr] | None = None
                  ) -> ast.Expr:
        return ast.copy_location(ast.Expr(value=self.call(helper, args or [], where)), where)

    def checked(self, value: ast.expr, target: ast.expr) -> ast.expr:
        """``value`` as it may be bound to ``target``: checked, or unpacked item by item."""
        shape = _shape(target)
        if shape is None:
            return self.call(_CHECK, [value], value)
        return self.call(_UNPACK, [ast.copy_location(ast.Constant(value=shape), value), value],
                         value)

    def iterated(self, iterable: ast.expr, target: ast.expr | None) -> ast.Call:
        shape = None if target is None else _shape(target)
        args = [iterable] if shape is None else [
            iterable, ast.copy_location(ast.Constant(value=shape), iterable)]
        return self.call(_ITER, args, iterable)

    @staticmethod
    def parameters(args: ast.arguments, where: ast.AST) -> list[ast.expr]:
        """The named parameters (not ``*args`` / ``**kwargs``, whose items are checked when
        read) as loads, for the guard to check."""
        named = [*getattr(args, "posonlyargs", []), *args.args, *args.kwonlyargs]
        return [ast.copy_location(ast.Name(id=arg.arg, ctx=ast.Load()), where) for arg in named]

    # -- values coming in --

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        for arg in node.args:                      # f(*items): each item is checked
            if isinstance(arg, ast.Starred):
                arg.value = self.iterated(arg.value, None)
        for keyword in node.keywords:              # f(**mapping): each value is checked
            if keyword.arg is None:
                keyword.value = self.call(_KWARGS, [keyword.value], keyword.value)
        return self.call(_CHECK, [node], node)

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.ctx, ast.Load):
            return self.call(_CHECK, [node], node)
        return node

    visit_Subscript = visit_Attribute

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.iter = self.iterated(node.iter, node.target)
        node.body.insert(0, self.statement(_GUARD, node.body[0]))
        return node

    def visit_While(self, node: ast.While) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self.statement(_GUARD, node.body[0]))
        return node

    def visit_comprehension(self, node: ast.comprehension) -> ast.AST:
        self.generic_visit(node)
        node.iter = self.iterated(node.iter, node.target)
        node.ifs.insert(0, self.call(_GUARD, [], node.iter))
        return node

    def visit_With(self, node: ast.With) -> ast.AST:
        """``with a as x, b as y: body`` becomes ``with a as T: x = check(T); with b as T:
        y = check(T); body`` (the documented meaning of several items); T is a hidden name.
        A refused value raises inside the ``with``, so the manager still exits."""
        self.generic_visit(node)
        if all(item.optional_vars is None for item in node.items):
            return node
        body = node.body
        for item in reversed(node.items):
            target = item.optional_vars
            if target is not None:
                hidden = ast.copy_location(ast.Name(id=_WITH_VALUE, ctx=ast.Load()), target)
                bind = ast.Assign(targets=[target], value=self.checked(hidden, target))
                body = [ast.copy_location(bind, target), *body]
                item.optional_vars = ast.copy_location(ast.Name(id=_WITH_VALUE,
                                                                ctx=ast.Store()), target)
            body = [ast.copy_location(ast.With(items=[item], body=body), node)]
        return body[0]

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self.generic_visit(node)
        first = node.body[0]
        docstring = (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                     and isinstance(first.value.value, str))
        at = 1 if docstring else 0
        where = node.body[at] if at < len(node.body) else first
        node.body.insert(at, self.statement(_GUARD, where, self.parameters(node.args, where)))
        if node.decorator_list:   # what the decorators made of the function is checked
            node.decorator_list.insert(0, ast.copy_location(
                ast.Name(id=_CHECK, ctx=ast.Load()), node.decorator_list[0]))
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        self.generic_visit(node)
        guard = self.call(_GUARD, self.parameters(node.args, node.body), node.body)
        node.body = ast.copy_location(ast.BoolOp(op=ast.And(), values=[guard, node.body]),
                                      node.body)
        return node

    # -- everything else --

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self.statement(_HANDLER, node.body[0]))
        return node

    def visit_Try(self, node: ast.Try) -> ast.AST:
        self.generic_visit(node)
        if node.finalbody:
            node.finalbody.insert(0, self.statement(_GUARD, node.finalbody[0]))
        return node

    def visit_Assign(self, node: ast.Assign) -> ast.AST | list[ast.stmt]:
        self.generic_visit(node)
        target = node.targets[0]
        if len(node.targets) == 1 and isinstance(target, ast.Attribute):
            name = ast.copy_location(ast.Constant(value=target.attr), target)
            return self.statement(_SETATTR, node, [target.value, name, node.value])
        if not any(isinstance(t, (ast.Tuple, ast.List)) for t in node.targets):
            return node
        if len(node.targets) == 1:   # a, (b, *c) = value
            node.value = self.checked(node.value, target)
            return node
        # x = a, b = value: evaluate once into a hidden name, then bind each target from it
        hidden = ast.Name(id=_ASSIGN_VALUE, ctx=ast.Store())
        out: list[ast.stmt] = [ast.Assign(targets=[hidden], value=node.value)]
        for each in node.targets:
            value = ast.Name(id=_ASSIGN_VALUE, ctx=ast.Load())
            if isinstance(each, (ast.Tuple, ast.List)):
                value = self.checked(ast.copy_location(value, node), each)
            out.append(ast.Assign(targets=[each], value=value))
        out.append(ast.Delete(targets=[ast.Name(id=_ASSIGN_VALUE, ctx=ast.Del())]))
        return [ast.copy_location(stmt, node) for stmt in out]

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        self.generic_visit(node)
        target = node.target
        if isinstance(target, ast.Attribute):
            name = ast.copy_location(ast.Constant(value=target.attr), target)
            op = ast.copy_location(ast.Constant(value=type(node.op).__name__), node)
            return self.statement(_AUGATTR, node, [target.value, name, op, node.value])
        return node


# ---------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------


class _Output:
    """Captured print output, kept to ``limit`` characters."""

    def __init__(self, limit: int) -> None:
        self.limit = max(0, limit)
        self.parts: list[str] = []
        self.size = 0
        self.dropped = 0

    def write(self, text: str) -> None:
        room = self.limit - self.size
        if room > 0:
            piece = text[:room]
            self.parts.append(piece)
            self.size += len(piece)
            self.dropped += len(text) - len(piece)
        else:
            self.dropped += len(text)

    def text(self) -> str:
        out = "".join(self.parts)
        if self.dropped:
            out += f"\n... [output truncated: {self.dropped} more characters]"
        return out


def _line_of(depth: int) -> Any:
    try:
        return sys._getframe(depth + 1).f_lineno
    except Exception:  # noqa: BLE001 - only used in messages
        return "?"


def _internal_import(name: str) -> None:
    """Load a module for C code that imports it (see ``guarded_import``). Restricted code never
    receives the module; only modules already loaded or from the standard library load."""
    if name in sys.modules:
        return
    if name.partition(".")[0] not in sys.stdlib_module_names:
        raise ImportError(f"import of {name!r} is not allowed in restricted mode", name=name)
    importlib.import_module(name)


_MISSING = object()


def _kind(obj: Any) -> str:
    """How messages name an object: a facade by its module name, anything else by its type."""
    if type(obj) is _Facade:
        return object.__getattribute__(obj, "_sp_name")
    if isinstance(obj, type):
        return f"class {obj.__name__}"
    return f"a {type(obj).__name__} object"


# ---------------------------------------------------------------------------
# Painter value objects, getattr, type_name, dataclasses.replace
# ---------------------------------------------------------------------------

_PAINTER_PACKAGES = frozenset({"substance_painter", "_substance_painter"})
_DATACLASSES_DENY = {
    name: "builds or changes classes, or hands out field objects; restricted mode has "
          "dataclasses.replace and dataclasses.is_dataclass only"
    for name in ("dataclass", "make_dataclass", "field", "fields", "Field", "asdict",
                 "astuple", "InitVar", "KW_ONLY", "MISSING", "FrozenInstanceError")
}
_MAX_FIELD_ITEMS = 10000
_FIELD_DATA = ("numbers, strings, None, Painter enums and value objects, or lists and tuples "
               "of those")


def _from_painter(kind: type, packages: Iterable[str] = ("substance_painter",)) -> bool:
    """Whether the class ``kind`` is defined in one of Painter's packages (exact package
    name: ``substance_painter_mcp_bridge`` is not Painter's) and really is the class found
    there (see :func:`_at_home`): ``__module__`` alone is a claim any class can make, such
    as ``collections.namedtuple(..., module="substance_painter.layerstack")``."""
    try:
        module = _MODULE(kind)
    except Exception:  # noqa: BLE001
        return False
    return (isinstance(module, str) and module.partition(".")[0] in packages
            and _at_home(kind, module))


def _at_home(kind: type, module: str) -> bool:
    """Whether ``kind`` is the object its module holds under its ``__qualname__``: the
    module from ``sys.modules`` (or reached from its top package, for a compiled submodule
    that is not registered there), then each dotted part of the qualified name from the
    namespace's own ``__dict__`` (no ``__getattr__``, no descriptors). A class made at run
    time, or one defined in a function (``<locals>``), is not at home."""
    try:
        qualname = _QUALNAME(kind)
        if not isinstance(qualname, str) or "<" in qualname:
            return False
        found = sys.modules.get(module)
        if found is None:
            top, *rest = module.split(".")
            found = sys.modules.get(top)
            for part in rest:
                found = vars(found).get(part) if found is not None else None
                if not isinstance(found, types.ModuleType):
                    return False
        for part in qualname.split("."):
            if found is None:
                return False
            found = (vars(found) if isinstance(found, (types.ModuleType, type)) else {}).get(part)
        return found is kind
    except Exception:  # noqa: BLE001 - when in doubt, not Painter's
        return False


def _value_field(obj: Any, attr: str) -> Any:
    """The dataclass field ``attr`` of a Painter value object, or None.

    A Painter value object is an instance (never a class) of a dataclass defined in the
    ``substance_painter`` package itself, such as ``layerstack.TriplanarProjectionParams``.
    Only declared fields count (not ClassVar or InitVar pseudo-fields), never a name starting
    with "_"."""
    kind = type(obj)
    if isinstance(obj, type) or attr.startswith("_") or not _from_painter(kind):
        return None
    try:
        if not dataclasses.is_dataclass(kind):
            return None
        for field in dataclasses.fields(kind):
            if field.name == attr:
                return field
    except Exception:  # noqa: BLE001 - when in doubt, not a field
        return None
    return None


def _field_value_refusal(value: Any, depth: int = 0) -> str | None:
    """Why ``value`` may not be stored in a Painter value object's field, or None.

    Fields have no setter to check their type, and Painter reads them later, so only data
    goes in: never a class, function or anything else callable."""
    kind = type(value)
    if kind in (type(None), bool, int, float, str):
        return None
    if kind is list or kind is tuple:
        if depth >= 4 or len(value) > _MAX_FIELD_ITEMS:
            return "the list is too large or too deeply nested"
        for item in value:
            why = _field_value_refusal(item, depth + 1)
            if why:
                return why
        return None
    try:
        if isinstance(value, type) or callable(value):
            return f"{_describe(value)} is not data (allowed: {_FIELD_DATA})"
        if _from_painter(kind, _PAINTER_PACKAGES) and _value_refusal(value) is None:
            return None
    except Exception:  # noqa: BLE001 - when in doubt, refuse
        pass
    return f"{_describe(value)} cannot be stored in a field (allowed: {_FIELD_DATA})"


def _field_copy(value: Any, depth: int = 0) -> Any:
    """A fresh copy of the lists and tuples in a value bound for a field, so the code keeps
    no reference to what is stored (``lst = [1.0]; pr.scale = lst; lst.append(f)``). Copies
    only as far as :func:`_field_value_refusal` accepts: anything deeper or larger is
    returned as it is, and that check refuses it."""
    kind = type(value)
    if (kind is list or kind is tuple) and depth < 4 and len(value) <= _MAX_FIELD_ITEMS:
        items = [_field_copy(item, depth + 1) for item in value]
        return items if kind is list else tuple(items)
    return value


def _field_store_refusal(obj: Any, field: Any, value: Any) -> str | None:
    """Why ``obj.<field> = value`` is refused for a Painter value object, or None."""
    kind = type(obj)
    name = field.name
    try:
        if getattr(getattr(kind, "__dataclass_params__", None), "frozen", False):
            return (f"{kind.__name__} is frozen; make a changed copy with "
                    f"dataclasses.replace(obj, {name}=...)")
        for klass in _MRO(kind):   # a method or property defined over the field wins
            found = vars(klass).get(name, _MISSING)
            if found is not _MISSING:
                if found is not field.default and not hasattr(type(found), "__set__"):
                    return (f"{name!r} is not a settable field of {kind.__name__} (methods "
                            "and class attributes cannot be replaced)")
                break
    except Exception:  # noqa: BLE001 - when in doubt, refuse
        return "the object's class cannot be checked"
    return _field_value_refusal(value)


_NAME_REFUSED = "names starting with '_' are private"


def _safe_getattr(obj: Any, name: Any, *default: Any) -> Any:
    """``getattr`` for restricted code: the names ``obj.name`` may use (not starting with "_",
    not in :data:`BLOCKED_ATTRIBUTES`), the value checked like any attribute read. With a
    default, a refused or missing name gives the default, as ``hasattr`` says False."""
    if len(default) > 1:
        raise TypeError(f"getattr expected at most 3 arguments, got {2 + len(default)}")
    if type(name) is not str:
        raise TypeError("getattr(): attribute name must be a str")
    plain = unicodedata.normalize("NFKC", name)
    why = None
    if name.startswith("_") or plain.startswith("_"):
        why = _NAME_REFUSED
    elif name in BLOCKED_ATTRIBUTES or plain in BLOCKED_ATTRIBUTES:
        why = BLOCKED_ATTRIBUTES.get(name) or BLOCKED_ATTRIBUTES[plain]
    if why:
        if default:
            return default[0]
        raise RefusedName(f"attribute {name!r} is not allowed in restricted mode: {why}",
                          name=name)
    if default:
        value = getattr(obj, name, _MISSING)
        if value is _MISSING:
            return default[0]
    else:
        value = getattr(obj, name)
    return _check(value)


def _safe_type_name(obj: Any) -> str:
    """The name of ``obj``'s class as a string ("int", "substance_painter.layerstack.Node"):
    restricted mode's stand-in for ``type(obj)``, which would hand out the class. A module
    (a read-only stand-in here) is "module"."""
    return "module" if type(obj) is _Facade else _type_name(type(obj))


def _safe_replace(obj: Any, /, **changes: Any) -> Any:
    """``dataclasses.replace`` for Painter value objects only, with the field rules of a
    store (declared fields, data values)."""
    if isinstance(obj, type) or not _from_painter(type(obj)) or not _is_dataclass(type(obj)):
        raise TypeError("dataclasses.replace() in restricted mode takes a Painter value object "
                        f"(such as layerstack.UVTransformationParams), not {_describe(obj)}")
    copied = {}
    for name, value in changes.items():
        field = _value_field(obj, name) if isinstance(name, str) else None
        if field is None:
            raise TypeError(f"{type(obj).__name__} has no field {name!r}")
        copied[name] = value = _field_copy(value)
        why = _field_value_refusal(value)
        if why:
            raise TypeError(f"cannot set {name!r} in restricted mode: {why}")
    return _check(dataclasses.replace(obj, **copied))


def _is_dataclass(kind: type) -> bool:
    try:
        return bool(dataclasses.is_dataclass(kind))
    except Exception:  # noqa: BLE001
        return False


_safe_getattr.__name__ = _safe_getattr.__qualname__ = "getattr"
_safe_type_name.__name__ = _safe_type_name.__qualname__ = "type_name"
_safe_replace.__name__ = _safe_replace.__qualname__ = "replace"


def _setattr_refusal(obj: Any, attr: str, value: Any) -> str | None:
    if attr.startswith("_") or attr in BLOCKED_ATTRIBUTES:
        return "private or blocked name"
    if isinstance(obj, _Facade):
        return "modules are read-only"
    if isinstance(obj, (type, types.ModuleType)):
        return "classes and modules cannot be changed"
    if isinstance(obj, (_ROUTINE_TYPES, functools.partial)):
        return "functions cannot be changed"
    field = _value_field(obj, attr)
    if field is not None:
        return _field_store_refusal(obj, field, value)
    try:
        for klass in type(obj).__mro__:
            found = vars(klass).get(attr, _MISSING)
            if found is not _MISSING:
                if hasattr(type(found), "__set__"):
                    return None
                return (f"{attr!r} is not a settable property of {type(obj).__name__} "
                        "(methods and class attributes cannot be replaced)")
    except Exception:  # noqa: BLE001 - when in doubt, refuse
        return "the object's class cannot be checked"
    return (f"{type(obj).__name__} has no property {attr!r}; restricted code can only set "
            "properties an object's class defines, not add attributes")


class _Session:
    """One restricted run: its builtins, globals, captured output and deadline."""

    def __init__(self, api: Mapping[str, object], timeout: float, max_output: int) -> None:
        for key in api:
            if not isinstance(key, str) or key.startswith("__"):
                raise ValueError(f"api names must be plain strings without '__': {key!r}")
        self.api = dict(api)
        self.timeout = timeout
        self.deadline = math.inf
        self.timed_out = False
        self.finished = False
        self.output = _Output(max_output)
        self.builtins = self._builtins()

    # -- the hidden helpers (closures, so the code gets functions, not this object) --

    def _builtins(self) -> dict[str, Any]:
        session = self

        def stop(depth: int) -> None:
            if session.finished:
                raise SandboxError([
                    f"line {_line_of(depth + 1)}: this code belongs to a restricted run that "
                    "has finished; restricted code only runs during its python.exec call"])
            if _monotonic() > session.deadline:
                session.timed_out = True
                raise SandboxTimeout([f"time limit of {session.timeout:g} s exceeded (line "
                                      f"{_line_of(depth + 1)})"])

        def guard(*arguments: Any) -> bool:
            """Deadline / finished-run check; also checks a function's or lambda's arguments,
            which Painter or a builtin (sorted, map...) may pass without the code reading
            them first."""
            stop(1)
            if arguments:
                _check_all(arguments)
            return True

        def handler() -> None:
            stop(1)
            exc = sys.exc_info()[1]
            if isinstance(exc, AttributeError):
                try:  # may hold an object from inside a library (a module, a frame...)
                    exc.obj = None
                except Exception:  # noqa: BLE001
                    pass

        def checked_setattr(obj: Any, attr: str, value: Any) -> None:
            if _value_field(obj, attr) is not None:
                value = _field_copy(value)     # checked and stored: the same fresh copy
            why = _setattr_refusal(obj, attr, value)
            if why:
                raise RefusedName(f"cannot set {attr!r} on {_kind(obj)} in restricted "
                                  f"mode: {why}", name=attr)
            setattr(obj, attr, value)

        def checked_augattr(obj: Any, attr: str, op: str, value: Any) -> None:
            why = _setattr_refusal(obj, attr, None)
            if not why:
                current = _check(getattr(obj, attr))
                if _value_field(obj, attr) is not None:
                    # ``pr.scale += [f]`` would extend the stored list in place before the
                    # result is checked: work on a copy, and store a copy of the result
                    value = _field_copy(_INPLACE[op](_field_copy(current), value))
                else:
                    value = _INPLACE[op](current, value)
                why = _setattr_refusal(obj, attr, value)
            if why:
                raise RefusedName(f"cannot set {attr!r} on {_kind(obj)} in restricted "
                                  f"mode: {why}", name=attr)
            setattr(obj, attr, value)

        def captured_print(*args: Any, sep: Any = " ", end: Any = "\n", file: Any = None,
                           flush: Any = False) -> None:
            sep = " " if sep is None else sep
            end = "\n" if end is None else end
            if not isinstance(sep, str) or not isinstance(end, str):
                raise TypeError("print: sep and end must be None or strings")
            session.output.write(sep.join(str(arg) for arg in args) + end)

        def guarded_import(name: Any, globals: Any = None, locals: Any = None,
                           fromlist: Any = (), level: Any = 0) -> object:
            if level:
                raise ImportError("relative imports are not allowed in restricted mode")
            if not isinstance(name, str):
                raise ImportError("module names must be strings")
            if type(fromlist) is list and not fromlist:
                # PyImport_Import from C code called by restricted code (datetime's strptime
                # and today(), pybind11 casters): it passes an empty list, which an import
                # statement never does, drops what we return and reads sys.modules itself.
                _internal_import(name)
                return None
            why = _module_refusal(name)
            if why:
                raise ImportError(why, name=name)
            items = tuple(fromlist or ())
            if name in ALLOWED_STDLIB:
                module = target = _stdlib_facade(name)
            else:
                module = session.api.get("substance_painter")
                if type(module) is not _Facade:
                    raise ImportError("substance_painter is not available in this restricted "
                                      "run", name=name)
                short = name.partition(".")[2]
                try:
                    target = getattr(module, short) if short else module
                except AttributeError as exc:
                    raise ImportError(str(exc), name=name) from None
            for item in items:
                why = (_from_import_refusal(name, item) if isinstance(item, str)
                       else "import names must be strings")
                if why:
                    raise ImportError(why, name=name)
                try:
                    getattr(target, item)
                except AttributeError as exc:
                    raise ImportError(str(exc), name=name) from None
            return target if items else module

        captured_print.__name__ = captured_print.__qualname__ = "print"
        guarded_import.__name__ = guarded_import.__qualname__ = "__import__"
        made = dict(SAFE_BUILTINS)
        made.update({
            "print": captured_print, "__import__": guarded_import, "getattr": _safe_getattr,
            "type_name": _safe_type_name, _GUARD: guard,
            _HANDLER: handler, _SETATTR: checked_setattr, _AUGATTR: checked_augattr,
            _CHECK: _check, _ITER: _checked_iter, _UNPACK: _unpack, _KWARGS: _checked_kwargs,
        })
        return made

    def namespace(self) -> dict[str, Any]:
        names: dict[str, Any] = dict(self.api)
        names["__builtins__"] = self.builtins
        names["__name__"] = _RUN_MODULE
        return names

    # -- tracing --

    def _timeout(self, line: Any) -> None:
        self.timed_out = True
        raise SandboxTimeout([f"time limit of {self.timeout:g} s exceeded (line {line})"])

    def _trace_calls(self, frame: Any, event: str, arg: Any) -> Any:
        if frame.f_code.co_filename != FILENAME:
            return None
        if _monotonic() > self.deadline:
            self._timeout(frame.f_lineno)
        return self._trace_lines

    def _trace_lines(self, frame: Any, event: str, arg: Any) -> Any:
        if event == "line" and _monotonic() > self.deadline:
            self._timeout(frame.f_lineno)
        return self._trace_lines

    def execute(self, code: types.CodeType) -> dict[str, Any]:
        names = self.namespace()
        previous = sys.gettrace()
        self.deadline = _monotonic() + self.timeout
        sys.settrace(self._trace_calls)
        try:
            exec(code, names)
        except SandboxError as exc:
            exc.output = self.output.text()
            raise
        except Exception as exc:
            if self.timed_out:  # something caught the time-out and raised its own error
                timeout = SandboxTimeout([f"time limit of {self.timeout:g} s exceeded"])
                timeout.output = self.output.text()
                raise timeout from exc
            raise
        finally:
            # A trace function that raises is switched off by CPython; restore the caller's.
            sys.settrace(previous)
            self.finished = True
        return {"result": names.get("result"), "output": self.output.text()}


def run(code: str, api: Mapping[str, object], *, timeout: float = 30.0,
        max_output: int = 20000) -> dict[str, Any]:
    """Run ``code`` in restricted mode with ``api`` (see :func:`painter_api`) pre-bound.

    Raises :class:`SandboxError` (with ``problems``) when :func:`check` refuses the code, and
    :class:`SandboxTimeout` when it runs past ``timeout`` seconds. Exceptions raised by the
    code itself propagate unchanged. Returns ``{"result": <the code's ``result`` variable>,
    "output": <printed text, cut at max_output characters with a marker>}``.
    """
    tree, problems = _analyse(code)
    if problems or tree is None:
        raise SandboxError(problems or ["line 1: the code could not be checked"])
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise SandboxError([f"timeout must be a positive number of seconds, not {timeout!r}"])
    try:
        rewritten = ast.fix_missing_locations(_Rewriter().visit(tree))
        compiled = compile(rewritten, FILENAME, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise SandboxError([f"line 1: the code could not be compiled: {exc}"]) from exc
    return _Session(api, float(timeout), int(max_output)).execute(compiled)
