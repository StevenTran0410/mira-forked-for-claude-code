"""Deployment limits: publishing nothing to the code host, and the repository allowlist."""

from __future__ import annotations

import functools
import json
import logging
import os
import re
from typing import Any
from urllib.parse import urlsplit

import httpx
import requests  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "uploads.github.com",
        "gitlab.com",
        "codeberg.org",
        "api.bitbucket.org",
        "bitbucket.org",
    }
)
_HOST_ENV = (
    "MIRA_GITHUB_API_URL",
    "MIRA_GITHUB_GRAPHQL_URL",
    "MIRA_GITLAB_API_URL",
    "MIRA_FORGEJO_API_URL",
    "MIRA_BITBUCKET_API_URL",
)
# POSTs that only sign in; they change nothing on the host.
_SIGN_IN = re.compile(r"(/app/installations/\d+/access_tokens|/site/oauth2/access_token)$")
_PORTS = {"http": 80, "https": 443}


class PublishingDisabled(RuntimeError):
    """A write to the code host was refused because of local-only mode."""


def local_only() -> bool:
    """Deployment setting or dashboard switch. Unreadable settings count as local only."""
    try:
        from mira.claude_code.settings import SETTINGS_KEY
        from mira.config import load_config

        if load_config().local_only:
            return True
        from mira.dashboard.api import _app_db

        raw = _app_db.get_setting(SETTINGS_KEY) if _app_db is not None else None
        return bool(raw and json.loads(raw).get("local_only"))
    except Exception:
        logger.warning("Could not read the publishing setting; nothing is published", exc_info=True)
        return True


def repo_allowed(full_name: str) -> bool:
    """An empty allowlist allows every repository."""
    from mira.config import load_config

    allowed = load_config().repos
    return not allowed or full_name.casefold() in {name.casefold() for name in allowed}


def auto_index(full_name: str) -> bool:
    """Whether indexing may start, resume or retry with nobody asking for it."""
    from mira.config import load_config

    return load_config().auto_index and repo_allowed(full_name)


def _origin(url: str) -> tuple[str, int | None]:
    parts = urlsplit(url)
    return (parts.hostname or "").lower(), parts.port or _PORTS.get(parts.scheme)


def _is_code_host(url: str) -> bool:
    host, port = _origin(url)
    if host in _HOSTS:
        return True
    return any(
        (host, port) == _origin(value) for env in _HOST_ENV if (value := os.environ.get(env))
    )


def _is_graphql_read(path: str, body: Any) -> bool:
    if not path.endswith("/graphql"):
        return False
    try:
        query = json.loads(body)["query"].lstrip()
    except (TypeError, ValueError, KeyError, AttributeError):
        return False
    return query.startswith(("query", "{")) and not re.search(r"\bmutation\b", query)


def check_request(method: str, url: str, body: Any = None) -> None:
    """Raise unless this request may leave: in local-only mode, reads and sign-in only."""
    method = method.upper()
    if method in _SAFE_METHODS or not _is_code_host(url):
        return
    path = urlsplit(url).path
    if method == "POST" and (_SIGN_IN.search(path) or _is_graphql_read(path, body)):
        return
    if local_only():
        raise PublishingDisabled(f"Local-only mode: {method} {path} was not sent")


def install_write_guard() -> None:
    """Check every request where httpx and requests (PyGithub) send it."""
    if getattr(httpx.Client.send, "_mira_guard", False):
        return
    sync_send = httpx.Client.send
    async_send = httpx.AsyncClient.send
    session_send = requests.Session.send

    @functools.wraps(sync_send)
    def send(self: httpx.Client, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        check_request(request.method, str(request.url), _body(request))
        return sync_send(self, request, **kwargs)

    @functools.wraps(async_send)
    async def asend(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        check_request(request.method, str(request.url), _body(request))
        return await async_send(self, request, **kwargs)

    @functools.wraps(session_send)
    def ssend(self: requests.Session, request: Any, **kwargs: Any) -> requests.Response:
        check_request(request.method, request.url, request.body)
        return session_send(self, request, **kwargs)

    send._mira_guard = True  # type: ignore[attr-defined]
    httpx.Client.send = send  # type: ignore[method-assign]
    httpx.AsyncClient.send = asend  # type: ignore[method-assign]
    requests.Session.send = ssend  # type: ignore[method-assign]


def _body(request: httpx.Request) -> bytes | None:
    # A streamed body cannot be inspected, so it is not a known read.
    try:
        return request.content
    except httpx.RequestNotRead:
        return None
