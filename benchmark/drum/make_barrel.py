"""200 L steel drum with rolling hoops, chimes, lids and bungs; clean UVs, named parts."""
import math
V, VT, F = [], [], []   # F: (group, [(vi, ti), ...])
def v(p): V.append(p); return len(V)
def t(u, w): VT.append((u, w)); return len(VT)

def revolve(group, prof, seg, uv_box, cx=0.0):
    # prof: list of (r, z); u around, v along arclength
    L = [0.0]
    for a, b in zip(prof, prof[1:]): L.append(L[-1] + math.dist(a, b))
    u0, v0, u1, v1 = uv_box
    vid = [[v((cx + r * math.cos(2 * math.pi * k / seg), z, r * math.sin(2 * math.pi * k / seg))) for k in range(seg)] for r, z in prof]
    tid = [[t(u0 + (u1 - u0) * k / seg, v0 + (v1 - v0) * L[i] / L[-1]) for k in range(seg + 1)] for i in range(len(prof))]
    for i in range(len(prof) - 1):
        for k in range(seg):
            k1 = (k + 1) % seg
            F.append((group, [(vid[i][k], tid[i][k]), (vid[i + 1][k], tid[i + 1][k]), (vid[i + 1][k1], tid[i + 1][k + 1]), (vid[i][k1], tid[i][k + 1])]))

def disc(group, cx, cz, r, y, seg, rings, uv_c, uv_r, up=True, holes=()):
    # concentric rings; planar UV
    c = v((cx, y, cz)); tc = t(*uv_c)
    prev = None
    for j in range(1, rings + 1):
        rr = r * j / rings
        ring = [v((cx + rr * math.cos(2 * math.pi * k / seg), y, cz + rr * math.sin(2 * math.pi * k / seg))) for k in range(seg)]
        tr = [t(uv_c[0] + uv_r * j / rings * math.cos(2 * math.pi * k / seg), uv_c[1] + uv_r * j / rings * math.sin(2 * math.pi * k / seg)) for k in range(seg)]
        for k in range(seg):
            k1 = (k + 1) % seg
            if prev is None:
                f = [(c, tc), (ring[k1], tr[k1]), (ring[k], tr[k])]
            else:
                f = [(prev[0][k], prev[1][k]), (prev[0][k1], prev[1][k1]), (ring[k1], tr[k1]), (ring[k], tr[k])]
            if not up: f = f[::-1]
            F.append((group, f))
        prev = (ring, tr)

H, R = 88.0, 29.0
body = [(27.6, 2.2), (27.6, 0.0), (29.6, 0.0), (29.8, 1.6), (29.6, 3.2), (R, 3.6)]
for zc in (29.0, 59.0):   # rolling hoops
    body += [(R, zc - 2.2), (R + 0.6, zc - 1.2), (R + 1.0, zc), (R + 0.6, zc + 1.2), (R, zc + 2.2)]
body += [(R, H - 3.6), (29.6, H - 3.2), (29.8, H - 1.6), (29.6, H), (27.6, H), (27.6, H - 2.2)]
revolve("Drum Body", body, 96, (0.0, 0.0, 1.0, 0.6))
disc("Lid Top", 0, 0, 27.6, H - 2.2, 96, 8, (0.25, 0.8), 0.19, up=True)
disc("Lid Bottom", 0, 0, 27.6, 2.2, 96, 8, (0.75, 0.8), 0.19, up=False)
# bungs on the top lid
for name, cx, rr in (("Bung Large", 17.0, 3.6), ("Bung Small", -17.0, 2.2)):
    prof = [(0.0001, H - 2.2 + 1.4), (rr * 0.8, H - 2.2 + 1.4), (rr, H - 2.2 + 1.1), (rr, H - 2.2)]
    base = len(F)
    revolve(name, prof[::-1], 32, (0.0 if rr > 3 else 0.5, 0.62, 0.45 if rr > 3 else 0.95, 0.66), cx=cx)
    # translate the bung vertices to its position (vertices appended last)
for i, p in enumerate(V):
    pass
with open("barrel.obj", "w") as fh:
    fh.write("# 200 L steel drum, generated\n")
    for x, y, z in V: fh.write(f"v {x:.4f} {y:.4f} {z:.4f}\n")
    for u, w in VT: fh.write(f"vt {u:.5f} {w:.5f}\n")
    cur = None
    for g, f in F:
        if g != cur:
            fh.write(f"g {g}\nusemtl Drum\n"); cur = g
        fh.write("f " + " ".join(f"{a}/{b}" for a, b in f) + "\n")
print(len(V), len(F))
