"""Recent warnings and errors from Painter's own log file, read-only.

Painter's Python API can write to Painter's log (``substance_painter.logging``) but not read
it, and Painter's own messages (a mesh n-gon it could not triangulate, a shader that failed)
do not come through Qt's message handler either. Painter does write every message to
``log.txt`` in its user folder (``Documents/Adobe/Adobe Substance 3D Painter`` on Windows and
Linux, ``~/Library/Application Support/Adobe/Adobe Substance 3D Painter`` on macOS), so the
bridge reads the end of that file: only reads, never more than ``MAX_BYTES``, and only
Painter's own file (or the one ``SP_MCP_BRIDGE_PAINTER_LOG`` names).

"Since the project was opened": the file's size is noted when the bridge opens or creates a
project, when a project closes and when the bridge starts with no project open; lines after
that mark belong to the current project. Without a mark (the bridge started with a project
already open) the end of the file is read instead, and the answer says so.

The level of a line is read from its head (after a timestamp and up to two bracketed
channel names): ``[Warning]``, ``WARNING:``, ``(error)``, ``[Critical]`` ... Painter's exact
log format is not documented, so anything else is not reported rather than guessed at.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

ENV = "SP_MCP_BRIDGE_PAINTER_LOG"
FOLDER = "Adobe Substance 3D Painter"
#: never read more of the file than this per call
MAX_BYTES = 1 << 20
#: without a mark, read only the end of the file
TAIL_BYTES = 256 << 10
MAX_ITEMS = 20
MAX_MESSAGE = 300

try:  # kept across plugin reloads (a reload re-runs this module in the same namespace)
    _MARK  # type: ignore[used-before-def]  # noqa: B018
except NameError:
    _MARK: dict[str, Any] = {}

_STAMP = re.compile(r"^\s*[\[(]?\s*\d[\d\-/:.,T +Z]*[\])]?\s*")
_GROUP = re.compile(r"^\s*[\[(<]\s*([^\])>]{1,40}?)\s*[\])>]\s*:?\s*")
#: a bare level word needs a separator after it ("Warning: ...", "ERROR | ...") or capitals
#: ("WARNING ..."), so a message that merely starts with "Error" is not taken for one
_WORD = re.compile(r"^\s*([A-Za-z]+)\s*(:|\||-(?=\s)|\s(?=\S))")
_LEVELS = {"warning": "warning", "warn": "warning", "error": "error", "err": "error",
           "critical": "error", "fatal": "error"}
_OTHER = {"info", "information", "debug", "verbose", "trace", "notice", "note"}


def candidates() -> list[Path]:
    """Where Painter's log may be, best first. ``SP_MCP_BRIDGE_PAINTER_LOG`` replaces them."""
    env = os.environ.get(ENV, "").strip()
    if env:
        return [Path(env).expanduser()]
    out: list[Path] = []
    try:   # Painter's user folder: the parent of its user shelf ("<folder>/assets")
        import substance_painter.resource as resource

        shelf = resource.Shelves.user_shelf().path()
        if shelf:
            out.append(Path(shelf).parent / "log.txt")
    except Exception:  # noqa: BLE001 - no shelf API here: the usual places below
        pass
    try:   # follows a moved or redirected Documents folder (OneDrive, a network share)
        from PySide6 import QtCore

        docs = QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.DocumentsLocation)
        if isinstance(docs, str) and docs:
            out.append(Path(docs) / "Adobe" / FOLDER / "log.txt")
    except Exception:  # noqa: BLE001
        pass
    home = Path.home()
    out.append(home / "Documents" / "Adobe" / FOLDER / "log.txt")
    if sys.platform == "darwin":
        out.append(home / "Library" / "Application Support" / "Adobe" / FOLDER / "log.txt")
    seen, unique = set(), []
    for p in out:
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def log_path() -> Path | None:
    """Painter's log file, or None when none of the candidates exists."""
    for p in candidates():
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def mark(reason: str) -> None:
    """Note where the log ends now: lines after this belong to what happens next."""
    path = log_path()
    size = _size(path) if path is not None else None
    _MARK.clear()
    _MARK.update({"path": str(path) if path else None, "offset": size or 0, "reason": reason,
                  "time": time.time()})


def has_mark() -> bool:
    return bool(_MARK)


def level(line: str) -> tuple[str, str] | None:
    """("warning" | "error", message) for a warning or error line, else None."""
    rest = _STAMP.sub("", line, count=1)
    channels = []
    for _ in range(3):
        rest = rest.lstrip(" \t|:-")
        m = _GROUP.match(rest)
        token = m.group(1).strip().lower() if m else None
        if m is None:
            w = _WORD.match(rest)
            if w is None or w.group(1).lower() not in _LEVELS:
                return None
            if w.group(2).isspace() and not w.group(1).isupper():
                return None
            msg = rest[w.end():]
            return _LEVELS[w.group(1).lower()], " ".join([*channels, msg.strip()]).strip()
        if token in _LEVELS:
            msg = rest[m.end():]
            return _LEVELS[token], " ".join([*channels, msg.strip()]).strip()
        if token in _OTHER or not token:
            return None
        if not token[0].isdigit():         # a thread id or time in brackets is skipped
            channels.append(f"({m.group(1).strip()})")
        rest = rest[m.end():]
    return None


def parse(text: str) -> tuple[list[dict[str, Any]], int]:
    """Warnings and errors in ``text``, each message once with its count, the most recent
    last, at most MAX_ITEMS. Returns (entries, how many more distinct messages were left out)."""
    found: dict[str, dict[str, Any]] = {}
    for n, line in enumerate(text.splitlines()):
        got = level(line)
        if got is None:
            continue
        lvl, msg = got
        msg = " ".join(msg.split())[:MAX_MESSAGE] or line.strip()[:MAX_MESSAGE]
        key = msg.lower()
        e = found.get(key)
        if e is None:
            e = found[key] = {"level": lvl, "message": msg, "count": 0}
        e["count"] += 1
        e["_last"] = n
        if lvl == "error":
            e["level"] = "error"
    entries = sorted(found.values(), key=lambda e: e["_last"])
    for e in entries:
        del e["_last"]
    more = max(0, len(entries) - MAX_ITEMS)
    return entries[more:], more


def _read(path: Path, start: int, end: int) -> str:
    """Bytes start..end as text, without a first line that started before ``start``."""
    with open(path, "rb") as fh:
        fh.seek(max(0, start - 1))
        data = fh.read(end - max(0, start - 1))
    if start > 0:
        cut = data[:1] not in (b"\n", b"\r")
        data = data[1:]
        if cut:
            nl = data.find(b"\n")
            data = data[nl + 1:] if nl >= 0 else b""
    return data.decode("utf-8", errors="replace")


def recent() -> dict[str, Any]:
    """{"log_file", "since", "warnings": [{"level", "message", "count"}], "more"?,
    "read_from_byte"?} for the current project, or {"unavailable": why}."""
    path = log_path()
    if path is None:
        return {"unavailable": "Painter's log file was not found (looked for "
                               + ", ".join(str(p) for p in candidates()) + f"; set {ENV} to its path)"}
    size = _size(path)
    if size is None:
        return {"unavailable": f"Painter's log file {path} could not be read"}
    out: dict[str, Any] = {"log_file": str(path)}
    same = _MARK.get("path") and os.path.normcase(_MARK["path"]) == os.path.normcase(str(path))
    if same and _MARK.get("offset", 0) <= size:
        start = int(_MARK["offset"])
        out["since"] = _MARK.get("reason")
    elif same:   # the file is shorter than at the mark: Painter started a new log
        start = 0
        out["since"] = "the start of Painter's current log (the log was restarted)"
    else:
        start = max(0, size - TAIL_BYTES)
        out["since"] = ("the end of Painter's log (the bridge started with this project already "
                        "open, so where the project began is not known)")
    if size - start > MAX_BYTES:
        start = size - MAX_BYTES
        out["read_from_byte"] = start
    try:
        text = _read(path, start, size)
    except OSError as exc:
        return {"unavailable": f"Painter's log file {path} could not be read: {exc.strerror or exc}"}
    out["warnings"], more = parse(text)
    if more:
        out["more"] = more
    return out


def summary() -> dict[str, Any]:
    """What app.info and project.info carry: recent_warnings and where they come from. Never
    raises: a problem reading the log is reported, it never fails the op."""
    try:
        got = recent()
    except Exception as exc:  # noqa: BLE001
        return {"recent_warnings_unavailable": f"reading Painter's log failed: {exc}"}
    if "unavailable" in got:
        return {"recent_warnings_unavailable": got["unavailable"]}
    out: dict[str, Any] = {"recent_warnings": got["warnings"],
                           "painter_log": {k: got[k] for k in ("log_file", "since", "more", "read_from_byte")
                                           if k in got}}
    return out
