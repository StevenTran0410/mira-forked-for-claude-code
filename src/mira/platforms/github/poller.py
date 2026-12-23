"""Poll GitHub for what a webhook would deliver, for hosts GitHub cannot reach.

Each change is turned into a webhook-shaped payload and handed to
``dispatch_github_event``, so filters, commands and claims behave the same.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

from mira.claude_code.settings import polling_config
from mira.config import load_config
from mira.dashboard.db import redact
from mira.deployment import repo_allowed
from mira.platforms.github.auth import _GITHUB_API_URL, GitHubAppAuth, _parse_next_link
from mira.platforms.github.webhook import (
    dispatch_github_event,
    event_key,
    handle_installation,
    handle_repo_renamed,
)
from mira.platforms.handlers import classify_command
from mira.platforms.index_handlers import _get_app_db
from mira.platforms.mentions import mention_names, strip_mentions

logger = logging.getLogger(__name__)

OVERLAP = 60.0
CONCURRENCY = 4
CLAIM_TTL = 30 * 86400
_ATTEMPTS = 3
_COMPARE_FILE_CAP = 300
_ACTIVE_STATES = ("queued", "running", "paused")
CANCEL_RETRY = 3.0

_status: dict[str, Any] = {
    "last_round_at": None,
    "last_duration_seconds": None,
    "last_error": "",
    "repos_watched": 0,
    "rate_limited_until": None,
}


def runtime_status() -> dict[str, Any]:
    status = dict(_status)
    if (status["rate_limited_until"] or 0) <= time.time():
        status["rate_limited_until"] = None
    return status


class PollError(Exception):
    def __init__(self, message: str, status: int = 0, date: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.date = date


class RateLimited(Exception):
    """GitHub asked us to wait; the round stops and nothing is marked as seen."""


def _ts(value: str | None) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else 0.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _server_time(response: httpx.Response) -> float:
    # The local clock of a home PC may be off; cursors are compared with GitHub's times.
    try:
        return parsedate_to_datetime(response.headers["date"]).timestamp()
    except (KeyError, ValueError):
        return time.time()


def _wait_seconds(response: httpx.Response) -> float:
    retry_after = response.headers.get("retry-after", "")
    if retry_after.isdigit():
        return float(retry_after)
    reset = response.headers.get("x-ratelimit-reset", "")
    # A secondary limit leaves quota over, so the hourly reset says nothing about it.
    if reset.isdigit() and response.headers.get("x-ratelimit-remaining") == "0":
        return max(float(reset) - _server_time(response), 1.0)
    return 60.0


async def cancel_and_wait(tasks: Iterable[asyncio.Task[Any]]) -> None:
    pending = {task for task in tasks if not task.done()}
    while pending:
        for task in pending:
            task.cancel()
        # httpx can lose a cancel that lands while it connects, so ask again.
        _, pending = await asyncio.wait(pending, timeout=CANCEL_RETRY)


class _Tasks:
    """TaskScheduler that runs handlers beside the polling, a few at a time."""

    def __init__(self, limit: int = CONCURRENCY) -> None:
        self._slots = asyncio.Semaphore(limit)
        self.running: set[asyncio.Task[None]] = set()

    def add_task(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        task = asyncio.create_task(self._run(func, args, kwargs))
        self.running.add(task)
        task.add_done_callback(self.running.discard)

    async def _run(self, func: Callable[..., Any], args: tuple, kwargs: dict) -> None:
        async with self._slots:
            try:
                if inspect.iscoroutinefunction(func):
                    await func(*args, **kwargs)
                else:
                    await asyncio.to_thread(func, *args, **kwargs)
            except Exception:
                logger.exception("Polled event handler failed")

    async def drain(self) -> None:
        while self.running:
            await asyncio.gather(*self.running, return_exceptions=True)

    async def cancel(self) -> None:
        await cancel_and_wait(self.running)


class Poller:
    def __init__(
        self,
        app_auth: GitHubAppAuth,
        bot_name: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._auth = app_auth
        self._bot_name = bot_name
        self._client = httpx.AsyncClient(transport=transport, timeout=30, follow_redirects=True)
        self._sleep = sleep
        self.tasks = _Tasks()
        self._etags: dict[str, tuple[str, Any, str | None]] = {}
        self._paused_until = 0.0
        self._started = time.time()
        self._errors: list[str] = []

    async def close(self) -> None:
        await self.tasks.cancel()
        await self._client.aclose()

    # ── HTTP ──

    def _pause(self, seconds: float) -> None:
        until = time.time() + seconds
        if self._paused_until <= time.time():
            logger.warning("GitHub rate limit reached; polling pauses until %s", _iso(until))
        self._paused_until = max(self._paused_until, until)
        _status["rate_limited_until"] = self._paused_until

    async def _get(
        self, url: str, token: str, *, cache: bool = False
    ) -> tuple[Any, str | None, float]:
        """One GET as ``(body, next page url, server time)``."""
        if time.time() < self._paused_until:
            raise RateLimited
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        known = self._etags.get(url) if cache else None
        if known:
            headers["If-None-Match"] = known[0]
        path = url.removeprefix(_GITHUB_API_URL).split("?")[0]
        for attempt in range(_ATTEMPTS):
            try:
                response = await self._client.get(url, headers=headers)
            except httpx.TransportError as exc:
                failure = PollError(f"GET {path} failed: {type(exc).__name__}")
            else:
                if response.status_code < 500:
                    break
                failure = PollError(f"GET {path} returned {response.status_code}", 500)
            if attempt == _ATTEMPTS - 1:
                raise failure
            await self._sleep(2.0**attempt)

        status = response.status_code
        exhausted = response.headers.get("x-ratelimit-remaining") == "0"
        limited = status == 403 and (
            exhausted or "retry-after" in response.headers or "rate limit" in response.text.lower()
        )
        if status == 429 or limited:
            self._pause(_wait_seconds(response))
            raise RateLimited
        if exhausted:
            self._pause(_wait_seconds(response))
        if status == 304 and known:
            return known[1], known[2], _server_time(response)
        if status != 200:
            raise PollError(
                f"GET {path} returned {status}", status, response.headers.get("date", "")
            )
        body = response.json()
        next_url = _parse_next_link(response.headers.get("link", ""))
        if cache and (etag := response.headers.get("etag")):
            self._etags[url] = (etag, body, next_url)
        return body, next_url, _server_time(response)

    async def _pages(self, url: str, token: str, key: str = "") -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        while next_url:
            body, next_url, _ = await self._get(next_url, token)
            items.extend(body[key] if key else body)
        return items

    async def _pulls(
        self, base: str, token: str, state: str, since: float
    ) -> tuple[list[dict[str, Any]], float]:
        """PRs updated since ``since`` (newest first) and GitHub's time of the listing."""
        url: str | None = f"{base}/pulls?state={state}&sort=updated&direction=desc&per_page=100"
        found: list[dict[str, Any]] = []
        now = 0.0
        while url:
            page, url, server_now = await self._get(url, token, cache=True)
            now = now or server_now
            for pr in page:
                if _ts(pr.get("updated_at")) < since:
                    return found, now
                found.append(pr)
        return found, now

    async def _pr(self, base: str, token: str, number: int) -> dict[str, Any] | None:
        try:
            body, _, _ = await self._get(f"{base}/pulls/{number}", token)
        except PollError as exc:
            if exc.status == 404:
                return None
            raise
        return body

    async def _head(self, base: str, token: str, branch: str) -> str:
        try:
            body, _, _ = await self._get(
                f"{base}/branches/{quote(branch, safe='')}", token, cache=True
            )
        except PollError as exc:
            if exc.status in (404, 409):  # empty repository
                return ""
            raise
        return str(body["commit"]["sha"])

    # ── Rounds ──

    async def step(self) -> float:
        """Run one round if polling is on; returns how long to wait before the next."""
        config = polling_config(load_config())
        interval = float(config.interval_seconds)
        if not config.enabled:
            try:
                _get_app_db().prune_events(time.time() - CLAIM_TTL)
                await self._redeliver()  # webhook events a restart cut off
            except Exception as exc:
                logger.warning("Could not redeliver events: %s", redact(str(exc)))
            return min(interval, 60.0)  # so that turning it on takes effect soon
        if self._paused_until <= time.time():
            started = time.time()
            self._errors = []
            try:
                await self.poll_round()
            except RateLimited:
                pass
            except Exception as exc:
                logger.warning("Polling round failed: %s", redact(str(exc)))
                self._errors.append(str(exc))
            _status.update(
                last_round_at=started,
                last_duration_seconds=round(time.time() - started, 3),
                last_error=redact(self._errors[-1]) if self._errors else "",
            )
        remaining = self._paused_until - time.time()
        return min(max(remaining, 1.0), interval) if remaining > 0 else interval

    async def poll_round(self) -> None:
        db = _get_app_db()
        db.prune_events(time.time() - CLAIM_TTL)
        await self._redeliver()
        installations = await self._installations()
        seen: set[str] = set()
        complete = True
        for installation in installations:
            if installation.get("suspended_at"):
                continue
            installation_id = int(installation["id"])
            try:
                token = await self._auth.get_installation_token(installation_id)
                repos = await self._pages(
                    f"{_GITHUB_API_URL}/installation/repositories?per_page=100",
                    token,
                    "repositories",
                )
                repos = [r for r in repos if repo_allowed(r["full_name"])]
                await self._follow_renames(repos)
                await self._register(installation_id, repos)
            except RateLimited:
                raise
            except Exception as exc:
                complete = False
                self._failed(f"installation {installation_id}", exc, installation_id)
                continue
            for repo in repos:
                if repo.get("archived") or repo.get("disabled"):
                    continue
                seen.add(repo["full_name"])
                try:
                    await self._poll_repo(installation_id, token, repo)
                except RateLimited:
                    raise
                except Exception as exc:
                    self._failed(repo["full_name"], exc, installation_id)
        _status["repos_watched"] = len(seen)
        # Only a complete listing proves that access to a repository is gone.
        if complete:
            for full_name in db.list_poll_repos():
                if full_name not in seen:
                    db.delete_poll_state(full_name)

    async def _installations(self) -> list[dict[str, Any]]:
        url = f"{_GITHUB_API_URL}/app/installations?per_page=100"
        try:
            return await self._pages(url, self._auth._generate_jwt())
        except PollError as exc:
            if exc.status != 401 or not self._auth.learn_clock(exc.date):
                raise
        return await self._pages(url, self._auth._generate_jwt())

    async def _follow_renames(self, repos: list[dict[str, Any]]) -> None:
        """The ``repository.renamed`` webhook does not arrive here; the id stays the same."""
        db = _get_app_db()
        for repo in repos:
            full_name = repo["full_name"]
            if db.get_poll_state(full_name):
                continue
            owner, name = full_name.split("/", 1)
            for old in db.find_poll_repos("id", str(repo.get("id"))):
                old_owner, old_name = old.split("/", 1)
                if old_owner != owner:
                    continue  # a transfer is a new repository
                await handle_repo_renamed(
                    {
                        "repository": {"owner": {"login": owner}, "name": name},
                        "changes": {"repository": {"name": {"from": old_name}}},
                    },
                    self._auth,
                    self._bot_name,
                )
                db.rename_poll_state(old, full_name)

    def _failed(self, what: str, exc: Exception, installation_id: int) -> None:
        if getattr(exc, "status", 0) == 401:
            self._auth.forget_token(installation_id)  # revoked before its hour was up
        message = redact(f"{what}: {exc}")
        logger.warning("Polling failed for %s", message)
        self._errors.append(message)

    async def _register(self, installation_id: int, repos: list[dict[str, Any]]) -> None:
        """Installation webhooks do not arrive here, so new repositories show up by polling."""
        db = _get_app_db()
        new = []
        for repo in repos:
            owner, name = repo["full_name"].split("/", 1)
            record = db.get_repo(owner, name)
            if record is None:
                new.append({"full_name": repo["full_name"], "private": bool(repo.get("private"))})
            elif record.installation_id != installation_id:
                db.register_repo(owner, name, installation_id)
        if new:
            await handle_installation(
                {"installation": {"id": installation_id}, "repositories": new},
                self._auth,
                self._bot_name,
            )

    async def _dispatch(self, event: str, payload: dict[str, Any]) -> bool:
        key = event_key(event, payload)
        try:
            await dispatch_github_event(
                event,
                payload,
                self._auth,
                self._bot_name,
                self.tasks,
                delivery_id=f"poll:{key}" if key else "",
            )
        except Exception:
            logger.exception("Could not dispatch polled %s", key or event)
            return False
        return True

    async def _baseline(self, base: str, token: str, repo: dict[str, Any]) -> None:
        # First contact reviews nothing: every old open PR at once would be a surprise bill.
        db = _get_app_db()
        full_name = repo["full_name"]
        pulls, now = await self._pulls(base, token, "open", 0.0)
        head = await self._head(base, token, repo.get("default_branch") or "main")
        db.delete_poll_state(full_name)
        for pr in pulls:
            db.set_poll_state(full_name, f"pr:{pr['number']}", f"open {pr['head']['sha']}")
        db.set_poll_state(full_name, "id", str(repo.get("id")))
        db.set_poll_state(full_name, "default", head)
        db.set_poll_state(full_name, "baseline", str(now))
        # Written last: an interrupted baseline is done again.
        db.set_poll_state(full_name, "cursor", str(now))

    async def _redeliver(self) -> None:
        """Offer events whose handler failed or was cut off, once more."""
        db = _get_app_db()
        for key, at, event, raw in db.unfinished_events(self._started):
            try:
                payload = json.loads(raw)
                if await self._taken_over(event, payload, at):
                    db.finish_event(key, failed_too=True)
                    continue
                db.offer_event(key)
                await self._dispatch(event, payload)
            except RateLimited:
                raise
            except Exception as exc:
                logger.warning("Could not redeliver %s: %s", key, redact(str(exc)))

    async def _taken_over(self, event: str, payload: dict[str, Any], at: float) -> bool:
        """Whether a review job or a newer head already stands for this event."""
        pr = payload.get("pull_request") or {}
        review = event == "pull_request" and not pr.get("merged")
        if event == "issue_comment":
            names = mention_names(self._bot_name, await self._auth.get_bot_identity())
            question = strip_mentions(payload["comment"]["body"], names)
            if classify_command(question, []) not in ("review", "review_rest"):
                return False
        elif not review:
            return False

        db = _get_app_db()
        repository = payload["repository"]
        owner, name = repository["owner"]["login"], repository["name"]
        number = int((pr or payload.get("issue") or {})["number"])
        sha = (pr.get("head") or {}).get("sha")
        jobs, _ = db.list_review_jobs(owner=owner, repo=name, pr_number=number, limit=200)
        # resume_loop finishes anything that got as far as a job row.
        if any(
            j.state in _ACTIVE_STATES or (sha and j.head_sha == sha) or j.created_at >= at - 1
            for j in jobs
        ):
            return True
        if not review:
            return False
        if db.get_last_reviewed_sha(owner, name, number) == sha:
            return True
        token = await self._auth.get_installation_token(payload["installation"]["id"])
        current = await self._pr(f"{_GITHUB_API_URL}/repos/{owner}/{name}", token, number)
        return not current or current["state"] != "open" or current["head"]["sha"] != sha

    async def _poll_repo(self, installation_id: int, token: str, repo: dict[str, Any]) -> None:
        db = _get_app_db()
        full_name: str = repo["full_name"]
        base = f"{_GITHUB_API_URL}/repos/{full_name}"
        state = db.get_poll_state(full_name)
        if "cursor" not in state:
            await self._baseline(base, token, repo)
            return

        floor = float(state["baseline"])
        since = max(float(state["cursor"]) - OVERLAP, floor)
        pulls, now = await self._pulls(base, token, "all", since)
        # Older claims are gone, so replaying a longer gap could repeat old work.
        if now - float(state["cursor"]) > CLAIM_TTL:
            await self._baseline(base, token, repo)
            return
        envelope = {
            "installation": {"id": installation_id},
            "repository": repo,
        }

        # Everything is read before anything is dispatched: a failed read moves nothing.
        pr_events: list[tuple[str, dict[str, Any]]] = []
        for listed in reversed(pulls):
            number = listed["number"]
            known_state, _, known_sha = state.get(f"pr:{number}", "").partition(" ")
            action = ""
            if listed["state"] == "open":
                if not known_state:
                    # Every PR open at baseline is known, so an older unknown one was reopened.
                    action = "opened" if _ts(listed.get("created_at")) >= floor else "reopened"
                elif known_state == "closed":
                    action = "reopened"
                elif known_sha != listed["head"]["sha"]:
                    action = "synchronize"
            else:
                recently = _ts(listed.get("closed_at")) >= since
                if known_state == "open" or (
                    recently and (not known_state or listed.get("merged_at"))
                ):
                    action = "closed"
            if action and (pr := await self._pr(base, token, number)):
                pr_events.append((action, pr))

        events: list[tuple[str, dict[str, Any]]] = []
        if pulls:  # comments and reviews move a PR's updated_at, so quiet repos cost nothing
            events = await self._conversation(base, token, pulls, since)

        push = None
        branch = repo.get("default_branch") or "main"
        head = await self._head(base, token, branch)
        if head and head != state.get("default"):
            push = await self._push(base, token, branch, state.get("default", ""), head)

        delivered = True
        for action, pr in pr_events:
            sender = (pr.get("merged_by") if action == "closed" else None) or pr.get("user")
            payload = {**envelope, "action": action, "pull_request": pr, "sender": sender or {}}
            # Saved per PR, so a later failure does not offer this one again.
            if await self._dispatch("pull_request", payload):
                db.set_poll_state(
                    full_name, f"pr:{pr['number']}", f"{pr['state']} {pr['head']['sha']}"
                )
            else:
                delivered = False
        for event, payload in events:
            delivered = await self._dispatch(event, {**envelope, **payload}) and delivered
        if push:
            if await self._dispatch("push", {**envelope, **push}):
                db.set_poll_state(full_name, "default", head)
            else:
                delivered = False
        # Claims stop the delivered ones from running twice on the next round.
        if delivered:
            db.set_poll_state(full_name, "cursor", str(now))

    async def _conversation(
        self, base: str, token: str, pulls: list[dict[str, Any]], since: float
    ) -> list[tuple[str, dict[str, Any]]]:
        """Reviews and comments created since ``since``; edits are not new events."""
        by_number = {pr["number"]: {**pr, "merged": bool(pr.get("merged_at"))} for pr in pulls}
        found: list[tuple[float, str, dict[str, Any]]] = []
        for number, pr in by_number.items():
            for review in await self._pages(f"{base}/pulls/{number}/reviews?per_page=100", token):
                if (at := _ts(review.get("submitted_at"))) >= since:
                    found.append(
                        (
                            at,
                            "pull_request_review",
                            {
                                "action": "submitted",
                                "review": review,
                                "pull_request": pr,
                                "sender": review.get("user") or {},
                            },
                        )
                    )

        query = f"since={_iso(since)}&sort=created&direction=asc&per_page=100"
        for comment in await self._pages(f"{base}/issues/comments?{query}", token):
            at = _ts(comment.get("created_at"))
            if at < since or "/pull/" not in comment.get("html_url", ""):
                continue
            number = int(comment["issue_url"].rsplit("/", 1)[1])
            issue = {
                "number": number,
                "title": by_number.get(number, {}).get("title", ""),
                "pull_request": {"url": f"{base}/pulls/{number}"},
            }
            payload = {"action": "created", "issue": issue, "comment": comment}
            found.append((at, "issue_comment", {**payload, "sender": comment.get("user") or {}}))

        for comment in await self._pages(f"{base}/pulls/comments?{query}", token):
            at = _ts(comment.get("created_at"))
            if at < since:
                continue
            number = int(comment["pull_request_url"].rsplit("/", 1)[1])
            payload = {
                "action": "created",
                "pull_request": by_number.get(number, {"number": number}),
                "comment": comment,
                "sender": comment.get("user") or {},
            }
            found.append((at, "pull_request_review_comment", payload))

        return [(event, payload) for _, event, payload in sorted(found, key=lambda f: f[0])]

    async def _push(
        self, base: str, token: str, branch: str, before: str, after: str
    ) -> dict[str, Any]:
        compare: dict[str, Any] = {}
        if before:
            try:
                compare, _, _ = await self._get(f"{base}/compare/{before}...{after}", token)
            except PollError as exc:
                if exc.status not in (404, 422):
                    raise
        files = compare.get("files") or []
        # A rewritten history or a cut-off file list cannot be applied file by file.
        full = compare.get("status") != "ahead" or len(files) >= _COMPARE_FILE_CAP

        commits: list[dict[str, Any]] = []
        sender = ""
        for item in compare.get("commits") or []:
            login = (item.get("author") or {}).get("login", "")
            sender = login or sender
            details = item.get("commit") or {}
            commits.append(
                {
                    "id": item.get("sha", ""),
                    "message": details.get("message", ""),
                    "timestamp": (details.get("author") or {}).get("date", ""),
                    "author": {"username": login},
                }
            )
        changes: dict[str, list[str]] = {"added": [], "modified": [], "removed": []}
        for item in files:
            status, path = item.get("status"), item["filename"]
            if status == "renamed":
                changes["removed"].append(item["previous_filename"])
                changes["added"].append(path)
            elif status in ("added", "removed"):
                changes[status].append(path)
            elif status != "unchanged":
                changes["modified"].append(path)
        commits.append(changes)
        return {
            "ref": f"refs/heads/{branch}",
            "before": before or "0" * 40,
            "after": after,
            "sender": {"login": sender},
            "commits": commits,
            "mira_full_reindex": full,
        }


async def run_forever(app_auth: GitHubAppAuth, bot_name: str) -> None:
    """Poll until cancelled. The setting is re-read every round, so no restart is needed."""
    poller = Poller(app_auth, bot_name)
    try:
        while True:
            try:
                delay = await poller.step()
            except Exception:
                logger.warning("Polling failed", exc_info=True)
                delay = 60.0
            await asyncio.sleep(delay)
    finally:
        # Shutdown may cancel again, which must not abandon reviews that are cleaning up.
        closing = asyncio.ensure_future(poller.close())
        while not closing.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(closing)
