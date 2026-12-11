#!/usr/bin/env python3
"""Asset tools against the real services (and Painter, with --apply).

    python scripts/e2e_assets.py                     # search + download, Painter may be closed
    python scripts/e2e_assets.py --apply             # also apply to the open Painter project
    python scripts/e2e_assets.py --probe-store       # describe Painter's Substance 3D Assets window

Downloads go to a temporary cache unless SP_MCP_ASSET_DIR is set. Uses 1k files (a few MB).
Nothing is bought; Adobe's servers are never called.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", default="worn painted metal")
    ap.add_argument("--apply", action="store_true", help="apply the pick in the running Painter")
    ap.add_argument("--probe-store", action="store_true", help="probe Painter's Substance 3D Assets window")
    ap.add_argument("--sheet", default="asset_sheet.jpg", help="where to save the contact sheet")
    args = ap.parse_args()
    os.environ.setdefault("SP_MCP_ASSET_DIR", tempfile.mkdtemp(prefix="sp_mcp_assets_"))

    from substance_painter_mcp import tools_assets as T

    ok = True
    res = T.asset_search(args.query, sources_csv="local,polyhaven,ambientcg,adobe", limit=8)
    out = json.loads(res[0])
    print("search:", json.dumps({k: v for k, v in out.items() if k != "candidates"}, indent=1)[:800])
    for c in out["candidates"]:
        print(f"  {c['n']:>2}. {c['id']:<45} {c['score']:.2f} {c.get('name')}")
    if len(res) > 1:
        Path(args.sheet).write_bytes(res[1].data)
        print("contact sheet ->", args.sheet)
    else:
        print("no contact sheet (Pillow missing or no thumbnails)")
        ok = False
    online = [c for c in out["candidates"] if c["source"] in ("polyhaven", "ambientcg")]
    if not online:
        print("FAIL: no online candidates", out.get("unreachable"))
        return 1
    for src in ("polyhaven", "ambientcg"):
        pick = next((c for c in online if c["source"] == src), None)
        if pick is None:
            print(f"no {src} candidate")
            ok = False
            continue
        man = json.loads(T.asset_download(pick["id"], resolution="1k"))
        if "error" in man:
            print(f"FAIL download {pick['id']}: {man['error']}")
            ok = False
            continue
        files = man.get("maps") or man.get("sbsar")
        print(f"downloaded {pick['id']} ({man['kind']}):", json.dumps(files, indent=1))
        if args.apply:
            got = T.asset_apply(pick["id"], resolution="1k")
            print("apply:", got[:1200])
            ok = ok and '"error"' not in got
    if args.probe_store:
        print("store probe:", T.painter_assets_store("probe")[:6000])
    print("OK" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
