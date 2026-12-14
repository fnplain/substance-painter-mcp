"""Painter's own warnings (painterlog): read from Painter's log file, since the project began
opening, deduplicated and capped, and carried by app.info (painter_status) and project.info
(painter_project_info). On load, Painter 12.2 showed "Failed to triangulate polygon (no ear
found)" in its status bar and the MCP surfaced nothing."""
from __future__ import annotations

import sys
from pathlib import Path

import fake_painter as F
import pytest

NGON = "[Warning] (Mesh) Failed to triangulate polygon (no ear found)"


@pytest.fixture()
def L(tmp_path, monkeypatch):
    log = tmp_path / "Adobe Substance 3D Painter" / "log.txt"
    log.parent.mkdir()
    log.write_text("[Info] (Painter) starting\n[Warning] (Shader) left over from before\n", encoding="utf-8")
    monkeypatch.setenv("SP_MCP_BRIDGE_PAINTER_LOG", str(log))
    F.install()
    from substance_painter_mcp_bridge import painterlog, registry

    class Api:
        file = log
        mod = painterlog

        @staticmethod
        def write(*lines):
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("".join(line + "\n" for line in lines))

        @staticmethod
        def call(op, **params):
            return registry.dispatch(op, params)

    return Api


@pytest.mark.parametrize("line, want", [
    (NGON, ("warning", "(Mesh) Failed to triangulate polygon (no ear found)")),
    ("[2026-01-02 10:00:00.123] [warning] [Mesh] no ear", ("warning", "[Mesh] no ear")),
    ("WARNING: (Scripting) deprecated", ("warning", "(Scripting) deprecated")),
    ("12:00:01 | ERROR | boom", ("error", "boom")),
    ("[Engine] [Critical] GPU lost", ("error", "(Engine) GPU lost")),
    ("(Qt) [12] [error] bad", ("error", "(Qt) bad")),
    ("Error: shader failed", ("error", "shader failed")),
    ("[Info] all good", None),
    ("[Debug] error while probing", None),
    ("[INFO] [Scripting] loading error plugin", None),
    ("Error handler installed", None),            # a message that only starts with "Error"
    ("Warning lights on", None),
    ("", None),
])
def test_levels_are_read_from_the_head_of_a_line(L, line, want):
    assert L.mod.level(line) == want


def test_repeats_are_counted_and_the_list_is_capped(L, monkeypatch):
    monkeypatch.setattr(L.mod, "MAX_ITEMS", 3)
    text = "\n".join([NGON, "[Error] a", NGON, "[Warning] b", "[Warning] c", "[Info] x", NGON])
    got, more = L.mod.parse(text)
    assert more == 1                                   # "a" is the oldest distinct message
    assert [e["message"] for e in got] == ["b", "c", "(Mesh) Failed to triangulate polygon (no ear found)"]
    assert got[-1] == {"level": "warning", "message": got[-1]["message"], "count": 3}


def test_status_and_project_info_carry_the_warnings_since_the_project_opened(L):
    L.mod.mark("the bridge began opening plane.spp")
    L.write("[Info] (Mesh) loading plane.fbx", NGON, NGON, "[Error] (Shader) compile failed")
    for op in ("app.info", "project.info"):
        got = L.call(op)
        warn = got["recent_warnings"]
        assert [(w["level"], w["count"]) for w in warn] == [("warning", 2), ("error", 1)], op
        assert "left over from before" not in str(warn)            # before the project began
        assert got["painter_log"]["log_file"] == str(L.file)
        assert got["painter_log"]["since"] == "the bridge began opening plane.spp"


def test_opening_a_project_marks_the_log(L, monkeypatch):
    pj = sys.modules["substance_painter.project"]
    spp = L.file.parent / "plane.spp"
    spp.write_text("spp")

    def open_(path):           # Painter logs while it loads the mesh
        L.write(NGON)

    monkeypatch.setattr(pj, "open", open_)
    monkeypatch.setattr(pj, "is_open", lambda: False)
    monkeypatch.setattr(pj, "file_path", lambda: str(spp), raising=False)
    from substance_painter_mcp_bridge import ops
    monkeypatch.setattr(ops, "_make_room", lambda close_current: None)
    monkeypatch.setattr(ops, "project_info", lambda params: {"open": True, **L.mod.summary()})
    got = L.call("project.open", file_path=str(spp))
    assert [w["message"] for w in got["recent_warnings"]] == [
        "(Mesh) Failed to triangulate polygon (no ear found)"]
    assert "plane.spp" in got["painter_log"]["since"]


def test_a_closed_project_starts_a_new_list(L):
    from substance_painter_mcp_bridge import ops
    L.mod.mark("the bridge began opening a.spp")
    L.write("[Warning] from a")
    ops._on_project_closed(None)
    L.write("[Warning] from b")
    assert [w["message"] for w in L.mod.recent()["warnings"]] == ["from b"]


def test_without_a_mark_the_end_of_the_log_is_read_and_said_so(L, monkeypatch):
    monkeypatch.setattr(L.mod, "TAIL_BYTES", 60)
    L.write("[Warning] " + "x" * 80, "[Warning] recent one")
    got = L.mod.recent()
    assert [w["message"] for w in got["warnings"]] == ["recent one"]   # the cut first line is dropped
    assert "already open" in got["since"]


def test_reading_is_bounded_and_survives_a_new_log(L, monkeypatch):
    L.mod.mark("start")
    monkeypatch.setattr(L.mod, "MAX_BYTES", 40)
    L.write("[Warning] old " + "y" * 100, "[Warning] newest")
    got = L.mod.recent()
    assert [w["message"] for w in got["warnings"]] == ["newest"] and got["read_from_byte"] > 0
    L.file.write_text("[Error] fresh session\n", encoding="utf-8")      # Painter restarted its log
    got = L.mod.recent()
    assert [w["message"] for w in got["warnings"]] == ["fresh session"] and "restarted" in got["since"]


def test_a_missing_log_is_reported_not_raised(L, monkeypatch, tmp_path):
    monkeypatch.setenv("SP_MCP_BRIDGE_PAINTER_LOG", str(tmp_path / "nowhere" / "log.txt"))
    got = L.call("app.info")
    assert "recent_warnings" not in got
    assert "SP_MCP_BRIDGE_PAINTER_LOG" in got["recent_warnings_unavailable"]


def test_painters_folder_is_found_from_the_user_shelf(L, monkeypatch, tmp_path):
    monkeypatch.delenv("SP_MCP_BRIDGE_PAINTER_LOG")
    res = sys.modules["substance_painter.resource"]
    shelf = type("Shelf", (), {"path": lambda self: str(L.file.parent / "assets")})()
    monkeypatch.setattr(res.Shelves, "user_shelf", lambda: shelf, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert L.mod.log_path() == L.file
    assert L.mod.candidates()[0] == L.file
