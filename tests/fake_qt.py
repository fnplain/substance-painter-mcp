"""A tiny widget toolkit with the parts of Qt that uipanel and displayops use, so the panel
driver can be tested without PySide6. Painter's own widget classes are modelled by their
class names (``Alg::Slider``) and child layout, as seen live on Painter 12.2.

``install(monkeypatch)`` points ``uipanel._qt`` at this module and returns the App, whose
``widgets`` list is what ``QApplication.allWidgets()`` returns.
"""
from __future__ import annotations

import types


class Signal:
    def __init__(self):
        self.slots = []
        self.emitted = []

    def connect(self, fn):
        self.slots.append(fn)

    def emit(self, *args):
        self.emitted.append(args)
        for fn in list(self.slots):
            fn(*args)


class ClickedSignal(Signal):
    """``clicked(bool checked = false)`` as PySide6 binds it: plain ``clicked`` is the
    no-argument overload, ``clicked[bool]`` the other; both reach the same listeners."""

    def emit(self, *args):
        if args:
            raise TypeError(f"clicked() only accepts 0 argument(s), {len(args)} given!")
        super().emit()

    def __getitem__(self, kind):
        if kind is not bool:
            raise KeyError(kind)
        return _BoolOverload(self)


class _BoolOverload:
    def __init__(self, sig):
        self._sig = sig

    def emit(self, checked):
        Signal.emit(self._sig, checked)


class _Meta:
    def __init__(self, name):
        self._name = name

    def className(self):
        return self._name


class App:
    widgets: list = []
    _inst = None

    @classmethod
    def allWidgets(cls):
        return list(cls.widgets)

    @classmethod
    def instance(cls):
        return cls._inst

    def processEvents(self, *a):
        pass


class QWidget:
    CLASS = "QWidget"

    def __init__(self, parent=None, name="", cls=None, enabled=True, visible=True, tip=""):
        self._parent = parent
        self._children = []
        self._name = name
        self._cls = cls or self.CLASS
        self._enabled = enabled
        self._visible = visible
        self._tip = tip
        self._actions = []
        if parent is not None:
            parent._children.append(self)
        App.widgets.append(self)

    def objectName(self):
        if getattr(self, "_deleted", False):
            raise RuntimeError("Internal C++ object (QWidget) already deleted.")
        return self._name

    def delete(self):
        """Painter destroying the widget: its wrapper goes stale."""
        self._deleted = True
        if self in App.widgets:
            App.widgets.remove(self)
        if self._parent is not None and self in self._parent._children:
            self._parent._children.remove(self)

    def metaObject(self):
        return _Meta(self._cls)

    def parentWidget(self):
        return self._parent

    def children(self):
        return list(self._children)

    def findChildren(self, kind, name=None):
        out = []
        for c in self._children:
            if isinstance(c, kind) and (name is None or c._name == name):
                out.append(c)
            out += c.findChildren(kind, name)
        return out

    def isEnabled(self):
        return self._enabled and (self._parent is None or self._parent.isEnabled())

    def setEnabled(self, on):
        self._enabled = bool(on)

    def isVisible(self):
        return self._visible

    def toolTip(self):
        return self._tip

    def windowTitle(self):
        return ""

    def actions(self):
        return list(self._actions)

    def property(self, name):
        return None


class QLabel(QWidget):
    CLASS = "QLabel"

    def __init__(self, parent=None, name="", text="", **kw):
        super().__init__(parent, name, **kw)
        self._text = text

    def text(self):
        return self._text


class QLineEdit(QLabel):
    CLASS = "QLineEdit"

    def setText(self, t):
        self._text = t


class QAbstractButton(QWidget):
    CLASS = "QAbstractButton"

    def __init__(self, parent=None, name="", text="", checkable=False, checked=False, **kw):
        super().__init__(parent, name, **kw)
        self._text = text
        self._checkable = checkable
        self._checked = checked
        self.toggled = Signal()
        self.clicked = Signal()

    def text(self):
        return self._text

    def isCheckable(self):
        return self._checkable

    def isChecked(self):
        return self._checked

    def setChecked(self, on):
        if self._checked != bool(on):
            self._checked = bool(on)
            self.toggled.emit(self._checked)

    def click(self):
        if not self.isEnabled():
            return
        if self._checkable:
            self.setChecked(not self._checked)
        self.clicked.emit(self._checked)


class QPushButton(QAbstractButton):
    CLASS = "QPushButton"


class QToolButton(QAbstractButton):
    CLASS = "QToolButton"


class QCheckBox(QAbstractButton):
    CLASS = "QCheckBox"

    def __init__(self, *a, **kw):
        kw.setdefault("checkable", True)
        super().__init__(*a, **kw)


class QRadioButton(QAbstractButton):
    CLASS = "QRadioButton"

    def __init__(self, *a, **kw):
        kw.setdefault("checkable", True)
        super().__init__(*a, **kw)

    def click(self):
        if not self.isEnabled() or self._checked:
            return
        for sib in self._parent._children:
            if isinstance(sib, QRadioButton) and sib is not self:
                sib.setChecked(False)
        self.setChecked(True)
        self.clicked.emit(True)


class QComboBox(QWidget):
    CLASS = "QComboBox"

    def __init__(self, parent=None, name="", items=(), current=0, **kw):
        super().__init__(parent, name, **kw)
        self._items = list(items)
        self._index = current
        self.currentIndexChanged = Signal()
        self.activated = Signal()

    def count(self):
        return len(self._items)

    def itemText(self, i):
        return self._items[i]

    def currentIndex(self):
        return self._index

    def currentText(self):
        return self._items[self._index] if self._items else ""

    def setCurrentIndex(self, i):
        if i != self._index:
            self._index = i
            self.currentIndexChanged.emit(i)


class QAbstractSpinBox(QWidget):
    CLASS = "QAbstractSpinBox"


class QSpinBox(QAbstractSpinBox):
    CLASS = "QSpinBox"

    def __init__(self, parent=None, name="", value=0, **kw):
        super().__init__(parent, name, **kw)
        self._value = value

    def value(self):
        return self._value

    def setValue(self, v):
        self._value = int(v)

    def text(self):
        return str(self._value)


class QGroupBox(QWidget):
    CLASS = "QGroupBox"

    def __init__(self, parent=None, name="", title="", checkable=False, checked=False, **kw):
        super().__init__(parent, name, **kw)
        self._title = title
        self._checkable = checkable
        self._checked = checked
        self.toggled = Signal()
        self.clicked = ClickedSignal()

    def title(self):
        return self._title

    def isCheckable(self):
        return self._checkable

    def isChecked(self):
        return self._checked

    def setChecked(self, on):
        if self._checked != bool(on):
            self._checked = bool(on)
            self.toggled.emit(self._checked)

    def isEnabled(self):
        return super().isEnabled()


class QDockWidget(QWidget):
    CLASS = "QDockWidget"

    def __init__(self, parent=None, name="", title="", **kw):
        super().__init__(parent, name, **kw)
        self._title = title

    def windowTitle(self):
        return self._title


class Action:
    def __init__(self, text="", name="", checkable=True, checked=False):
        self._text, self._name, self._checkable, self._checked = text, name, checkable, checked
        self.triggered = 0

    def text(self):
        return self._text

    def objectName(self):
        return self._name

    def isCheckable(self):
        return self._checkable

    def isChecked(self):
        return self._checked

    def trigger(self):
        self.triggered += 1
        if self._checkable:
            self._checked = not self._checked


# ---- Painter's own widgets ------------------------------------------------------------


class Slider(QWidget):
    """``Alg::Slider``: a header with QLabel "title" and QLineEdit "value"; setValue(float)."""

    CLASS = "Alg::Slider"

    def __init__(self, parent=None, name="", title="", value=0.0, lo=None, hi=None, **kw):
        super().__init__(parent, name, **kw)
        header = QWidget(QWidget(self), cls="Alg::SliderHeader")
        self._title = QLabel(header, "title", title)
        self._edit = QLineEdit(header, "value", f"{value:g}")
        QWidget(self, "slider_" + name, cls="Alg::InternalSlider")
        self._lo, self._hi = lo, hi

    def setValue(self, v):
        v = float(v)
        if self._lo is not None:
            v = max(self._lo, v)
        if self._hi is not None:
            v = min(self._hi, v)
        self._edit.setText(f"{v:g}")


def group(parent, title, name="GroupWidget", toggle=None, **kw):
    """``Alg::GroupWidget``: title bar (titleButton / titleLabel, optional "enable" switch)
    and a content frame; returns (group, content, switch)."""
    g = QWidget(parent, name, cls="Alg::GroupWidget", **kw)
    bar = QWidget(g, "groupTitle", cls="QFrame")
    QPushButton(bar, "titleButton", title)
    QLabel(bar, "titleLabel", title)
    switch = None
    if toggle is not None:
        switch = QToolButton(bar, "enable", checkable=True, checked=toggle)
    content = QWidget(g, "content", cls="QFrame", enabled=bool(toggle) if toggle is not None else True)
    if switch is not None:
        switch.toggled.connect(content.setEnabled)
    return g, content, switch


# ---- QtCore -------------------------------------------------------------------------------

QtCore = types.SimpleNamespace(
    Qt=types.SimpleNamespace(DirectConnection=0),
    QEventLoop=types.SimpleNamespace(AllEvents=0),
    Q_ARG=lambda kind, value: value,
    QMetaObject=types.SimpleNamespace(invokeMethod=lambda w, slot, conn, arg: getattr(w, slot)(arg)),
)

QtWidgets = types.SimpleNamespace(
    QApplication=App, QWidget=QWidget, QLabel=QLabel, QLineEdit=QLineEdit, QAbstractButton=QAbstractButton,
    QPushButton=QPushButton, QToolButton=QToolButton, QCheckBox=QCheckBox, QRadioButton=QRadioButton,
    QComboBox=QComboBox, QAbstractSpinBox=QAbstractSpinBox, QSpinBox=QSpinBox, QGroupBox=QGroupBox,
    QDockWidget=QDockWidget,
)


def install(monkeypatch):
    """Use this toolkit in uipanel (and everything that goes through it)."""
    from substance_painter_mcp_bridge import uipanel

    App.widgets = []
    App._inst = App()
    monkeypatch.setattr(uipanel, "_qt", lambda: (QtCore, QtWidgets))
    monkeypatch.setattr(uipanel, "_CACHE", {})
    return App
