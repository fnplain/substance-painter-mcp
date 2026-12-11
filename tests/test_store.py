"""Painter's built-in Substance 3D Assets store driver: the safety gates and the plumbing.

The page itself can only be exercised live (probe scripts in the project files did that);
here the web page is replaced by canned readings shaped like the live ones.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

ASSET = "a4a6797afafac69cb5504ae9a6946fd03e98ce5c"
PAGE_FREE = {"title": "Worn Painted Metal Panels",
             "buttons": [{"text": "Download (SBSAR)", "cta": True, "disabled": False}],
             "details": [["Technique", "Scanned"], ["Format(s)", "SBSAR"], ["Physical size", "1.2 m x 1.2 m x 4.51 cm"]],
             "groups": {"category": ["Metal"], "keywords": ["metal", "painted", "worn"]}, "money": []}
PAGE_PAID = dict(PAGE_FREE, buttons=[{"text": "Download (SBSAR) · 5 credits", "cta": True, "disabled": False}],
                 money=["5 credits", "You have 40 credits"])


@pytest.fixture()
def store(monkeypatch):
    import fake_painter as F

    F.install()
    from substance_painter_mcp_bridge import registry, storeops

    page = {"asset": PAGE_FREE}

    class FakeUrl:
        def scheme(self):
            return "https"

        def host(self):
            return "substance3d.adobe.com"

        def path(self):
            return "/assets/allassets"

    class FakePage:
        def url(self):
            return FakeUrl()

    class FakeStore:
        opened = 0

        def __init__(self, open_window=True):
            FakeStore.opened += 1
            self.opened_by_us = open_window
            self.page = FakePage()

        def url(self, path, items=()):
            return (path, tuple(items))

        def go(self, url, timeout=20.0):
            self.at = url

        def is_open(self):
            return False

        def close(self):
            self.opened_by_us = False

        def remember_frame(self):
            pass

        def picture(self, **_kw):
            self.picture_info = {"fresh": True, "method": "grab", "tries": 1}
            return "UElD"

    clicks = []

    def fake_js(_page, code, timeout=10.0):
        if code is storeops.JS_CLICK_DOWNLOAD:
            clicks.append(1)
            storeops._DOWNLOADS.append({"req": FakeReq(), "info": {"asset_id": ASSET}})
            return {"clicked": True}
        if code is storeops.JS_STATUS:
            return {"ready": "complete", "log_in_button": False}
        raise AssertionError("unexpected JS")

    def fake_wait(_page, code, pred, timeout=15.0):
        if code is storeops.JS_ASSET:
            return page["asset"]
        if code is storeops.JS_IMAGES_READY:
            return {"visible": 0, "loaded": 0}
        raise AssertionError("unexpected wait")

    class FakeReq:
        def state(self):
            return "DownloadState.DownloadCompleted"

        def isFinished(self):
            return True

        def receivedBytes(self):
            return 1234

        def totalBytes(self):
            return 1234

        def downloadDirectory(self):
            return "C:/lib/materials"

        def downloadFileName(self):
            return "worn_painted_metal_panels.sbsar"

        def interruptReasonString(self):
            return ""

    monkeypatch.setattr(storeops, "_Store", FakeStore)
    monkeypatch.setattr(storeops, "_js", fake_js)
    monkeypatch.setattr(storeops, "_wait_for", fake_wait)
    monkeypatch.setattr(storeops, "_pump", lambda s: None)
    storeops._QUOTES.clear()
    storeops._DOWNLOADS.clear()
    return registry, storeops, page, clicks


def test_reading_an_item_gives_details_and_a_quote_without_clicking(store):
    registry, storeops, _page, clicks = store
    got = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})
    assert got["title"] == "Worn Painted Metal Panels"
    assert got["details"]["Technique"] == "Scanned"
    assert got["category"] == ["Metal"]
    assert got["download_button"] == "Download (SBSAR)" and got["download_enabled"]
    assert got["shows_cost"] is False and got["quote"]
    assert not clicks


def test_download_needs_a_fresh_matching_quote(store):
    registry, storeops, page, clicks = store
    from substance_painter_mcp_bridge.registry import OpError

    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": "made-up"})
    assert e.value.kind == "needs_quote"
    q = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})["quote"]
    page["asset"] = PAGE_PAID  # the page now shows a cost: what the person saw is stale
    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": q, "method": "js"})
    assert e.value.kind == "quote_changed"
    storeops._QUOTES[ASSET]["at"] -= storeops.QUOTE_TTL_S + 1
    page["asset"] = PAGE_FREE
    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": q, "method": "js"})
    assert e.value.kind == "needs_quote"
    assert not clicks


def test_costs_need_allow_spend(store):
    registry, _storeops, page, clicks = store
    from substance_painter_mcp_bridge.registry import OpError

    page["asset"] = PAGE_PAID
    item = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})
    assert item["shows_cost"] and "5 credits" in item["spend_texts"]
    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": item["quote"], "method": "js"})
    assert e.value.kind == "needs_spend_ok"
    assert not clicks
    got = registry.dispatch("store.download", {"asset_id": ASSET, "quote": item["quote"], "method": "js",
                                               "allow_spend": True, "wait_s": 5})
    assert clicks == [1] and got["download"]["finished"]


def test_download_presses_once_and_reports_the_file(store):
    registry, _storeops, _page, clicks = store
    q = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})["quote"]
    got = registry.dispatch("store.download", {"asset_id": ASSET, "quote": q, "method": "js", "wait_s": 5})
    assert clicks == [1]
    assert got["download"]["file"] == "worn_painted_metal_panels.sbsar"
    assert got["download"]["state"] == "DownloadCompleted"
    assert registry.dispatch("store.downloads", {})["downloads"][0]["received"] == 1234


def test_disabled_button_is_not_pressed(store):
    registry, _storeops, page, clicks = store
    from substance_painter_mcp_bridge.registry import OpError

    page["asset"] = dict(PAGE_FREE, buttons=[{"text": "Download (SBSAR)", "cta": True, "disabled": True}])
    q = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})["quote"]
    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": q, "method": "js"})
    assert e.value.kind == "cannot_download" and not clicks


def test_bad_input_is_refused_before_touching_painter(store):
    registry, storeops, *_ = store
    from substance_painter_mcp_bridge.registry import OpError

    for op, params in (("store.asset", {"asset_id": "nope"}), ("store.search", {"query": "  "}),
                       ("store.search", {"query": "x", "kind": "car"}),
                       ("store.search", {"query": "x", "category": "Cheese"}),
                       ("store.search", {"query": "x", "colour": "red"})):
        with pytest.raises(OpError):
            registry.dispatch(op, params)


def test_one_store_action_at_a_time(store):
    registry, storeops, *_ = store
    from substance_painter_mcp_bridge.registry import OpError

    storeops._BUSY["on"] = True
    try:
        with pytest.raises(OpError) as e:
            registry.dispatch("store.status", {})
        assert e.value.kind == "busy"
    finally:
        storeops._BUSY["on"] = False
    got = registry.dispatch("store.status", {})
    assert got["signed_in"] is True and got["page"] == "https://substance3d.adobe.com/assets/allassets"


# --------------------------------------------------------------------------- MCP side

@pytest.fixture()
def mcp_side(monkeypatch):
    from substance_painter_mcp import bridge, tools_assets

    monkeypatch.delenv("PAINTER_MCP_STORE_DOWNLOADS", raising=False)
    monkeypatch.delenv("PAINTER_MCP_STORE_SPEND", raising=False)
    bridge._PERMITS.clear()
    calls = []
    state = {"item": {"asset_id": ASSET, "title": "Worn Painted Metal Panels", "download_button": "Download (SBSAR)",
                      "spend_texts": [], "shows_cost": False, "quote": "q1",
                      "details": {"Physical size": "1.2 m x 1.2 m x 4.51 cm"}}}

    def fake(op, params, timeout=None):
        bridge.check_store_gate(op, params)  # the real chokepoint every bridge call passes
        calls.append((op, params))
        if op == "store.asset":
            return dict(state["item"]), None
        if op == "resource.search":  # live: Painter matches display words, not file names
            if params["query"] != "Worn Painted Metal Panels":
                return {"resources": []}, None
            return {"resources": [{"name": "w", "url": "resource://your_assets/w/w?version=1.sbsar"}]}, None
        if op == "store.download":
            return {"asset_id": ASSET, "clicked": True, "download": {
                "finished": True, "state": "DownloadCompleted", "directory": "C:/Temp/dl", "file": "w.sbsar"}}, None
        raise AssertionError(op)

    monkeypatch.setattr(tools_assets, "_call_raw", fake)
    return tools_assets, calls, state


def _run(coro):
    return asyncio.run(coro)


class _Ctx:
    """A client that shows the person a confirmation prompt; ``answer`` is what they pick."""

    def __init__(self, answer, can_ask=True):
        self.answer, self.asked, self.can_ask = answer, [], can_ask
        ctx = self

        class Session:
            def check_client_capability(self, _cap):
                return ctx.can_ask

        self.session = Session()

    async def elicit(self, message, schema):
        self.asked.append((message, schema))
        field = next(iter(schema.model_fields))
        data = schema(**{field: self.answer})
        return type("R", (), {"action": "accept", "data": data})()


def _paid(state):
    state["item"].update(shows_cost=True, spend_texts=["5 credits"])


def test_mcp_download_refuses_without_the_persons_ok(mcp_side):
    t, calls, _ = mcp_side
    out = json.loads(_run(t.painter_store_download(ASSET, "q1")))
    assert "ask the person first" in out["error"]
    assert [c[0] for c in calls] == ["store.asset"]


def test_mcp_download_refuses_a_stale_quote(mcp_side):
    t, calls, _ = mcp_side
    assert "no longer matches" in json.loads(_run(t.painter_store_download(ASSET, "old", person_approved=True)))["error"]
    assert "store.download" not in [c[0] for c in calls]


def test_free_item_with_ok_in_chat_reports_the_file(mcp_side):
    t, calls, _ = mcp_side
    out = json.loads(_run(t.painter_store_download(ASSET, "q1", person_approved=True)))
    assert out["status"] == "downloaded" and out["approved_by"] == "conversation (free item)"
    assert out["shelf_resource"] == "resource://your_assets/w/w?version=1.sbsar"
    assert 'asset_apply(asset="painter:resource://your_assets/w/w?version=1.sbsar", tile_m=1.2)' in out["next"]
    assert out["tile_m"] == 1.2
    assert ("store.download", {"asset_id": ASSET, "quote": "q1", "allow_spend": False, "wait_s": 90}) in calls


def test_the_persons_prompt_answer_decides(mcp_side):
    t, calls, _ = mcp_side
    no = _Ctx(False)
    out = json.loads(_run(t.painter_store_download(ASSET, "q1", person_approved=True, ctx=no)))
    assert "declined" in out["error"] and "Worn Painted Metal Panels" in no.asked[0][0]
    assert "store.download" not in [c[0] for c in calls]
    out = json.loads(_run(t.painter_store_download(ASSET, "q1", ctx=_Ctx(True))))
    assert out["status"] == "downloaded" and out["approved_by"] == "confirmation prompt"


def test_spending_needs_the_persons_own_answer_to_that_cost(mcp_side):
    t, calls, state = mcp_side
    _paid(state)
    # the model saying the person agreed is not enough, and there is no flag to say so
    out = json.loads(_run(t.painter_store_download(ASSET, "q1", person_approved=True)))
    assert "5 credits" in out["error"] and "confirmation prompt" in out["error"]
    assert "store.download" not in [c[0] for c in calls]
    with pytest.raises(TypeError):
        _run(t.painter_store_download(ASSET, "q1", person_approved=True, allow_credit_spend=True))
    yes = _Ctx(True)
    out = json.loads(_run(t.painter_store_download(ASSET, "q1", ctx=yes)))
    assert out["status"] == "downloaded"
    message, schema = yes.asked[0]
    assert "Spend 5 credits" in message and "spend" in schema.model_fields
    assert ("store.download", {"asset_id": ASSET, "quote": "q1", "allow_spend": True, "wait_s": 90}) in calls


def test_spending_can_be_turned_off_and_downloads_can_require_a_prompt(mcp_side, monkeypatch):
    t, calls, state = mcp_side
    monkeypatch.setenv("PAINTER_MCP_STORE_DOWNLOADS", "confirm")
    out = json.loads(_run(t.painter_store_download(ASSET, "q1", person_approved=True)))
    assert "confirm" in out["error"]
    monkeypatch.setenv("PAINTER_MCP_STORE_DOWNLOADS", "off")
    assert "turned off" in json.loads(_run(t.painter_store_download(ASSET, "q1", ctx=_Ctx(True))))["error"]
    monkeypatch.setenv("PAINTER_MCP_STORE_DOWNLOADS", "ask")
    monkeypatch.setenv("PAINTER_MCP_STORE_SPEND", "never")
    _paid(state)
    yes = _Ctx(True)
    assert "spending is turned off" in json.loads(_run(t.painter_store_download(ASSET, "q1", ctx=yes)))["error"]
    assert not yes.asked
    monkeypatch.setenv("PAINTER_MCP_STORE_SPEND", "sure")  # unknown: the strictest
    assert "turned off" in json.loads(_run(t.painter_store_download(ASSET, "q1", ctx=yes)))["error"]
    assert "store.download" not in [c[0] for c in calls]


def test_no_other_route_reaches_store_download(monkeypatch):
    from substance_painter_mcp import bridge
    from substance_painter_mcp.bridge import (
        BridgeError,
        PainterBridge,
        check_store_gate,
        grant_store_download,
    )

    bridge._PERMITS.clear()
    b = PainterBridge(port=1)  # nothing listens: the gate refuses before any connection
    for op, params in (("store.download", {"asset_id": ASSET, "quote": "q1", "allow_spend": True}),
                       ("bridge.batch", {"calls": [{"op": "store.download", "params": {}}]}),
                       ("bridge.batch", {"calls": [{"op": "bridge.batch", "params": {
                           "calls": [{"op": "store.download"}]}}]}),
                       ("jobs.start", {"kind": "op", "op": " Store.Download ", "params": {}})):
        with pytest.raises(BridgeError) as e:
            b.call(op, params)
        assert e.value.kind == "store_gate"
    # a permit is for one item, one time, and the cost the person approved
    grant_store_download(ASSET, "q1", allow_spend=False, by="test")
    with pytest.raises(BridgeError):
        check_store_gate("store.download", {"asset_id": ASSET, "quote": "q1", "allow_spend": True})
    grant_store_download(ASSET, "q1", allow_spend=False, by="test")
    with pytest.raises(BridgeError):
        check_store_gate("store.download", {"asset_id": ASSET, "quote": "other"})
    check_store_gate("store.download", {"asset_id": ASSET.upper(), "quote": "q1"})
    with pytest.raises(BridgeError):
        check_store_gate("store.download", {"asset_id": ASSET, "quote": "q1"})  # used up
    grant_store_download(ASSET, "q1", allow_spend=False, by="test")
    bridge._PERMITS[(ASSET, "q1")]["until"] -= bridge.PERMIT_TTL_S + 1
    with pytest.raises(BridgeError):
        check_store_gate("store.download", {"asset_id": ASSET, "quote": "q1"})  # expired
    check_store_gate("layers.tree", {})


def test_painter_side_floor(store, monkeypatch):
    registry, _storeops, page, clicks = store
    from substance_painter_mcp_bridge.registry import OpError

    q = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})["quote"]
    monkeypatch.setenv("SP_MCP_BRIDGE_STORE_DOWNLOADS", "off")
    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": q, "method": "js"})
    assert e.value.kind == "store_disabled"
    monkeypatch.delenv("SP_MCP_BRIDGE_STORE_DOWNLOADS")
    page["asset"] = PAGE_PAID
    q = registry.dispatch("store.asset", {"asset_id": ASSET, "picture": False})["quote"]
    monkeypatch.setenv("SP_MCP_BRIDGE_STORE_SPEND", "never")
    with pytest.raises(OpError) as e:
        registry.dispatch("store.download", {"asset_id": ASSET, "quote": q, "method": "js", "allow_spend": True})
    assert e.value.kind == "store_disabled" and not clicks


def test_store_ops_reject_unknown_parameters():
    import fake_painter as F

    F.install()
    from substance_painter_mcp_bridge import registry

    known = registry._KNOWN
    assert {"query", "kind", "category", "limit", "picture", "keep_open"} <= set(known["store.search"])
    assert {"asset_id", "quote", "allow_spend", "wait_s", "method", "keep_open"} <= set(known["store.download"])
