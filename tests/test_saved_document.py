import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from substance_painter_mcp.surface import saved as SV  # noqa: E402


def _doc(tmp_path):
    chains = tmp_path / "lines.json"
    chains.write_text(json.dumps([{"points": [[0, 0, 0], [1, 0, 0]], "closed": False}]))
    return {"mask_bits": "auto", "layers": [
        {"name": "Panel lines", "fill": {"basecolor": "#111111"}, "mask": {"curves": {"chains": "lines.json", "width": 1.5}}},
        {"name": "Grime", "mask": {"mul": [{"band": {"chains": str(chains), "radius": 4}}, {"dirt": {"level": 0.5}}]}},
        {"name": "Traced", "mask": {"curves": {"chains": [{"points": [[0.123456789, 1, 2]], "closed": False}], "width": 1}}},
        {"name": "From ref", "mask": {"project": {"ref": "r1", "mode": "color", "color": "#ff0000"}}},
    ]}


def test_store_merge_and_restore_round_trip(tmp_path):
    doc, files = SV.storable(_doc(tmp_path), str(tmp_path))
    # one chains file referenced twice (relative and absolute) is stored once
    assert len(files) == 1
    key = next(iter(files))
    assert doc["layers"][0]["mask"]["curves"]["chains"] == SV.SAVED_PREFIX + key
    assert doc["layers"][1]["mask"]["mul"][0]["band"]["chains"] == SV.SAVED_PREFIX + key
    assert doc["layers"][2]["mask"]["curves"]["chains"][0]["points"][0][0] == 0.1235
    assert doc["layers"][3]["mask"] == {"reference": {"ref_id": "r1", "mode": "color", "color": "#ff0000"}}
    assert doc["mask_bits"] == "auto"

    # re-sending one layer replaces it in place; a new layer goes on top
    upd = {"layers": [{"name": "Grime", "mask": "all"}, {"name": "Serial", "mask": "all"}]}
    merged = SV.merge(doc, upd)
    assert [L["name"] for L in merged["layers"]] == ["Panel lines", "Grime", "Traced", "From ref", "Serial"]
    assert merged["layers"][1]["mask"] == "all"

    # after a restart: files come back from the metadata and paths point at them
    packed = {k: SV.pack_file(v) for k, v in files.items()}
    back, missing = SV.restore(json.loads(SV.dumps(doc)), packed, str(tmp_path / "restored"))
    assert missing == []
    p = back["layers"][0]["mask"]["curves"]["chains"]
    assert os.path.isfile(p) and json.load(open(p))[0]["points"][1] == [1, 0, 0]
    back2, missing2 = SV.restore(json.loads(SV.dumps(doc)), {}, str(tmp_path / "elsewhere"))
    assert missing2 == [key]


def test_paint_and_build_tools_keep_the_document_in_the_project(tmp_path, monkeypatch):
    from substance_painter_mcp import server

    meta: dict = {}

    def fake_raw(op, params, timeout=None):
        if op == "surface.find":                 # every layer is still in Painter
            return {"layers": [{"name": L["name"], "found": {"Body": 1}} for L in params["layers"]]}, ""
        assert op == "project.metadata" and params.get("context") == SV.CONTEXT
        meta.update(params.get("set") or {})
        if params.get("list_only"):
            return {"keys": list(meta)}, ""
        keys = params.get("keys") or list(meta)
        return {"metadata": {k: meta[k] for k in keys if k in meta}}, ""

    monkeypatch.setattr(server, "_call_raw", fake_raw)
    r = server._save_surface_document("paint", _doc(tmp_path), str(tmp_path))
    assert r["saved"] and r["layers"] == 4 and r["files_added"] == 1
    r = server._save_surface_document("paint", {"layers": [{"name": "Serial", "mask": "all"}]})
    assert r["saved"] and r["layers"] == 5 and r["files_added"] == 0
    fn = getattr(server.painter_surface_document, "fn", server.painter_surface_document)
    out = json.loads(fn("paint"))
    assert out["layers"] == ["Panel lines", "Grime", "Traced", "From ref", "Serial"]
    assert os.path.isfile(out["document"]["layers"][0]["mask"]["curves"]["chains"])
    assert "error" in json.loads(fn("build"))
