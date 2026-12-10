"""Check a painted line mask against the lines it was meant to draw.

usage: python3 -I maskcheck.py chains.json "Part A (Fus)=maskA.png" "Part B (Wings)=maskB.png" [--out report.json]
       [--junctions junctions.json]

chains.json comes from build_line_mask(export_chains=...): every chain's surface samples with
pos / uv / material (+ uv_in / material_in at UV seams).
For every chain it walks its UV path in each texture and samples the mask (bilinear) every 0.35 texel.
A run of samples below THRESH is a GAP: the line was meant to be there but the texture doesn't
show it (island clipping, UV seam, rasterising bug). Reports gaps with their 3D position.
With --junctions (from junction_report=...) it also lists line ends that miss another line by
0.3 .. 8 world units (near misses: they look disconnected on the model).
"""
import json, math, sys
import numpy as np
import cv2

THRESH = 96          # mask value (0-255) that counts as "line present"
MAX_UV_STEP = 0.02   # longer UV steps are not drawn (seam / part change)


def bilinear(img, x, y):
    h, w = img.shape
    x0, y0 = int(math.floor(x)), int(math.floor(y))
    fx, fy = x - x0, y - y0
    def g(xx, yy):
        return float(img[min(max(yy, 0), h - 1), min(max(xx, 0), w - 1)])
    return (g(x0, y0) * (1 - fx) * (1 - fy) + g(x0 + 1, y0) * fx * (1 - fy)
            + g(x0, y0 + 1) * (1 - fx) * fy + g(x0 + 1, y0 + 1) * fx * fy)


def main():
    a = sys.argv[1:]
    out = None
    jpath = None
    if "--out" in a:
        i = a.index("--out"); out = a[i + 1]; del a[i:i + 2]
    if "--junctions" in a:
        i = a.index("--junctions"); jpath = a[i + 1]; del a[i:i + 2]
    chains = json.load(open(a[0]))
    masks = {}
    for spec in a[1:]:
        k, v = spec.split("=", 1)
        masks[k] = cv2.imread(v, cv2.IMREAD_GRAYSCALE)
    gaps = []
    sampled = 0
    covered = 0
    for ci, c in enumerate(chains):
        P = c["points"]
        n = len(P)
        m = n if c["closed"] else n - 1
        run = None
        for i in range(m):
            p, q = P[i], P[(i + 1) % n]
            # the UV segment p -> q lives in q's "inside" UV when q is a seam point
            mat = p.get("material")
            uv0 = p.get("uv")
            uv1 = q.get("uv_in") if q.get("uv_in") is not None else q.get("uv")
            mat1 = q.get("material_in") or q.get("material")
            if uv0 is None or uv1 is None or mat != mat1 or mat not in masks:
                continue
            if math.dist(uv0, uv1) > MAX_UV_STEP:
                continue
            img = masks[mat]
            R = img.shape[0]
            L = math.dist(uv0, uv1) * R
            k = max(1, int(L / 0.35))
            for j in range(k + (1 if i == m - 1 else 0)):
                t = j / k
                x = (uv0[0] + (uv1[0] - uv0[0]) * t) * R - 0.5
                y = (1 - (uv0[1] + (uv1[1] - uv0[1]) * t)) * R - 0.5
                v = bilinear(img, x, y)
                sampled += 1
                pos = [p["pos"][d] + (q["pos"][d] - p["pos"][d]) * t for d in range(3)]
                if v >= THRESH:
                    covered += 1
                    if run and run["texels"] >= 0.7:
                        gaps.append(run)
                    run = None
                else:
                    if run is None:
                        run = {"chain": ci, "src": c.get("src"), "material": mat, "start": pos, "texels": 0.0,
                               "part": p.get("part"), "uv": [x / R, 1 - y / R], "min_value": v}
                    run["texels"] += L / k
                    run["end"] = pos
                    run["min_value"] = min(run["min_value"], v)
        if run and run["texels"] >= 0.7:
            gaps.append(run)
    gaps.sort(key=lambda g: -g["texels"])
    rep = {"chains": len(chains), "samples": sampled, "coverage": round(covered / max(1, sampled), 4),
           "gaps": len(gaps), "gap_texels": round(sum(g["texels"] for g in gaps), 1),
           "worst": gaps[:40]}
    if jpath:
        J = json.load(open(jpath))
        near = [j for j in J if j.get("gap") is not None and 0.3 <= j["gap"] < 8]
        rep["junctions"] = {"open_ends": len(J), "touching": sum(1 for j in J if j.get("gap") is not None and j["gap"] < 0.3),
                            "near_miss": len(near),
                            "free": sum(1 for j in J if j.get("gap") is None or j["gap"] >= 8)}
        rep["near_miss_list"] = sorted(near, key=lambda j: -j["gap"])[:60]
    print(json.dumps({k: v for k, v in rep.items() if k not in ("worst", "near_miss_list")}))
    if out:
        json.dump(rep, open(out, "w"), indent=1)


if __name__ == "__main__":
    main()
