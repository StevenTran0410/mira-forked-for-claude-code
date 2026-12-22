"""A repository tarball served by a mock transport, shaped like GitHub's."""

from __future__ import annotations

import io
import tarfile

import httpx

TOP = "acme-app-aaaaaaa"


def entry(name: str, data: str | bytes = "x\n", kind: bytes = tarfile.REGTYPE, link: str = ""):
    return name, data.encode() if isinstance(data, str) else data, kind, link


def tarball(*entries, top: str = TOP) -> bytes:
    """``entries`` are paths below the top folder; a leading "/" keeps the name as is."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data, kind, link in entries:
            info = tarfile.TarInfo(name[1:] if name.startswith("=") else f"{top}/{name}")
            info.type, info.linkname = kind, link
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            tar.addfile(info, io.BytesIO(data) if info.size else None)
    return buffer.getvalue()


def transport(blob: bytes, seen: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, content=blob)

    return httpx.MockTransport(handle)
