"""painter-cli: tools, ops and workflows from a terminal, against the fake Painter."""
from __future__ import annotations

import json
import socket

import pytest
from test_workflow import painter  # noqa: F401 - the fake Painter fixture

from substance_painter_mcp import cli


def out_json(capsys):
    return json.loads(capsys.readouterr().out)


def test_argv_split_and_values():
    pos, opts = cli.split_argv(["run", "wf", "a=1", "--dry-run", "--vars", '{"b": 2}', "--port=1234", "--", "--x"])
    assert pos == ["run", "wf", "a=1", "--x"]
    assert opts == {"--dry-run": True, "--vars": '{"b": 2}', "--port": "1234"}
    with pytest.raises(cli.UsageError, match="unknown option"):
        cli.split_argv(["--nope"])
    with pytest.raises(cli.UsageError, match="needs a value"):
        cli.split_argv(["--port"])
    text = {"type": "string"}
    either = {"anyOf": [{"type": "string"}, {"type": "object"}]}
    assert cli.coerce("123", text) == "123"
    assert cli.coerce('{"a": 1}', either) == '{"a": 1}'           # the tool reads its own JSON text
    assert cli.coerce("123", {"type": "integer"}) == 123
    assert cli.coerce("true", {"anyOf": [{"type": "boolean"}, {"type": "null"}]}) is True
    assert cli.coerce("[1, 2]", None) == [1, 2]
    assert cli.coerce("Rust", None) == "Rust"
    assert cli.parse_pairs(["a=@@x", "b=x=y"]) == {"a": "@x", "b": "x=y"}
    with pytest.raises(cli.UsageError, match="name=value"):
        cli.parse_pairs(["oops"])


def test_tools_by_short_name_with_typed_values(painter, capsys):  # noqa: F811
    assert cli.main(["insert_layer", "name=123", "texture_set=Body"]) == 0
    uid = out_json(capsys)["uid"]
    assert painter.names() == ["123"]                                   # text stays text
    assert cli.main(["call", "painter_set_layer", f"uid={uid}", "opacity=0.25", "--compact"]) == 0
    line = capsys.readouterr().out
    assert line.count("\n") == 1
    assert set(painter.state["nodes"][uid].opacity.values()) == {0.25}
    assert cli.main(["set_layer", "--args", json.dumps({"uid": uid, "name": "Renamed"})]) == 0
    capsys.readouterr()
    assert painter.names() == ["Renamed"]


def test_errors_and_exit_codes(painter, capsys):  # noqa: F811
    assert cli.main(["insert_layr"]) == 2
    assert "did you mean ['painter_insert_layer'" in capsys.readouterr().err
    assert cli.main(["set_layer", "uid=notanumber"]) == 1
    assert "uid" in out_json(capsys)["error"]
    assert cli.main(["delete_layer", "uid=4242"]) == 1
    assert "4242" in out_json(capsys)["error"]
    assert cli.main([]) == 2
    capsys.readouterr()


def test_not_connected_exit_code(capsys, monkeypatch):
    from substance_painter_mcp import server

    for k in ("host", "port", "timeout"):
        monkeypatch.setattr(server._bridge, k, getattr(server._bridge, k))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert cli.main(["--port", str(port), "--timeout", "3", "status"]) == 3
    assert out_json(capsys)["kind"] == "not_connected"
    assert cli.main(["op", "layers.tree", "--port", str(port)]) == 3
    capsys.readouterr()


def test_raw_ops(painter, capsys):  # noqa: F811
    assert cli.main(["op", "layers.insert_fill", "name=Op", "texture_set=Body"]) == 0
    uid = out_json(capsys)["uid"]
    assert cli.main(["op", "layers.find", "--params", '{"name": "Op"}']) == 0
    found = out_json(capsys)
    assert [h["uid"] for h in found["nodes"]] == [uid]


def test_help_and_tool_list(painter, capsys):  # noqa: F811
    assert cli.main(["help", "set_fill"]) == 0
    text = capsys.readouterr().out
    assert text.startswith("painter_set_fill") and "uid: integer (required)" in text
    assert cli.main(["tools", "workflow", "--json"]) == 0
    assert [t["name"] for t in out_json(capsys)] == ["painter_workflow_record", "painter_workflow_run",
                                                     "painter_workflows"]
    assert cli.main(["tools", "--profile", "core"]) == 0
    assert "painter_paint_stroke" not in capsys.readouterr().out
    assert cli.main(["status", "--help"]) == 0 and "usage:" in capsys.readouterr().out
    assert cli.main(["set_fill", "--help"]) == 0 and "channels_json" in capsys.readouterr().out


def test_record_and_run_workflows_from_the_terminal(painter, capsys, tmp_path):  # noqa: F811
    assert cli.main(["workflow", "record", "start", "cli wf"]) == 0
    capsys.readouterr()
    assert cli.main(["insert_layer", "name=Grime", "texture_set=Body"]) == 0
    capsys.readouterr()
    assert cli.main(["workflow", "record", "stop", "texture_set=Body"]) == 0
    saved = out_json(capsys)
    assert saved["saved"] == "cli wf" and saved["variables"] == {"texture_set": "Body"}
    assert cli.main(["run", "cli wf", "texture_set=Wings", "--dry-run"]) == 0
    dry = out_json(capsys)
    assert dry["steps"][0]["args"] == {"name": "Grime", "texture_set": "Wings"}
    assert painter.names(1) == []
    assert cli.main(["workflow", "run", "cli wf", "--vars", '{"texture_set": "Wings"}']) == 0
    capsys.readouterr()
    assert painter.names(1) == ["Grime"]
    f = tmp_path / "exported.json"
    assert cli.main(["workflow", "export", "cli wf", str(f)]) == 0
    capsys.readouterr()
    assert json.loads(f.read_text())["steps"][0]["tool"] == "painter_insert_layer"
    assert cli.main(["workflow", "save", "copy", str(f)]) == 0
    capsys.readouterr()
    assert cli.main(["workflow", "parameterize", "copy", "layer_name=Grime"]) == 0
    assert out_json(capsys)["replaced"] == {"layer_name": 1}
    assert cli.main(["run", "copy", "layer_name=Soot", "texture_set=Body"]) == 0
    capsys.readouterr()
    assert painter.names(0) == ["Soot", "Grime"]
    assert cli.main(["run", "missing wf"]) == 1
    assert "no workflow" in out_json(capsys)["error"]
    assert cli.main(["workflow", "save-recent", "last one", "--last", "1"]) == 0
    assert [s["call"] for s in out_json(capsys)["steps"]] == ["painter_insert_layer"]


def test_images_are_written_to_files(painter, capsys, tmp_path):  # noqa: F811
    from substance_painter_mcp import server
    from substance_painter_mcp.server import Image

    def picture_tool() -> list:
        return ['{"ok": true}', Image(data=b"\x89PNG fake", format="png")]

    server.mcp.add_tool(picture_tool, name="test_picture_tool")
    try:
        assert cli.main(["test_picture_tool", "--out", str(tmp_path / "shot")]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"ok": True}
        assert (tmp_path / "shot.png").read_bytes() == b"\x89PNG fake"
        assert "image:" in captured.err
    finally:
        server.mcp.remove_tool("test_picture_tool")
