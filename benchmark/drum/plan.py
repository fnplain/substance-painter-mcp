import sys, json, time
sys.path.insert(0, "/tmp/work/src")
from substance_painter_mcp.surface.service import Session, compile_native
from substance_painter_mcp.surface import compose as C, render as R
S = Session(); print(S.load("/tmp/barrel/barrel.obj")["seconds"])
scene = {"center": [0.0, 44.0, 0.0], "radius": 44.0, "meshes": {"Drum": ['Bung Large', 'Bung Small', 'Drum Body', 'Lid Bottom', 'Lid Top']}}
t = time.time(); plan = compile_native(S, json.load(open("doc.json")), scene, out_dir="/tmp/drum/out")
print("plan", plan["seconds"])
for L in plan["layers"]: print(L["name"], [(e["kind"], e.get("resource")) for e in L["effects"]], L.get("geometry_meshes"))
json.dump(plan, open("plan.json", "w"), indent=1)
