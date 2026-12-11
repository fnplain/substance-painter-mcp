"""Channels, the bake queue and texture sets (setops) against the in-memory imitation of Painter,
plus the MCP tools that drive them."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import fake_painter as F
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


@pytest.fixture()
def P():
    F.install()
    from substance_painter_mcp_bridge import registry

    class Api:
        state = F.STATE
        OpError = registry.OpError

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

    return Api


def ct(name):
    import substance_painter.textureset as ts

    return getattr(ts.ChannelType, name)


def body():
    return F.STATE["sets"][0]


# ---------------------------------------------------------------------------
# channels on several sets
# ---------------------------------------------------------------------------


def test_add_a_channel_on_every_set_in_one_undo_step(P):
    out = P.call("channels.set", channel="Opacity", format="L8", texture_set="*")
    assert [r["texture_set"] for r in out["texture_sets"]] == ["Body", "Wings"]
    assert all(r["added"] for r in out["texture_sets"])
    assert all(ct("Opacity") in t.stack.channels for t in F.STATE["sets"])
    assert [e for e in F.STATE["log"] if e[0] == "add_channel"] == [
        ("add_channel", "Body", "Opacity"),
        ("add_channel", "Wings", "Opacity"),
    ]


def test_emissive_is_created_by_painters_own_name(P):
    out = P.call("channels.set", channel="emissive", format="sRGB8", texture_set=["Wings"])
    row = out["texture_sets"][0]
    assert row["added"] and "EmissionColor" in [c["channel"] for c in row["channels"]]


def test_remove_dry_run_names_the_layers_that_would_lose_content(P):
    uid = P.call("layers.insert_fill", name="Paint")["uid"]
    dry = P.call("channels.set", channel="roughness", remove=True, dry_run=True)
    row = dry["texture_sets"][0]
    assert dry["dry_run"] and row["would_remove"] and row["channel"] == "SpecularRoughness"
    assert [u["uid"] for u in row["content_lost_in"]] == [uid]
    assert ct("SpecularRoughness") in body().stack.channels  # nothing changed
    gone = P.call("channels.set", channel="roughness", remove=True)["texture_sets"][0]
    assert gone["removed"] and ct("SpecularRoughness") not in body().stack.channels
    again = P.call("channels.set", channel="roughness", remove=True)["texture_sets"][0]
    assert again["removed"] is False and "no such channel" in again["note"]


def test_old_set_channel_op_keeps_its_answer(P):
    assert P.call("textureset.set_channel", channel="Opacity", format="L8")["added"] is True
    assert P.call("textureset.set_channel", channel="Opacity", format="L16")["edited"] is True
    assert P.call("textureset.set_channel", channel="Opacity", remove=True)["removed"] is True
    assert P.call("textureset.set_channel", channel="Opacity", remove=True)["removed"] is False


def test_usage_lists_unused_channels_and_hidden_ones(P):
    uid = P.call("layers.insert_fill", name="Rough only")["uid"]
    P.call("layers.edit", uid=uid, active_channels=["roughness"])
    P.call("channels.layer", uid=uid, hide=["roughness"])
    out = P.call("channels.usage")
    b = out["texture_sets"][0]
    assert b["channels"]["SpecularRoughness"]["used_by"] == 1
    assert b["channels"]["SpecularRoughness"]["hidden_on"][0]["uid"] == uid
    assert "BaseColor" in b["unused"] and "SpecularRoughness" not in b["unused"]
    assert b["unused_mb"] > 0 and b["channels"]["BaseColor"]["mb"] == 12.0  # 2048² x 3 bytes


# ---------------------------------------------------------------------------
# hide / show / solo a layer's channels
# ---------------------------------------------------------------------------


def test_hide_remembers_the_blending_and_show_puts_it_back(P):
    import substance_painter.layerstack as ls

    uid = P.call("layers.insert_fill", name="Grime")["uid"]
    node = F.STATE["nodes"][uid]
    node.set_blending_mode(ls.BlendingMode.Multiply, ct("BaseColor"))
    node.set_blending_mode(ls.BlendingMode.LinearDodge, ct("Height"))
    out = P.call("channels.layer", uids=[uid], hide=["base color", "height"])
    assert out["layers"][0]["changed"] == {"BaseColor": "hidden", "Height": "hidden"}
    assert node.get_blending_mode(ct("BaseColor")).name == "Disable"
    hidden = P.call("channels.layer")["layers_with_hidden_channels"]
    assert hidden[0]["uid"] == uid and hidden[0]["remembered"] == {
        "BaseColor": "Multiply",
        "Height": "LinearDodge",
    }
    back = P.call("channels.layer", uid=uid, show="all")
    assert back["layers"][0]["changed"] == {
        "BaseColor": "shown (Multiply)",
        "Height": "shown (LinearDodge)",
    }
    assert node.get_blending_mode(ct("BaseColor")).name == "Multiply"
    assert P.call("channels.layer")["layers_with_hidden_channels"] == []


def test_solo_and_show_with_a_chosen_mode_and_defaults(P):
    uid = P.call("layers.insert_fill", name="Rough")["uid"]
    node = F.STATE["nodes"][uid]
    out = P.call("channels.layer", uid=uid, solo="roughness")
    assert sorted(out["layers"][0]["hidden"]) == ["BaseColor", "BaseMetalness", "Height", "Normal"]
    # hidden in Painter's own UI (nothing remembered): Height comes back adding, others Normal
    import substance_painter.project as pj

    pj.Metadata("claude").set("hidden_channel_blending", "{}")
    P.call("channels.layer", uid=uid, show={"Normal": "Overlay", "height": None, "BaseColor": None})
    assert node.get_blending_mode(ct("Normal")).name == "Overlay"
    assert node.get_blending_mode(ct("Height")).name == "LinearDodge"
    assert node.get_blending_mode(ct("BaseColor")).name == "Normal"
    with pytest.raises(P.OpError, match="solo is on its own"):
        P.call("channels.layer", uid=uid, solo="roughness", hide=["height"])
    with pytest.raises(P.OpError, match="Name the layers"):
        P.call("channels.layer", hide=["height"])


def test_a_new_fill_with_no_channels_enabled_still_hides_and_shows(P):
    # live 12.2: a new fill has no active channel but blends every channel of the stack
    uid = P.call("layers.insert_fill", name="Empty fill")["uid"]
    node = F.STATE["nodes"][uid]
    node._active = set()
    out = P.call("channels.layer", uid=uid, hide=["roughness", "height"])
    assert sorted(out["layers"][0]["hidden"]) == ["Height", "SpecularRoughness"]
    found = P.call("channels.layer")["layers_with_hidden_channels"]
    assert found[0]["uid"] == uid and sorted(found[0]["hidden"]) == ["Height", "SpecularRoughness"]
    back = P.call("channels.layer", uid=uid, show="all")["layers"][0]
    assert back["changed"] == {"Height": "shown (Normal)", "SpecularRoughness": "shown (Normal)"}
    assert back["hidden"] == []


def test_show_falls_back_to_painters_defaults_for_a_new_layer(P):
    import substance_painter.layerstack as ls

    uid = P.call("layers.insert_paint", name="Paint")["uid"]
    node = F.STATE["nodes"][uid]
    for c in ("Normal", "Height"):
        node.set_blending_mode(ls.BlendingMode.Disable, ct(c))  # hidden in Painter's own UI
    P.call("channels.layer", uid=uid, show="all")
    assert node.get_blending_mode(ct("Normal")).name == "NormalMapDetail"
    assert node.get_blending_mode(ct("Height")).name == "LinearDodge"


def test_paint_layers_count_for_every_channel(P):
    uid = P.call("layers.insert_paint", name="Hand painted")["uid"]
    b = P.call("channels.usage")["texture_sets"][0]
    assert b["unused"] == [] and b["channels"]["BaseColor"]["paint_layers"] == 1
    lost = P.call("channels.set", channel="height", remove=True, dry_run=True)["texture_sets"][0]
    assert lost["content_lost_in"] == [
        {"uid": uid, "path": "Hand painted", "hidden": False, "may_hold_paint": True}
    ]


def test_a_gone_or_unsuitable_layer_is_skipped_and_reported(P):
    good = P.call("layers.insert_fill", name="Good")["uid"]
    masked = P.call("layers.insert_fill", name="Masked")["uid"]
    eff = P.call("effects.insert", kind="levels", uid=masked, stack="mask")["inserted"][0]["uid"]
    out = P.call("channels.layer", uids=[good, eff, 999999], hide=["roughness"])
    assert [r["uid"] for r in out["layers"]] == [good]
    assert [s["uid"] for s in out["skipped"]] == [eff, 999999]
    assert "mask stack" in out["skipped"][0]["reason"]
    with pytest.raises(P.OpError, match="mask stack"):  # nothing left to change
        P.call("channels.layer", uids=[eff], hide="all")


def test_memory_of_another_layer_under_the_same_uid_is_not_used(P):
    import substance_painter.layerstack as ls
    import substance_painter.project as pj

    uid = P.call("layers.insert_fill", name="Grime")["uid"]
    node = F.STATE["nodes"][uid]
    node.set_blending_mode(ls.BlendingMode.Multiply, ct("BaseColor"))
    P.call("channels.layer", uid=uid, hide=["base color"])
    memo = json.loads(pj.Metadata("claude").get("hidden_channel_blending"))
    assert memo[str(uid)] == {
        "layer": "Grime",
        "texture_set": "Body",
        "modes": {"BaseColor": "Multiply"},
    }
    memo[str(uid)]["layer"] = "Some other layer"  # e.g. uids handed out again after a reopen
    pj.Metadata("claude").set("hidden_channel_blending", json.dumps(memo))
    out = P.call("channels.layer", uid=uid, show=["base color"])["layers"][0]
    assert out["changed"] == {"BaseColor": "shown (Normal)"} and "another layer" in out["note"]


def test_layer_channels_on_a_layered_material_use_its_first_stack(P, monkeypatch):
    t = body()
    monkeypatch.setattr(t, "get_stack", lambda name="": (_ for _ in ()).throw(ValueError(name)))
    out = P.call("channels.set", channel="Opacity", format="L8")
    assert out["texture_sets"][0]["added"]


def test_mask_effects_have_no_channels(P):
    uid = P.call("layers.insert_fill", name="Masked")["uid"]
    eff = P.call("effects.insert", kind="levels", uid=uid, stack="mask")
    with pytest.raises(P.OpError, match="mask stack"):
        P.call("channels.layer", uid=eff["inserted"][0]["uid"], hide="all")


# ---------------------------------------------------------------------------
# the viewport's channel view
# ---------------------------------------------------------------------------

#: the 3D viewport's view menu, as read live on 12.2 (jet scratch copy)
LIVE_ITEMS = [
    "Lighting",
    "Material",
    "Single channel",
    "Base color",
    "Height",
    "Roughness",
    "Metallic",
    "Normal",
    "Opacity",
    "Normal+height+mesh",
    "Mask",
    "Mesh maps",
    "Normal",
    "World space normal",
]


def test_view_index_reads_sections_and_aliases(P):
    from substance_painter_mcp_bridge.setops import view_index

    assert view_index(LIVE_ITEMS, "material") == 1
    assert view_index(LIVE_ITEMS, "Roughness") == 5
    assert view_index(LIVE_ITEMS, "SpecularRoughness") == 5  # OpenPBR name -> the menu's label
    assert view_index(LIVE_ITEMS, "base_metalness") == 6
    assert view_index(LIVE_ITEMS, "base color") == 3
    assert view_index(LIVE_ITEMS, "normal") == 7  # the channel first
    assert view_index(LIVE_ITEMS, "mesh:normal") == 12  # the baked map
    assert view_index(LIVE_ITEMS, "mesh: wsn") == 13
    assert view_index(LIVE_ITEMS, "mask") == 10
    assert view_index(LIVE_ITEMS, "mesh:ao") is None  # not offered in this project
    assert view_index(LIVE_ITEMS, "single channel") is None  # a header, not a view


class Combo:
    """The view menu. Like the live viewer, a view it applies shows in every twin menu;
    ``refuse``: entries the viewer does not apply (the menu alone changes)."""

    def __init__(self, items, follows=True, visible=True, name="", twins=(), refuse=()):
        self.items, self.idx, self.follows, self.visible, self.name = (
            list(items),
            1,
            follows,
            visible,
            name,
        )
        self.twins, self.refuse = list(twins), set(refuse)
        outer = self

        class Sig:
            def emit(self, i):
                outer.emitted = i
                if i not in outer.refuse:
                    for t in outer.twins:
                        t.idx = i

        self.activated = Sig()

    def count(self):
        return len(self.items)

    def itemText(self, i):
        return self.items[i]

    def currentIndex(self):
        return self.idx

    def currentText(self):
        return self.items[self.idx]

    def setCurrentIndex(self, i):
        if self.follows:
            self.idx = i

    def isVisible(self):
        return self.visible

    def objectName(self):
        return self.name


class StepAction:
    """DISPLAY_NEXT_CHANNEL: the next channel entry, wrapping around."""

    def __init__(self, combo, entries):
        self.combo, self.entries = combo, entries

    def trigger(self):
        c = self.combo
        nxt = [i for i in self.entries if i > c.idx]
        c.idx = nxt[0] if nxt else self.entries[0]
        for t in c.twins:
            t.idx = c.idx


def test_channel_view_by_menu_and_by_shortcut(P, monkeypatch):
    from substance_painter_mcp_bridge import setops

    twin = Combo(LIVE_ITEMS, visible=False)
    combo = Combo(LIVE_ITEMS, twins=[twin])
    monkeypatch.setattr(setops, "_view_widgets", lambda: (combo, [twin], {}))
    out = P.call("display.channel_view", view="roughness")
    assert out["view"] == "Roughness" and out["switched_by"] == "menu" and combo.emitted == 5
    assert out["choices"]["mesh"] == ["Normal", "World space normal"]
    assert P.call("display.channel_view")["view"] == "Roughness"

    stubborn = Combo(LIVE_ITEMS, follows=False)
    act = StepAction(stubborn, [3, 4, 5, 6, 7, 8, 9, 10])
    monkeypatch.setattr(
        setops, "_view_widgets", lambda: (stubborn, [], {"DISPLAY_NEXT_CHANNEL": act})
    )
    assert P.call("display.channel_view", view="height")["switched_by"] == "shortcut"
    assert stubborn.currentText() == "Height"
    monkeypatch.setattr(setops, "_view_widgets", lambda: (Combo(LIVE_ITEMS, follows=False), [], {}))
    with pytest.raises(P.OpError, match="did not switch"):
        P.call("display.channel_view", view="height")
    # Lighting has no shortcut: the mesh-map one must not be pressed, the view stays as it was
    stuck = Combo(LIVE_ITEMS, follows=False)
    stuck.idx = 5
    maps = StepAction(stuck, [12, 13])
    monkeypatch.setattr(
        setops, "_view_widgets", lambda: (stuck, [], {"DISPLAY_NEXT_ADDITIONAL_MAP": maps})
    )
    with pytest.raises(P.OpError, match="did not switch the view to 'Lighting'"):
        P.call("display.channel_view", view="lighting")
    assert stuck.currentText() == "Roughness"
    # live 12.2: the menu showed Lighting but the viewer kept Material (its twin menus too)
    twin = Combo(LIVE_ITEMS, visible=False)
    menu = Combo(LIVE_ITEMS, twins=[twin], refuse={0})
    monkeypatch.setattr(setops, "_view_widgets", lambda: (menu, [twin], {}))
    with pytest.raises(P.OpError, match="other view menus \\['Material'\\]"):
        P.call("display.channel_view", view="lighting")
    assert menu.currentText() == "Material" and twin.currentText() == "Material"
    assert P.call("display.channel_view", view="height")["other_views"] == ["Height"]
    with pytest.raises(P.OpError, match="No view 'sparkle'"):
        P.call("display.channel_view", view="sparkle")
    monkeypatch.setattr(setops, "_view_widgets", lambda: (None, [], {}))
    with pytest.raises(P.OpError, match="not found"):
        P.call("display.channel_view")


# ---------------------------------------------------------------------------
# bake queue: only some maps, at a size, settings put back
# ---------------------------------------------------------------------------


def test_bake_only_ao_at_4k_then_settings_come_back(P):
    out = P.call("bake.run", texture_sets="*", maps=["ambient occlusion"], size=4096)
    assert (
        out["running"] and out["current"]["texture_set"] == "Body" and out["pending"] == ["Wings"]
    )
    assert out["maps"] == ["AO"] and out["size"] == [4096, 4096]
    assert F.STATE["bakes"] == [{"texture_set": "Body", "enabled": ["AO"], "size": (12, 12)}]
    with pytest.raises(P.OpError, match="already running"):
        P.call("bake.run", texture_sets="*")
    with pytest.raises(P.OpError, match="already running"):
        P.call("baking.bake")
    F.fire("BakingProcessEnded", status="Success")
    # Body's own settings are back; Wings is baking with the run's
    assert [u.name for u in F.STATE["bake"]["Body"]["enabled"]] == ["AO", "Curvature"]
    assert F.STATE["bake"]["Body"]["common"]["OutputSize"].value() == (11, 11)
    assert F.STATE["bakes"][1] == {"texture_set": "Wings", "enabled": ["AO"], "size": (12, 12)}
    F.fire("BakingProcessEnded", status="Success")
    st = P.call("bake.run")
    assert not st["running"] and [d["texture_set"] for d in st["done"]] == ["Body", "Wings"]
    assert all(d["status"] == "Success" and d["restored"] is True for d in st["done"])
    assert "total_seconds" in st
    assert F.STATE["bake"]["Wings"]["common"]["OutputSize"].value() == (11, 11)


def test_the_queue_goes_back_to_the_painting_mode_when_it_ends(P):
    P.call("bake.run", texture_sets="*", maps=["AO"])
    assert F.STATE["ui_mode"] == "Baking"
    F.fire("BakingProcessEnded", status="Success")
    assert F.STATE["ui_mode"] == "Baking"  # still baking Wings
    F.fire("BakingProcessEnded", status="Success")
    st = P.call("bake.run")
    assert F.STATE["ui_mode"] == "Edition" and st["ui_mode"] == "Edition"
    assert ("switch_to_mode", "Edition") in F.STATE["log"]


def test_a_single_bake_also_goes_back_and_waits_for_a_queue(P):
    from substance_painter_mcp_bridge import ops, setops

    ops._events_connected = False
    ops.connect_events()  # the plugin does this when it starts
    P.call("baking.bake", texture_set="Wings")
    assert F.STATE["ui_mode"] == "Baking"
    F.fire("BakingProcessEnded", status="Success")
    assert F.STATE["ui_mode"] == "Edition"
    assert P.call("baking.status")["ui_mode"] == "Edition"
    # a queue between two sets (its next bake not started yet) is still busy
    setops._q["ending"] = {"texture_set": "Body"}
    try:
        with pytest.raises(P.OpError, match="already running"):
            P.call("baking.bake")
    finally:
        setops._q["ending"] = None


def test_a_half_applied_override_is_put_back(P, monkeypatch):
    import substance_painter.baking as bk

    def refuse(values):
        raise RuntimeError("OutputSize is locked")

    monkeypatch.setattr(bk.BakingParameters, "set", staticmethod(refuse))
    out = P.call("bake.run", texture_sets="Body", maps=["AO"], size=4096)
    assert out["done"][0]["status"] == "Error" and out["done"][0]["restored"] is True
    assert [u.name for u in F.STATE["bake"]["Body"]["enabled"]] == ["AO", "Curvature"]


def test_progress_and_cancel_need_no_project(P, monkeypatch):
    import substance_painter.project as pj

    monkeypatch.setattr(pj, "is_open", lambda: False)
    assert P.call("bake.run")["running"] is False
    assert P.call("bake.run", cancel=True)["cancelled"] is False
    with pytest.raises(P.OpError, match="No project"):
        P.call("bake.run", texture_sets="*")


def test_keep_settings_leaves_the_run_settings(P):
    P.call("bake.run", texture_sets="Wings", maps="curvature", keep_settings=True)
    F.fire("BakingProcessEnded", status="Success")
    assert [u.name for u in F.STATE["bake"]["Wings"]["enabled"]] == ["Curvature"]


def test_cancel_lets_the_running_set_finish_and_skips_the_rest(P):
    P.call("bake.run", texture_sets=["Body", "Wings"], maps="all")
    assert len(F.STATE["bakes"][0]["enabled"]) == 10
    out = P.call("bake.run", cancel=True)
    assert out["cancelled"] and out["skipped"] == ["Wings"]
    assert "finishes" in out["current"]["note"]
    assert ("request_stop", "Body") not in F.STATE["log"]
    F.fire("BakingProcessEnded", status="Success")
    st = P.call("bake.run")
    assert not st["running"] and st["done"][0]["status"] == "Success"
    assert st["done"][0]["restored"] is True and "stop_answers" not in st["done"][0]
    assert [u.name for u in F.STATE["bake"]["Body"]["enabled"]] == ["AO", "Curvature"]
    assert len(F.STATE["bakes"]) == 1
    assert P.call("bake.run", cancel=True)["cancelled"] is False


def test_a_stop_is_only_sent_once_painter_has_started_the_bake(P):
    # live 12.2: request_stop in the same call as bake_async wedged the bake for good
    qtimer = sys.modules["PySide6"].QtCore.QTimer
    qtimer.singleShot.reset_mock()
    P.call("bake.run", texture_sets="*", maps=["AO"])
    out = P.call("bake.run", cancel=True, stop_running=True)
    assert out["current"]["stop"] == "held until Painter has started the bake"
    assert ("request_stop", "Body") not in F.STATE["log"]
    F.fire("BakingProcessAboutToStart", stop_source=None)  # started: wait STOP_SETTLE
    assert ("request_stop", "Body") not in F.STATE["log"]
    ms, again = qtimer.singleShot.call_args[0]
    assert 0 < ms <= 1000
    from substance_painter_mcp_bridge import setops

    setops._live["began"] -= setops.STOP_SETTLE  # a moment later, the timer fires
    again()
    assert ("request_stop", "Body") in F.STATE["log"]
    cur = P.call("bake.run")["current"]
    assert cur["stop"] == "sent" and cur["answers"] == [True]
    F.fire("BakingProcessEnded", status="Cancel")
    st = P.call("bake.run")
    assert st["done"][0]["stop_answers"] == [True] and st["skipped"] == ["Wings"]
    assert not st["running"] and st["done"][0]["restored"] is True


def test_progress_from_painter_lets_the_stop_go_at_once(P):
    P.call("bake.run", texture_sets=["Body"], maps=["AO"])
    P.call("bake.run", cancel=True, stop_running=True)
    F.fire("BakingProcessProgress", progress=0.25)
    assert ("request_stop", "Body") in F.STATE["log"]
    assert P.call("bake.run")["current"]["progress"] == 0.25


def test_a_single_bake_is_stopped_the_same_way(P):
    P.call("baking.bake", texture_set="Wings")
    out = P.call("baking.cancel")
    assert out["cancelled"] and out["stop"] == "held until Painter has started the bake"
    assert ("request_stop", "Wings") not in F.STATE["log"]
    F.fire("BakingProcessProgress", progress=0.1)
    assert ("request_stop", "Wings") in F.STATE["log"]


def test_a_set_that_cannot_start_is_reported_and_the_queue_goes_on(P):
    F.STATE["bake_refuse"] = {"Body"}
    out = P.call("bake.run", texture_sets="*", maps=["AO"])
    assert out["done"][0]["texture_set"] == "Body" and out["done"][0]["status"] == "Error"
    assert "busy" in out["done"][0]["error"] and out["done"][0]["restored"] is True
    assert out["current"]["texture_set"] == "Wings"


def test_bake_queue_refuses_bad_maps_and_sizes(P):
    with pytest.raises(P.OpError, match="mesh map"):
        P.call("bake.run", texture_sets="*", maps=["sparkle"])
    with pytest.raises(P.OpError, match="power of two"):
        P.call("bake.run", texture_sets="*", size=3000)
    with pytest.raises(P.OpError, match="No texture set"):
        P.call("bake.run", texture_sets=["Nope"])
    assert not P.call("bake.run")["running"]


def test_old_queue_op_uses_the_same_queue(P):
    out = P.call("baking.queue", texture_sets="*")
    assert out["current"]["texture_set"] == "Body"
    assert P.call("bake.run")["pending"] == ["Wings"]


def test_mesh_maps_list_what_is_baked_and_what_needs_a_bake(P):
    import substance_painter.baking as bk
    import substance_painter.resource as rs
    import substance_painter.textureset as ts

    body().set_mesh_map_resource(
        ts.MeshMapUsage.AO, rs.ResourceID("project0", "ambient occlusion Body")
    )
    bk.set_linked_group_common_parameters(F.STATE["sets"], body())
    out = P.call("bake.maps")
    b = out["texture_sets"][0]
    assert b["baked"] == ["AO"] and b["needs_bake"] == ["Curvature"]
    assert b["maps"]["AO"]["resource"] == "resource://project0/ambient occlusion Body"
    assert b["output_size"] == [2048, 2048] and b["common_settings_linked_with"] == ["Wings"]
    assert len(b["maps"]) == 10
    with pytest.raises(P.OpError, match="Nothing is baked"):
        P.call("bake.maps", texture_set="Wings", export_dir="/tmp/x")


# ---------------------------------------------------------------------------
# texture sets: resolution for many, UV tiles, names, auto-unwrap
# ---------------------------------------------------------------------------


def test_resolution_for_all_sets_in_one_call_and_by_scale(P):
    out = P.call("textureset.resolution", texture_set="*", size=1024)
    assert out["changed"] == 2 and out["calls"] == 1
    assert ("set_resolutions", ["Body", "Wings"], (1024, 1024)) in F.STATE["log"]
    again = P.call("textureset.resolution", texture_set="*", size=1024)
    assert again["changed"] == 0 and again["calls"] == 0
    body().res = type(body().res)(4096, 4096)
    scaled = P.call("textureset.resolution", texture_set="*", scale=0.5)
    assert [r["after"] for r in scaled["texture_sets"]] == [[2048, 2048], [512, 512]] and scaled[
        "calls"
    ] == 2
    with pytest.raises(P.OpError, match="power of two"):
        P.call("textureset.resolution", texture_set="Wings", scale=0.1)
    with pytest.raises(P.OpError, match="size or scale"):
        P.call("textureset.resolution", texture_set="Wings")
    assert P.call("textureset.set_resolution", size=2048) == {
        "texture_set": "Body",
        "resolution": [2048, 2048],
        "unchanged": True,
    }


def test_uv_tiles_listed_and_renamed(P):
    out = P.call(
        "textureset.uv_tiles",
        texture_set="Wings",
        names={"1002": "Wing right"},
        descriptions={"1001": "left"},
    )
    tiles = {t["udim"]: t for t in out["uv_tiles"]}
    assert tiles[1002]["name"] == "Wing right" and tiles[1001]["description"] == "left"
    assert tiles[1002]["u"] == 1 and tiles[1002]["resolution"] == [2048, 2048]
    assert tiles[1001]["meshes"] == ["tile1001_mesh"]
    assert P.call("textureset.uv_tiles", texture_set="Body")["note"].startswith(
        "This texture set does not"
    )
    with pytest.raises(P.OpError, match="No UV tile"):
        P.call("textureset.uv_tiles", texture_set="Wings", names={"1009": "x"})


def test_rename_writes_description_and_reports_an_unsupported_name(P):
    out = P.call("textureset.rename", texture_set="Wings", description="both wings, UDIM")
    assert out["description"] == "both wings, UDIM"
    with pytest.raises(P.OpError, match="no way to change"):
        P.call("textureset.rename", texture_set="Wings", name="Wing")
    with pytest.raises(P.OpError, match="already called"):
        P.call("textureset.rename", texture_set="Wings", name="Body")


def test_names_are_written_through_a_property_as_on_12_2(P):
    from substance_painter_mcp_bridge.setops import _set_text

    class Tile:  # 12.2: TextureSet.name / description and UVTile.name are properties
        def __init__(self):
            self._name = "1001"

        @property
        def name(self):
            return self._name

        @name.setter
        def name(self, v):
            if not v:
                raise ValueError("empty")
            self._name = v

    t = Tile()
    assert _set_text(t, "name", "Wing left") == "property" and t.name == "Wing left"
    with pytest.raises(P.OpError, match="refused"):
        _set_text(t, "name", "")


def test_new_ops_refuse_unknown_parameters(P):
    from substance_painter_mcp_bridge import registry

    for name in (
        "channels.set",
        "channels.usage",
        "channels.layer",
        "display.channel_view",
        "bake.run",
        "bake.maps",
        "textureset.resolution",
        "textureset.uv_tiles",
        "textureset.rename",
    ):
        assert registry._KNOWN.get(name) is not None, name
    with pytest.raises(P.OpError, match="Unknown parameter"):
        P.call("bake.run", texture_sets="*", map=["AO"])


# ---------------------------------------------------------------------------
# the MCP tools, with the bridge answering from the fake
# ---------------------------------------------------------------------------


@pytest.fixture()
def tools(monkeypatch):
    F.install()
    from substance_painter_mcp_bridge import registry

    from substance_painter_mcp import server, tools_channels, tools_pro
    from substance_painter_mcp.bridge import BridgeError

    sent = []

    class Bridge:
        def call(self, op, params=None, timeout=None):
            sent.append((op, params))
            try:
                return json.loads(
                    json.dumps(
                        registry.dispatch(op, json.loads(json.dumps(params or {}))), default=str
                    )
                )
            except registry.OpError as exc:
                raise BridgeError(str(exc), kind=exc.kind) from exc

    monkeypatch.setattr(server, "_bridge", Bridge())
    monkeypatch.setattr(tools_pro, "_bridge", server._bridge)
    monkeypatch.setattr(
        tools_pro.time, "sleep", lambda s: F.fire("BakingProcessEnded", status="Success")
    )
    return type("T", (), {"server": server, "pro": tools_pro, "ch": tools_channels, "sent": sent})


def test_tools_set_channel_and_resolution_on_every_set(tools):
    out = json.loads(tools.server.painter_set_channel("Opacity", "L8", texture_set="*"))
    assert len(out["texture_sets"]) == 2
    out = json.loads(
        tools.server.painter_set_channel(
            "Opacity", remove=True, texture_set='["Wings"]', dry_run=True
        )
    )
    assert out["dry_run"] and out["texture_sets"][0]["texture_set"] == "Wings"
    out = json.loads(tools.server.painter_set_resolution(1024, texture_set="all"))
    assert out["changed"] == 2
    out = json.loads(tools.server.painter_set_resolution(scale=2, texture_set="Body"))
    assert out["texture_sets"][0]["after"] == [2048, 2048]


def test_tool_bake_sets_bakes_only_the_named_maps_and_waits(tools):
    out = json.loads(tools.pro.painter_bake_sets("*", maps_json='["AO"]', size=1024))
    assert out["finished"] and [d["texture_set"] for d in out["done"]] == ["Body", "Wings"]
    assert [b["enabled"] for b in F.STATE["bakes"]] == [["AO"], ["AO"]]
    assert [b["size"] for b in F.STATE["bakes"]] == [(10, 10), (10, 10)]
    linked = json.loads(tools.pro.painter_bake_sets("*", link_from="Body", bake=False))
    assert linked["linked"]["linked"] == ["Body", "Wings"]
    unl = json.loads(tools.pro.painter_bake_sets(unlink=True, bake=False))
    assert unl["linked"] == {"unlinked": True}
    status = json.loads(tools.server.painter_baking_status())
    assert status["queue"]["running"] is False and "bake" in status


def test_tool_texture_set_actions_and_channels(tools):
    maps = json.loads(tools.pro.painter_texture_set_tools("mesh_maps", texture_set="Body"))
    assert maps["texture_sets"][0]["needs_bake"] == ["AO", "Curvature"]
    tiles = json.loads(
        tools.pro.painter_texture_set_tools(
            "uv_tiles", texture_set="Wings", names_json='{"1001": "Left"}'
        )
    )
    assert tiles["uv_tiles"][0]["name"] == "Left"
    ren = json.loads(
        tools.pro.painter_texture_set_tools("rename", texture_set="Body", description="hull")
    )
    assert ren["description"] == "hull"
    usage = json.loads(tools.ch.painter_channels())
    assert usage["texture_sets"][0]["texture_set"] == "Body"
    err = json.loads(tools.ch.painter_channels("solo", uids_json="[1]", channels_json="all"))
    assert "exactly one" in err["error"]
    err = json.loads(tools.ch.painter_channels("hide", channels_json="roughness"))
    assert "uids_json" in err["error"]
    assert json.loads(tools.ch.painter_channels("view"))["error"]  # no viewport in the fake


# ---------------------------------------------------------------------------
# curves through levels
# ---------------------------------------------------------------------------


def test_a_curve_is_fitted_to_levels_settings(P):
    from substance_painter_mcp_bridge.curves import fit_levels, levels_value

    # a gamma curve with crushed blacks: levels can follow it exactly
    want = {"input_min": 0.1, "input_max": 0.9, "gamma": 2.0, "output_min": 0.0, "output_max": 1.0}
    pts = [[x / 10, levels_value(x / 10, want)] for x in range(11)]
    fit = fit_levels(pts)
    assert fit["max_error"] <= 0.01 and "note" not in fit
    assert abs(fit["parameters"]["gamma"] - 2.0) < 0.1
    # live 12.2: 0.25 with gamma 2 gives 0.0625
    assert abs(levels_value(0.25, {**want, "input_min": 0, "input_max": 1}) - 0.0625) < 1e-9
    s_curve = fit_levels(
        [[0, 0], [0.1, 0.022], [0.2, 0.0676], [0.3, 0.1556], [0.4, 0.3029], [0.5, 0.5]]
        + [[0.6, 0.6971], [0.7, 0.8444], [0.8, 0.9324], [0.9, 0.978], [1, 1]]
    )
    assert s_curve["max_error"] > 0.02 and "S-curve" in s_curve["note"]
    # few points: the plainest settings (gamma 1, input range spanning the points)
    assert fit_levels([[0, 0.2], [1, 0.8]])["parameters"]["gamma"] == 1.0
    clip = fit_levels([[0.2, 0], [0.8, 1]])["parameters"]
    assert (clip["input_min"], clip["input_max"], clip["gamma"]) == (0.2, 0.8, 1.0)
    assert fit_levels([[0, 0], [0.5, 0.25], [1, 1]])["parameters"]["gamma"] == 2.0
    down = fit_levels({0: 1, 1: 0})
    assert down["inverted"] and down["max_error"] < 0.01
    with pytest.raises(ValueError, match="two"):
        fit_levels([[0.5, 0.5]])


def test_levels_effect_by_curve(P):
    uid = P.call("layers.insert_fill", name="Rough")["uid"]
    out = P.call(
        "effects.insert",
        kind="levels",
        uid=uid,
        stack="content",
        channel="roughness",
        parameters={"curve": [[0, 0.2], [1, 0.8]], "clamp": True},
    )
    p = out["inserted"][0]["parameters"]
    assert abs(p["output_min"] - 0.2) < 0.01 and abs(p["output_max"] - 0.8) < 0.01
    assert out["curve_fit"]["max_error"] < 0.01
    with pytest.raises(P.OpError, match="in and out go from 0 to 1"):
        P.call(
            "effects.insert",
            kind="levels",
            uid=uid,
            stack="content",
            parameters={"curve": [[0, 2], [1, 0]]},
        )


def test_workflows_know_the_channel_bake_and_texture_set_tools():
    from substance_painter_mcp import workflow as W

    # only-looking calls are not recorded
    assert W.is_read_only("painter_channels", {})
    assert W.is_read_only("painter_channels", {"action": "hidden"})
    assert W.is_read_only("painter_channels", {"action": "view"})
    assert not W.is_read_only("painter_channels", {"action": "view", "view": "roughness"})
    assert not W.is_read_only("painter_channels", {"action": "hide", "uids_json": [1]})
    assert W.is_read_only("painter_texture_set_tools", {"action": "mesh_maps"})
    assert not W.is_read_only("painter_texture_set_tools",
                              {"action": "mesh_maps", "export_dir": "out"})
    assert W.is_read_only("painter_texture_set_tools", {"action": "uv_tiles", "texture_set": "A"})
    assert not W.is_read_only("painter_texture_set_tools",
                              {"action": "uv_tiles", "names_json": {"1001": "x"}})
    assert not W.is_read_only("painter_texture_set_tools", {"action": "rename", "name": "B"})
    assert W.is_read_only("painter_baking_status", {})
    assert not W.is_read_only("painter_baking_status", {"cancel": True})
    assert W.is_read_only("painter_call", {"op": "channels.usage"})

    # what a trial skips, and what an undo does not put back
    hide = {"tool": "painter_channels"}
    assert W.outside_history(hide, {"action": "hide", "uids_json": [1]}) is None
    assert W.not_restored(hide, {"action": "hide"}) is None
    assert W.not_restored(hide, {"action": "view", "view": "height"})
    assert W.outside_history({"tool": "painter_baking_status"}, {"cancel": True})
    assert W.outside_history({"tool": "painter_bake_sets"}, {})
    assert W.outside_history({"tool": "painter_texture_set_tools"}, {"action": "rename"})
    assert W.not_restored({"tool": "painter_call"}, {"op": "display.channel_view"})
    assert W.outside_history({"op": "bake.run"}, {})
    assert W.outside_history({"op": "channels.set"}, {})
