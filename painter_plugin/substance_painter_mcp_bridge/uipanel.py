"""Painter's own panels as named controls, for settings that have no Python or JavaScript API.

Display Settings (environment exposure, rotation, blur, shadows, post effects, camera, render
settings), the paint tools' symmetry popup and similar panels are Qt widgets. This module
lists the controls of a panel by the label a person sees ("Environment Exposure (EV)",
"Vignette / Amount", "Shadows") and reads or sets them the way a click or a typed value
would, so Painter's own handlers run and its undo / project state stay consistent.

Seen live on Painter 12.2 (probe in the project's display-symmetry notes):
* sliders are ``Alg::Slider`` with a ``QLabel`` "title" and a ``QLineEdit`` "value" child, and
  a ``setValue(float)`` slot (the same path the brush toolbar uses);
* post-effect groups are ``Alg::GroupWidget`` with a checkable ``QToolButton`` "enable" in
  their title bar;
* combo boxes have their label as a sibling ``QLabel`` (``envSpace`` / ``envSpaceLabel``).
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from .registry import OpError

SLIDER = "Alg::Slider"
_SKIP_UNDER = ("QComboBoxPrivateContainer", "Alg::InternalSlider", "Alg::SliderHeader", "Alg::BoolWidget")


def _qt():
    from PySide6 import QtCore, QtWidgets

    return QtCore, QtWidgets


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _plain(text: str) -> str:
    """Label text without HTML or trailing colons."""
    t = re.sub(r"<[^>]+>", "", text or "").strip()
    return t[:-1].strip() if t.endswith(":") else t


def _alive(w: Any) -> bool:
    try:
        import shiboken6

        if not shiboken6.isValid(w):
            return False
    except ImportError:
        pass
    try:
        w.objectName()
        return True
    except RuntimeError:
        return False


def cls(w: Any) -> str:
    try:
        return w.metaObject().className()
    except RuntimeError:
        return "?"


def pump(ms: float) -> None:
    QtCore, QtWidgets = _qt()
    end = time.perf_counter() + ms / 1000.0
    app = QtWidgets.QApplication.instance()
    while True:
        app.processEvents(QtCore.QEventLoop.AllEvents, 5)
        if time.perf_counter() >= end:
            break
        time.sleep(0.002)


def live_widgets():
    _, QtWidgets = _qt()
    for w in QtWidgets.QApplication.allWidgets():
        if _alive(w):
            yield w


#: widgets found by a full scan, kept while they live. Painter has thousands of widgets and a
#: scan costs about half a second, so lookups of long-lived ones (docks, the symmetry menu,
#: viewport menus, tool buttons) go through here.
_CACHE: dict[str, Any] = {}


def _still(w: Any, match: Callable[[Any], bool]) -> bool:
    if w is None or not _alive(w):
        return False
    try:
        return bool(match(w))
    except RuntimeError:
        return False


def cached_widget(key: str, match: Callable[[Any], bool]) -> Any:
    """The first live widget for which ``match`` holds (None if there is none), remembered
    under ``key`` until Painter deletes it."""
    w = _CACHE.get(key)
    if _still(w, match):
        return w
    _CACHE.pop(key, None)
    for w in live_widgets():
        if _still(w, match):
            _CACHE[key] = w
            return w
    return None


def cached_action(key: str, match: Callable[[Any], bool]) -> Any:
    """The first action of any live widget for which ``match`` holds, remembered under
    ``key`` until Painter deletes it."""
    a = _CACHE.get(key)
    if _still(a, match):
        return a
    _CACHE.pop(key, None)
    for w in live_widgets():
        try:
            acts = list(w.actions())
        except RuntimeError:
            continue
        for a in acts:
            if _still(a, match):
                _CACHE[key] = a
                return a
    return None


def cached_widgets(key: str, match: Callable[[Any], bool]) -> list[Any]:
    """All live widgets for which ``match`` holds, remembered under ``key`` while every one
    of them lives (an empty result is not remembered)."""
    ws = _CACHE.get(key)
    if ws and all(_still(w, match) for w in ws):
        return list(ws)
    _CACHE.pop(key, None)
    ws = [w for w in live_widgets() if _still(w, match)]
    if ws:
        _CACHE[key] = ws
    return list(ws)


# ---------------------------------------------------------------------------
# controls
# ---------------------------------------------------------------------------


class Control:
    """One settable control: ``label`` as shown, ``path`` the group titles around it."""

    def __init__(self, widget: Any, kind: str, label: str, path: list[str]):
        self.widget = widget
        self.kind = kind            # slider | check | radio | combo | toggle | spin
        self.label = label
        self.path = path

    @property
    def key(self) -> str:
        return " / ".join(self.path + [self.label]) if self.path else self.label

    def enabled(self) -> bool:
        try:
            return bool(self.widget.isEnabled())
        except RuntimeError:
            return False

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"value": read(self), "kind": self.kind}
        if self.kind == "combo":
            out["options"] = options(self)
        if not self.enabled():
            out["enabled"] = False
        return out


def _group_title(w: Any) -> str | None:
    """Title of an Alg::GroupWidget / QGroupBox / parameters view, or None."""
    _, QtWidgets = _qt()
    c = cls(w)
    if c == "Alg::GroupWidget":
        # its own title bar only (a nested group has one too)
        for bar in w.children():
            if isinstance(bar, QtWidgets.QWidget) and bar.objectName() == "groupTitle":
                for child in bar.children():
                    if getattr(child, "objectName", lambda: "")() in ("titleButton", "titleLabel"):
                        t = child.text() if hasattr(child, "text") else ""
                        if t:
                            return _plain(t)
        return None
    if isinstance(w, QtWidgets.QGroupBox):
        return _plain(w.title()) or None
    return None


def _path(w: Any, root: Any) -> list[str]:
    out: list[str] = []
    p = w.parentWidget()
    while p is not None and p is not root:
        t = _group_title(p)
        if t and (not out or out[0] != t):
            out.insert(0, t)
        p = p.parentWidget()
    return out


def _sibling_label(w: Any) -> str:
    """The QLabel next to a combo box / spin box: same parent, nearest in child order; one
    level up when the control sits alone in a frame."""
    _, QtWidgets = _qt()
    node = w
    for _ in range(2):
        parent = node.parentWidget()
        if parent is None:
            return ""
        kids = [k for k in parent.children() if isinstance(k, QtWidgets.QWidget)]
        try:
            i = kids.index(node)
        except ValueError:
            return ""
        best = None
        for j, k in enumerate(kids):
            if isinstance(k, QtWidgets.QLabel) and _plain(k.text()) and not k.objectName().startswith("dropzone"):
                score = (abs(j - i), 0 if j < i else 1)
                stem = _norm(node.objectName())[:5]
                if stem and _norm(k.objectName()).startswith(stem):
                    score = (-1, 0)
                if best is None or score < best[0]:
                    best = (score, _plain(k.text()))
        if best is not None:
            return best[1]
        node = parent
    return ""


def _skip(w: Any, root: Any) -> bool:
    p = w.parentWidget()
    while p is not None and p is not root:
        if cls(p) in _SKIP_UNDER or cls(p) == SLIDER:
            return True
        p = p.parentWidget()
    return False


def controls(root: Any) -> list[Control]:
    """Every settable control under ``root``, in panel order."""
    _, QtWidgets = _qt()
    out: list[Control] = []
    for w in root.findChildren(QtWidgets.QWidget):
        if not _alive(w) or _skip(w, root):
            continue
        c = cls(w)
        name = w.objectName()
        if c == SLIDER or c.endswith("::Slider"):
            title = next((lab.text() for lab in w.findChildren(QtWidgets.QLabel) if lab.objectName() == "title"), "")
            label = _plain(title) or name
            out.append(Control(w, "slider", label.strip(), _path(w, root)))
        elif isinstance(w, QtWidgets.QComboBox):
            out.append(Control(w, "combo", _sibling_label(w) or name, _path(w, root)))
        elif isinstance(w, QtWidgets.QAbstractSpinBox) and not isinstance(w.parentWidget(), QtWidgets.QAbstractSpinBox):
            out.append(Control(w, "spin", _sibling_label(w) or name, _path(w, root)))
        elif isinstance(w, QtWidgets.QRadioButton):
            out.append(Control(w, "radio", _plain(w.text()) or name, _path(w, root)))
        elif isinstance(w, QtWidgets.QCheckBox):
            out.append(Control(w, "check", _plain(w.text()) or name, _path(w, root)))
        elif c == "Alg::BoolWidget":
            # Iray's on / off switches: a checkable tool button inside, label beside it
            inner = next((b for b in w.findChildren(QtWidgets.QToolButton) if b.isCheckable()), None)
            if inner is not None:
                out.append(Control(inner, "toggle", _sibling_label(w) or name, _path(w, root)))
        elif isinstance(w, QtWidgets.QPushButton) and w.isCheckable() and name not in ("titleButton", "iconButton"):
            out.append(Control(w, "check", _plain(w.text()) or name, _path(w, root)))
        elif isinstance(w, QtWidgets.QToolButton) and name == "enable" and w.isCheckable():
            # an effect group's on / off switch sits in the group's title bar
            group = w.parentWidget().parentWidget() if w.parentWidget() is not None else None
            title = _group_title(group) if group is not None else None
            path = _path(group, root) if group is not None else []
            out.append(Control(w, "toggle", title or name, path))
        elif isinstance(w, QtWidgets.QGroupBox) and w.isCheckable():
            out.append(Control(w, "check", _plain(w.title()) or name, _path(w, root)))
    return out


def snapshot(root: Any, include_disabled: bool = True) -> dict[str, Any]:
    """{key: value} for every control (disabled ones marked)."""
    out: dict[str, Any] = {}
    for c in controls(root):
        if not include_disabled and not c.enabled():
            continue
        try:
            d = c.describe()
        except Exception as exc:  # noqa: BLE001 - one odd widget must not hide the rest
            d = {"error": str(exc)}
        key = c.key
        n = 2
        while key in out:
            key = f"{c.key} ({n})"
            n += 1
        out[key] = d
    return out


def find(root: Any, key: str, kinds: tuple[str, ...] | None = None) -> Control:
    """A control by label, "Group / Label" path, or object name. Exact matches first, then a
    unique match on the end of the path, then a unique substring of the label."""
    cands = [c for c in controls(root) if kinds is None or c.kind in kinds]
    want = _norm(key)
    parts = [_norm(p) for p in re.split(r"\s*/\s*", key) if p.strip()]

    def pick(found: list[Control], how: str) -> Control | None:
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            enabled = [c for c in found if c.enabled()]
            if len(enabled) == 1:
                return enabled[0]
            raise OpError(f"{key!r} is ambiguous ({how}): " + "; ".join(c.key for c in found[:12])
                          + ". Use 'Group / Label'.", kind="bad_params")
        return None

    tests = [
        ("full path", lambda c: _norm(c.key) == want),
        ("label", lambda c: _norm(c.label) == want),
        ("object name", lambda c: _norm(c.widget.objectName()) == want),
        ("path end", lambda c: len(parts) > 1 and [_norm(p) for p in (c.path + [c.label])][-len(parts):] == parts),
        ("label contains", lambda c: want and want in _norm(c.label)),
    ]
    for how, test in tests:
        hit = pick([c for c in cands if test(c)], how)
        if hit is not None:
            return hit
    near = sorted({c.key for c in cands})
    raise OpError(f"No control {key!r} here. Controls: " + "; ".join(near[:80]), kind="bad_params")


# ---------------------------------------------------------------------------
# reading and writing
# ---------------------------------------------------------------------------


def _slider_text(w: Any) -> str | None:
    _, QtWidgets = _qt()
    for e in w.findChildren(QtWidgets.QLineEdit):
        if e.objectName() == "value":
            return e.text()
    return None


def _num(text: Any) -> Any:
    try:
        f = float(str(text).replace(",", "."))
    except (TypeError, ValueError):
        return text
    return int(f) if f.is_integer() and "." not in str(text) else f


def read(c: Control) -> Any:
    w = c.widget
    if c.kind == "slider":
        t = _slider_text(w)
        if t is None:
            try:
                return float(w.property("value"))
            except (TypeError, ValueError):
                return None
        return _num(t)
    if c.kind in ("check", "radio", "toggle"):
        return bool(w.isChecked())
    if c.kind == "combo":
        return w.currentText()
    if c.kind == "spin":
        return _num(w.text())
    return None


def options(c: Control) -> list[str]:
    w = c.widget
    return [w.itemText(i) for i in range(w.count()) if w.itemText(i)]


def _truthy(v: Any) -> bool:
    if isinstance(v, str):
        if _norm(v) in ("true", "on", "yes", "1", "enabled", "enable"):
            return True
        if _norm(v) in ("false", "off", "no", "0", "disabled", "disable"):
            return False
        raise OpError(f"Expected true / false, got {v!r}.", kind="bad_params")
    return bool(v)


def combo_index(c: Control, value: Any) -> int:
    opts = [c.widget.itemText(i) for i in range(c.widget.count())]
    want = _norm(value)
    for test in (lambda o: o == str(value), lambda o: _norm(o) == want,
                 lambda o: want and _norm(o).startswith(want), lambda o: want and want in _norm(o)):
        hits = [i for i, o in enumerate(opts) if o and test(o)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1 and test is not None:
            exact = [i for i in hits if _norm(opts[i]) == want]
            if len(exact) == 1:
                return exact[0]
    raise OpError(f"{c.key}: no option {value!r}. Options: {', '.join(o for o in opts if o)}", kind="bad_params")


def _emit_clicked(w: Any, checked: bool) -> None:
    """Emit a button's ``clicked`` as a real click would. PySide6 binds ``w.clicked`` to the
    no-argument overload ``clicked()`` (confirmed live: ``clicked.emit(True)`` raises), so
    ask for ``clicked(bool)`` and fall back to ``clicked()``."""
    try:
        w.clicked[bool].emit(checked)
    except (KeyError, IndexError, TypeError, AttributeError):
        w.clicked.emit()


def write(c: Control, value: Any, emit_activated: bool = True) -> Any:
    """Set a control as a person would and return the value it shows afterwards."""
    QtCore, QtWidgets = _qt()
    w = c.widget
    if not c.enabled():
        raise OpError(f"{c.key} is disabled in Painter right now"
                      + (" (turn its effect on first)" if c.path else "") + ".", kind="disabled")
    if c.kind == "slider":
        try:
            f = float(value)
        except (TypeError, ValueError) as exc:
            raise OpError(f"{c.key}: a number is expected, got {value!r}.", kind="bad_params") from exc
        QtCore.QMetaObject.invokeMethod(w, "setValue", QtCore.Qt.DirectConnection, QtCore.Q_ARG(float, f))
    elif c.kind in ("check", "toggle"):
        want = _truthy(value)
        if bool(w.isChecked()) != want:
            if isinstance(w, QtWidgets.QGroupBox):
                # a checkable group box has no click(): set it, then tell click listeners too
                w.setChecked(want)
                _emit_clicked(w, want)
            else:
                w.click()
    elif c.kind == "radio":
        if not _truthy(value):
            raise OpError(f"{c.key} is one of a set of choices: pick the one you want instead.",
                          kind="bad_params")
        if not w.isChecked():
            w.click()
    elif c.kind == "combo":
        i = combo_index(c, value)
        if w.currentIndex() != i:
            w.setCurrentIndex(i)
            if emit_activated:
                # Painter connects some combos to the user-only "activated" signal
                w.activated.emit(i)
    elif c.kind == "spin":
        w.setValue(type(w.value())(value))
    else:
        raise OpError(f"{c.key}: cannot set a {c.kind}.", kind="bad_params")
    pump(60)
    return read(c)


def set_many(root: Any, values: dict[str, Any], *, emit_activated: bool = True) -> dict[str, Any]:
    """Set several controls by label. Switches turned on go first and switches turned off go
    last, and a control that is disabled until another one in the same call is set (an
    effect's slider until the effect is on) is retried after the rest. Every value is read
    back; a mismatch is reported, not hidden."""
    if not isinstance(values, dict) or not values:
        raise OpError("settings: {label: value, ...}.", kind="bad_params")
    resolved = [(k, v, find(root, k)) for k, v in values.items()]

    def order(t: tuple[str, Any, Control]) -> tuple[int, int]:
        # switches turned on first, outermost first (they enable what is inside them);
        # switches turned off last, innermost first
        depth = len(t[2].path)
        if t[2].kind not in ("toggle", "check"):
            return (1, 0)
        try:
            return (0, depth) if _truthy(t[1]) else (2, -depth)
        except OpError:
            return (1, 0)

    resolved.sort(key=order)
    done: dict[str, Any] = {}
    mismatched: dict[str, Any] = {}
    pending = resolved
    results: list[tuple[Any, Any, Control]] = []
    while pending:
        waiting = []
        for key, value, c in pending:
            try:
                got = write(c, value, emit_activated=emit_activated)
            except OpError as exc:
                if exc.kind != "disabled":
                    raise
                waiting.append((key, value, c, exc))
                continue
            results.append((value, got, c))
        if len(waiting) == len(pending):
            raise waiting[0][3]
        pending = [(k, v, c) for k, v, c, _ in waiting]
    for value, got, c in results:
        done[c.key] = got
        if c.kind == "slider" and isinstance(got, (int, float)):
            if abs(float(got) - float(value)) > max(1e-3, abs(float(value)) * 1e-3):
                mismatched[c.key] = {"asked": value, "now": got}
        elif c.kind in ("check", "toggle") and got != _truthy(value):
            mismatched[c.key] = {"asked": value, "now": got}
    out: dict[str, Any] = {"set": done}
    if mismatched:
        out["clamped_or_refused"] = mismatched
    return out


# ---------------------------------------------------------------------------
# panels
# ---------------------------------------------------------------------------


def dock(object_name: str | None = None, title: str | None = None) -> Any:
    """A dock widget by object name or window title (None when Painter has not built it)."""
    _, QtWidgets = _qt()

    def match(w: Any) -> bool:
        if not isinstance(w, QtWidgets.QDockWidget):
            return False
        return bool((object_name and w.objectName() == object_name)
                    or (title and _norm(w.windowTitle()) == _norm(title)))

    return cached_widget(f"dock:{object_name}:{title}", match)


def toggle_action(text: str) -> Any:
    """The checkable window-menu action that shows a dock ("Display Settings")."""
    return cached_action(f"toggle:{_norm(text)}", lambda a: _norm(a.text()) == _norm(text) and a.isCheckable())


def ensure_dock(object_name: str, title: str) -> Any:
    """The dock, building it once if Painter has not yet (showing and hiding it again)."""
    d = dock(object_name, title)
    if d is not None:
        return d
    act = toggle_action(title)
    if act is None:
        raise OpError(f"Painter's {title!r} window was not found in this build.", kind="not_available")
    was = act.isChecked()
    if not was:
        act.trigger()
        pump(300)
    d = dock(object_name, title)
    if not was and act.isChecked():
        act.trigger()
        pump(100)
    if d is None:
        raise OpError(f"Painter's {title!r} window did not build.", kind="not_available")
    return d
