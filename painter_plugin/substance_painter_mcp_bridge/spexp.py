"""Painter's export-preset files (.spexp): read and write them, with no Painter imports.

A .spexp is an export preset ("output template") as Painter keeps it on a shelf, so a preset
written here shows up in Painter's Export window, persists across projects and can be shared
as a file. Painter's Python API can export with an inline preset but cannot save one; this
module fills that gap.

The file is Painter's own binary serialisation (little endian), in one of two layouts:

* layout 0 (written by Painter up to 10.0): self-describing. Every value carries a type byte;
  objects carry their class name, field names and the file offset where they end.
* layout 1 (written by Painter 10.1 and later): each class is described once, the first time
  it appears, and values follow without names. Painter versions that predate it refuse it
  ("Don't know how to read this version"). Whether newer versions still read layout 0 is not
  confirmed, so :mod:`exportops` writes layout 1 for them.

Classes: ``DataExportPreset {maps, uid}``, ``DataExportMap {bitdepth, channels, dithering,
fileformat, path, uid}`` and ``DataExportChannel {channelSrc, mapId, mapIdType}``. A map's
``channels`` are in destination order (R, G, B, then A; one entry for a grey map).
``channelSrc`` picks the source component (0 R, 1 G, 2 B, 3 A, 4 L). ``mapId`` is a Qt
QVariant (big endian): a number for a document channel, a string for other maps.
``mapIdType`` says which kind of map it names.

How document channels are numbered is not published. The ids in :data:`KNOWN_IDS` come from
presets Painter wrote; in those, ``mapIdType`` is 1 (document channel, id a single bit as
QVariant UInt or ULongLong), 2 (converted map, id its name) or 3 (mesh map, id a UInt), and
``bitdepth`` is always 0. Painter's reader may crash rather than raise on values it never
writes, so :mod:`exportops` writes nothing else, and finds other ids only on request
(opt-in calibration, one journalled probe at a time).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

MAGIC = b"\xdd\x2f\x7c\x1b"

T_INT, T_BOOL, T_UID, T_BYTES = 0x09, 0x0A, 0x0C, 0x10
T_STRUCTS, T_OBJ, T_OBJS, T_STRUCT = 0x11, 0x12, 0x13, 0x14
_ARRAYS = (T_STRUCTS, T_OBJS)
_ITEM = {T_STRUCTS: T_STRUCT, T_OBJS: T_OBJ}

# QVariant type ids (QMetaType) used for mapId
QV_UINT, QV_ULONGLONG, QV_STRING = 3, 5, 10

#: channelSrc: which component of the source map is read
SRC_COMPONENT = {"R": 0, "G": 1, "B": 2, "A": 3, "L": 4}
COMPONENT_NAME = {v: k for k, v in SRC_COMPONENT.items()}

#: destination channels in file order, by how many a map has
DEST_ORDER = {1: ["L"], 2: ["L", "A"], 3: ["R", "G", "B"], 4: ["R", "G", "B", "A"]}


class SpexpError(ValueError):
    """The bytes are not a .spexp this module understands."""


@dataclass
class Obj:
    """One serialised object: its class name and ordered (name, type, value) fields.

    ``tag`` is how it was stored (T_OBJ for shared objects such as maps, T_STRUCT for plain
    structs such as channels). Array values are lists of Obj; others are int, bool or bytes.
    """

    cls: str
    fields: list[tuple[str, int, Any]] = field(default_factory=list)
    tag: int = T_OBJ

    def get(self, name: str, default: Any = None) -> Any:
        for k, _, v in self.fields:
            if k == name:
                return v
        return default


#: header words this reader knows: 4 (written here, and by Painter up to at least 10.x) and 5
#: (Painter 12.2 re-serialises imported presets with it; the layout-1 structure is the same)
WORDS = (4, 5)


@dataclass
class Spexp:
    root: Obj
    layout: int = 0
    word: int = 4


# ---------------------------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------------------------
class _Reader:
    def __init__(self, data: bytes):
        self.b, self.o = data, 0

    def take(self, fmt: str):
        try:
            v = struct.unpack_from("<" + fmt, self.b, self.o)
        except struct.error as exc:
            raise SpexpError(f"file ends early at byte {self.o}") from exc
        self.o += struct.calcsize(fmt)
        return v[0] if len(v) == 1 else v

    def raw(self, n: int) -> bytes:
        if n < 0 or self.o + n > len(self.b):
            raise SpexpError(f"bad length {n} at byte {self.o}")
        v = self.b[self.o:self.o + n]
        self.o += n
        return v

    def text(self) -> str:
        return self.raw(self.take("I")).decode("utf-8")

    def check_end(self, end: int, what: str) -> None:
        if end != self.o:
            raise SpexpError(f"{what} should end at byte {end}, ends at {self.o}")

    # layout 0 ---------------------------------------------------------------------------
    def v0_value(self, t: int) -> Any:
        if t == T_INT:
            return self.take("q")
        if t == T_BOOL:
            return bool(self.take("B"))
        if t == T_UID:
            return self.take("Q")
        if t == T_BYTES:
            return self.raw(self.take("I"))
        if t in _ARRAYS:
            end, count = self.take("I"), self.take("I")
            items = []
            for _ in range(count):
                it = self.take("B")
                if it not in (T_OBJ, T_STRUCT):
                    raise SpexpError(f"array item of type {it:#x} at byte {self.o - 1}")
                items.append(self.v0_obj(it))
            self.check_end(end, "array")
            return items
        if t in (T_OBJ, T_STRUCT):
            return self.v0_obj(t)
        raise SpexpError(f"unknown value type {t:#x} at byte {self.o - 1}")

    def v0_obj(self, tag: int) -> Obj:
        if self.take("B") != 0:
            raise SpexpError(f"unexpected object flag at byte {self.o - 1}")
        end = self.take("I")
        obj = Obj(self.text(), tag=tag)
        for _ in range(self.take("H")):
            name = self.text()
            t = self.take("B")
            obj.fields.append((name, t, self.v0_value(t)))
        self.check_end(end, obj.cls)
        return obj

    # layout 1 ---------------------------------------------------------------------------
    def v1_class(self, classes: list) -> tuple[str, list[tuple[str, int]]]:
        ref = self.take("i")
        if ref >= 0:
            if ref >= len(classes):
                raise SpexpError(f"class {ref} used before it is described")
            return classes[ref]
        if ref != -1:
            raise SpexpError(f"bad class reference {ref}")
        name = self.text()
        spec = [(self.text(), self.take("I")) for _ in range(self.take("I"))]
        classes.append((name, spec))
        return classes[-1]

    def v1_fields(self, obj: Obj, spec, classes: list) -> Obj:
        for name, t in spec:
            obj.fields.append((name, t, self.v1_value(t, classes)))
        return obj

    def v1_value(self, t: int, classes: list) -> Any:
        if t == T_INT:
            return self.take("i")
        if t == T_BOOL:
            return bool(self.take("B"))
        if t == T_UID:
            return self.take("Q")
        if t == T_BYTES:
            return self.raw(self.take("I"))
        if t == T_OBJS:
            return [self.v1_obj(classes) for _ in range(self.take("I"))]
        if t == T_STRUCTS:
            count = self.take("I")
            if not count:
                return []
            name, spec = self.v1_class(classes)
            return [self.v1_fields(Obj(name, tag=T_STRUCT), spec, classes) for _ in range(count)]
        if t == T_OBJ:
            return self.v1_obj(classes)
        if t == T_STRUCT:
            name, spec = self.v1_class(classes)
            return self.v1_fields(Obj(name, tag=T_STRUCT), spec, classes)
        raise SpexpError(f"unknown value type {t:#x}")

    def v1_obj(self, classes: list) -> Obj:
        end = self.take("I")
        name, spec = self.v1_class(classes)
        obj = self.v1_fields(Obj(name, tag=T_OBJ), spec, classes)
        self.check_end(end, name)
        return obj


def decode(data: bytes) -> Spexp:
    """Parse .spexp bytes (either layout)."""
    if data[:4] != MAGIC:
        raise SpexpError("not a .spexp file (wrong magic number)")
    r = _Reader(data)
    r.o = 4
    layout, word = r.take("I"), r.take("I")
    if word not in WORDS:
        raise SpexpError(f"unexpected header word {word}")
    if layout == 0:
        if r.take("B") != T_OBJ:
            raise SpexpError("root is not an object")
        root = r.v0_obj(T_OBJ)
    elif layout == 1:
        if r.take("I") != T_OBJ:
            raise SpexpError("root is not an object")
        r.take("I")                              # number of classes described in the file
        root = r.v1_obj([])
    else:
        raise SpexpError(f"layout {layout} is newer than this reader knows")
    if r.o != len(data):
        raise SpexpError(f"{len(data) - r.o} unread bytes at the end")
    return Spexp(root, layout, word)


# ---------------------------------------------------------------------------------------------
# writing
# ---------------------------------------------------------------------------------------------
class _Writer:
    def __init__(self):
        self.b = bytearray()

    def put(self, fmt: str, *v) -> None:
        self.b += struct.pack("<" + fmt, *v)

    def text(self, s: str | bytes) -> None:
        raw = s.encode("utf-8") if isinstance(s, str) else bytes(s)
        self.put("I", len(raw))
        self.b += raw

    def hole(self) -> int:
        at = len(self.b)
        self.put("I", 0)
        return at

    def fill(self, at: int) -> None:
        struct.pack_into("<I", self.b, at, len(self.b))

    # layout 0 ---------------------------------------------------------------------------
    def v0_value(self, t: int, v: Any) -> None:
        if t == T_INT:
            self.put("q", int(v))
        elif t == T_BOOL:
            self.put("B", 1 if v else 0)
        elif t == T_UID:
            self.put("Q", int(v))
        elif t == T_BYTES:
            self.text(v)
        elif t in _ARRAYS:
            at = self.hole()
            self.put("I", len(v))
            for item in v:
                self.put("B", item.tag)
                self.v0_obj(item)
            self.fill(at)
        elif t in (T_OBJ, T_STRUCT):
            self.v0_obj(v)
        else:
            raise SpexpError(f"cannot write value type {t:#x}")

    def v0_obj(self, obj: Obj) -> None:
        self.put("B", 0)
        at = self.hole()
        self.text(obj.cls)
        self.put("H", len(obj.fields))
        for name, t, v in obj.fields:
            self.text(name)
            self.put("B", t)
            self.v0_value(t, v)
        self.fill(at)

    # layout 1 ---------------------------------------------------------------------------
    def v1_class(self, obj: Obj, classes: dict) -> None:
        spec = tuple((n, t) for n, t, _ in obj.fields)
        known = classes.get(obj.cls)
        if known is not None:
            if known[1] != spec:
                raise SpexpError(f"class {obj.cls} written with two different field lists")
            self.put("i", known[0])
            return
        classes[obj.cls] = (len(classes), spec)
        self.put("i", -1)
        self.text(obj.cls)
        self.put("I", len(spec))
        for n, t in spec:
            self.text(n)
            self.put("I", t)

    def v1_values(self, obj: Obj, classes: dict) -> None:
        for _, t, v in obj.fields:
            self.v1_value(t, v, classes)

    def v1_value(self, t: int, v: Any, classes: dict) -> None:
        if t == T_INT:
            self.put("i", int(v))
        elif t == T_BOOL:
            self.put("B", 1 if v else 0)
        elif t == T_UID:
            self.put("Q", int(v))
        elif t == T_BYTES:
            self.text(v)
        elif t == T_OBJS:
            self.put("I", len(v))
            for item in v:
                self.v1_obj(item, classes)
        elif t == T_STRUCTS:
            self.put("I", len(v))
            if v:
                self.v1_class(v[0], classes)
                for item in v:
                    if item.cls != v[0].cls:
                        raise SpexpError("a struct array must hold one class")
                    self.v1_values(item, classes)
        elif t == T_OBJ:
            self.v1_obj(v, classes)
        elif t == T_STRUCT:
            self.v1_class(v, classes)
            self.v1_values(v, classes)
        else:
            raise SpexpError(f"cannot write value type {t:#x}")

    def v1_obj(self, obj: Obj, classes: dict) -> None:
        at = self.hole()
        self.v1_class(obj, classes)
        self.v1_values(obj, classes)
        self.fill(at)


def _count_classes(obj: Obj, seen: set) -> None:
    seen.add(obj.cls)
    for _, t, v in obj.fields:
        if t in _ARRAYS:
            for item in v:
                _count_classes(item, seen)
        elif t in (T_OBJ, T_STRUCT):
            _count_classes(v, seen)


def encode(doc: Spexp | Obj, layout: int | None = None) -> bytes:
    """Serialise to .spexp bytes. ``layout`` defaults to the document's own (0 for an Obj)."""
    root = doc.root if isinstance(doc, Spexp) else doc
    if layout is None:
        layout = doc.layout if isinstance(doc, Spexp) else 0
    w = _Writer()
    w.b += MAGIC
    w.put("II", layout, doc.word if isinstance(doc, Spexp) else 4)
    if layout == 0:
        w.put("B", T_OBJ)
        w.v0_obj(root)
    elif layout == 1:
        seen: set = set()
        _count_classes(root, seen)
        w.put("II", T_OBJ, len(seen))
        w.v1_obj(root, {})
    else:
        raise SpexpError(f"unknown layout {layout}")
    return bytes(w.b)


# ---------------------------------------------------------------------------------------------
# mapId (a QVariant in Qt's big-endian stream format)
# ---------------------------------------------------------------------------------------------
def qvariant(value: int | str, number_type: int = QV_ULONGLONG) -> bytes:
    if isinstance(value, str):
        raw = value.encode("utf-16-be")
        return struct.pack(">IBI", QV_STRING, 0, len(raw)) + raw
    if number_type == QV_UINT:
        return struct.pack(">IBI", QV_UINT, 0, int(value))
    return struct.pack(">IBQ", QV_ULONGLONG, 0, int(value))


def from_qvariant(raw: bytes) -> int | str:
    if len(raw) < 5:
        raise SpexpError("mapId is too short")
    t = struct.unpack_from(">I", raw)[0]
    if t == QV_STRING:
        n = struct.unpack_from(">I", raw, 5)[0]
        return raw[9:9 + n].decode("utf-16-be") if n != 0xFFFFFFFF else ""
    if t in (QV_UINT, 2):                                    # UInt, Int
        return struct.unpack_from(">I" if t == QV_UINT else ">i", raw, 5)[0]
    if t in (QV_ULONGLONG, 4):                               # ULongLong, LongLong
        return struct.unpack_from(">Q" if t == QV_ULONGLONG else ">q", raw, 5)[0]
    raise SpexpError(f"mapId of QVariant type {t} is not understood")


# ---------------------------------------------------------------------------------------------
# presets <-> plain data
# ---------------------------------------------------------------------------------------------
def channel(component: str, map_id: int | str, map_id_type: int, number_type: int = QV_ULONGLONG) -> Obj:
    return Obj("DataExportChannel", [("channelSrc", T_INT, SRC_COMPONENT[component]),
                                     ("mapId", T_BYTES, qvariant(map_id, number_type)),
                                     ("mapIdType", T_INT, int(map_id_type))], tag=T_STRUCT)


def export_map(path: str, channels: list[Obj], fileformat: str = "png", bitdepth: int = 0,
               dithering: bool = False, uid: int = 1) -> Obj:
    return Obj("DataExportMap", [("bitdepth", T_INT, int(bitdepth)),
                                 ("channels", T_STRUCTS, channels),
                                 ("dithering", T_BOOL, bool(dithering)),
                                 ("fileformat", T_BYTES, fileformat.encode()),
                                 ("path", T_BYTES, path.encode()),
                                 ("uid", T_UID, int(uid))], tag=T_OBJ)


def preset(maps: list[Obj], uid: int | None = None) -> Obj:
    """A DataExportPreset. Map uids are renumbered from 2 and the preset takes the next one,
    as Painter numbers them in the files it writes."""
    for i, m in enumerate(maps):
        m.fields = [(n, t, (i + 2) if n == "uid" else v) for n, t, v in m.fields]
    return Obj("DataExportPreset", [("maps", T_OBJS, maps),
                                    ("uid", T_UID, uid if uid is not None else len(maps) + 2)], tag=T_OBJ)


def describe(doc: Spexp) -> list[dict[str, Any]]:
    """Maps as plain data with raw ids: [{"path", "fileformat", "bitdepth", "dithering",
    "channels": [{"dest", "component", "map_id", "map_id_type"}]}]."""
    out = []
    for m in doc.root.get("maps") or []:
        chans = m.get("channels") or []
        dests = DEST_ORDER.get(len(chans), [str(i) for i in range(len(chans))])
        out.append({
            "path": (m.get("path") or b"").decode("utf-8", "replace"),
            "fileformat": (m.get("fileformat") or b"").decode("utf-8", "replace"),
            "bitdepth": m.get("bitdepth"),
            "dithering": bool(m.get("dithering")),
            "channels": [{"dest": d,
                          "component": COMPONENT_NAME.get(c.get("channelSrc"), c.get("channelSrc")),
                          "map_id": from_qvariant(c.get("mapId") or b""),
                          "map_id_type": c.get("mapIdType")}
                         for d, c in zip(dests, chans, strict=False)],
        })
    return out


# ---------------------------------------------------------------------------------------------
# ids
# ---------------------------------------------------------------------------------------------
#: mapIdType by export source type (``defaultMap`` is measured live)
MAP_ID_TYPE = {"documentMap": 1, "virtualMap": 2, "meshMap": 3}

#: Ids found in presets that Painter itself wrote (both layouts, Painter 8 to 10), checked
#: against the presets' published descriptions. Document channels are bit flags; mesh maps
#: are small numbers; converted (virtual) maps are their names. Other ids come from
#: MEASURED_IDS for the Painter version, or from the opt-in calibration (exportops).
KNOWN_IDS: dict[str, dict[str, int]] = {
    "documentMap": {"basecolor": 1 << 0, "specular": 1 << 2, "opacity": 1 << 3, "emissive": 1 << 4,
                    "glossiness": 1 << 6, "roughness": 1 << 7, "metallic": 1 << 13, "user0": 1 << 14,
                    "user1": 1 << 15, "ambientOcclusion": 1 << 23, "diffuse": 1 << 24},
    "meshMap": {"ambient_occlusion": 1},
}

#: Ids measured live by the opt-in calibration (Painter reading one-map probe presets back),
#: per "major.minor" Painter version. Bit 31 reads back as "UNKNOWN" and mesh ids from 10 as
#: empty, so they are left out. Names are export srcMapName forms (exportcfg.doc_map_name).
MEASURED_IDS: dict[str, dict[str, dict[str, int]]] = {
    "12.2": {
        "documentMap": {"height": 1 << 1, "displacement": 1 << 5, "anisotropylevel": 1 << 8,
                        "anisotropyangle": 1 << 9, "transmissive": 1 << 10, "reflection": 1 << 11,
                        "ior": 1 << 12, "user2": 1 << 16, "user3": 1 << 17, "user4": 1 << 18,
                        "user5": 1 << 19, "user6": 1 << 20, "user7": 1 << 21, "normal": 1 << 22,
                        "specularlevel": 1 << 25, "blendingmask": 1 << 26, "scattering": 1 << 27,
                        "sheenopacity": 1 << 28, "sheenroughness": 1 << 29, "sheencolor": 1 << 30},
        "meshMap": {"id": 0, "curvature": 2, "world_space_normals": 3, "position": 4,
                    "thickness": 5, "normal_base": 6, "height": 7, "bent_normals": 8,
                    "opacity": 9},
    },
}
