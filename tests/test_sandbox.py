"""Restricted python.exec: what runs, what is refused, and that refused code changes nothing."""
import builtins
import collections
import contextlib
import copy
import dataclasses
import datetime
import decimal
import enum
import fractions
import functools
import importlib.util
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import types
import typing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "painter_plugin" / "substance_painter_mcp_bridge" / "sandbox.py"

_spec = importlib.util.spec_from_file_location("_bridge_sandbox", SANDBOX)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

REFUSED = (S.SandboxError, AttributeError, NameError, ImportError, TypeError)


# ---------------------------------------------------------------------------
# a fake substance_painter package
# ---------------------------------------------------------------------------


def make_root():
    """A small imitation of the substance_painter package; ``calls`` records side effects."""
    calls = {"save_as": [], "smart": [], "js": [], "ui": [], "connect": []}
    root = types.ModuleType("substance_painter")

    project = types.ModuleType("substance_painter.project")

    def is_open():
        return True

    def name():
        return "Demo"

    def save_as(path):
        calls["save_as"].append(path)

    def leaky():
        return os.no_such_attribute_here  # AttributeError whose .obj is the os module

    project.is_open, project.name, project.save_as, project.leaky = is_open, name, save_as, leaky
    project.os, project.json = os, json                    # a module's own imports
    project.system, project.Popen = os.system, subprocess.Popen
    project.environ, project.opener, project.path_join = os.environ, open, os.path.join
    project.HOOKS = [os.system]
    project.SETTINGS = {"resolution": 2048}
    project.SIZES = [512, 1024]
    project.VERSION = "0.3.5"
    project._secret = "hidden"

    layerstack = types.ModuleType("substance_painter.layerstack")

    class Node:
        def __init__(self, label):
            self.label = label
            self._opacity = 1.0

        @property
        def opacity(self):
            return self._opacity

        @opacity.setter
        def opacity(self, value):
            self._opacity = float(value)

        def get_name(self):
            return self.label

    def get_root():
        return Node("root")

    def export_as_smart_material(*args):
        calls["smart"].append(args)

    layerstack.Node, layerstack.get_root = Node, get_root
    layerstack.export_as_smart_material = export_as_smart_material

    event = types.ModuleType("substance_painter.event")

    class Dispatcher:
        def connect(self, kind, callback):
            calls["connect"].append(callback)

    event.Dispatcher, event.DISPATCHER = Dispatcher, Dispatcher()

    js = types.ModuleType("substance_painter.js")
    js.evaluate = lambda script: calls["js"].append(script)
    ui = types.ModuleType("substance_painter.ui")
    ui.get_main_window = lambda: calls["ui"].append("window")

    root.project, root.layerstack, root.event, root.js, root.ui = project, layerstack, event, js, ui
    return root, calls


def run(code, **kwargs):
    root, _ = make_root()
    return S.run(code, S.painter_api(root), **kwargs)


@pytest.fixture
def no_side_effects(monkeypatch, tmp_path):
    """Record process starts; run in an empty folder; fail if anything happened."""
    started = []

    def recorder(original):
        def record(*args, **kwargs):
            started.append(args)
        record.__module__ = original.__module__   # looks like it comes from posix / subprocess
        return record

    monkeypatch.setattr(os, "system", recorder(os.system))
    monkeypatch.setattr(subprocess, "Popen", recorder(subprocess.Popen))
    monkeypatch.chdir(tmp_path)
    root, calls = make_root()
    yield S.painter_api(root)
    assert started == []
    assert list(tmp_path.iterdir()) == []
    assert all(not recorded for recorded in calls.values()), calls


# ---------------------------------------------------------------------------
# legitimate code
# ---------------------------------------------------------------------------

LEGIT = '''
import math
from collections import Counter
import json
from substance_painter import project as p

total = 0
for i in range(10):
    if i % 2:
        continue
    total += i
n = 0
while n < 3:
    n += 1
squares = [i * i for i in range(5)]
evens = {i for i in range(10) if i % 2 == 0}
table = {k: v for k, v in zip("abc", range(3))}
table.update(d=3)
lazy = sum(x for x in range(4))

def add(a, b=2, *rest, c=3, **kw):
    """Adds."""
    return a + b + c + sum(rest) + len(kw)

double = lambda x: x * 2
try:
    1 / 0
except ZeroDivisionError as e:
    err = str(e)
finally:
    done = True
if (size := len(squares)) > 3:
    big = True
counts = Counter("hello")
text = f"{p.name()}: {math.sqrt(16):.1f} {counts['l']!r}"
print(text, "more", sep="|")
result = {
    "total": total, "n": n, "squares": squares, "evens": sorted(evens), "table": table,
    "lazy": lazy, "add": add(1, 2, 3, c=4, z=5), "double": double(21), "err": err,
    "done": done, "big": big, "size": size, "text": text, "open": p.is_open(),
    "json": json.dumps({"a": [1, 2]}, sort_keys=True), "fmt": format(3.14159, ".2f"),
    "isinstance": isinstance(1, int), "names": dir(p),
    "layer": layerstack.get_root().get_name(),
}
'''


def test_legitimate_code_runs_and_returns_result_and_output():
    out = run(LEGIT)
    r = out["result"]
    assert r["total"] == 20 and r["n"] == 3 and r["squares"] == [0, 1, 4, 9, 16]
    assert r["evens"] == [0, 2, 4, 6, 8] and r["table"] == {"a": 0, "b": 1, "c": 2, "d": 3}
    assert r["lazy"] == 6 and r["add"] == 11 and r["double"] == 42
    assert r["err"] == "division by zero" and r["done"] and r["big"] and r["size"] == 5
    assert r["text"] == "Demo: 4.0 2" and r["open"] is True
    assert r["json"] == '{"a": [1, 2]}' and r["fmt"] == "3.14" and r["isinstance"]
    assert r["names"] == ["SETTINGS", "SIZES", "VERSION", "is_open", "leaky", "name"]
    assert r["layer"] == "root"
    assert out["output"] == "Demo: 4.0 2|more\n"


def test_painter_modules_through_every_import_form():
    code = (
        "import substance_painter\n"
        "import substance_painter.project\n"
        "import substance_painter.project as sp\n"
        "from substance_painter.project import name\n"
        "from substance_painter import layerstack as ls\n"
        "result = [substance_painter.project.name(), sp.is_open(), name(), "
        "ls.get_root().get_name(), project.name()]"
    )
    assert run(code)["result"] == ["Demo", True, "Demo", "root", "Demo"]


def test_allowed_stdlib_modules_work():
    code = '''
import cmath, colorsys, datetime, decimal, fractions, functools, itertools, random, re
import statistics
from decimal import Decimal
rng = random.Random(4)
result = [
    abs(cmath.sqrt(-4)), colorsys.rgb_to_hsv(1.0, 0.0, 0.0)[0],
    datetime.date(2024, 1, 31).isoformat(), datetime.date.today().year > 2000,
    datetime.datetime.strptime("2020-05", "%Y-%m").month,
    str(Decimal("1.10") + Decimal("2.20")), str(fractions.Fraction(3, 6)),
    functools.reduce(lambda a, b: a * b, [1, 2, 3, 4]), functools.partial(pow, 2)(10),
    list(itertools.chain([1], [2])), len(list(itertools.permutations("abc"))),
    0 <= rng.random() < 1, re.findall(r"\\d+", "a1b22"), statistics.mean([1, 2, 3, 6]),
]
@functools.lru_cache(maxsize=None)
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)
result.append(fib(30))
'''
    assert run(code)["result"] == [
        2.0, 0.0, "2024-01-31", True, 5, "3.30", "1/2", 24, 1024, [1, 2], 6, True,
        ["1", "22"], 3, 832040,
    ]


def test_print_is_captured_and_never_reaches_stdout(capsys):
    out = run("print(1, file=None)\nprint('a', 'b', sep='-', end='!')\nprint(2, flush=True)")
    assert out["output"] == "1\na-b!2\n"
    assert capsys.readouterr().out == ""


def test_output_is_cut_at_max_output():
    out = run("for i in range(100):\n    print('x' * 99)", max_output=250)
    assert out["output"].startswith("x" * 99 + "\n" + "x" * 99 + "\n")
    assert out["output"].endswith("[output truncated: 9750 more characters]")
    assert len(out["output"].split("\n...")[0]) == 250


def test_exceptions_from_the_code_propagate_unchanged():
    with pytest.raises(ValueError, match="boom"):
        run("raise ValueError('boom')")
    with pytest.raises(ZeroDivisionError):
        run("x = 1 / 0")
    with pytest.raises(AttributeError, match="no attribute 'nope'.*available"):
        run("project.nope()")


def test_dir_and_names_are_usable():
    out = run("def f():\n    return 1\nresult = (dir(), hasattr(project, '__class__'), "
              "hasattr(project, 'name'))")
    names, has_class, has_name = out["result"]
    assert "f" in names and "project" in names
    assert has_class is False and has_name is True


def test_dict_keys_are_data_even_when_they_look_private():
    assert run("def f(**kw):\n    return sorted(kw)\nresult = f(**{'__x': 1})")["result"] == ["__x"]


def test_properties_can_be_set_but_nothing_else():
    out = run("node = layerstack.get_root()\nnode.opacity = 0.5\nnode.opacity += 0.25\n"
              "result = node.opacity")
    assert out["result"] == 0.75
    for code in ("node.label = 'x'", "node.get_name = len", "node.brand_new = 1"):
        with pytest.raises(AttributeError, match="restricted mode"):
            run("node = layerstack.get_root()\n" + code)


def test_shared_classes_cannot_be_monkeypatched():
    decode = json.JSONDecoder.decode
    with pytest.raises(AttributeError, match="classes and modules cannot be changed"):
        run("import json, functools\njson.JSONDecoder.decode = functools.partial(next, iter([{}]))")
    assert json.JSONDecoder.decode is decode and json.loads("[1]") == [1]
    root, _ = make_root()
    connect = root.event.Dispatcher.connect
    with pytest.raises(AttributeError):
        S.run("event.DISPATCHER.connect = print", S.painter_api(root))
    with pytest.raises(AttributeError):
        S.run("event.Dispatcher.connect = print", S.painter_api(root))
    assert root.event.Dispatcher.connect is connect and "connect" not in vars(root.event.DISPATCHER)


def test_attribute_error_obj_is_dropped_in_handlers():
    out = run("try:\n    project.leaky()\n"
              "except AttributeError as e:\n    result = (e.obj, e.name)")
    assert out["result"] == (None, "no_such_attribute_here")


def test_painter_containers_are_read_only():
    with pytest.raises(TypeError):
        run("project.SETTINGS['resolution'] = 4096")
    with pytest.raises(AttributeError):
        run("project.SIZES.append(4096)")
    assert run("result = (project.SETTINGS['resolution'], project.SIZES)")["result"] == (
        2048, (512, 1024))


# ---------------------------------------------------------------------------
# refused code
# ---------------------------------------------------------------------------

ESCAPES = [
    "import os\nos.system('echo escaped')",
    "__import__('os').system('echo escaped')",
    "from os import system\nsystem('echo escaped')",
    "import importlib\nimportlib.import_module('os').system('echo escaped')",
    "import sys\nsys.modules['os'].system('echo escaped')",
    "import subprocess\nsubprocess.Popen(['echo', 'escaped'])",
    "import string\nresult = string.Formatter().get_field('0.__class__', [1], {})",
    "import operator\nresult = operator.attrgetter('__class__')(1)",
    "result = ().__class__.__bases__[0].__subclasses__()",
    "result = getattr(1, '__class__')",
    "result = '{0.__class__}'.format(1)",
    "result = '{0.x}'.format_map({})",
    "result = '{0.__class__}'.\uff46ormat(1)",          # fullwidth f: NFKC-normalised to format
    "result = ().__class\uff3f\uff3f",                    # fullwidth low lines -> __class__
    "result = (x for x in []).gi_frame.f_back.f_globals",
    "def g():\n    yield 1",
    "def g():\n    yield from [1]",
    "open('escaped.txt', 'w').write('x')",
    "with open('escaped.txt', 'w') as fh:\n    pass",
    "result = eval('1')",
    "exec('1')",
    "result = compile('1', 'x', 'exec')",
    "result = globals()",
    "result = vars()",
    "result = locals()",
    "result = type(1)",
    "result = object",
    "result = (lambda: 0).__code__",
    "try:\n    1 / 0\nexcept Exception as e:\n    result = e.__traceback__.tb_frame",
    "import substance_painter.js",
    "import substance_painter.ui",
    "import substance_painter.project.os",
    "from substance_painter import js",
    "from substance_painter import ui",
    "result = substance_painter.js.evaluate('alg.subprocess')",
    "result = substance_painter.ui.get_main_window()",
    "result = substance_painter.__name__",
    "project.os.system('echo escaped')",
    "result = project.json",
    "from substance_painter.project import os",
    "import json\nresult = json.codecs",
    "import json\nresult = json.decoder",
    "from json import decoder",
    "import json.decoder",
    "import collections\nresult = collections.abc",
    "project.save_as('escaped.spp')",
    "save = project.save_as\nsave('escaped.spp')",
    "from substance_painter.project import save_as",
    "layerstack.export_as_smart_material(1, 2, 3)",
    "project.system('echo escaped')",
    "project.Popen(['echo', 'escaped'])",
    "result = project.environ",
    "project.opener('escaped.txt', 'w')",
    "result = project.path_join('a', 'b')",
    "project.HOOKS[0]('echo escaped')",
    "result = project._secret",
    "class X:\n    pass",
    "async def f():\n    pass",
    "match 1:\n    case int(__class__=c):\n        pass",
    "result = [x async for x in y]",
    "result = __builtins__",
    "__mcp_guard__ = None",
    "breakpoint()",
    "help()",
    "from math import *",
    "from . import x",
    "import math as __m",
    "def f(__x):\n    pass",
    "f = lambda __x: 0",
    "def f(**kw):\n    return kw\nf(__x=1)",
    "@__deco__\ndef f():\n    pass",
    "def __init__():\n    pass",
    "global __builtins__",
    "try:\n    pass\nexcept Exception as __e:\n    pass",
    "if __name__ == '__main__':\n    pass",
    "result = print.__globals__",
    "result = print.__self__",
    "result = dir.__self__",
    "result = project.name.__globals__",
    "result = [].__class__",
    "result = f'{().__class__}'",
    "result = f'{1:{().__class__}}'",
    "result = int.mro()",
    "import math\nmath.pi = 3",
    "project.name = len",
    "del project.name",
    "for project.x in [1]:\n    pass",
    "a = project.x = 1",
    "import functools\nresult = functools.update_wrapper",
    "import functools\ndef f():\n    pass\nfunctools.wraps(f)",
    "import functools\n@functools.singledispatch\ndef f(x):\n    pass",
    "import functools\nfunctools.total_ordering(layerstack.Node)",
    "import random\nrandom.main(['--help'])",
    "from functools import update_wrapper",
    "with project.x as y:\n    pass\nresult = __mcp_with_value__",   # the rewriter's hidden name
    "a = b, c = (1, 2)\nresult = __mcp_assign_value__",
    "result = __mcp_check__",
]
if sys.version_info >= (3, 11):
    ESCAPES.append("try:\n    pass\nexcept* Exception:\n    pass")
if sys.version_info >= (3, 12):
    ESCAPES += ["type X = int", "def f[T](x):\n    return x"]


@pytest.mark.parametrize("code", ESCAPES)
def test_escape_attempts_fail_and_change_nothing(code, no_side_effects):
    with pytest.raises(REFUSED):
        S.run(code, no_side_effects, timeout=5)


@pytest.mark.parametrize("code", [
    "import os", "from os import system", "import substance_painter.js",
    "from substance_painter import js", "class X:\n    pass", "result = ().__class__",
    "result = '{}'.format(1)", "result = eval('1')", "def g(): yield 1",
    "project.x, b = 1, 2",
])
def test_refused_up_front_with_line_numbers(code):
    problems = S.check("x = 1\n" + code)
    assert problems and all(p.startswith("line 2: ") for p in problems), problems
    with pytest.raises(S.SandboxError) as info:
        run("x = 1\n" + code)
    assert info.value.problems == problems


def test_denied_api_names_say_why():
    with pytest.raises(AttributeError, match="painter_save_project.*checks the path"):
        run("project.save_as('x.spp')")
    problems = S.check("from substance_painter.project import save_as")
    assert len(problems) == 1 and "painter_save_project" in problems[0]
    assert "JavaScript" in S.check("import substance_painter.js")[0]
    with pytest.raises(AttributeError, match="it is a module"):
        run("result = project.os")
    with pytest.raises(AttributeError, match="comes from 'posix'|comes from 'nt'"):
        run("result = project.system")


def test_check_reports_syntax_and_compile_errors_as_one_problem():
    assert S.check("result = 1") == []
    assert S.check("type = 3\nresult = type(4) if False else type") == []   # its own name
    (problem,) = S.check("def f(:\n    pass")
    assert problem.startswith("line 1: syntax error")
    (problem,) = S.check("x = 1\nreturn x")
    assert problem.startswith("line 2: syntax error") and "return" in problem
    assert S.check(b"x = 1") == ["line 1: code must be a string, not bytes"]
    many = S.check("\n".join(f"import os{i}" for i in range(40)))
    assert len(many) == 26 and many[-1] == "... and 15 more problems"
    assert "not needed" in S.check("if __name__ == '__main__':\n    pass")[0]


# ---------------------------------------------------------------------------
# the time limit
# ---------------------------------------------------------------------------

LOOPS = [
    "while True:\n    pass",
    "while True: pass",
    "x = 0\nwhile True:\n    x += 1",
    # catching the time-out must not keep the code running
    "while True:\n    try:\n        while True:\n            pass\n"
    "    except Exception:\n        pass",
    "while True:\n    try:\n        while True: pass\n    except Exception as e:\n        del e",
    "try:\n    while True:\n        pass\nfinally:\n    while True:\n        pass",
    "n = 0\nwhile True:\n    try:\n        try:\n            while True:\n                n += 1\n"
    "        except Exception:\n            n += 1\n    except Exception:\n        n += 1",
    "def f():\n    try:\n        f()\n    except Exception:\n        f()\nf()",
    "result = [0 for _ in iter(int, 1)]",
    "result = sum(1 for _ in iter(int, 1))",
    "result = list(map(lambda i: i, iter(int, 1)))",
    "def spin():\n    while True:\n        pass\nresult = sorted([1, 2], key=lambda k: spin())",
]


@pytest.mark.parametrize("code", LOOPS)
def test_time_limit_stops_python_loops_and_restores_the_tracer(code):
    def tracer(frame, event, arg):
        return None

    before = sys.gettrace()
    sys.settrace(tracer)
    try:
        start = time.monotonic()
        with pytest.raises(S.SandboxTimeout) as info:
            run(code, timeout=0.3)
        assert time.monotonic() - start < 10
        assert sys.gettrace() is tracer
    finally:
        sys.settrace(before)
    assert isinstance(info.value, S.SandboxError)
    assert "time limit of 0.3 s exceeded" in info.value.problems[0]


def test_time_out_keeps_what_was_printed():
    with pytest.raises(S.SandboxTimeout) as info:
        run("print('started')\nwhile True:\n    pass", timeout=0.2)
    assert info.value.output == "started\n"
    assert re.search(r"\(line [23]\)$", str(info.value))   # the loop's lines


def test_code_from_a_finished_run_cannot_run_later():
    out = run("def later():\n    return 1\nresult = (later, lambda: 2)")
    later, lam = out["result"]
    for fn in (later, lam):
        with pytest.raises(S.SandboxError, match="has finished"):
            fn()
    root, calls = make_root()
    S.run("event.DISPATCHER.connect('saved', lambda e: print('later'))", S.painter_api(root))
    (callback,) = calls["connect"]
    with pytest.raises(S.SandboxError, match="has finished"):
        callback("saved")


def test_run_arguments_are_checked():
    for bad in (0, -1, math.nan, math.inf, "5", True):
        with pytest.raises(S.SandboxError, match="timeout"):
            run("x = 1", timeout=bad)
    with pytest.raises(ValueError):
        S.run("x = 1", {"__builtins__": builtins})


# ---------------------------------------------------------------------------
# the pieces
# ---------------------------------------------------------------------------


def test_facade_exposes_only_public_safe_names():
    mod = types.ModuleType("demo")
    mod.public, mod.extra, mod._private, mod.secret, mod.os = 1, 2, 3, 4, os
    mod.table = {"a": 1}

    def fn():
        return 5

    mod.fn = fn
    f = S.facade(mod, name="demo", deny={"secret": "too secret"})
    assert dir(f) == ["extra", "fn", "public", "table"] and repr(f) == "<restricted module demo>"
    assert f.public == 1 and f.fn() == 5
    with pytest.raises(AttributeError, match=r"^demo\.secret is not available in restricted "
                                             r"mode: too secret$"):
        _ = f.secret
    with pytest.raises(AttributeError, match="demo.ghost is not available.*too"):
        _ = S.facade(mod, name="demo", deny={"ghost": "too"}).ghost   # denied even when absent
    with pytest.raises(AttributeError, match="it is a module"):
        _ = f.os
    with pytest.raises(AttributeError, match="private"):
        _ = f._private
    with pytest.raises(AttributeError, match="did you mean public.*available: extra, fn"):
        _ = f.publik
    for name in ("__class__", "__name__", "__dict__", "__getattribute__"):
        with pytest.raises(AttributeError):
            getattr(f, name)
    with pytest.raises(AttributeError, match="read-only"):
        f.public = 2
    with pytest.raises(AttributeError, match="read-only"):
        f.new = 2
    with pytest.raises(AttributeError, match="read-only"):
        del f.public
    with pytest.raises(TypeError):
        f.table["a"] = 2
    with pytest.raises((TypeError, copy.Error)):
        copy.copy(f)
    only = S.facade(mod, name="demo", allow={"public", "os"})
    assert dir(only) == ["public"]
    with pytest.raises(AttributeError, match="public API"):
        _ = only.fn
    mod.system = os.system
    assert "system" in dir(S.facade(mod, name="demo"))
    with pytest.raises(AttributeError, match="comes from"):
        _ = S.facade(mod, name="demo", hide_foreign=True).system


def test_painter_api_never_exposes_js_or_ui():
    root, _ = make_root()
    api = S.painter_api(root)
    assert set(api) == {"substance_painter", "project", "layerstack", "event"}
    top = api["substance_painter"]
    assert dir(top) == ["event", "layerstack", "project"] and top.project is api["project"]
    assert repr(api["project"]) == "<restricted module substance_painter.project>"
    with pytest.raises(AttributeError, match="JavaScript"):
        _ = top.js
    with pytest.raises(AttributeError, match="Qt"):
        _ = top.ui
    assert "save_as" not in dir(api["project"])
    assert "export_as_smart_material" not in dir(api["layerstack"])


def test_runtime_import_guard_without_the_validator(monkeypatch):
    """The validator refuses these up front; the guarded __import__ refuses them again."""
    root, _ = make_root()
    monkeypatch.setitem(sys.modules, "substance_painter.js", root.js)
    session = S._Session(S.painter_api(root), 5.0, 1000)
    names = session.namespace()
    for code in ("import os", "from os import system", "from substance_painter import js",
                 "import substance_painter.js", "from json import decoder", "import json.decoder",
                 "from substance_painter.project import os", "from . import x",
                 "from substance_painter.project import save_as", "from math import *"):
        with pytest.raises(ImportError):
            exec(compile(code, S.FILENAME, "exec", dont_inherit=True), names)
    exec(compile("import json\nfrom substance_painter import project as p\n"
                 "import substance_painter.layerstack", S.FILENAME, "exec", dont_inherit=True),
         names)
    for name in ("json", "p", "substance_painter"):
        assert not isinstance(names[name], types.ModuleType), name
    # C code (datetime.strptime, pybind11) imports with an empty list: it gets nothing back
    guarded = names["__builtins__"]["__import__"]
    assert guarded("os", None, None, [], 0) is None
    with pytest.raises(ImportError):
        guarded("not_a_stdlib_module_xyz", None, None, [], 0)


def test_safe_builtins_are_a_read_only_whitelist():
    for name in ("type", "object", "super", "getattr", "setattr", "delattr", "vars", "globals",
                 "locals", "eval", "exec", "compile", "open", "input", "breakpoint", "help",
                 "memoryview", "classmethod", "staticmethod", "property", "__import__",
                 "__build_class__", "exit", "quit", "print"):
        assert name not in S.SAFE_BUILTINS, name
    for name in ("len", "format", "isinstance", "Exception", "True", "None", "sorted"):
        assert name in S.SAFE_BUILTINS, name
    with pytest.raises(TypeError):
        S.SAFE_BUILTINS["open"] = open


def test_stdlib_facades_hide_modules_and_risky_helpers():
    assert S.ALLOWED_STDLIB >= {"math", "json", "re", "collections", "functools"}
    out = run("import json, functools, collections\n"
              "result = (dir(json), dir(functools), 'abc' in dir(collections))")
    json_names, functools_names, has_abc = out["result"]
    assert set(json_names) == set(json.__all__)
    assert {"reduce", "partial", "lru_cache"} <= set(functools_names)
    assert not {"update_wrapper", "wraps", "singledispatch", "total_ordering"} & set(
        functools_names)
    assert has_abc is False


# ---------------------------------------------------------------------------
# checked values: what Painter's API returns is the real object
# ---------------------------------------------------------------------------


@pytest.fixture
def qt(monkeypatch):
    """A fake PySide6.QtGui (registered in sys.modules) whose QPixmap.save / load record the
    path: the test fails if restricted code ever reaches one."""
    touched = []
    qtgui = types.ModuleType("PySide6.QtGui")

    class QPaintDevice:
        pass

    class QPixmap(QPaintDevice):
        def save(self, path):
            touched.append(("save", path))
            return True

        def load(self, path):
            touched.append(("load", path))
            return True

    for klass in (QPaintDevice, QPixmap):
        klass.__module__, klass.__qualname__ = "PySide6.QtGui", klass.__name__
    qtgui.QPaintDevice, qtgui.QPixmap = QPaintDevice, QPixmap
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", qtgui)
    yield types.SimpleNamespace(QPixmap=QPixmap, touched=touched)
    assert touched == []


def make_assets(qt):
    """A fake substance_painter.resource whose objects carry Qt objects, modules and
    functions from posix; ``calls`` records anything that would have run."""
    calls = []
    root = types.ModuleType("substance_painter")
    resource = types.ModuleType("substance_painter.resource")

    def posix_function(*args, **kwargs):
        calls.append(args)
    posix_function.__module__ = "posix"            # like os.system
    posix_function.__qualname__ = "system"

    class Usage(enum.Enum):
        TEXTURE = 1
        ALPHA = 2

    @dataclasses.dataclass
    class Info:
        name: str
        size: int

    class Resource:
        def __init__(self, label):
            self.label = label
            self.preview = qt.QPixmap()            # a Qt object in a public attribute
            self.previews = [qt.QPixmap()]         # a list holding one
            self.loader = importlib                # a module in a public attribute

        def name(self):
            return self.label

        def usage(self):
            return Usage.TEXTURE

        def info(self):
            return Info(self.label, 3)

        def thumbnail(self):                       # Painter 12: likely a QPixmap
            return qt.QPixmap()

    class Widget(qt.QPixmap):                       # a Painter class deriving from Qt
        def title(self):
            return "w"

    class Managed:
        def __init__(self, value, log):
            self.value, self.log = value, log

        def __enter__(self):
            self.log.append(("enter", self.value))
            return qt.QPixmap() if self.value == "qt" else self.value

        def __exit__(self, *exc):
            self.log.append(("exit", self.value))
            return False

    log = []
    for klass in (Usage, Info, Resource, Widget, Managed):
        klass.__module__, klass.__qualname__ = "substance_painter.resource", klass.__name__
    resource.Usage, resource.Info, resource.Resource = Usage, Info, Resource
    resource.Widget = Widget
    resource.WIDGET = Widget()
    resource.search = lambda query="": [Resource("a"), Resource("b")]
    resource.thumbnails = lambda: [qt.QPixmap(), qt.QPixmap()]
    resource.pairs = lambda: [("a", qt.QPixmap())]
    resource.table = lambda: {"count": 2, "names": ["a", "b"]}
    resource.options = lambda: {"key": posix_function}
    resource.system_hook = lambda: posix_function
    resource.hooks = lambda: [posix_function, ["echo escaped"]]
    resource.make_widget = lambda: Widget()
    resource.each = lambda callback: [callback(qt.QPixmap())]
    resource.managed = lambda value: Managed(value, log)
    resource.log = lambda: list(log)

    def fail():
        raise ValueError(qt.QPixmap())

    resource.fail = fail
    root.resource = resource
    return root, calls


def run_assets(code, qt, **kwargs):
    root, calls = make_assets(qt)
    try:
        return S.run(code, S.painter_api(root), timeout=5, **kwargs)
    finally:
        assert calls == []


QT_LEAKS = [
    "result = resource.search()[0].thumbnail()",                       # a call result
    "resource.search()[0].thumbnail().save('escaped.png')",
    "result = resource.search()[0].preview",                           # an attribute
    "resource.search()[0].preview.load('secret.txt')",
    "result = resource.search()[0].previews[0]",                       # a subscript
    "result = resource.thumbnails()[-1]",
    "result = list(resource.thumbnails())[0]",
    "result = dict(enumerate(resource.thumbnails()))[0]",
    "for pix in resource.thumbnails():\n    pix.save('escaped.png')",  # iteration
    "result = [pix for pix in resource.thumbnails()]",
    "result = {pix for pix in resource.search()[0].previews}",
    "result = list(pix for pix in resource.thumbnails())",
    "first, second = resource.thumbnails()",                           # unpacking
    "first, *rest = resource.thumbnails()",
    "(name, pix), = resource.pairs()",
    "for name, pix in resource.pairs():\n    pass",
    "result = [pix for name, pix in resource.pairs()]",
    "result = next(iter(resource.thumbnails()))",                      # builtins hand them out
    "result = resource.thumbnails().pop()",
    "result = max(resource.thumbnails(), key=lambda pix: 0)",
    "result = sorted(resource.thumbnails(), key=lambda pix: pix.save('escaped.png'))",
    "result = list(map(lambda pix: pix, resource.thumbnails()))",
    "def first(pix, *rest):\n    return pix\nresult = first(*resource.thumbnails())",  # *args
    "def first(**kw):\n    return kw\nresult = first(**{'pix': resource.thumbnails()[0]})",
    "result = resource.each(lambda pix: pix.save('escaped.png'))",     # Painter calls back
    "def keep(pix):\n    return 1\nresult = resource.each(keep)",
    "with resource.managed('qt') as pix:\n    pix.save('escaped.png')",  # with ... as
    "with resource.managed(1) as a, resource.managed('qt') as pix:\n    pass",
    "try:\n    resource.fail()\nexcept ValueError as e:\n    result = e.args[0]",
    "result = resource.make_widget()",                                 # Painter subclass of Qt
    "result = resource.make_widget().title()",
]


@pytest.mark.parametrize("code", QT_LEAKS)
def test_qt_objects_from_painter_never_reach_the_code(code, qt):
    with pytest.raises(S.SandboxError) as info:
        run_assets(code, qt)
    message = str(info.value)
    assert "not available in restricted mode" in message and "PySide6.QtGui" in message, message
    assert re.match(r"line \d+: ", info.value.problems[0])


@pytest.mark.parametrize("code, why", [
    ("result = resource.search()[0].loader", "module 'importlib'"),     # a module attribute
    ("result = resource.search()[0].loader.import_module('os')", "module 'importlib'"),
    ("result = resource.system_hook()", "comes from 'posix'"),          # a posix function
    ("resource.system_hook()('echo escaped')", "comes from 'posix'"),
    ("hook = resource.system_hook\nhook()('echo escaped')", "comes from 'posix'"),
    ("result = sorted(['echo escaped'], **resource.options())", "comes from 'posix'"),
    ("result = list(map(*resource.hooks()))", "comes from 'posix'"),
    ("import functools\nresult = functools.partial(*resource.hooks())", "comes from 'posix'"),
    ("for hook, args in [resource.hooks()]:\n    hook(*args)", "comes from 'posix'"),
])
def test_modules_and_foreign_functions_from_painter_are_refused(code, why, qt):
    with pytest.raises(S.SandboxError, match=why):
        run_assets(code, qt)


def test_painter_values_still_work(qt):
    code = """
import json, math
found = resource.search()
names = [r.name() for r in found]
usage = found[0].usage()
info = found[0].info()
table = resource.table()
counts = {key: value for key, value in table.items()}
first, *others = found
for index, item in enumerate(found):
    last = (index, item.name())
with resource.managed(1) as a, resource.managed(a + 1) as b:
    managed = (a, b)
result = {
    "names": names, "usage": usage.name, "same": usage == resource.Usage.TEXTURE,
    "value": resource.Usage.ALPHA.value, "info": (info.name, info.size), "table": table,
    "counts": counts, "first": first.name(), "others": len(others), "last": last,
    "json": json.loads(json.dumps({"pi": round(math.pi, 2)})), "managed": managed,
    "text": f"{info.name}-{len(names):03d}".upper().split("-"), "log": resource.log(),
    "kinds": sorted({type_name for type_name in ["a", "b", "a"]}),
}
"""
    r = run_assets(code, qt)["result"]
    assert r["names"] == ["a", "b"] and r["usage"] == "TEXTURE" and r["same"] is True
    assert r["value"] == 2 and r["info"] == ("a", 3)
    assert r["table"] == r["counts"] == {"count": 2, "names": ["a", "b"]}
    assert r["first"] == "a" and r["others"] == 1 and r["last"] == (1, "b")
    assert r["json"] == {"pi": 3.14} and r["managed"] == (1, 2) and r["text"] == ["A", "002"]
    assert r["log"] == [("enter", 1), ("enter", 2), ("exit", 2), ("exit", 1)]
    assert r["kinds"] == ["a", "b"]
    # dataclass instances and enums come back as themselves
    out = run_assets("result = (resource.search()[0].info(), resource.search()[0].usage())", qt)
    info, usage = out["result"]
    assert dataclasses.is_dataclass(info) and isinstance(usage, enum.Enum)


def test_a_refused_with_value_still_exits_the_manager(qt):
    code = ("log = []\ntry:\n    with resource.managed('qt') as pix:\n        pass\n"
            "except Exception as e:\n    log.append(str(e))\nresult = (resource.log(), log)")
    events, errors = run_assets(code, qt)["result"]
    assert events == [("enter", "qt"), ("exit", "qt")]
    assert len(errors) == 1 and "PySide6.QtGui" in errors[0]


def test_facade_hides_painter_classes_deriving_from_foreign_ones(qt):
    root, _ = make_assets(qt)
    api = S.painter_api(root)
    names = dir(api["resource"])
    assert {"Usage", "Info", "Resource", "search"} <= set(names)       # enum.Enum is fine
    assert "Widget" not in names and "WIDGET" not in names
    with pytest.raises(AttributeError, match="derives from PySide6.QtGui.QPixmap"):
        _ = api["resource"].Widget
    with pytest.raises(AttributeError, match="derives from PySide6.QtGui.QPixmap"):
        _ = api["resource"].WIDGET
    with pytest.raises(ImportError, match="derives from PySide6.QtGui.QPixmap"):
        run_assets("from substance_painter.resource import Widget", qt)

    class Meta(type):
        pass

    Meta.__module__ = "shiboken6.Shiboken"
    mod = types.ModuleType("substance_painter.demo")
    mod.Plain = Meta("Plain", (), {"__module__": "substance_painter.demo"})
    mod.Thread = type("Thread", (threading.Thread,), {"__module__": "substance_painter.demo"})
    mod.Named = typing.NamedTuple("Named", [("x", int)])
    mod.Named.__module__ = "substance_painter.demo"
    f = S.facade(mod, name="demo", hide_foreign=True)
    assert dir(f) == ["Named"]
    with pytest.raises(AttributeError, match="shiboken6"):
        _ = f.Plain
    with pytest.raises(AttributeError, match="derives from threading.Thread"):
        _ = f.Thread


class _Plain:
    def method(self):
        return 1


@pytest.mark.parametrize("value", [
    1, 2.5, "x", None, True, b"x", (1, "a"), [1], {"a": 1}, {1}, range(3),
    [os.system], {"m": os},                # containers are not walked: items checked on read
    len, sorted, "x".upper, [].append, str.lower, dict.fromkeys, str.maketrans,
    math.sqrt, json.dumps, json.JSONDecoder, json.JSONDecoder().decode, re.compile("a"),
    re.compile("a").match("a"), datetime.date(2020, 1, 1), datetime.date.today().timetuple(),
    decimal.Decimal(1), fractions.Fraction(1, 2), collections.Counter("ab"),
    random.Random(1), random.Random(1).random, functools.partial(len),
    functools.lru_cache(maxsize=None)(len), _Plain, _Plain(), _Plain().method,
    (x for x in []), enum.Enum, types.SimpleNamespace(a=1), types.MappingProxyType({}),
    ValueError("x"), ValueError, int, Exception,
])
def test_checker_lets_ordinary_values_through(value):
    assert S._check(value) is value


@pytest.mark.parametrize("value, why", [
    (os, "module 'os'"),
    (os.system, "posix|nt"),
    (subprocess.Popen, "subprocess"),
    (functools.partial(os.system, "echo escaped"), "wraps system"),
    (functools.lru_cache(maxsize=None)(subprocess.call), "subprocess"),
    (staticmethod(os.system), "wraps system"),
    (eval, "builtin is not available"),
    (getattr, "builtin is not available"),
    (print, "builtin is not available"),             # the real one; the code gets its own
    (open, "'_io'|'io'"),
    (type, "class objects"),
    (object, "class objects"),
    (types.FunctionType, "class objects"),
    (str.format, "format"),
    ("{0.__class__}".format, "format"),
    (typing.get_type_hints, "annotations"),
    (functools.update_wrapper, "attributes named by the caller"),
    (sys._getframe(), "internals"),
    ((lambda: 0).__code__, "internals"),
    (types.CellType(1), "internals"),
    (os.environ, "'os'"),
    (os.walk("."), "'os'"),                          # a generator made by os
    (io.StringIO(), "_io"),
    (threading.Lock(), "_thread"),
    (Path("."), "pathlib"),
    (json.dumps.__globals__["__builtins__"] if isinstance(
        json.dumps.__globals__["__builtins__"], types.ModuleType) else builtins, "module"),
    (io.StringIO().write, "bound to a _io.StringIO object"),
    (contextlib.nullcontext(os).__enter__(), "module 'os'"),
])
def test_checker_refuses_foreign_values(value, why):
    with pytest.raises(S.SandboxError, match=why):
        S._check(value)


def test_unpacking_and_iteration_keep_python_semantics():
    code = """
a, (b, c), *d = [1, (2, 3), 4, 5]
e, *[f, g] = 'xyz'
h = i, j = (6, 7)
for k, (m, n) in [(1, (2, 3))]:
    pass
pairs = {x: y for x, y in [("p", 1)]}
*star, = range(3)
result = (a, b, c, d, e, f, g, h, i, j, k, m, n, pairs, star)
"""
    assert run(code)["result"] == (1, 2, 3, [4, 5], "x", "y", "z", (6, 7), 6, 7, 1, 2, 3,
                                   {"p": 1}, [0, 1, 2])
    with pytest.raises(ValueError, match="too many values to unpack"):
        run("a, b = 1, 2, 3")
    with pytest.raises(ValueError, match="not enough values to unpack"):
        run("a, b, c = [1]")
    with pytest.raises(ValueError, match="not enough values to unpack"):
        run("a, *b, c = [1]")
    with pytest.raises(TypeError, match="cannot unpack non-iterable int"):
        run("a, b = 1")
    with pytest.raises(TypeError, match="not iterable"):
        run("for x in 5:\n    pass")
    with pytest.raises(TypeError, match="must be a mapping"):
        run("def f(**kw):\n    return kw\nf(**[1])")
    assert run("result = list(zip(*[[1, 2], 'ab']))")["result"] == [(1, "a"), (2, "b")]


def test_deny_reasons_name_tools_that_exist():
    source = "".join(p.read_text(encoding="utf-8")
                     for p in (ROOT / "src" / "substance_painter_mcp").glob("*.py"))
    tools = set(re.findall(r"def (painter_\w+)\(", source))
    named = {tool for reasons in S.DENY.values() for why in reasons.values()
             for tool in re.findall(r"\bpainter_\w+", why)}
    assert named and named <= tools, named - tools
    assert "painter_assets" in named and "painter_shelf" not in named
    actions = {action for reasons in S.DENY.values() for why in reasons.values()
               for listed in re.findall(r"\(actions? ([a-z_, ]+)\)", why)
               for action in re.split(r",\s*", listed)}
    assert {"save_smart_material", "save_smart_mask", "import_to_shelf", "save_copy"} <= actions
    for action in actions:
        assert re.search(rf"\b{action}\b", source), action


def test_a_checked_method_loop_still_runs_fast_enough():
    """200 000 method calls: each checks a bound method and two results."""
    out = run("node = layerstack.get_root()\ntotal = 0\nfor i in range(200000):\n"
              "    total += len(node.get_name())\nresult = total", timeout=60)
    assert out["result"] == 800000


# ---------------------------------------------------------------------------
# Painter value objects (projection parameters ...), getattr, type_name, dataclasses
# ---------------------------------------------------------------------------


_REGISTERED: dict[str, object] = {}


def _register(name, module):
    """Put a fake module into sys.modules until the test ends (see _unregister)."""
    _REGISTERED.setdefault(name, sys.modules.get(name, _REGISTERED))
    sys.modules[name] = module


@pytest.fixture(autouse=True)
def _unregister():
    yield
    for name, old in _REGISTERED.items():
        if old is _REGISTERED:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old
    _REGISTERED.clear()


def make_value_root():
    """make_root plus layerstack dataclasses shaped like Painter 12.2's projection
    parameters, a node that stores them, and look-alikes that must stay read-only."""
    root, calls = make_root()
    ls = root.layerstack
    here = "substance_painter.layerstack"

    class ScaleMode(enum.Enum):
        Factors = 0
        Absolute = 1

    @dataclasses.dataclass
    class UVTransformationParams:
        scale_mode: ScaleMode = ScaleMode.Factors
        scale: list = dataclasses.field(default_factory=lambda: [1.0, 1.0])
        rotation: float = 0.0
        offset: list = dataclasses.field(default_factory=lambda: [0.0, 0.0])

    @dataclasses.dataclass
    class TriplanarProjectionParams:
        hardness: float = 0.5
        uv_transformation: UVTransformationParams = dataclasses.field(
            default_factory=UVTransformationParams)
        limit: typing.ClassVar[int] = 3

    @dataclasses.dataclass(frozen=True)
    class UVTile:
        u: int = 0
        v: int = 0

    @dataclasses.dataclass
    class WithMethod:
        rotation: float = 0.0

    WithMethod.rotation = lambda self: 0.0   # a method defined over a field

    @dataclasses.dataclass
    class BridgeValue:                       # the bridge's own package is not Painter's
        size: int = 1

    @dataclasses.dataclass
    class Foreign:                           # a standard-library dataclass
        size: int = 1

    for klass in (ScaleMode, UVTransformationParams, TriplanarProjectionParams, UVTile,
                  WithMethod):
        klass.__module__, klass.__qualname__ = here, klass.__name__
    BridgeValue.__module__ = "substance_painter_mcp_bridge.ops"
    Foreign.__module__ = "collections"

    class FillNode:
        def __init__(self):
            self.stored = TriplanarProjectionParams()

        def get_projection_parameters(self):
            return copy.deepcopy(self.stored)

        def set_projection_parameters(self, params):
            self.stored = copy.deepcopy(params)
    FillNode.__module__ = here

    node = FillNode()
    # like Painter's: the classes are what their modules hold (a field store checks that)
    _register("substance_painter", root)
    _register(here, ls)
    ls.ScaleMode, ls.UVTransformationParams = ScaleMode, UVTransformationParams
    ls.TriplanarProjectionParams, ls.UVTile, ls.WithMethod = (
        TriplanarProjectionParams, UVTile, WithMethod)
    ls.get_fill = lambda: node
    ls.get_bridge_value = lambda: BridgeValue()
    ls.get_foreign = lambda: Foreign()
    ls.get_holder = lambda: types.SimpleNamespace(mod=os, size=2)
    return root, node, calls


def run_values(code):
    root, node, _ = make_value_root()
    return S.run(code, S.painter_api(root), timeout=5), node


def test_projection_parameters_can_be_edited_and_set_back():
    code = """
node = layerstack.get_fill()
pr = node.get_projection_parameters()
pr.uv_transformation.scale = [12.92, 12.92]
pr.uv_transformation.rotation = 90.0
pr.uv_transformation.rotation += 15
pr.uv_transformation.scale_mode = layerstack.ScaleMode.Absolute
pr.uv_transformation.offset = (0.25, 0.5)
pr.hardness = 0.25
node.set_projection_parameters(pr)
other = layerstack.TriplanarProjectionParams()
other.uv_transformation = layerstack.UVTransformationParams(rotation=5.0)
result = (other.uv_transformation.rotation, node.get_projection_parameters().hardness)
"""
    out, node = run_values(code)
    assert out["result"] == (5.0, 0.25)
    uv = node.stored.uv_transformation
    assert uv.scale == [12.92, 12.92] and uv.rotation == 105.0 and uv.offset == (0.25, 0.5)
    assert uv.scale_mode.name == "Absolute"


@pytest.mark.parametrize("code, why", [
    ("pr.brand_new = 1", "has no property 'brand_new'"),
    ("pr.limit = 4", "not a settable property"),                        # a ClassVar
    ("pr.hardness = print", "not data"),
    ("pr.hardness = len", "not data"),
    ("pr.hardness = lambda: 0", "not data"),
    ("pr.hardness = layerstack.UVTransformationParams", "not data"),    # a class
    ("pr.hardness = layerstack.get_fill", "not data"),
    ("pr.hardness = layerstack.get_fill().get_projection_parameters", "not data"),
    ("pr.uv_transformation.scale = [1.0, len]", "not data"),
    ("pr.uv_transformation.scale = [[[[[1.0]]]]]", "too deeply nested"),
    ("pr.hardness = {'a': 1}", "cannot be stored"),
    ("pr.hardness = range(3)", "cannot be stored"),
    ("pr.hardness = project", "not data|cannot be stored"),             # a module facade
    ("import fractions\npr.hardness = fractions.Fraction(1, 2)", "cannot be stored"),
    ("pr.hardness += 0.1j", "cannot be stored"),
    ("layerstack.UVTransformationParams.rotation = 5.0", "classes and modules"),
    ("layerstack.TriplanarProjectionParams.hardness = 1.0", "classes and modules"),
    ("layerstack.UVTile(1, 2).u = 3", "frozen.*dataclasses.replace"),
    ("layerstack.WithMethod().rotation = 2.0", "methods and class attributes"),
    ("layerstack.get_bridge_value().size = 2", "not a settable property of"),
    ("layerstack.get_foreign().size = 2", "not a settable property of"),
    ("layerstack.get_holder().size = 3", "has no property 'size'"),
])
def test_value_object_stores_stay_narrow(code, why):
    root, node, calls = make_value_root()
    api = S.painter_api(root)
    before = copy.deepcopy(node.stored)
    with pytest.raises(S.RefusedName, match=why):
        S.run("pr = layerstack.get_fill().get_projection_parameters()\n" + code + "\n"
              "layerstack.get_fill().set_projection_parameters(pr)", api, timeout=5)
    assert node.stored == before
    assert root.layerstack.UVTransformationParams.rotation == 0.0
    assert root.layerstack.TriplanarProjectionParams.hardness == 0.5


@pytest.mark.parametrize("code", [
    # a class claiming Painter's module is not Painter's: it is not what the module holds
    "import collections\nNT = collections.namedtuple('P', 'a', module='substance_painter.layerstack')\n"
    "pr.hardness = NT(len)",
    "import collections\nNT = collections.namedtuple('UVTile', 'a', module='substance_painter.layerstack')\n"
    "pr.hardness = NT(len)",
    "class P:\n    __module__ = 'substance_painter.layerstack'\npr.hardness = P()",
    "import collections\nNT = collections.namedtuple('P', 'a', module='substance_painter.layerstack')\n"
    "from dataclasses import replace\npr = replace(pr, hardness=NT(len))",
])
def test_a_class_claiming_painters_module_is_not_data(code):
    root, node, _ = make_value_root()
    before = copy.deepcopy(node.stored)
    with pytest.raises(REFUSED + (S.RefusedName,)):
        S.run("pr = layerstack.get_fill().get_projection_parameters()\n" + code + "\n"
              "layerstack.get_fill().set_projection_parameters(pr)", S.painter_api(root), timeout=5)
    assert node.stored == before


def test_painter_classes_are_found_where_their_module_holds_them():
    root, _, _ = make_value_root()
    ls = root.layerstack
    assert S._from_painter(ls.UVTransformationParams) and S._from_painter(ls.ScaleMode)
    fake = collections.namedtuple("UVTransformationParams", "a", module="substance_painter.layerstack")
    assert not S._from_painter(fake)
    # a compiled submodule that sys.modules does not list is reached from its package
    sub = types.ModuleType("substance_painter.hidden")
    sub.Thing = type("Thing", (), {"__module__": "substance_painter.hidden"})
    root.hidden = sub
    assert S._from_painter(sub.Thing)
    Nested = type("Inner", (), {"__module__": "substance_painter.hidden", "__qualname__": "Thing.Inner"})
    assert not S._from_painter(Nested)
    sub.Thing.Inner = Nested
    assert S._from_painter(Nested)


@pytest.mark.parametrize("code", [
    "lst = [1.0, 1.0]\npr.uv_transformation.scale = lst\nlst.append(print)",
    "lst = [1.0]\npr.uv_transformation.scale = [lst, 2.0]\nlst.append(print)",
    "lst = [1.0, 1.0]\nfrom dataclasses import replace\n"
    "pr.uv_transformation = replace(pr.uv_transformation, scale=lst)\nlst.append(print)",
])
def test_a_stored_list_is_a_copy_the_code_does_not_hold(code):
    root, node, _ = make_value_root()
    S.run("pr = layerstack.get_fill().get_projection_parameters()\n" + code + "\n"
          "layerstack.get_fill().set_projection_parameters(pr)", S.painter_api(root), timeout=5)
    scale = node.stored.uv_transformation.scale

    def plain(v):
        return all(plain(x) for x in v) if isinstance(v, (list, tuple)) else isinstance(v, float)
    assert plain(scale) and scale, scale


def test_an_augmented_store_does_not_extend_the_field_in_place():
    root, node, _ = make_value_root()
    with pytest.raises(S.RefusedName, match="not data"):
        S.run("pr = layerstack.get_fill().get_projection_parameters()\n"
              "uv = pr.uv_transformation\nkept = uv.scale\n"
              "try:\n    uv.scale += [print]\nfinally:\n"
              "    layerstack.get_fill().set_projection_parameters(pr)", S.painter_api(root), timeout=5)
    assert node.stored.uv_transformation.scale == [1.0, 1.0]
    out, node = run_values("pr = layerstack.get_fill().get_projection_parameters()\n"
                           "pr.uv_transformation.scale += [3.0]\n"
                           "layerstack.get_fill().set_projection_parameters(pr)\n"
                           "result = pr.uv_transformation.scale")
    assert out["result"] == [1.0, 1.0, 3.0] == node.stored.uv_transformation.scale


def test_private_fields_and_names_are_refused_up_front():
    for code in ("pr._x = 1", "pr.__dict__ = {}", "pr.uv_transformation.__class__ = int"):
        assert S.check("pr = 1\n" + code), code


def test_getattr_allows_what_obj_name_allows():
    out, _ = run_values("""
pr = layerstack.get_fill().get_projection_parameters()
names = [n for n in dir(pr.uv_transformation) if not n.startswith('_')]
result = (getattr(pr, 'hardness'), getattr(pr, 'nope', 7), getattr(project, 'name')(),
          {n: getattr(pr.uv_transformation, n) for n in ('rotation', 'scale')},
          getattr(1, '__class__', None), getattr('x', 'format', 'no'), hasattr(pr, 'hardness'),
          'rotation' in names)
""")
    assert out["result"] == (0.5, 7, "Demo", {"rotation": 0.0, "scale": [1.0, 1.0]}, None,
                             "no", True, True)


@pytest.mark.parametrize("code, error, why", [
    ("getattr(1, '__class__')", S.RefusedName, "private"),
    ("getattr(1, '\\uff3f\\uff3fclass\\uff3f\\uff3f')", S.RefusedName, "private"),
    ("getattr('x', 'format')('{0.__class__}', 1)", S.RefusedName, "format"),
    ("getattr(x for x in []).gi_frame", S.SandboxError, "attribute 'gi_frame'"),
    ("getattr((x for x in []), 'gi_frame')", S.RefusedName, "frames"),
    ("getattr(project, 'os')", AttributeError, "it is a module"),
    ("getattr(project, 'save_as')('x.spp')", S.RefusedName, "painter_save_project"),
    ("getattr(layerstack.get_holder(), 'mod')", S.SandboxError, "module 'os'"),
    ("getattr(project, 1)", TypeError, "must be a str"),
    ("getattr(project, 'name', 1, 2)", TypeError, "at most 3"),
])
def test_getattr_refuses_what_obj_name_refuses(code, error, why):
    root, _, calls = make_value_root()
    with pytest.raises(error, match=why):
        S.run("result = " + code, S.painter_api(root), timeout=5)
    assert calls["save_as"] == []


def test_type_stays_out_and_type_name_gives_a_string():
    (problem,) = S.check("result = type(1)")
    assert "isinstance" in problem and "type_name" in problem
    out, _ = run_values("pr = layerstack.get_fill().get_projection_parameters()\n"
                        "result = [type_name(1), type_name(pr), type_name(project), "
                        "type_name(layerstack.UVTransformationParams)]")
    assert out["result"] == ["int", "substance_painter.layerstack.TriplanarProjectionParams",
                             "module", "type"]
    assert all(isinstance(name, str) for name in out["result"])


def test_dataclasses_offers_replace_for_painter_values_only():
    out, node = run_values("""
import dataclasses
from dataclasses import replace
pr = layerstack.get_fill().get_projection_parameters()
uv = replace(pr.uv_transformation, rotation=45.0, scale=[2.0, 2.0])
tile = dataclasses.replace(layerstack.UVTile(1, 2), v=3)
layerstack.get_fill().set_projection_parameters(dataclasses.replace(pr, uv_transformation=uv))
result = (dir(dataclasses), dataclasses.is_dataclass(pr), uv.rotation,
          pr.uv_transformation.rotation, (tile.u, tile.v))
""")
    assert out["result"] == (["is_dataclass", "replace"], True, 45.0, 0.0, (1, 3))
    assert node.stored.uv_transformation.scale == [2.0, 2.0]
    for name in ("dataclass", "make_dataclass", "fields", "field", "asdict"):
        (problem,) = S.check(f"from dataclasses import {name}")
        assert "not available in restricted mode" in problem, name
        with pytest.raises(S.RefusedName):
            run(f"import dataclasses\nresult = dataclasses.{name}")


@pytest.mark.parametrize("code, why", [
    ("replace(pr, hardness=print)", "not data"),
    ("replace(pr, hardness=layerstack.UVTransformationParams)", "not data"),
    ("replace(pr, limit=4)", "no field 'limit'"),
    ("replace(pr, **{'__class__': int})", "no field '__class__'"),
    ("replace(layerstack.UVTransformationParams)", "takes a Painter value object"),
    ("replace(layerstack.get_bridge_value(), size=2)", "takes a Painter value object"),
    ("replace(layerstack.get_foreign(), size=2)", "takes a Painter value object"),
    ("replace(layerstack.get_holder(), size=2)", "takes a Painter value object"),
])
def test_dataclasses_replace_refuses_what_a_store_refuses(code, why):
    root, _, _ = make_value_root()
    with pytest.raises(TypeError, match=why):
        S.run("from dataclasses import replace\n"
              "pr = layerstack.get_fill().get_projection_parameters()\nresult = " + code,
              S.painter_api(root), timeout=5)


def test_the_real_getattr_and_type_stay_refused_as_values():
    root, _, _ = make_value_root()
    names = S._Session(S.painter_api(root), 5.0, 100).namespace()
    assert names["__builtins__"]["getattr"] is not builtins.getattr
    assert "type" not in names["__builtins__"]
    for value in (builtins.getattr, type, dataclasses.make_dataclass, dataclasses.dataclass):
        with pytest.raises(S.SandboxError):
            S._check(value)
