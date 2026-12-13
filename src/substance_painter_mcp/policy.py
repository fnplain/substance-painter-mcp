r"""What a bridge client may do: run Python, and which files it may read or write.

Pure standard library, with no imports from the rest of the plugin, so the same file can
be copied verbatim into the MCP server package (``src/substance_painter_mcp/policy.py``)
and both sides apply the same rules. A test keeps the two copies identical.

Three things are decided here:

* **Exec mode** for ``python.exec``: ``full`` (any Python), ``restricted`` (Painter's API
  through ``sandbox.py``: no imports outside a short list, no files, no processes, no
  Python internals) or ``off``.
* **Always-on path guards.** Whatever the settings, nothing writes scripts or programs,
  or writes into places that run code at start (Painter's Python folders, OS autostart
  folders, shell start-up files in the home folder), this plugin's own folder or system
  folders; nothing reads credential folders such as ``~/.ssh``.
* **Optional allowlists** of folders for reads and for writes. When set, every file
  argument must lie inside one of them (or in the temp folder or ``~/.substance-painter-mcp``,
  which the bridge itself uses).

A file argument is checked as Painter will use it: ``~`` is not expanded (Painter, Qt and
Python's ``open`` take it literally, as a folder named "~" in the working folder), a relative
path is resolved against the working folder, symlinks are followed, and on macOS and Windows
names are compared without regard to case. Network paths (``\\host\share``, ``//host/x``,
``file://host/x``) are refused unless a configured folder is on that share, because opening
one sends the user's Windows sign-in to that computer; this computer's administrative shares
(``\\localhost\C$``) are always refused.

The plugin reads its base policy from ``SP_MCP_BRIDGE_EXEC`` / ``SP_MCP_BRIDGE_READ_ROOTS``
/ ``SP_MCP_BRIDGE_WRITE_ROOTS`` in Painter's environment. Each client connection can then
only tighten it (``bridge.restrict``), never loosen it, so a model talking through the MCP
server cannot undo the server's own settings (``PAINTER_MCP_EXEC`` and friends).
"""

from __future__ import annotations

import contextlib
import ntpath
import os
import re
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

EXEC_MODES = ("off", "restricted", "full")  # strictest first

#: Folders every allowlist includes: the bridge writes screenshots, read-backs, masks and
#: views to the temp folder, and the MCP server keeps its data in ~/.substance-painter-mcp.
ALWAYS_ALLOWED = ("<temp>", "<mcp_home>")

MCP_HOME_NAME = ".substance-painter-mcp"

#: Never written, whatever the settings: programs, scripts and files that make other
#: programs run code.
EXECUTABLE_EXTENSIONS = frozenset(
    ".py .pyc .pyo .pyw .pyd .so .dll .dylib .exe .com .bat .cmd .ps1 .psm1 .vbs .vbe .js .jse "
    ".wsf .wsh .msi .msp .scr .lnk .url .reg .sh .bash .zsh .fish .command .app .jar .qml "
    ".desktop .service .plist .pth".split()
)

#: Folders under the home folder that hold credentials: never read or written.
CREDENTIAL_PATHS = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
                    os.path.join(".config", "gcloud"), ".netrc", ".git-credentials", ".pypirc")

POSIX_SYSTEM_DIRS = ("/etc", "/bin", "/sbin", "/usr", "/lib", "/lib64", "/boot", "/dev", "/proc",
                     "/sys", "/System", "/Library", "/Applications", "/private/etc")
WINDOWS_SYSTEM_ENV = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")

#: Component sequences that mark an autostart folder anywhere in a path (case-insensitive).
AUTOSTART_SEQUENCES = (("start menu", "programs", "startup"),)

ENV_HELP = {
    "read": "PAINTER_MCP_READ_ROOTS (MCP server) or SP_MCP_BRIDGE_READ_ROOTS (Painter plugin)",
    "write": "PAINTER_MCP_WRITE_ROOTS (MCP server) or SP_MCP_BRIDGE_WRITE_ROOTS (Painter plugin)",
    "exec": "PAINTER_MCP_EXEC (MCP server) or SP_MCP_BRIDGE_EXEC (Painter plugin)",
}


class PolicyError(Exception):
    """A request the policy refuses. ``kind``: path_denied, exec_disabled or bad_policy."""

    def __init__(self, message: str, kind: str = "path_denied"):
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------------------
# the policy
# ---------------------------------------------------------------------------


def _exec_rank(mode: str) -> int:
    return EXEC_MODES.index(mode)


def _norm_exec(value: Any, where: str) -> str:
    mode = str(value).strip().lower()
    if mode not in EXEC_MODES:
        raise PolicyError(f"{where}={value!r} is not an exec mode; use one of: "
                          f"{', '.join(EXEC_MODES)}", kind="bad_policy")
    return mode


def _clean_roots(roots: Any, where: str) -> tuple[str, ...] | None:
    if roots is None:
        return None
    if isinstance(roots, str):
        roots = roots.split(os.pathsep)
    if not isinstance(roots, (list, tuple)):
        raise PolicyError(f"{where} must be a list of folders", kind="bad_policy")
    out = []
    for r in roots:
        if not isinstance(r, str):
            raise PolicyError(f"{where} must be a list of folders", kind="bad_policy")
        if r.strip():
            out.append(r.strip())
    return tuple(out)


def _root_key(root: str) -> str | None:
    """Comparable form of a root for tightening: resolved like a checked path (symlinks
    followed, case folded where the file system ignores it). Tokens compare literally."""
    if root.startswith("<") and root.endswith(">"):
        return None
    if _remote_parts(root):
        return _remote_key(root)
    try:
        return _fold(_real(os.path.expanduser(root)))
    except (OSError, ValueError):
        return None


def _root_within(inner: str, outer: str) -> bool:
    if inner == outer:
        return True
    a, b = _root_key(inner), _root_key(outer)
    if a is None or b is None:
        return False
    if a[:2] == "\\\\" or b[:2] == "\\\\":
        return _inside_remote(a, b)
    return _inside(a, b)


Roots = tuple[str, ...] | None


def _intersect_roots(mine: Roots, other: Roots) -> Roots:
    if mine is None:
        return other
    if other is None:
        return mine
    kept: list[str] = []
    for a in mine:
        for b in other:
            if _root_within(a, b):
                pick = a
            elif _root_within(b, a):
                pick = b
            else:
                continue
            if pick not in kept:
                kept.append(pick)
    return tuple(kept)


@dataclass(frozen=True)
class Policy:
    exec_mode: str = "full"
    read_roots: tuple[str, ...] | None = None  # None: reads are not limited to folders
    write_roots: tuple[str, ...] | None = None

    def __post_init__(self):
        _norm_exec(self.exec_mode, "exec")

    def tighten(self, other: Policy) -> Policy:
        """The stricter of the two, part by part; never looser than ``self``."""
        mode = min(self.exec_mode, other.exec_mode, key=_exec_rank)
        return Policy(mode, _intersect_roots(self.read_roots, other.read_roots),
                      _intersect_roots(self.write_roots, other.write_roots))

    def describe(self) -> dict[str, Any]:
        def show(roots):
            return None if roots is None else [_display(r) for r in roots]

        return {"exec": self.exec_mode, "read_roots": show(self.read_roots),
                "write_roots": show(self.write_roots), "always_allowed": list(ALWAYS_ALLOWED)}

    def summary(self) -> str:
        """One line for a log: "exec: restricted; reads: any; writes: 2 folders"."""
        def count(roots):
            if roots is None:
                return "any"
            return f"{len(roots)} folder{'s' if len(roots) != 1 else ''}"

        return (f"exec: {self.exec_mode}; reads: {count(self.read_roots)}; "
                f"writes: {count(self.write_roots)}")


def _display(root: str) -> str:
    """A root as the person wrote it, with their home folder shown as ``~``."""
    if root.startswith("<"):
        return root
    home = os.path.expanduser("~")
    full = os.path.abspath(os.path.expanduser(root))
    if home and _inside(os.path.normcase(full), os.path.normcase(home)):
        rest = os.path.relpath(full, home)
        return "~" if rest == "." else "~" + os.sep + rest
    return root


def from_env(env: Mapping[str, str], prefix: str, *, default_exec: str = "full") -> Policy:
    """``{prefix}EXEC``, ``{prefix}READ_ROOTS``, ``{prefix}WRITE_ROOTS`` (os.pathsep-separated)."""
    raw = (env.get(prefix + "EXEC") or "").strip()
    mode = _norm_exec(raw, prefix + "EXEC") if raw else _norm_exec(default_exec, "default exec")

    def roots(name):
        value = env.get(prefix + name)
        if value is None:
            return None
        got = _clean_roots(value, prefix + name)
        return got or None

    return Policy(mode, roots("READ_ROOTS"), roots("WRITE_ROOTS"))


def to_params(p: Policy) -> dict[str, Any]:
    """Wire form for ``bridge.restrict``."""
    return {"exec": p.exec_mode,
            "read_roots": None if p.read_roots is None else list(p.read_roots),
            "write_roots": None if p.write_roots is None else list(p.write_roots)}


def from_params(d: Mapping[str, Any]) -> Policy:
    """A policy from ``bridge.restrict`` params; a missing part is unrestricted (so tightening
    with it changes nothing)."""
    if not isinstance(d, Mapping):
        raise PolicyError("restrictions must be an object", kind="bad_policy")
    mode = _norm_exec(d["exec"], "exec") if d.get("exec") not in (None, "") else "full"
    return Policy(mode, _clean_roots(d.get("read_roots"), "read_roots"),
                  _clean_roots(d.get("write_roots"), "write_roots"))


# ---------------------------------------------------------------------------
# sessions: one per client connection (plugin side)
# ---------------------------------------------------------------------------


@dataclass
class Session:
    policy: Policy = field(default_factory=lambda: base())


# Kept across importlib.reload (the plugin reloads itself): a request that is still running
# while the plugin reloads must keep its connection's session, and must never fall back to a
# fresh default.
_BASE: Policy = globals().get("_BASE") or Policy()
_ACTIVE: list[Session] = globals().get("_ACTIVE", [])

#: Returns the open project's folder, for the "<project>" root when a caller passes none
#: (set by the plugin and the MCP server; kept across reloads).
project_dir_lookup: Callable[[], str | None] | None = globals().get("project_dir_lookup")


def set_base(p: Policy) -> None:
    global _BASE
    _BASE = p


def base() -> Policy:
    return _BASE


@contextlib.contextmanager
def active(session: Session) -> Iterator[Session]:
    """Run a request under ``session``. Re-entrant: an op that spins Qt's event loop can
    serve another connection's request in the middle, and that request gets its own."""
    _ACTIVE.append(session)
    try:
        yield session
    finally:
        # remove this exact entry (LIFO in practice; robust if not)
        for i in range(len(_ACTIVE) - 1, -1, -1):
            if _ACTIVE[i] is session:
                del _ACTIVE[i]
                break


def current_session() -> Session | None:
    return _ACTIVE[-1] if _ACTIVE else None


def effective() -> Policy:
    s = current_session()
    return s.policy if s is not None else _BASE


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


#: macOS and Windows file systems ignore case by default: compare names case-folded there.
_CASE_FOLD = sys.platform in ("darwin", "win32")

#: Names this computer answers to on the network: a share on one of them is a way back
#: onto its own disks, around every folder rule.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0", ".", "?"})


def _fold(path: str) -> str:
    """A path in the form used for comparisons."""
    path = os.path.normcase(path)
    return path.casefold() if _CASE_FOLD else path


def _inside(path: str, folder: str) -> bool:
    """Both already in comparison form (_fold). True if ``path`` is ``folder`` or below it."""
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:  # different drives on Windows
        return False


def _inside_remote(path: str, folder: str) -> bool:
    """For network paths in comparison form (_remote_key)."""
    folder = folder.rstrip("\\")
    return path == folder or path.startswith(folder + "\\")


def _remote_key(text: str) -> str:
    """A network path in comparison form: backslashes, normalised, case-folded (Windows
    compares server, share and file names without regard to case)."""
    return ntpath.normpath(text.replace("/", "\\")).casefold()


def _real(path: str) -> str:
    return os.path.realpath(os.path.abspath(path))


def _norm(path: str) -> str:
    return _fold(_real(path))


def _parts(path: str) -> list[str]:
    drive, rest = os.path.splitdrive(path)
    return [p for p in re.split(r"[\\/]+", rest) if p]


def _remote_parts(text: str) -> tuple[str, str] | None:
    r"""(host, share) when ``text`` is a network path: \\host\share\.. or //host/share/.."""
    if len(text) < 3 or text[0] not in "\\/" or text[1] not in "\\/":
        return None
    parts = [p for p in re.split(r"[\\/]+", text) if p]
    return (parts[0] if parts else "", parts[1] if len(parts) > 1 else "")


def _prepare(value: Any, access: str = "read") -> str:
    r"""The text Painter will open: file:/// URLs decoded, Windows' \\?\ and \\.\ prefixes
    removed. Raises PolicyError for what is not a file path at all."""
    if not isinstance(value, str) or not value.strip():
        raise PolicyError(f"{access} refused: {value!r} is not a file path", kind="path_denied")
    if "\x00" in value:
        raise PolicyError(f"{access} refused: {value!r} contains a NUL character",
                          kind="path_denied")
    text = value
    if text[:5].lower() == "file:":
        parsed = urllib.parse.urlparse(text)
        p = urllib.parse.unquote(parsed.path)
        if "\x00" in p:
            raise PolicyError(f"{access} refused: {value!r} contains a NUL character",
                              kind="path_denied")
        host = parsed.netloc
        if host and host.lower() != "localhost":
            text = "//" + host + p  # file://server/share/x is a network path
        else:
            if re.match(r"^/[A-Za-z]:([\\/]|$)", p):
                p = p[1:]  # file:///C:/x -> C:/x
            text = p
    if text[:4] in ("\\\\?\\", "//?/", "\\\\.\\", "//./"):
        rest = text[4:]
        if rest[:4].upper() in ("UNC\\", "UNC/"):
            text = "\\\\" + rest[4:]
        elif re.match(r"^[A-Za-z]:([\\/]|$)", rest):
            text = rest
        else:
            raise PolicyError(f"{access} refused: {value!r} is a device path, not a file",
                              kind="path_denied")
    return text


def normalize(value: str) -> str:
    """A file argument as Painter will use it, made absolute and real: file:/// URLs decoded,
    ``..`` resolved, symlinks followed. ``~`` is NOT expanded (Painter takes it literally)."""
    text = _prepare(value)
    if _remote_parts(text):
        return ntpath.normpath(text.replace("/", "\\"))
    return _real(text)


def _home() -> str:
    return _real(os.path.expanduser("~"))


def _expand_root(root: str, project_dir: str | None) -> str | None:
    """A root as a real path (``~`` expanded: roots come from the person's own settings)."""
    if root == "<project>":
        return _real(project_dir) if project_dir else None
    if root == "<temp>":
        return _real(tempfile.gettempdir())
    if root == "<mcp_home>":
        return _real(os.path.join(os.path.expanduser("~"), MCP_HOME_NAME))
    if root.startswith("<") and root.endswith(">"):
        return None
    return _real(os.path.expanduser(root))


def _plugin_dir() -> str:
    return _real(os.path.dirname(os.path.abspath(__file__)))


def _stat_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None  # FAT and some shares report 0


class _Where:
    """Where a (real, absolute) path is, compared both by name and by identity: a folder
    that exists is recognised by its device and inode too, so another spelling of it (case,
    Windows 8.3 short names, a second mount) still counts as that folder."""

    def __init__(self, path: str, *, identity: bool = True):
        self.path = path
        self.folded = _fold(path)
        self.identity = identity  # False for a network path: looking at it would log in there
        chain = [path]
        while True:
            parent = os.path.dirname(chain[-1])
            if parent == chain[-1]:
                break
            chain.append(parent)
        self.chain = chain  # the path, its parent, ..., the root
        self._ids: dict[str, tuple[int, int] | None] = {}

    def _id(self, p: str) -> tuple[int, int] | None:
        if not self.identity:
            return None
        if p not in self._ids:
            self._ids[p] = _stat_id(p)
        return self._ids[p]

    def under(self, folder: str) -> bool:
        if _inside(self.folded, _fold(folder)):
            return True
        fid = _stat_id(folder)
        return fid is not None and any(self._id(p) == fid for p in self.chain)

    def child_of(self, folder: str) -> str | None:
        """The name of the path's component directly inside ``folder``, or None."""
        ffold, fid = _fold(folder), _stat_id(folder)
        for i in range(len(self.chain) - 1):
            parent = self.chain[i + 1]
            if _fold(parent) == ffold or (fid is not None and self._id(parent) == fid):
                return os.path.basename(self.chain[i])
        return None


def _bare(name: str) -> str:
    """A name as Windows stores it (trailing dots and spaces dropped), case-folded: the
    rules below name well-known folders and file types, matched whatever the case."""
    return name.casefold().rstrip(". ")


def _write_refusal(path: str, where: _Where | None = None) -> str | None:
    """Why writing ``path`` (real, absolute) is never allowed, or None."""
    where = where or _Where(path)
    parts = _parts(path)
    name = _bare(parts[-1]) if parts else ""
    ext = os.path.splitext(name)[1].lower()
    if ext in EXECUTABLE_EXTENSIONS:
        return f"files of type {ext} are programs or scripts"
    if ":" in os.path.splitdrive(path)[1]:
        return "a ':' in a file name writes a hidden data stream on Windows"
    folded = [_bare(p) for p in parts]
    for i, p in enumerate(folded):
        if p == "adobe substance 3d painter" and "python" in folded[i + 1:]:
            return "Painter runs the Python in this folder at start"
    for seq in AUTOSTART_SEQUENCES:
        n = len(seq)
        if any(tuple(folded[i:i + n]) == seq for i in range(len(folded) - n + 1)):
            return "programs in this folder start when you log in"
    if where.under(_plugin_dir()):
        return "it is inside the bridge's own code folder"
    home = _home()
    if home and not where.under(_real(tempfile.gettempdir())):
        child = where.child_of(home)
        if child is not None and _bare(child).startswith(".") \
                and _bare(child) != _bare(MCP_HOME_NAME):
            return "dot-files and dot-folders in the home folder hold start-up scripts and settings"
        if where.under(os.path.join(home, "Library", "LaunchAgents")):
            return "programs in this folder start when you log in"
    for env_name in WINDOWS_SYSTEM_ENV:
        folder = os.environ.get(env_name)
        if folder and where.under(_real(folder)):
            return "it is a system folder"
    for folder in POSIX_SYSTEM_DIRS:
        if where.under(os.path.abspath(folder)):
            return "it is a system folder"
    return None


def _read_refusal(path: str, where: _Where | None = None) -> str | None:
    where = where or _Where(path)
    home = _home()
    if not home:
        return None
    for rel in CREDENTIAL_PATHS:
        if where.under(os.path.join(home, rel)):
            return "it holds credentials"
    return None


def _project_dir_for(roots: Iterable[str], project_dir: str | None) -> str | None:
    if project_dir is not None or "<project>" not in roots or project_dir_lookup is None:
        return project_dir or None
    try:
        return project_dir_lookup()
    except Exception:  # noqa: BLE001 - no project folder: "<project>" allows nothing
        return None


def check_path(value: Any, access: str, policy: Policy | None = None, *,
               project_dir: str | None = None) -> str:
    """Return ``value`` as a normalised real path, or raise PolicyError(kind="path_denied").

    ``access``: "read" or "write" ("both" checks both). ``project_dir``: the open project's
    folder for a "<project>" root; None asks ``project_dir_lookup`` (only when such a root is
    set), "" means unknown (the root then allows nothing)."""
    if access == "both":
        check_path(value, "read", policy, project_dir=project_dir)
        return check_path(value, "write", policy, project_dir=project_dir)
    if access not in ("read", "write"):
        raise ValueError(f"access must be read, write or both, not {access!r}")
    policy = policy or effective()
    verb = "Writing" if access == "write" else "Reading"
    text = _prepare(value, access)
    roots = policy.read_roots if access == "read" else policy.write_roots
    remote = _remote_parts(text)
    if remote:
        real = ntpath.normpath(text.replace("/", "\\"))
        host, share = remote[0].lower(), remote[1]
        if host in _LOCAL_HOSTS or host.startswith("127.") or share.endswith("$"):
            raise PolicyError(f"{verb} {real} is refused: it reaches a computer's disks through "
                              "an administrative network share.", kind="path_denied")
        if access == "write":
            why = _write_refusal(real, _Where(real, identity=False))
            if why:
                raise PolicyError(f"{verb} {real} is refused: {why}.", kind="path_denied")
        key = _remote_key(real)
        for r in roots or ():
            if _remote_parts(r) and _inside_remote(key, _remote_key(r)):
                return real
        raise PolicyError(
            f"{verb} {real} is refused: it is on another computer ({remote[0]}), and opening it "
            f"would send your Windows sign-in to that computer. Add that network folder to "
            f"{ENV_HELP[access]} to allow it.", kind="path_denied")
    try:
        real = _real(text)
    except (OSError, ValueError) as exc:
        raise PolicyError(f"{verb} {value!r} is refused: {exc}", kind="path_denied") from exc
    where = _Where(real)
    why = _write_refusal(real, where) if access == "write" else _read_refusal(real, where)
    if why is None and access == "write":
        why = _read_refusal(real, where)  # credential folders are not written either
    if why:
        raise PolicyError(f"{verb} {real} is refused: {why}.", kind="path_denied")
    if roots is not None:
        project_dir = _project_dir_for(roots, project_dir)
        for r in (*roots, *ALWAYS_ALLOWED):
            if _remote_parts(r):
                continue
            full = _expand_root(r, project_dir)
            if full and _inside(where.folded, _fold(full)):
                return real
        shown = ", ".join(_display(r) for r in roots) or "none"
        raise PolicyError(
            f"{verb} {real} is refused: it is outside the allowed folders ({shown}; plus the temp "
            f"folder and ~/{MCP_HOME_NAME}). Add its folder to {ENV_HELP[access]} to allow it.",
            kind="path_denied")
    return real


# ---------------------------------------------------------------------------
# which op parameters are paths
# ---------------------------------------------------------------------------


def _project_file_access(params: Mapping[str, Any]) -> str:
    action = re.sub(r"[\s_\-]", "", str(params.get("action", ""))).lower()
    if action in ("savecopy", "backup", "savetemplate", "template", "exportmesh"):
        return "write"
    if action == "reloadmesh":
        return "read"
    return "both"


def _shader_file_access(params: Mapping[str, Any]) -> str:
    action = re.sub(r"[^a-z0-9]", "", str(params.get("action", "")).lower())
    return {"save": "write", "load": "read"}.get(action, "both")


Access = str | Callable[[Mapping[str, Any]], str]

#: op -> {dotted parameter key: "read" | "write" | "both" | callable(params) -> access}.
#: A dotted key walks into objects ("config.exportPath"); lists along the way are walked
#: item by item; "*" matches every key of an object. Every op parameter that names a file
#: must be listed here (tests/test_policy.py checks the ops' source for path-like names);
#: anything else that looks like a path is still checked by the fallback in guard().
PATH_PARAMS: dict[str, dict[str, Access]] = {
    "project.create": {"mesh_file_path": "read", "template_file_path": "read",
                       "mesh_map_file_paths": "read", "default_save_path": "write",
                       "export_path": "write"},
    "project.open": {"file_path": "read"},
    "project.save": {"file_path": "write"},
    "project.file": {"path": _project_file_access},
    "resource.import": {"file_path": "read"},
    "resource.import_shelf": {"file_path": "read"},
    "resource.save_smart": {"path": "write"},
    "layers.set_fill_source": {"file_path": "read"},
    "textureset.mesh_map": {"file_path": "read"},
    "baking.set_parameters": {"common.HipolyMesh": "read", "common.CageMesh": "read"},
    "export.textures": {"config.exportPath": "write"},
    "export.maps": {"out_dir": "write"},
    "export.profile": {"out_dir": "write"},
    "ui.screenshot": {"file_path": "write"},
    "mask.lines": {"output_dir": "write", "junction_report": "write", "export_chains": "write"},
    "view.reference": {"image": "read"},
    "surface.apply": {"layers.masks.*": "read"},
    "surface.build_native": {"layers.effects.png.*": "read"},
    "shader.file": {"path": _shader_file_access},
    "bake.maps": {"export_dir": "write"},
    "export.run": {"out_dir": "write"},
    "export.preset_save": {"path": "write"},
    "export.preset_read": {"path": "read"},
    "export.mesh": {"path": "write"},
    "export.layer": {"out_dir": "write"},
}

#: (op, parameter) pairs whose op expands a leading "~" itself (os.path.expanduser) before
#: opening the file, unlike Painter's own APIs: these are checked as expanded, so "~/x" is
#: checked as the file the op will really open.
EXPANDS_USER = frozenset({("shader.file", "path")})

#: Ops never checked: they carry no files, and a client must always be able to call them.
UNGUARDED = frozenset({"bridge.ping", "bridge.restrict", "bridge.policy"})

#: Parameters whose text is not a path even when it looks like one: per op, and for every op
#: under "*" (names and free text, which the fallback below would otherwise mistake for paths).
NOT_PATH_KEYS = {
    "*": frozenset({"name", "names", "new_name", "label", "title", "description", "notes", "text",
                    "query", "comment", "message", "undo_name", "layer_name", "group"}),
    "python.exec": frozenset({"code"}),
    "bridge.probe_api": frozenset({"path"}),  # a dotted name under substance_painter, not a file
}

_PATHLIKE_KEY = re.compile(r"path|file|dir|folder|directory|image|mesh", re.I)
_WRITE_WORDS = re.compile(r"out|export|save|report|dest|target|screenshot|write|chains", re.I)
_READ_WORDS = re.compile(
    r"import|open|load|reference|source|input|template|mesh|image|src|read", re.I)
_FILE_LIKE = re.compile(r"[\\/]|\.[A-Za-z0-9]{1,5}$")


def _resolve_access(access: Access, params: Mapping[str, Any]) -> str:
    return access(params) if callable(access) else access


def _values_at(node: Any, keys: list[str]) -> Iterator[Any]:
    """Values at a dotted key; lists on the way are walked item by item."""
    if isinstance(node, list):
        for item in node:
            yield from _values_at(item, keys)
        return
    if not keys:
        yield node
        return
    if not isinstance(node, Mapping):
        return
    head, rest = keys[0], keys[1:]
    if head == "*":
        for v in node.values():
            yield from _values_at(v, rest)
    elif head in node:
        yield from _values_at(node[head], rest)


def _leaves(value: Any) -> Iterator[str]:
    """Strings to check in a value: each string whole and, when it has a ';', each part too.
    Baking's FileList settings are ';'-separated lists that Painter splits, while ';' is also
    legal in a file name, so both readings must pass."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            yield text
            if ";" in text:
                yield from (p.strip() for p in text.split(";") if p.strip())
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(item))


def _key_matches(pattern: list[str], key: list[str]) -> bool:
    if len(pattern) != len(key):
        return False
    return all(p in ("*", k) for p, k in zip(pattern, key, strict=True))


_RELATIVE_PREFIX = re.compile(r"^\.{1,2}([\\/]|$)")


def looks_like_path(value: str, key: str = "") -> bool:
    """Is this text a file path? Resource names ("starter_assets/Metal Edge Wear"), layer
    paths ("/Body/Rust") and non-file URLs are not; a relative path is when it names a file
    or folder that exists (Painter resolves it against its working folder)."""
    text = value.strip()
    if not text:
        return False
    low = text.lower()
    if low.startswith("file:"):
        return True
    if "://" in text:
        return False
    if text == "~" or re.match(r"^~[^\s\\/]*[\\/]", text) or _RELATIVE_PREFIX.match(text):
        return True  # checked literally: Painter does not expand "~"
    if re.match(r"^[A-Za-z]:", text) or text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return True
    if text.startswith("/"):
        first = _parts(text)
        if bool(first) and os.path.exists(os.path.join(os.sep, first[0])):
            return True
    elif "\n" not in text and _FILE_LIKE.search(text):
        if key and _PATHLIKE_KEY.search(key):
            return True
        try:
            return os.path.exists(normalize(text))
        except (PolicyError, OSError, ValueError):
            return False
    return False


#: Parameters that become file names inside a folder Painter picks (the shelf's folder, or
#: next to an exported file), so a folder separator or ".." in them would leave that folder.
NAME_PARAMS: dict[str, tuple[str, ...]] = {
    "resource.import_shelf": ("name", "group"),
    "resource.save_smart": ("name",),
}


def check_name(value: Any, what: str = "name") -> None:
    """Refuse a name Painter will turn into a file name if it could leave its folder."""
    if value is None:
        return
    text = str(value)
    if any(bad in text for bad in ("\x00", "/", "\\", ":", "..")):
        raise PolicyError(
            f"{what} {text!r} is refused: Painter makes a file name from it, so it may not "
            "contain '/', '\\', ':', '..' or a NUL character.", kind="path_denied")


#: A walk of an op's parameters stops (and refuses) past this many objects, lists and
#: strings (numbers are not counted: stroke and mask data are mostly numbers), so a request
#: cannot make the guard spend unbounded time.
GUARD_NODE_BUDGET = 1_000_000


def guard(op: str, params: Mapping[str, Any] | None, policy: Policy | None = None, *,
          project_dir: str | None = None) -> None:
    """Refuse a request the policy does not allow (raises PolicyError).

    ``project_dir``: the open project's folder for a "<project>" root; None asks
    ``project_dir_lookup`` when such a root is set, "" means unknown."""
    if op in UNGUARDED:
        return
    policy = policy or effective()
    if op == "python.exec" and policy.exec_mode == "off":
        raise PolicyError(f"python.exec is turned off (exec mode \"off\"); set {ENV_HELP['exec']} "
                          "to restricted or full to allow it.", kind="exec_disabled")
    if op == "bridge.batch":
        return  # each call is guarded when the batch dispatches it, after "$i.field" substitution
    params = params or {}
    roots = (*(policy.read_roots or ()), *(policy.write_roots or ()))
    project_dir = _project_dir_for(roots, project_dir) if project_dir is None else project_dir
    project_dir = project_dir or ""  # looked up at most once per request
    try:
        _guard_params(op, params, policy, project_dir)
    except RecursionError as exc:
        raise PolicyError(f"{op} is refused: its parameters are nested too deeply to check.",
                          kind="path_denied") from exc


def _guard_params(op: str, params: Mapping[str, Any], policy: Policy, project_dir: str) -> None:
    if not isinstance(params, Mapping):
        return
    for key in NAME_PARAMS.get(op, ()):
        check_name(params.get(key), key)
    declared = PATH_PARAMS.get(op, {})
    for key, access in declared.items():
        mode = _resolve_access(access, params)
        expands = (op, key) in EXPANDS_USER
        for value in _values_at(params, key.split(".")):
            for leaf in _leaves(value):
                if expands and leaf.startswith("~"):
                    leaf = os.path.expanduser(leaf)
                check_path(leaf, mode, policy, project_dir=project_dir)
    patterns = [k.split(".") for k in declared]
    skip = NOT_PATH_KEYS.get(op, frozenset())
    text_keys = NOT_PATH_KEYS["*"]
    op_writes = bool(_WRITE_WORDS.search(op))
    op_reads = bool(_READ_WORDS.search(op))
    budget = GUARD_NODE_BUDGET
    stack: list[tuple[Any, list[str]]] = [(params, [])]
    while stack:
        node, path = stack.pop()
        budget -= 1
        if budget < 0:
            raise PolicyError(f"{op} is refused: its parameters are too large to check "
                              f"(more than {GUARD_NODE_BUDGET} objects, lists and texts).",
                              kind="path_denied")
        if isinstance(node, Mapping):
            for k, v in node.items():
                k = str(k)
                key = path + [k]
                if len(key) == 1 and k in skip:
                    continue
                if k in text_keys:
                    # free text, but a resource spec such as {"name": "<file>"} imports that file
                    # (stackops.resource_id), so a name that IS an existing file is still a read
                    for leaf in _leaves(v):
                        if looks_like_path(leaf) and _is_file(leaf):
                            check_path(leaf, "read", policy, project_dir=project_dir)
                    continue
                if any(_key_matches(p, key) for p in patterns):
                    continue
                if isinstance(v, _WALKED):
                    stack.append((v, key))
        elif isinstance(node, (list, tuple)):
            stack.extend((v, path) for v in node if isinstance(v, _WALKED))
        elif isinstance(node, str):
            name = path[-1] if path else ""
            for leaf in _leaves(node):
                if not looks_like_path(leaf, name):
                    continue
                if _WRITE_WORDS.search(name) or op_writes:
                    mode = "write"
                elif _READ_WORDS.search(name) or op_reads or op in PATH_PARAMS:
                    mode = "read"
                else:
                    mode = "both"
                check_path(leaf, mode, policy, project_dir=project_dir)


_WALKED = (Mapping, list, tuple, str)


def _is_file(text: str) -> bool:
    try:
        if _remote_parts(_prepare(text)):
            return True  # never looked at (that would log in there): check_path decides
        return os.path.isfile(normalize(text))
    except (PolicyError, OSError, ValueError):
        return True  # cannot tell: let check_path decide


def declared_ops() -> Iterable[str]:
    return PATH_PARAMS.keys()
