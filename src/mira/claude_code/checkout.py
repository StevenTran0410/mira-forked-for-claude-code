"""A read-only copy of a pull request's head commit for Claude Code to read.

The GitHub tarball is unpacked by our own extractor: git never runs, so no
hooks, submodules or filters, and only plain files reach the disk.
"""

from __future__ import annotations

import asyncio
import errno
import gzip
import logging
import os
import re
import secrets
import shutil
import stat
import sys
import tarfile
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from mira.claude_code.errors import claude_error

logger = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024
MAX_FILES = 100_000
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
STALE_SECONDS = 24 * 3600
_MAX_MEMBERS = 4 * MAX_FILES
_MAX_NOTES = 100
_MAX_DEPTH = 100
# Tar and pax headers, which no member size accounts for.
_MAX_HEADER_BYTES = 256 * 1024 * 1024
_DOWNLOAD_TIMEOUT = 15 * 60
_MAX_REDIRECTS = 5
_DOWNLOAD_PREFIX = ".download-"
_ID = re.compile(r"[0-9a-f]{32}")
_NAME = re.compile(r"(?!\.\.?$)[A-Za-z0-9_.\-]+")
_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_WINDOWS_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{kind}{n}" for kind in ("COM", "LPT") for n in "0123456789¹²³"}
)
# Files an agent would read as its own settings or instructions.
_BANNED = frozenset(
    name.casefold()
    for name in (
        ".git",
        ".claude",
        ".mcp.json",
        "CLAUDE.md",
        "CLAUDE.local.md",
        "AGENTS.md",
        ".codex",
        ".cursor",
    )
)


class _HideSignedQuery(logging.Filter):
    # The tarball redirect carries a token in its query, and httpx logs every URL.
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                a.copy_with(query=None) if isinstance(a, httpx.URL) and "token" in a.params else a
                for a in record.args
            )
        return True


logging.getLogger("httpx").addFilter(_HideSignedQuery())


@dataclass
class Checkout:
    id: str
    path: Path
    notes: list[str] = field(default_factory=list)


def default_checkout_dir() -> str:
    return os.path.join(os.environ.get("MIRA_INDEX_DIR", "/data/indexes"), "checkouts")


def _failed(detail: str) -> Exception:
    return claude_error("claude_checkout_failed", detail=detail)


async def _token(source: Any) -> str:
    """A token string, an async supplier, or a provider that has one."""
    if isinstance(source, str):
        return source
    supplier = getattr(source, "_resolve_token", source)
    return await supplier()


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


async def _download(
    url: str, token: str, target: Path, transport: httpx.AsyncBaseTransport | None
) -> None:
    start = current = httpx.URL(url)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(60, connect=15), transport=transport, follow_redirects=False
    ) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            headers = {"User-Agent": "mira-review", "Accept": "application/vnd.github+json"}
            # The token goes to the API host only, never to where it redirects.
            if _origin(current) == _origin(start):
                headers["Authorization"] = f"Bearer {token}"
            async with client.stream("GET", current, headers=headers) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    current = current.join(response.headers.get("location", ""))
                    if start.scheme == "https" and current.scheme != "https":
                        raise _failed("the download redirected away from HTTPS")
                    continue
                if response.status_code == 404:
                    # Fork heads are served by the base repo, so this means the commit is gone.
                    raise _failed(
                        "the head commit was not found (removed by a force push, or no access)"
                    )
                if response.status_code != 200:
                    raise _failed(f"the download failed with HTTP {response.status_code}")
                size = 0
                with open(target, "xb") as handle:
                    async for chunk in response.aiter_bytes(1 << 20):
                        size += len(chunk)
                        if size > MAX_DOWNLOAD_BYTES:
                            raise _failed("the repository archive is too large")
                        handle.write(chunk)
                return
    raise _failed("the download redirected too many times")


def _safe_parts(name: str) -> list[str] | None:
    """Path parts below the archive's top folder, or None for an entry to drop."""
    if "\0" in name or "\\" in name or name.startswith("/"):
        return None
    parts = name.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    parts = parts[1:]
    # Creating and removing a tree recurses once per level.
    if len(parts) > _MAX_DEPTH:
        return None
    for part in parts:
        if (
            _WINDOWS_INVALID.search(part)
            or part.endswith((".", " "))
            or part.split(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED
            or len(part.encode("utf-8", errors="replace")) > 255
            or part.casefold() in _BANNED
        ):
            return None
    return parts or None


class _Capped:
    """The unpacked stream, refused once it grows past what the limits allow."""

    def __init__(self, source: gzip.GzipFile) -> None:
        self._source = source
        self._left = MAX_TOTAL_BYTES + _MAX_HEADER_BYTES

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise _failed("the repository is too large")
        return data


def _extract(archive: Path, root: Path, stop: threading.Event) -> list[str]:
    notes: list[str] = []
    omitted = 0
    members = files = total = 0

    def note(text: str) -> None:
        nonlocal omitted
        if len(notes) < _MAX_NOTES:
            notes.append(text)
        else:
            omitted += 1

    # Stream mode: members are read once, in order.
    # GzipFile, not "r|gz": tarfile's own reader accepts a truncated stream.
    with gzip.open(archive) as unpacked:
        data: Any = _Capped(unpacked)
        with tarfile.open(fileobj=data, mode="r|") as tar:
            for member in tar:
                if stop.is_set():
                    break
                members += 1
                total += max(member.size, 0)
                if members > _MAX_MEMBERS:
                    raise _failed("the repository has too many entries")
                if total > MAX_TOTAL_BYTES:
                    raise _failed("the repository is too large")
                # Links, devices and sparse files are never written.
                if not member.isreg() or member.issparse():
                    continue
                files += 1
                if files > MAX_FILES:
                    raise _failed("the repository has too many files")
                parts = _safe_parts(member.name)
                if parts is None:
                    continue
                # A name that is not UTF-8 would break the request that lists it.
                shown = "/".join(parts).encode("utf-8", errors="replace").decode("utf-8")
                if member.size > MAX_FILE_BYTES:
                    note(f"left out (over {MAX_FILE_BYTES // (1024 * 1024)} MB): {shown}")
                    continue
                source = tar.extractfile(member)
                if source is None:
                    continue
                target = root.joinpath(*parts)
                try:
                    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    # Exclusive: an earlier entry is never overwritten, on any file system.
                    with open(target, "xb") as handle:
                        shutil.copyfileobj(source, handle)
                    os.chmod(target, 0o444)
                except (OSError, ValueError) as exc:
                    if getattr(exc, "errno", None) == errno.ENOSPC:
                        raise _failed("no disk space is left") from exc
                    note(f"left out (could not be written): {shown}")
        # Reading to the end makes gzip check that nothing is missing.
        while not stop.is_set() and data.read(1 << 20):
            pass
    for directory, _, _ in os.walk(root):
        os.chmod(directory, 0o755)
    if omitted:
        notes.append(f"{omitted} more files were left out")
    return notes


def _make_writable(func: Any, path: str, _exc: Any) -> None:
    with suppress(OSError):
        os.chmod(os.path.dirname(path), 0o755)
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if os.path.isdir(path) else 0))
        func(path)


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            handler = "onexc" if sys.version_info >= (3, 12) else "onerror"
            shutil.rmtree(path, **{handler: _make_writable})  # type: ignore[arg-type]
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove a checkout: %s", type(exc).__name__)


async def _remove_when_free(path: Path) -> None:
    # A cancelled run gets here before its CLI is killed, and Windows keeps a
    # directory that a process still stands in.
    for _ in range(20):
        _remove(path)
        if not path.exists():
            return
        await asyncio.sleep(0.25)
    logger.warning("A checkout is still in use and was left behind")


def sweep_stale(checkout_dir: str = "", max_age: float = STALE_SECONDS) -> int:
    """Remove checkouts a killed process left behind. Only our own names are touched."""
    root = Path(checkout_dir or default_checkout_dir())
    if not root.is_dir():
        return 0
    removed = 0
    cutoff = time.time() - max_age
    for entry in root.iterdir():
        if not (_ID.fullmatch(entry.name) or entry.name.startswith(_DOWNLOAD_PREFIX)):
            continue
        with suppress(OSError):
            if entry.lstat().st_mtime < cutoff:
                _remove(entry)
                removed += 1
    return removed


@asynccontextmanager
async def checkout(
    source: Any,
    owner: str,
    repo: str,
    sha: str,
    checkout_dir: str = "",
    *,
    api_url: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[Checkout]:
    """Download and unpack ``owner/repo`` at ``sha``; removed again on exit."""
    if not (_NAME.fullmatch(owner) and _NAME.fullmatch(repo) and _SHA.fullmatch(sha)):
        raise _failed("invalid repository name or commit id")
    if not api_url:
        from mira.providers import github

        api_url = github._GITHUB_API_URL
    base = Path(checkout_dir or default_checkout_dir()).resolve()
    checkout_id = secrets.token_hex(16)
    root = base / checkout_id
    archive = base / f"{_DOWNLOAD_PREFIX}{checkout_id}"
    stop = threading.Event()
    worker: asyncio.Future[list[str]] | None = None
    try:
        try:
            base.mkdir(mode=0o755, parents=True, exist_ok=True)
            root.mkdir(mode=0o755)
            url = f"{api_url.rstrip('/')}/repos/{owner}/{repo}/tarball/{sha}"
            await asyncio.wait_for(
                _download(url, await _token(source), archive, transport), _DOWNLOAD_TIMEOUT
            )
            worker = asyncio.ensure_future(asyncio.to_thread(_extract, archive, root, stop))
            notes = await asyncio.shield(worker)
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            tarfile.TarError,
            OSError,
            EOFError,
            TimeoutError,
            # tarfile recurses once per chained long-name header.
            RecursionError,
        ) as exc:
            # The exception text may carry a signed download URL.
            raise _failed(type(exc).__name__) from exc
        archive.unlink(missing_ok=True)
        yield Checkout(checkout_id, root, notes)
    finally:
        # The thread cannot be cancelled: stop it before deleting what it writes.
        stop.set()
        # A second cancel must not abandon the wait either.
        while worker is not None and not worker.done():
            with suppress(BaseException):
                await asyncio.shield(worker)
        _remove(archive)
        removal = asyncio.ensure_future(_remove_when_free(root))
        cancelled: asyncio.CancelledError | None = None
        while not removal.done():
            try:
                await asyncio.shield(removal)
            except asyncio.CancelledError as exc:  # shutdown may ask twice
                cancelled = exc
        if cancelled:
            raise cancelled
