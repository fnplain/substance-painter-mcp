"""Visual check for geometry.py on an OBJ (default: /tmp/jet/jet.obj).

Not shipped into Painter (uses PIL). Writes, per texture set, UV-space
previews (UV layout in light grey + line sources) and 3D orthographic views
with the same lines, so one can judge whether they read as panel lines.

    python3 scripts/preview_geometry.py [mesh.obj] [out_prefix]
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "painter_plugin" / "substance_painter_mcp_bridge"))

import geometry as G  # noqa: E402
import meshindex as M  # noqa: E402

SIZE = 2048
COLORS = {
    "sections": (220, 30, 30),
    "seams": (30, 90, 230),
    "sharp": (20, 160, 60),
    "groups": (230, 140, 0),
    "rivets": (160, 0, 200),
}


def uv_canvas(idx, material, size=SIZE):
    img = Image.new("RGB", (size, size), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    for t, (_pi, ti, _ni) in enumerate(idx.tris):
        if idx.materials[t] != material or ti[0] < 0:
            continue
        pts = [(idx.uvs[i][0] * size, (1 - idx.uvs[i][1]) * size) for i in ti]
        dr.polygon(pts, outline=(215, 215, 215))
    return img, dr


def draw_uv_chains(dr, chains, material, color, width=3, size=SIZE, side="both"):
    n = 0
    for st in G.uv_strokes(chains, side=side):
        if st["material"] != material:
            continue
        pts = [(u * size, (1 - v) * size) for u, v in st["uv"]]
        if len(pts) >= 2:
            dr.line(pts, fill=color, width=width, joint="curve")
            n += 1
    return n


def draw_uv_dots(dr, samples, material, color, r=3, size=SIZE):
    for p in samples:
        if p["material"] != material or p["uv"] is None:
            continue
        x, y = p["uv"][0] * size, (1 - p["uv"][1]) * size
        dr.ellipse((x - r, y - r, x + r, y + r), fill=color)


# -- 3D orthographic view ----------------------------------------------------


def view_basis(name):
    # jet: Y up, length along Z
    return {
        "side": ((0, 0, 1), (0, 1, 0), (1, 0, 0)),   # look from +X: right=+Z, up=+Y
        "top": ((0, 0, 1), (1, 0, 0), (0, -1, 0)),   # look from +Y down
        "front": ((-1, 0, 0), (0, 1, 0), (0, 0, -1)),
        "iso": None,
    }[name]


def iso_basis():
    f = M._norm((-1.0, -0.8, -1.2))  # view direction (towards the mesh)
    right = M._norm(M._cross(f, (0, 1, 0)))
    up = M._cross(right, f)
    return right, up, f


class Ortho:
    def __init__(self, idx, view, size=SIZE):
        if view == "iso":
            self.r, self.u, self.f = iso_basis()
        else:
            r, u, toward_viewer = view_basis(view)
            self.r, self.u = r, u
            self.f = tuple(-c for c in toward_viewer)
        c = tuple((idx.bbox_min[k] + idx.bbox_max[k]) / 2 for k in range(3))
        self.c = c
        self.size = size
        ext = 0.0
        for p in idx.positions:
            d = M._sub(p, c)
            ext = max(ext, abs(M._dot(d, self.r)), abs(M._dot(d, self.u)))
        self.s = size * 0.47 / ext

    def xy(self, p):
        d = M._sub(p, self.c)
        return (self.size / 2 + M._dot(d, self.r) * self.s, self.size / 2 - M._dot(d, self.u) * self.s)

    def depth(self, p):
        return M._dot(M._sub(p, self.c), self.f)


def shaded(idx, cam, tris=None):
    img = Image.new("RGB", (cam.size, cam.size), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    tris = range(len(idx.tris)) if tris is None else tris
    order = sorted(tris, key=lambda t: -max(cam.depth(idx.positions[i]) for i in idx.tris[t][0]))
    light = M._norm((0.3, 0.8, 0.5))
    for t in order:
        n = idx.face_normals[t]
        if M._dot(n, cam.f) > 0:
            n = tuple(-c for c in n)
        lam = 0.55 + 0.4 * abs(M._dot(n, light))
        g = int(255 * min(lam, 1.0))
        pts = [cam.xy(idx.positions[i]) for i in idx.tris[t][0]]
        dr.polygon(pts, fill=(g, g, g))
    return img, dr


def visible(idx, cam, p, normal):
    return M._dot(normal, cam.f) < 0.05


def draw_3d_chains(dr, cam, chains, color, width=2, cull=True):
    for c in chains:
        pts = c["points"]
        seq = pts + ([pts[0]] if c.get("closed") else [])
        run = []
        for p in seq:
            if cull and not visible(None, cam, p["pos"], p["normal"]):
                if len(run) >= 2:
                    dr.line(run, fill=color, width=width)
                run = []
                continue
            run.append(cam.xy(p["pos"]))
        if len(run) >= 2:
            dr.line(run, fill=color, width=width)


def draw_3d_dots(dr, cam, samples, color, r=2):
    for p in samples:
        if not visible(None, cam, p["pos"], p["normal"]):
            continue
        x, y = cam.xy(p["pos"])
        dr.ellipse((x - r, y - r, x + r, y + r), fill=color)


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/jet/jet.obj"
    prefix = sys.argv[2] if len(sys.argv) > 2 else "/tmp/jet/preview"
    t0 = time.perf_counter()
    idx = M.MeshIndex.from_obj(path)
    t1 = time.perf_counter()
    print(f"load {t1 - t0:.2f}s  {idx.summary()['triangles']} tris, groups: {len(idx.group_names)}")

    timings = {}

    def timed(name, fn, *a, **kw):
        t = time.perf_counter()
        r = fn(*a, **kw)
        timings[name] = time.perf_counter() - t
        return r

    # (a) fuselage frames every ~80 cm along Z (length axis), Fuselage group only
    frames = timed("frames", G.section_series, idx, "z", 80.0, group="Fuselage", min_length=5.0)
    # longitudinal lines: a few planes along the length (horizontal + vertical)
    longs = []
    for y in (0.0, 60.0):
        longs += G.plane_section(idx, (0, y, 0), (0, 1, 0), group="Fuselage", min_length=20.0)
    for x in (-40.0, 40.0):
        longs += G.plane_section(idx, (x, 0, 0), (1, 0, 0), group="Fuselage", min_length=20.0)
    # (b) uv seams, (c) sharp edges, (e) group boundaries / open borders
    seams = timed("uv_seam", G.edge_chains, idx, "uv_seam", min_length=5.0)
    sharp = timed("sharp30", G.edge_chains, idx, "sharp", 30.0, min_length=5.0)
    opens = timed("open_boundary", G.edge_chains, idx, ["open_boundary", "group_boundary"], min_length=5.0)
    # (d) rivet rows 3 cm either side of a frame, 4 cm pitch
    frame = max((c for c in frames if abs(c["station"] - 80) < 41), key=lambda c: c["length"])
    rv = timed("rivets", G.rivets, idx, frame, 4.0, offset=3.0)
    rv += G.rivets(idx, frame, 4.0, offset=-3.0)
    for k, v in timings.items():
        print(f"  {k}: {v * 1000:.0f} ms")
    print(f"frames {len(frames)}, longitudinal {len(longs)}, seams {len(seams)}, sharp {len(sharp)}, "
          f"open/group {len(opens)}, rivets {len(rv)}")

    out = []
    for mat in idx.material_names:
        tag = "A" if "Part A" in mat else ("B" if "Part B" in mat else mat.replace(" ", "_"))
        # combined
        img, dr = uv_canvas(idx, mat)
        draw_uv_chains(dr, seams, mat, COLORS["seams"], 2)
        draw_uv_chains(dr, sharp, mat, COLORS["sharp"], 2)
        draw_uv_chains(dr, frames + longs, mat, COLORS["sections"], 3)
        draw_uv_dots(dr, rv, mat, COLORS["rivets"])
        f = f"{prefix}_uv_{tag}_all.png"
        img.save(f)
        out.append(f)
        # one source per image
        for name, chains, col in (("sections", frames + longs, COLORS["sections"]),
                                  ("seams", seams, COLORS["seams"]),
                                  ("sharp", sharp, COLORS["sharp"]),
                                  ("borders", opens, COLORS["groups"])):
            img, dr = uv_canvas(idx, mat)
            draw_uv_chains(dr, chains, mat, col, 3)
            if name == "sections":
                draw_uv_dots(dr, rv, mat, COLORS["rivets"])
            f = f"{prefix}_uv_{tag}_{name}.png"
            img.save(f)
            out.append(f)
        # the mask a renderer would make: white lines on black
        img = Image.new("L", (SIZE, SIZE), 0)
        dr = ImageDraw.Draw(img)
        for st in G.uv_strokes(frames + longs, side="both"):
            if st["material"] == mat:
                dr.line([(u * SIZE, (1 - v) * SIZE) for u, v in st["uv"]], fill=255, width=3)
        for p in rv:
            if p["material"] == mat:
                x, y = p["uv"][0] * SIZE, (1 - p["uv"][1]) * SIZE
                dr.ellipse((x - 3, y - 3, x + 3, y + 3), fill=255)
        f = f"{prefix}_mask_{tag}_sections.png"
        img.save(f)
        out.append(f)

    for view in ("side", "top", "iso"):
        cam = Ortho(idx, view)
        for name, layers in (
            ("sections", [(frames + longs, COLORS["sections"], 2), (None, COLORS["rivets"], 0)]),
            ("seams", [(seams, COLORS["seams"], 2)]),
            ("sharp", [(sharp, COLORS["sharp"], 2)]),
            ("borders", [(opens, COLORS["groups"], 2)]),
        ):
            img, dr = shaded(idx, cam)
            for chains, col, w in layers:
                if chains is None:
                    draw_3d_dots(dr, cam, rv, col)
                else:
                    draw_3d_chains(dr, cam, chains, col, w)
            f = f"{prefix}_3d_{view}_{name}.png"
            img.save(f)
            out.append(f)
    print("\n".join(out))


if __name__ == "__main__":
    main()
