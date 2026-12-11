"""Background-safe window capture (Windows): Painter can be covered or minimised.

A screen grab reads whatever is on screen at the window's place, so a covered Painter gave
another application's pixels (privacy) and a minimised one gave nothing. ``PrintWindow``
with ``PW_RENDERFULLCONTENT`` asks the window itself to render into our bitmap, which works
for covered windows, including GPU-drawn ones, on Windows 8.1 and later. A minimised window
is not drawn at all; ``behind()`` restores it without activating it at the bottom of the
z-order for the capture and minimises it again afterwards, so the person's own windows stay
in front.

Nothing here falls back to reading the screen: callers do that only after checking that no
other window covers Painter (views._covered).
"""
from __future__ import annotations

import contextlib
import sys
from typing import Any

PW_RENDERFULLCONTENT = 2


def available() -> bool:
    return sys.platform == "win32"


def _api():
    import ctypes
    from ctypes import wintypes

    u, g = ctypes.windll.user32, ctypes.windll.gdi32
    u.GetAncestor.restype = wintypes.HWND
    u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.c_uint]
    u.GetDC.restype = wintypes.HDC
    u.GetDC.argtypes = [wintypes.HWND]
    u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    u.IsIconic.argtypes = [wintypes.HWND]
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    g.CreateCompatibleDC.restype = wintypes.HDC
    g.CreateCompatibleDC.argtypes = [wintypes.HDC]
    g.CreateDIBSection.restype = wintypes.HBITMAP
    g.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, ctypes.c_uint,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    g.SelectObject.restype = wintypes.HGDIOBJ
    g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    g.DeleteDC.argtypes = [wintypes.HDC]
    return ctypes, wintypes, u, g


def top_hwnd(widget) -> int:
    ctypes, wintypes, u, _ = _api()
    return u.GetAncestor(wintypes.HWND(int(widget.window().winId())), 2)


def crop_box(win_rect, client_origin, widget_offset, widget_size, ratio: float):
    """Where a child widget lies in a PrintWindow bitmap (which starts at the window rect,
    frame included), in device pixels. All inputs are plain numbers so this is testable:
    win_rect (left, top, right, bottom) and client_origin (x, y) in device pixels,
    widget_offset / widget_size in Qt's logical pixels relative to the window's client area."""
    x = int(round(client_origin[0] - win_rect[0] + widget_offset[0] * ratio))
    y = int(round(client_origin[1] - win_rect[1] + widget_offset[1] * ratio))
    w = int(round(widget_size[0] * ratio))
    h = int(round(widget_size[1] * ratio))
    W, H = win_rect[2] - win_rect[0], win_rect[3] - win_rect[1]
    x0, y0 = max(0, min(x, W)), max(0, min(y, H))
    return x0, y0, max(0, min(x + w, W) - x0), max(0, min(y + h, H) - y0)


def looks_blank(img, step: int = 16) -> bool:
    """A failed PrintWindow gives a black (or one-colour) bitmap."""
    from . import pixels

    W, H = img.width(), img.height()
    if W < 4 or H < 4:
        return True
    b, bpl = pixels.rgb_bytes(img)
    seen = set()
    for y in range(0, H, max(1, H // step)):
        for x in range(0, W, max(1, W // step)):
            o = y * bpl + 3 * x
            seen.add((b[o] // 16, b[o + 1] // 16, b[o + 2] // 16))
            if len(seen) > 3:
                return False
    return True


def window_image(widget):
    """The whole top-level window as Windows renders it, covered or not; None if it fails."""
    if not available():
        return None
    from PySide6 import QtGui

    ctypes, wintypes, u, g = _api()
    hwnd = top_hwnd(widget)
    if u.IsIconic(hwnd):
        return None          # a minimised window renders only its 160x28 caption stub: use behind()
    r = wintypes.RECT()
    if not u.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    W, H = r.right - r.left, r.bottom - r.top
    if W <= 0 or H <= 0:
        return None

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    bi = BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.biWidth, bi.biHeight, bi.biPlanes, bi.biBitCount = W, -H, 1, 32   # top-down BGRA
    screen_dc = u.GetDC(None)
    mem = g.CreateCompatibleDC(screen_dc)
    bits = ctypes.c_void_p()
    bmp = g.CreateDIBSection(screen_dc, ctypes.byref(bi), 0, ctypes.byref(bits), None, 0)
    if not bmp or not bits:
        g.DeleteDC(mem)
        u.ReleaseDC(None, screen_dc)
        return None
    old = g.SelectObject(mem, bmp)
    try:
        ok = u.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT)
        if not ok:
            return None
        # copy our own GDI bitmap into Python bytes before Qt sees it (no shared memory)
        data = ctypes.string_at(bits, W * H * 4)
    finally:
        g.SelectObject(mem, old)
        g.DeleteObject(bmp)
        g.DeleteDC(mem)
        u.ReleaseDC(None, screen_dc)
    img = QtGui.QImage(data, W, H, W * 4, QtGui.QImage.Format_RGB32).copy()
    return img


def widget_image(widget):
    """Just ``widget`` cut out of window_image, or None when the capture failed or is blank."""
    if not available():
        return None
    ctypes, wintypes, u, _ = _api()
    whole = window_image(widget)
    if whole is None:
        return None
    hwnd = top_hwnd(widget)
    r = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    p = wintypes.POINT(0, 0)
    u.ClientToScreen(hwnd, ctypes.byref(p))
    top = widget.window()
    off = widget.mapTo(top, widget.rect().topLeft()) if widget is not top else None
    ox, oy = (off.x(), off.y()) if off is not None else (0, 0)
    x, y, w, h = crop_box((r.left, r.top, r.right, r.bottom), (p.x, p.y), (ox, oy),
                          (widget.width(), widget.height()), float(widget.devicePixelRatioF()))
    if w < 4 or h < 4:
        return None
    img = whole.copy(x, y, w, h)
    if (w, h) != (widget.width(), widget.height()):
        from PySide6 import QtCore

        img = img.scaled(widget.width(), widget.height(), QtCore.Qt.IgnoreAspectRatio,
                         QtCore.Qt.SmoothTransformation)
    return None if looks_blank(img) else img


@contextlib.contextmanager
def behind(widget, pump: Any = None, settle_ms: float = 400):
    """If Painter is minimised, restore it for the duration without activating it and at the
    bottom of the z-order (behind the person's windows), then minimise it again."""
    if not available():
        yield False
        return
    ctypes, wintypes, u, _ = _api()
    u.GetForegroundWindow.restype = wintypes.HWND
    u.SetForegroundWindow.argtypes = [wintypes.HWND]
    hwnd = top_hwnd(widget)
    was_min = bool(u.IsIconic(hwnd))
    fg = u.GetForegroundWindow()
    if was_min:
        SW_SHOWNOACTIVATE, HWND_BOTTOM = 4, 1
        u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        u.SetWindowPos(hwnd, wintypes.HWND(HWND_BOTTOM), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        if pump:
            pump(settle_ms)
    try:
        yield was_min
    finally:
        if was_min:
            u.ShowWindow(hwnd, 7)    # SW_SHOWMINNOACTIVE
            # never keep the keyboard: give the foreground back to the person's window
            if fg and fg != hwnd and u.GetForegroundWindow() != fg:
                u.SetForegroundWindow(fg)


@contextlib.contextmanager
def hud_hidden(viewer, max_share: float = 0.25):
    """Hide Painter's overlay widgets drawn over the 3D view (colour-profile and channel
    dropdowns, P17) for a capture, then show them again. Overlays are visible widgets of
    the window, other than the viewer and its ancestors, lying inside the viewer's rect
    and smaller than ``max_share`` of it. Yields the hidden widgets' descriptions."""
    from PySide6 import QtWidgets

    top = viewer.window()
    vr = viewer.rect().translated(viewer.mapTo(top, viewer.rect().topLeft()))
    anc = set()
    w = viewer
    while w is not None:
        anc.add(id(w))
        w = w.parentWidget()
    hidden = []
    for w in top.findChildren(QtWidgets.QWidget):
        try:
            if id(w) in anc or not w.isVisible() or w.isWindow():
                continue
            p = w.parentWidget()
            if p is not None and id(p) not in anc:
                continue          # only direct overlays: children of the viewer or its ancestors
            r = w.rect().translated(w.mapTo(top, w.rect().topLeft()))
            if not vr.contains(r) or r.width() * r.height() > max_share * vr.width() * vr.height():
                continue
            hidden.append(w)
        except RuntimeError:
            continue
    for w in hidden:
        w.setVisible(False)
    try:
        yield [f"{type(w).__name__}:{w.objectName()}" for w in hidden]
    finally:
        for w in hidden:
            try:
                w.setVisible(True)
            except RuntimeError:
                pass
