"""Painter's built-in Substance 3D Assets window, driven the way a person uses it.

The window (dock ``Substance3DAssetsDockWidget``) holds ``Alg::Substance3DAssetsBrowser``, a
QWebEngineView showing Adobe's own store page (substance3d.adobe.com/assets), signed in as
the person. These ops navigate that page, read what it shows and, for a download, press the
page's own Download button, exactly like a person would. Painter's own download handler
(the browser's ``download_requested`` signal) then saves the file into Painter's library.

Rules this module keeps (worked out with the person; Adobe's terms only allow their
interface, which this is):
  * never read cookies, web storage, tokens or account details. Page text containing "@" is
    dropped, and URLs are reported as scheme://host/path only;
  * reading and searching never click anything on the page;
  * ``store.download`` refuses unless the caller passes the quote from a fresh
    ``store.asset`` reading of that same item, and refuses anything that shows a price or
    credit cost unless ``allow_spend`` is true. Getting the person's OK is the caller's job;
    the MCP tool asks the person directly when the client supports it.

Everything here was checked live in Painter 12.2 with read-only probe scripts first.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from typing import Any

from .ops import _main_window, _try
from .registry import OpError, op, require

_BUSY: dict[str, bool] = {"on": False}
_QUOTES: dict[str, dict[str, Any]] = {}   # asset id -> last reading's quote
_DOWNLOADS: list[dict[str, Any]] = []     # observed download requests (newest last)
_HOOKED: dict[str, Any] = {}
QUOTE_TTL_S = 15 * 60
SEARCH_KEYS = ("q", "sort", "assetType", "category")
KINDS = {"material": "SubstanceMaterial", "substance": "SubstanceMaterial", "decal": "SubstanceDecal",
         "atlas": "SubstanceAtlas", "hdri": "SubstanceLight", "model": "SubstanceModel", "any": ""}
CATEGORIES = ("Ceramic", "Concrete - Asphalt", "Fabric", "Ground", "Leather", "Marble - Granite", "Metal",
              "Organic", "Paint", "Paper", "Plaster", "Plastic - Rubber", "Stone", "Terracotta",
              "Translucent", "Wood")
_SPEND_RX = re.compile(r"credit|point|price|purchas|\bbuy\b|[$€£¥]|\bcost", re.I)

# --------------------------------------------------------------------------- page readers
# Run in the isolated JS world 1 (ApplicationWorld): they see the DOM, not the page's script.

JS_STATUS = r"""
(function(){
  function vis(e){var r=e.getBoundingClientRect();var s=getComputedStyle(e);
    return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';}
  var btn=[].slice.call(document.querySelectorAll('button,[role=button],a')).filter(vis)
     .map(function(b){return (b.innerText||'').trim();});
  return JSON.stringify({ready:document.readyState,
    log_in_button:btn.some(function(t){return /^(log in|sign in)$/i.test(t);})});
})()
"""

JS_TILES = r"""
(function(){
  function vis(e){var r=e.getBoundingClientRect();var s=getComputedStyle(e);
    return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';}
  function clean(t){return (t||'').trim().replace(/\s+/g,' ');}
  var seen={},tiles=[];
  [].slice.call(document.querySelectorAll('a[href*="/assets/allassets/"]')).forEach(function(a){
    var m=a.href.match(/\/assets\/allassets\/([0-9a-f]{40})/); if(!m||seen[m[1]])return; seen[m[1]]=1;
    var card=a, best=null;
    for(var i=0;i<8&&card.parentElement;i++){
      card=card.parentElement;
      var ids={}; [].slice.call(card.querySelectorAll('a[href*="/assets/allassets/"]')).forEach(function(x){
        var mm=x.href.match(/([0-9a-f]{40})/); if(mm)ids[mm[1]]=1;});
      if(Object.keys(ids).length>1)break;
      if(clean(card.innerText)){best=card;break;}
    }
    card=best||a.parentElement;
    var lines=(card.innerText||'').split('\n').map(clean).filter(function(t){return t&&t.indexOf('@')<0&&!/^download$/i.test(t);});
    // live: the store's check badge (items you already have) is a span holding only an XS
    // spectrum icon, outside any button; it has no label, so it is matched by structure
    var badge=[].slice.call(card.querySelectorAll('span')).some(function(sp){
      return sp.children.length===1&&sp.children[0].tagName.toLowerCase()==='svg'
        &&/spectrum-Icon--sizeXS/.test(sp.children[0].getAttribute('class')||'')&&!sp.closest('button')&&vis(sp);});
    var r=card.getBoundingClientRect();
    tiles.push({id:m[1], name:lines[0]||'', sub:lines.slice(1,3), check_badge:badge,
                rect:[Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)]});
  });
  var heading=[].slice.call(document.querySelectorAll('h1,h2,h3,h4')).filter(vis).map(function(h){return clean(h.innerText);}).filter(function(t){return /result/i.test(t);}).slice(0,1);
  var errors=[].slice.call(document.querySelectorAll('body *')).filter(function(e){return e.children.length===0&&vis(e)&&/requires|not available|went wrong|no results/i.test(e.innerText||'');}).map(function(e){return clean(e.innerText).slice(0,120);}).slice(0,3);
  return JSON.stringify({n:tiles.length, total:heading[0]||'', errors:errors, tiles:tiles});
})()
"""

JS_ASSET = r"""
(function(){
  function vis(e){var r=e.getBoundingClientRect();var s=getComputedStyle(e);
    return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';}
  function clean(t){return (t||'').trim().replace(/\s+/g,' ');}
  function ok(t){return t&&t.indexOf('@')<0;}
  var out={};
  var h=[].slice.call(document.querySelectorAll('h1,h2,h3')).filter(vis).map(function(e){return clean(e.innerText);}).filter(ok);
  out.title=h[0]||'';
  out.buttons=[].slice.call(document.querySelectorAll('button,[role=button],a[download]')).filter(vis)
    .map(function(b){return {text:clean(b.innerText), cta:/cta|accent|primary/.test(b.className||''),
                             disabled:!!b.disabled||b.getAttribute('aria-disabled')==='true'};})
    .filter(function(b){return ok(b.text);}).slice(0,12);
  var rows=[];
  [].slice.call(document.querySelectorAll('tr,[role=row]')).filter(vis).forEach(function(tr){
    var c=[].slice.call(tr.children).map(function(x){return clean(x.innerText);}); if(c.length>=2&&ok(c.join(' ')))rows.push(c.slice(0,2));});
  if(!rows.length){  // label/value pairs: climb from the label until the box holds more text
    [].slice.call(document.querySelectorAll('body *')).filter(function(e){return e.children.length===0&&vis(e)&&/^(Technique|Format\(s\)|Physical size|Resolution|Author|Version)$/.test(clean(e.innerText));})
     .forEach(function(l){var lab=clean(l.innerText), box=l.parentElement, v='';
        for(var i=0;i<4&&box;i++){var t=(box.innerText||'').split('\n').map(clean).filter(function(x){return x;});
          if(t.length>1){var k=t.indexOf(lab); v=(k>=0&&t[k+1])?t[k+1]:t.filter(function(x){return x!==lab;})[0]||''; break;}
          box=box.parentElement;}
        rows.push([lab, ok(v)?v.slice(0,60):'']);});
  }
  out.details=rows.slice(0,12);
  var groups={};
  [].slice.call(document.querySelectorAll('body *')).filter(function(e){return e.children.length===0&&vis(e)&&/^(Category|Keywords|Tags)$/.test(clean(e.innerText));})
    .forEach(function(l){var box=l.parentElement; for(var i=0;i<3&&box&&clean(box.innerText)===clean(l.innerText);i++)box=box.parentElement;
      var vals=(box?box.innerText:'').split('\n').map(clean).filter(function(t){return t&&t!==clean(l.innerText)&&ok(t);});
      groups[clean(l.innerText).toLowerCase()]=vals.slice(0,30);});
  out.groups=groups;
  out.money=[].slice.call(document.querySelectorAll('body *')).filter(function(e){return e.children.length===0&&vis(e)&&/credit|point|price|cost|purchas|buy|\$|€|£|subscri|unmetered|licen|owned|downloaded/i.test(e.innerText||'');})
    .map(function(e){return clean(e.innerText).slice(0,120);}).filter(ok).filter(function(t,i,a){return a.indexOf(t)===i;}).slice(0,20);
  return JSON.stringify(out);
})()
"""

# are the visible pictures loaded? (grabs taken too early show empty tiles / blurry previews)
JS_IMAGES_READY = r"""
(function(){
  var imgs=[].slice.call(document.images).filter(function(i){var r=i.getBoundingClientRect();
    return r.width>40&&r.bottom>0&&r.top<innerHeight;});
  var done=imgs.filter(function(i){return i.complete&&i.naturalWidth>0;}).length;
  return JSON.stringify({visible:imgs.length, loaded:done});
})()
"""

JS_FOCUS_SEARCH = r"""
(function(){
  var el=document.querySelector('input[type=search]')||document.querySelector('[role=searchbox]')
        ||document.querySelector('input[placeholder*="Search"]');
  if(!el) return JSON.stringify({found:false});
  el.scrollIntoView({block:'center'}); el.focus();
  return JSON.stringify({found:true, focused:document.activeElement===el});
})()
"""

JS_ACTIVE_VALUE = r"""(function(){var e=document.activeElement;return JSON.stringify({value:e&&e.value||''});})()"""

# the page's Download call-to-action: scroll it into view and report where it is (CSS px)
JS_DOWNLOAD_BUTTON = r"""
(function(){
  function vis(e){var r=e.getBoundingClientRect();var s=getComputedStyle(e);
    return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';}
  var b=[].slice.call(document.querySelectorAll('button,[role=button]')).filter(vis).filter(function(b){
    return /^download\b/i.test((b.innerText||'').trim());})[0];
  if(!b) return JSON.stringify({found:false});
  b.scrollIntoView({block:'center'});
  var r=b.getBoundingClientRect();
  return JSON.stringify({found:true, text:(b.innerText||'').trim().replace(/\s+/g,' '),
    disabled:!!b.disabled||b.getAttribute('aria-disabled')==='true',
    x:r.x+r.width/2, y:r.y+r.height/2, w:r.width, h:r.height});
})()
"""

JS_CLICK_DOWNLOAD = r"""
(function(){
  var b=[].slice.call(document.querySelectorAll('button,[role=button]')).filter(function(b){
    return /^download\b/i.test((b.innerText||'').trim());})[0];
  if(!b) return JSON.stringify({clicked:false});
  b.click(); return JSON.stringify({clicked:true});
})()
"""


# --------------------------------------------------------------------------- Qt plumbing

def _qt():
    from PySide6 import QtCore, QtGui, QtWebEngineCore, QtWidgets
    return QtCore, QtGui, QtWebEngineCore, QtWidgets


def _pump(seconds: float) -> None:
    QtCore = _qt()[0]
    end = time.time() + seconds
    flags = QtCore.QEventLoop.AllEvents | QtCore.QEventLoop.ExcludeUserInputEvents
    while time.time() < end:
        QtCore.QCoreApplication.processEvents(flags, 50)
        time.sleep(0.02)


def _js(page: Any, code: str, timeout: float = 10.0) -> Any:
    QtCore = _qt()[0]
    got: dict[str, Any] = {}
    page.runJavaScript(code, 1, lambda v: got.setdefault("v", v))
    end = time.time() + timeout
    while "v" not in got and time.time() < end:
        QtCore.QCoreApplication.processEvents(QtCore.QEventLoop.AllEvents, 50)
        time.sleep(0.02)
    if "v" not in got:
        raise OpError("The store page did not answer (is the Substance 3D Assets window loaded?)",
                      kind="store_unavailable")
    try:
        return json.loads(got["v"])
    except Exception as exc:  # noqa: BLE001
        raise OpError(f"Unreadable answer from the store page: {exc}", kind="store_unavailable") from exc


def _wait_for(page: Any, code: str, pred: Any, timeout: float = 15.0) -> Any:
    end = time.time() + timeout
    val = None
    while time.time() < end:
        val = _js(page, code)
        if isinstance(val, dict) and pred(val):
            return val
        _pump(0.4)
    return val


def _clean(url: Any) -> str:
    return f"{url.scheme()}://{url.host()}{url.path()}"


class _Store:
    """The dock, its web view and page, opened for the duration of one op if needed."""

    def __init__(self, open_window: bool = True):
        QtCore, QtGui, QtWebEngineCore, QtWidgets = _qt()
        self.mw = _main_window()
        self.dock = self.mw.findChild(QtWidgets.QDockWidget, "Substance3DAssetsDockWidget")
        self.action = self._action()
        self.opened_by_us = False
        if open_window and not self.is_open():
            if self.action is None:
                raise OpError("Could not find Window > Views > Substance 3D Assets", kind="store_unavailable")
            # live: trigger() (what the menu does) makes the web view render; setChecked(True)
            # showed the dock but the view never redrew
            self.action.trigger()
            self.opened_by_us = True
            view = self.mw.findChild(QtWidgets.QWidget, "Substance3DAssetsBrowser")
            end = time.time() + 10
            while time.time() < end and not (view is not None and _try(view.isVisible)):
                _pump(0.2)
                view = view or self.mw.findChild(QtWidgets.QWidget, "Substance3DAssetsBrowser")
            _pump(2.5)  # and a moment before it takes keys and draws
        self.view = self.mw.findChild(QtWidgets.QWidget, "Substance3DAssetsBrowser")
        pages = self.view.findChildren(QtWebEngineCore.QWebEnginePage) if self.view is not None else []
        if not pages:
            self.close()
            raise OpError("Painter's Substance 3D Assets window has no web page yet. Open it once "
                          "(Window > Views > Substance 3D Assets) and sign in.", kind="store_unavailable")
        self.page = pages[0]
        self.base = QtCore.QUrl(self.page.url())   # keeps mode/referer/lang/featuresOn/fragment
        self._state: dict[str, Any] = {}
        self.page.loadFinished.connect(self._on_load)
        _hook_downloads(self.page)

    def _on_load(self, ok: bool) -> None:
        self._state.update(done=True, ok=ok)

    def _action(self) -> Any:
        QtGui = _qt()[1]
        for a in self.mw.findChildren(QtGui.QAction):
            t = (_try(a.text) or "").replace("&", "").strip().lower()
            if t == "substance 3d assets" and _try(a.isCheckable):
                return a
        return None

    def is_open(self) -> bool:
        if self.action is not None and _try(self.action.isCheckable):
            return bool(_try(self.action.isChecked))
        return bool(self.dock is not None and _try(self.dock.isVisible))

    def close(self) -> None:
        """Close a window this op opened, leaving its page where it was (the landing page),
        so the person does not find it on the agent's last search."""
        has_page = getattr(self, "page", None) is not None and getattr(self, "base", None) is not None
        if self.opened_by_us and self.action is not None:
            if has_page:
                home = self.url("/assets/allassets")
                if _clean(self.page.url()) != _clean(home) or _qt()[0].QUrlQuery(self.page.url()).hasQueryItem("q"):
                    _try(lambda: self.go(home, timeout=10))
            if self.is_open():
                _try(self.action.trigger)
            self.opened_by_us = False
        if has_page:
            _try(lambda: self.page.loadFinished.disconnect(self._on_load))

    def url(self, path: str, items: list[tuple[str, str]] = ()) -> Any:
        QtCore = _qt()[0]
        q = QtCore.QUrlQuery(self.base)
        for k in SEARCH_KEYS:
            q.removeAllQueryItems(k)
        for k, v in items:
            q.addQueryItem(k, v)
        url = QtCore.QUrl(self.base)
        url.setPath(path)
        url.setQuery(q)
        return url

    def go(self, url: Any, timeout: float = 20.0) -> None:
        self._state.clear()
        self.page.setUrl(url)
        end = time.time() + timeout
        while time.time() < end and not self._state.get("done"):
            _pump(0.05)
        _pump(0.5)

    def _frames(self) -> list[tuple[str, Any]]:
        """Pictures of the view by each available route (QQuickWidget framebuffer, widget grab)."""
        out = []
        proxy = _try(self.view.focusProxy)
        if proxy is not None and hasattr(proxy, "grabFramebuffer"):
            out.append(("framebuffer", _try(proxy.grabFramebuffer)))
        out.append(("grab", _try(self.view.grab)))
        return [(n, im) for n, im in out if im is not None and not im.isNull()]

    @staticmethod
    def _digest(img: Any) -> str:
        QtCore = _qt()[0]
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.WriteOnly)
        img.save(buf, "PNG")
        return hashlib.md5(bytes(buf.data())).hexdigest()

    def remember_frame(self) -> None:
        """The frame on screen before this op changed the page; a later picture equal to it
        is stale (live: a just-opened, covered window can hand back its last old frame)."""
        self.stale = {self._digest(im) for _, im in self._frames()}

    def picture(self, max_width: int = 1100, settle_s: float = 0.0) -> str | None:
        QtCore = _qt()[0]
        _wait_for(self.page, JS_IMAGES_READY, lambda v: v.get("loaded", 0) >= v.get("visible", 0), timeout=6)
        if settle_s:
            _pump(settle_s)
        self.picture_info: dict[str, Any] = {"fresh": False}
        for attempt in range(5):
            _try(self.view.update)
            _try(lambda: (self.view.focusProxy() or self.view).update())
            _pump(0.4 + 0.4 * attempt)
            for method, img in self._frames():
                if self._digest(img) in getattr(self, "stale", set()):
                    continue
                self.picture_info = {"fresh": True, "method": method, "tries": attempt + 1}
                if img.width() > max_width:
                    img = img.scaledToWidth(max_width, QtCore.Qt.SmoothTransformation)
                buf = QtCore.QBuffer()
                buf.open(QtCore.QIODevice.WriteOnly)
                img.save(buf, "JPEG", 82)
                return base64.b64encode(bytes(buf.data())).decode("ascii")
        self.picture_info["note"] = ("Painter did not redraw the Assets window, so no picture was taken "
                                     "(an old frame would have been misleading). Open the window to look.")
        return None


def _store_op(fn: Any) -> Any:
    """One store op at a time (they pump the event loop while the page loads)."""

    def wrapped(params: dict[str, Any]) -> Any:
        if _BUSY["on"]:
            raise OpError("Another Substance 3D Assets action is still running; try again in a moment.",
                          kind="busy")
        _BUSY["on"] = True
        try:
            return fn(params)
        finally:
            _BUSY["on"] = False

    wrapped.__name__ = fn.__name__
    wrapped.__qualname__ = fn.__qualname__
    wrapped.__module__ = fn.__module__
    wrapped.__wrapped__ = fn
    return wrapped


# --------------------------------------------------------------------------- downloads

def _req_info(rec: dict[str, Any]) -> dict[str, Any]:
    req = rec["req"]
    out = dict(rec["info"])
    try:
        out.update(state=str(req.state()).split(".")[-1], finished=bool(req.isFinished()),
                   received=int(req.receivedBytes()), total=int(req.totalBytes()),
                   directory=req.downloadDirectory(), file=req.downloadFileName())
        reason = _try(req.interruptReasonString)
        if reason and out["state"] not in ("DownloadCompleted", "DownloadInProgress"):
            out["interrupted"] = reason
    except RuntimeError:  # the request object is gone: keep what we saw last
        out["state"] = out.get("state") or "gone"
    rec["info"].update({k: v for k, v in out.items() if k != "asset_id"})
    return out


def _hook_downloads(page: Any) -> None:
    """Watch (never accept, cancel or redirect) downloads the store starts. Painter's own
    handler is connected first, so by the time this runs it has chosen where the file goes."""
    prof = page.profile()
    if _HOOKED.get("profile") is prof:
        return

    def seen(req: Any) -> None:
        _DOWNLOADS.append({"req": req, "info": {"asset_id": _HOOKED.get("expect"), "seen_at": time.time(),
                                                "url_host": _try(lambda: req.url().host()) or ""}})
        del _DOWNLOADS[:-50]

    prof.downloadRequested.connect(seen)
    _HOOKED["profile"] = prof
    _HOOKED["slot"] = seen


def _quote_of(asset_id: str, read: dict[str, Any]) -> dict[str, Any]:
    btn = next((b for b in read.get("buttons", []) if re.match(r"download\b", b.get("text", ""), re.I)), None)
    money = [t for t in read.get("money", []) if _SPEND_RX.search(t)]
    basis = json.dumps([asset_id, btn and btn["text"], sorted(money)])
    return {"asset_id": asset_id, "title": read.get("title", ""),
            "download_button": btn["text"] if btn else None,
            "download_enabled": bool(btn) and not btn.get("disabled"),
            "spend_texts": money, "shows_cost": bool(money or (btn and _SPEND_RX.search(btn["text"]))),
            "quote": hashlib.sha1(basis.encode()).hexdigest()[:12], "at": time.time()}


# --------------------------------------------------------------------------- ops

@op("store.status")
@_store_op
def store_status(params: dict[str, Any]) -> dict[str, Any]:
    """Is Painter's Substance 3D Assets window there, open, loaded and signed in? Nothing on
    the page is touched. ``open`` (default false) opens the window for the check and closes it
    again."""
    s = _Store(open_window=bool(params.get("open", False)))
    try:
        st = _js(s.page, JS_STATUS)
        return {"window_open": s.is_open() or s.opened_by_us, "page": _clean(s.page.url()),
                "loaded": st.get("ready") == "complete", "signed_in": not st.get("log_in_button"),
                "downloads_seen": len(_DOWNLOADS)}
    finally:
        s.close()


def _tiles(read: Any) -> list[dict[str, Any]]:
    return [{"id": t["id"], "name": t.get("name", ""), "detail": " · ".join(t.get("sub") or []),
             "check_badge": bool(t.get("check_badge"))} for t in (read or {}).get("tiles", [])]


def _search_box(s: _Store, query: str, filters: list[tuple[str, str]]) -> str:
    """Type the query into the page's own search box and press Enter, as a person does.

    Live finding: a relevance-sorted search only works when the page issues it itself; the
    same search loaded as a URL (q=...&sort=-searchScore) is refused by the store with "query
    requires text score metadata". Filters (type, category) load fine as a URL first."""
    QtCore, QtGui, _, QtWidgets = _qt()
    s.go(s.url("/assets/allassets", filters))
    _wait_for(s.page, JS_TILES, lambda v: v.get("n") or v.get("errors"), timeout=10)
    target = s.view.focusProxy() or s.view

    def press(key: Any, text: str = "", mods: Any = None) -> None:
        mods = QtCore.Qt.NoModifier if mods is None else mods
        for kind in (QtCore.QEvent.KeyPress, QtCore.QEvent.KeyRelease):
            QtWidgets.QApplication.sendEvent(target, QtGui.QKeyEvent(kind, key, mods, text))

    want = query.strip().lower()
    typed = ""
    # live: right after the window opens, the first key is sometimes swallowed; the typed value
    # is read back and, if it is wrong, cleared and typed again
    for attempt in range(3):
        s.view.setFocus()
        _pump(0.3 + 0.5 * attempt)
        if not _js(s.page, JS_FOCUS_SEARCH).get("found"):
            raise OpError("The store page has no search box", kind="store_changed")
        target = s.view.focusProxy() or s.view
        press(QtCore.Qt.Key_End)
        _pump(0.2)
        if attempt:
            press(QtCore.Qt.Key_A, "\x01", QtCore.Qt.ControlModifier)
            press(QtCore.Qt.Key_Backspace)
            _pump(0.2)
        for ch in query:
            key = QtCore.Qt.Key(ord(ch.upper())) if (ch.isascii() and ch.isalnum()) or ch == " " else QtCore.Qt.Key_unknown
            press(key, ch)
            _pump(0.02)
        typed = _js(s.page, JS_ACTIVE_VALUE).get("value", "")
        if typed.strip().lower() == want:
            break
    else:
        raise OpError(f"Typing into the store's search box gave {typed!r}", kind="store_changed")
    press(QtCore.Qt.Key_Return, "\r")
    return typed


def _url_query(s: _Store) -> dict[str, str]:
    QtCore = _qt()[0]
    q = QtCore.QUrlQuery(s.page.url())
    return {k: q.queryItemValue(k, QtCore.QUrl.FullyDecoded) for k in SEARCH_KEYS if q.hasQueryItem(k)}


@op("store.search")
@_store_op
def store_search(params: dict[str, Any]) -> dict[str, Any]:
    """Search Painter's Substance 3D Assets store, sorted by relevance, and list the results
    (name, id, badges such as the already-downloaded check). Types into the page's own search
    box; nothing is downloaded. ``query`` (required), ``kind`` (material, decal, atlas, hdri,
    model, any; default material), ``category`` (Metal, Wood, Paint, ...), ``limit`` (default
    24), ``picture`` (default true: a JPEG of the results grid, base64), ``keep_open`` (leave
    the window open afterwards; default leaves it as found)."""
    query = " ".join(str(require(params, "query")).split())
    if not query:
        raise OpError("query is empty", kind="bad_params")
    kind = str(params.get("kind", "material")).lower()
    if kind not in KINDS:
        raise OpError(f"kind must be one of {sorted(KINDS)}", kind="bad_params")
    category = str(params.get("category") or "").strip()
    if category:
        match = [c for c in CATEGORIES if c.lower() == category.lower()]
        if not match:
            raise OpError(f"category must be one of {list(CATEGORIES)}", kind="bad_params")
        category = match[0]
    limit = max(1, min(int(params.get("limit", 24)), 80))
    filters = ([("assetType", KINDS[kind])] if KINDS[kind] else []) + ([("category", category)] if category else [])
    s = _Store(open_window=True)
    try:
        s.remember_frame()
        _search_box(s, query, filters)
        # live: right after Enter the old (unfiltered) grid is still there; wait until the page
        # has applied the search (q in its URL, "N results for" heading) and tiles have names
        want = query.lower()

        def applied(v: dict[str, Any]) -> bool:
            if v.get("errors"):
                return True
            return (_url_query(s).get("q", "").lower() == want and "results for" in v.get("total", "").lower()
                    and v.get("n") and any(t.get("name") for t in v.get("tiles", [])))

        read = _wait_for(s.page, JS_TILES, applied, timeout=20)
        _pump(0.8)  # let the first rows settle, then read again
        read = _js(s.page, JS_TILES)
        if not isinstance(read, dict):
            raise OpError("The store page gave no results", kind="store_unavailable")
        out = {"query": query, "kind": kind, "category": category or None, "applied": _url_query(s),
               "total": read.get("total", ""), "errors": read.get("errors") or [],
               "results": _tiles(read)[:limit]}
        if params.get("picture", True):
            out["picture_jpeg_b64"] = s.picture()
            out["picture_info"] = s.picture_info
        return out
    finally:
        if not params.get("keep_open"):
            s.close()


@op("store.asset")
@_store_op
def store_asset(params: dict[str, Any]) -> dict[str, Any]:
    """Open one store item's page and read it: title, category, keywords, technique, format,
    size, the Download button's label and any price or credit wording. Returns a ``quote``
    that ``store.download`` needs. Nothing is clicked. ``asset_id`` (40 hex) required;
    ``picture`` (default true); ``keep_open``."""
    asset_id = str(require(params, "asset_id")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", asset_id):
        raise OpError("asset_id must be the 40-character id from store.search", kind="bad_params")
    s = _Store(open_window=True)
    try:
        s.remember_frame()
        s.go(s.url("/assets/allassets/" + asset_id))
        read = _wait_for(s.page, JS_ASSET, lambda v: bool(v.get("title")) and bool(v.get("buttons")))
        if not isinstance(read, dict) or not read.get("title"):
            raise OpError("The item's page did not load (wrong id, or the store is offline)", kind="store_unavailable")
        q = _quote_of(asset_id, read)
        _QUOTES[asset_id] = q
        details = {k: v for k, v in (read.get("details") or [])}
        out = {"asset_id": asset_id, "title": read["title"], "category": (read.get("groups") or {}).get("category", []),
               "keywords": (read.get("groups") or {}).get("keywords", []), "details": details,
               "download_button": q["download_button"], "download_enabled": q["download_enabled"],
               "spend_texts": q["spend_texts"], "shows_cost": q["shows_cost"], "quote": q["quote"],
               "page_texts": read.get("money", [])}
        if params.get("picture", True):
            out["picture_jpeg_b64"] = s.picture(settle_s=2.5)  # live: the preview sharpens late
            out["picture_info"] = s.picture_info
        return out
    finally:
        if not params.get("keep_open"):
            s.close()


@op("store.download")
@_store_op
def store_download(params: dict[str, Any]) -> dict[str, Any]:
    """Press the item page's own Download button, once. Requires ``asset_id`` and the
    ``quote`` from a ``store.asset`` reading of the same item in the last 15 minutes; the page
    is read again first and must still say the same. Anything showing a price or credits is
    refused unless ``allow_spend`` is true. ``wait_s`` (default 60) waits for Painter's own
    download to finish. ``method``: "mouse" (default, a real click on the button) or "js"."""
    asset_id = str(require(params, "asset_id")).strip().lower()
    quote = str(require(params, "quote")).strip()
    # a floor set in Painter's own environment, which no client can loosen
    if os.environ.get("SP_MCP_BRIDGE_STORE_DOWNLOADS", "").strip().lower() == "off":
        raise OpError("Store downloads are turned off in Painter (SP_MCP_BRIDGE_STORE_DOWNLOADS=off).",
                      kind="store_disabled")
    old = _QUOTES.get(asset_id)
    if not old or old["quote"] != quote or time.time() - old["at"] > QUOTE_TTL_S:
        raise OpError("No matching fresh quote for this item: read it with store.asset, show it to the "
                      "person, and pass that quote.", kind="needs_quote")
    s = _Store(open_window=True)
    QtCore, QtGui, _, QtWidgets = _qt()
    try:
        s.remember_frame()
        s.go(s.url("/assets/allassets/" + asset_id))
        read = _wait_for(s.page, JS_ASSET, lambda v: bool(v.get("title")) and bool(v.get("buttons")))
        now = _quote_of(asset_id, read if isinstance(read, dict) else {})
        if now["quote"] != quote:
            raise OpError(f"The item's page changed since it was shown (now: button {now['download_button']!r}, "
                          f"cost texts {now['spend_texts']}). Show it to the person again.", kind="quote_changed")
        if now["shows_cost"] and os.environ.get("SP_MCP_BRIDGE_STORE_SPEND", "").strip().lower() == "never":
            raise OpError(f"This download shows a cost ({now['spend_texts'] or now['download_button']}) and "
                          "spending is turned off in Painter (SP_MCP_BRIDGE_STORE_SPEND=never).",
                          kind="store_disabled")
        if now["shows_cost"] and not params.get("allow_spend"):
            raise OpError(f"This download shows a cost ({now['spend_texts'] or now['download_button']}). "
                          "Pass allow_spend only after the person agreed to that cost.", kind="needs_spend_ok")
        if not now["download_enabled"]:
            raise OpError(f"The Download button is missing or disabled ({now['download_button']!r}).",
                          kind="cannot_download")
        before = len(_DOWNLOADS)
        _HOOKED["expect"] = asset_id
        method = str(params.get("method", "mouse"))
        if method == "js":
            clicked = _js(s.page, JS_CLICK_DOWNLOAD).get("clicked")
        else:
            b = _js(s.page, JS_DOWNLOAD_BUTTON)
            if not b.get("found"):
                raise OpError("The Download button disappeared", kind="store_changed")
            _pump(0.3)
            b = _js(s.page, JS_DOWNLOAD_BUTTON)  # position after scrolling
            zoom = _try(s.page.zoomFactor) or 1.0
            pt = QtCore.QPointF(b["x"] * zoom, b["y"] * zoom)
            target = s.view.focusProxy() or s.view
            gpt = QtCore.QPointF(target.mapToGlobal(pt.toPoint()))
            for kind in (QtCore.QEvent.MouseButtonPress, QtCore.QEvent.MouseButtonRelease):
                buttons = QtCore.Qt.LeftButton if kind == QtCore.QEvent.MouseButtonPress else QtCore.Qt.NoButton
                ev = QtGui.QMouseEvent(kind, pt, gpt, QtCore.Qt.LeftButton, buttons, QtCore.Qt.NoModifier)
                QtWidgets.QApplication.sendEvent(target, ev)
                _pump(0.05)
            clicked = True
        out: dict[str, Any] = {"asset_id": asset_id, "title": now["title"], "clicked": bool(clicked),
                               "method": method, "button": now["download_button"]}
        wait_s = max(5.0, min(float(params.get("wait_s", 60)), 600.0))
        end = time.time() + wait_s
        started = None
        while time.time() < end:
            _pump(0.5)
            if started is None and len(_DOWNLOADS) > before:
                started = _DOWNLOADS[-1]
            if started is not None and _req_info(started).get("finished"):
                break
        _HOOKED["expect"] = None
        if started is None:
            out["download"] = None
            out["note"] = ("No download started within the wait. Painter may show a message in the "
                           "Substance 3D Assets window; look at the picture before trying again.")
            out["picture_jpeg_b64"] = s.picture()
            out["picture_info"] = s.picture_info
        else:
            out["download"] = _req_info(started)
        return out
    finally:
        _HOOKED["expect"] = None
        if not params.get("keep_open"):
            s.close()


@op("store.downloads")
def store_downloads(params: dict[str, Any]) -> dict[str, Any]:
    """Downloads the store started since Painter loaded the bridge (state, bytes, file)."""
    return {"downloads": [_req_info(r) for r in _DOWNLOADS[-int(params.get("limit", 10)):]]}
