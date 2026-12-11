"""Small HTTP layer: a named User-Agent, JSON with a disk cache, verified streamed downloads.

Only https, and downloads only from the hosts the sources publish files on, so a crafted
result can never make the server fetch from somewhere else.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .. import __version__

#: Poly Haven's API terms ask every client to send a User-Agent naming the software.
USER_AGENT = f"substance-painter-mcp/{__version__} (asset browser)"

#: Hosts files may be downloaded from (suffix match). API hosts are fixed in the sources.
DOWNLOAD_HOSTS = (
    "polyhaven.org", "polyhaven.com",
    "ambientcg.com", "struffelproductions.com", "backblazeb2.com",
)

DEFAULT_MAX_BYTES = 600 * 1024 * 1024


class NetError(RuntimeError):
    pass


def cache_dir() -> Path:
    base = os.environ.get("SP_MCP_ASSET_DIR")
    path = Path(base).expanduser() if base else Path.home() / ".substance-painter-mcp" / "assets"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _host_ok(url: str, hosts: tuple[str, ...]) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in hosts)


def _open(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - https checked by callers
    except urllib.error.HTTPError as exc:
        raise NetError(f"{url}: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NetError(f"{url}: {getattr(exc, 'reason', exc)}") from exc


def get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 25,
             cache_seconds: float = 0) -> Any:
    """GET a JSON document. With ``cache_seconds`` the answer is kept on disk that long."""
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(
            {k: v for k, v in params.items() if v is not None})
    cached = None
    if cache_seconds:
        key = hashlib.sha1(url.encode()).hexdigest()[:20]
        cached = cache_dir() / "_http" / f"{key}.json"
        if cached.is_file() and time.time() - cached.stat().st_mtime < cache_seconds:
            try:
                return json.loads(cached.read_text("utf-8"))
            except (OSError, ValueError):
                pass
    with _open(url, timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if cached is not None:
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), "utf-8")
        os.replace(tmp, cached)
    return data


def get_bytes(url: str, timeout: float = 20, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    if not _host_ok(url, DOWNLOAD_HOSTS):
        raise NetError(f"refusing to fetch {url}: not a known asset host")
    with _open(url, timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise NetError(f"{url}: larger than {max_bytes} bytes")
    return data


def download(url: str, dest: Path, size: int | None = None, md5: str | None = None,
             max_bytes: int = DEFAULT_MAX_BYTES, timeout: float = 60) -> Path:
    """Stream ``url`` to ``dest`` (atomically), checking host, size limit, size and md5.
    An existing file with the right size and md5 is kept and not fetched again."""
    if not _host_ok(url, DOWNLOAD_HOSTS):
        raise NetError(f"refusing to download {url}: not a known asset host")
    if size is not None and size > max_bytes:
        raise NetError(f"{url} is {size / 1e6:.0f} MB, above the {max_bytes / 1e6:.0f} MB limit "
                       "(pick a lower resolution, or raise max_mb)")
    if dest.is_file() and (size is None or dest.stat().st_size == size) and \
            (md5 is None or _md5(dest) == md5):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".part-", dir=dest.parent)
    got = 0
    digest = hashlib.md5()  # noqa: S324 - integrity check against the publisher's md5, not security
    try:
        with os.fdopen(fd, "wb") as out, _open(url, timeout) as resp:
            final = resp.geturl()
            if not _host_ok(final, DOWNLOAD_HOSTS):
                raise NetError(f"{url} redirected to {final}, not a known asset host")
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                got += len(chunk)
                if got > max_bytes:
                    raise NetError(f"{url}: more than {max_bytes / 1e6:.0f} MB, stopped")
                digest.update(chunk)
                out.write(chunk)
        if size is not None and got != size:
            raise NetError(f"{url}: got {got} bytes, expected {size}")
        if md5 is not None and digest.hexdigest() != md5:
            raise NetError(f"{url}: checksum mismatch")
        os.replace(tmp_name, dest)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest


def _md5(path: Path) -> str:
    h = hashlib.md5()  # noqa: S324
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
