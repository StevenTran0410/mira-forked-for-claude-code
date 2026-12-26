"""Persisted review jobs: visible outcomes, usage-limit pause and automatic resume."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from mira.branding import DEFAULT_MENTION, SHORT_NAME
from mira.claude_code.policy import Blocked, check_pr
from mira.config import load_config
from mira.core.engine import usage_limit_notice
from mira.core.review_status import tracker as review_tracker
from mira.dashboard.db import ReviewJob, redact
from mira.deployment import auto_index
from mira.evaluation import findings_of
from mira.exceptions import (
    ConfigError,
    LLMError,
    ProviderError,
    ReviewDeliveryError,
    UsageLimitError,
)
from mira.ledger import Ledger, fill_from_reports
from mira.models import WALKTHROUGH_MARKER, PRInfo, ReviewResult, Severity, build_review_stats
from mira.platforms.webhook_skips import SkipCallback, SkipReason, noop_skip
from mira.review_outcome import DeliveryStatus

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RESUME_INTERVAL = 30.0
BUSY_DELAY = 60.0
LOGIN_RETRY = 900.0
LOGIN_PATIENCE = 7 * 86400.0
MAX_REST_PASSES = 5
_CLOSED_STATES = frozenset({"closed", "merged", "declined", "superseded", "locked"})
_USAGE_FIELDS = {
    "input_tokens": "prompt_tokens",
    "output_tokens": "completion_tokens",
    "cache_read_tokens": "cache_read_tokens",
    "cache_write_tokens": "cache_write_tokens",
    "cost_usd": "cost_usd",
    "model_calls": "calls",
}

ProviderFactory = Callable[[str, str], Any]
IndexRunner = Callable[[ReviewJob], Awaitable[None]]

_provider_factories: dict[str, ProviderFactory] = {}
_index_runner: IndexRunner | None = None
_gave_up: list[ReviewJob] = []


def register_provider_factory(platform: str, factory: ProviderFactory) -> None:
    """``factory(owner, repo)`` returns a provider (or awaitable of one) for a resumed job."""
    _provider_factories[platform] = factory


def register_index_runner(callback: IndexRunner | None) -> None:
    global _index_runner
    _index_runner = callback


def _db() -> Any:
    from mira.dashboard import api

    return api._app_db


def _save(job_id: int | None, **values: Any) -> None:
    """Job bookkeeping must never change the outcome of the review itself."""
    if job_id is None:
        return
    try:
        _db().update_review_job(job_id, **values)
    except Exception:
        logger.warning("Could not update review job %s", job_id, exc_info=True)


def _finish(job_id: int | None, state: str, reason_code: str = "", reason: str = "", **values: Any):
    _save(
        job_id,
        state=state,
        reason_code=reason_code,
        reason=reason,
        finished_at=time.time(),
        **values,
    )


def _public_reason(exc: BaseException) -> str:
    """Text that may appear on a PR: a catalogued safe message, else the class name."""
    if isinstance(exc, LLMError | ConfigError) and not isinstance(exc, ProviderError):
        return redact(exc.safe_message)
    return type(exc).__name__


def _reason_code(exc: BaseException) -> str:
    if isinstance(exc, LLMError):
        return exc.code
    if isinstance(exc, ProviderError):
        return "provider_error"
    if isinstance(exc, ConfigError):
        return "config_error"
    return "internal_error"


def _mention(bot_name: str) -> str:
    return f"@{(bot_name or DEFAULT_MENTION).removesuffix('[bot]')}"


async def _note_on_pr(provider: Any, pr_info: PRInfo, text: str) -> None:
    """Post or update the walkthrough comment. Best effort: the job row keeps the reason."""
    body = f"{WALKTHROUGH_MARKER}\n## {SHORT_NAME} PR Walkthrough\n\n{text}\n"
    try:
        existing = await provider.find_bot_comment(pr_info, WALKTHROUGH_MARKER)
        if existing is not None:
            await provider.update_comment(pr_info, existing, body)
        else:
            await provider.post_comment(pr_info, body)
    except Exception as exc:
        logger.warning("Could not report on %s: %s", pr_info.url, redact(str(exc)))


def _resume_time(limit: UsageLimitError) -> float:
    # Never in the past, or the resume loop would claim the job again at once.
    now = time.time()
    return max(limit.resets_at or now + 1800, now + BUSY_DELAY)


async def _post_check(
    provider: Any, pr_info: PRInfo, conclusion: str, title: str, summary: str
) -> None:
    """A finished check run of its own, for outcomes decided outside an engine run."""
    try:
        run_id = await provider.start_check_run(
            pr_info, title=title, summary=summary, details_url=pr_info.url
        )
        await provider.finish_check_run(pr_info, run_id, conclusion, title=title, summary=summary)
    except Exception as exc:
        logger.warning("Could not set a check on %s: %s", pr_info.url, exc)


async def publish_skip_check(provider: Any, pr_info: PRInfo, reason: str) -> None:
    """A policy skip shows as a neutral check on the head commit, never as a comment."""
    if pr_info.platform != "github" or not pr_info.head_sha:
        return
    try:
        jobs, _ = _db().list_review_jobs(
            owner=pr_info.owner, repo=pr_info.repo, pr_number=pr_info.number, limit=200
        )
        # Neutral must not cover the real result of this commit.
        if any(j.head_sha == pr_info.head_sha and j.state != "skipped" for j in jobs):
            return
    except Exception:
        logger.warning("Could not read review jobs for %s", pr_info.url, exc_info=True)
    await _post_check(provider, pr_info, "neutral", "Code Review Skipped", reason)


async def record_policy_skip(
    provider: Any,
    pr_info: PRInfo | None,
    blocked: Blocked,
    *,
    platform: str,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    kind: str,
    pr_title: str = "",
    job_id: int | None = None,
) -> None:
    """A skipped job row and a neutral check; never a comment."""
    logger.info("Claude not used for %s: %s", pr_url, blocked.code)
    values: dict[str, Any] = {}
    if pr_info is not None:
        values = {"head_sha": pr_info.head_sha, "author": pr_info.author}
        if pr_info.title or pr_title:
            values["pr_title"] = pr_info.title or pr_title
    if job_id is not None:
        _finish(job_id, "skipped", blocked.code, blocked.reason, **values)
    else:
        try:
            _db().create_review_job(
                platform=platform,
                owner=owner,
                repo=repo,
                pr_number=number,
                pr_url=pr_url,
                kind=kind,
                state="skipped",
                reason_code=blocked.code,
                reason=blocked.reason,
                finished_at=time.time(),
                **values,
            )
        except Exception:
            logger.warning("Could not record review job for %s", pr_url, exc_info=True)
    if pr_info is not None:
        await publish_skip_check(provider, pr_info, blocked.reason)


def _wait_while_busy(
    job_id: int | None,
    *,
    platform: str,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    pr_title: str,
    kind: str,
    explicit: int,
) -> None:
    """Keep the request: one waiting row per PR, and waiting is not an attempt."""
    try:
        db = _db()
        paused, _ = db.list_review_jobs(
            state="paused", owner=owner, repo=repo, pr_number=number, limit=200
        )
        waiting = next(
            (j for j in paused if j.platform == platform and j.reason_code == "busy"), None
        )
        values: dict[str, Any] = {
            "state": "paused",
            "reason_code": "busy",
            "reason": "Waiting for the running review of this pull request.",
            "resume_at": time.time() + BUSY_DELAY,
            "finished_at": 0,
        }
        if waiting is not None:
            if explicit:
                values["explicit"] = explicit
            if kind == "review":
                values["kind"] = kind
            db.update_review_job(waiting.id, **values)
            _finish(job_id, "skipped", "superseded", "Another review of this request is waiting.")
        elif job_id is not None:
            attempts = db.get_review_job(job_id).attempts
            db.update_review_job(job_id, attempts=max(attempts - 1, 0), **values)
        else:
            db.create_review_job(
                platform=platform,
                owner=owner,
                repo=repo,
                pr_number=number,
                pr_url=pr_url,
                pr_title=pr_title,
                kind=kind,
                explicit=explicit,
                **values,
            )
    except Exception:
        logger.warning("Could not queue the review of %s", pr_url, exc_info=True)


def _usage(engine: Any) -> dict[str, float]:
    llms = {
        id(llm): llm
        for name in ("llm", "indexing_llm", "security_llm", "claude_reviewer")
        if (llm := getattr(engine, name, None)) is not None
    }
    totals: dict[str, float] = dict.fromkeys(_USAGE_FIELDS, 0.0)
    for llm in llms.values():
        usage = getattr(llm, "usage", None)
        if not isinstance(usage, dict):
            continue
        for column, key in _USAGE_FIELDS.items():
            value = usage.get(key)
            if isinstance(value, int | float):
                totals[column] += value
    return totals


def _run_details(job_id: int | None, engine: Any, result: ReviewResult | None) -> dict[str, Any]:
    """Usage, PR facts and finding counts of this run, added to earlier attempts."""
    try:
        previous = _db().get_review_job(job_id) if job_id is not None else None
        values: dict[str, Any] = {}
        for column, amount in _usage(engine).items():
            before = getattr(previous, column, 0)
            values[column] = (before if isinstance(before, int | float) else 0) + amount
        name = getattr(engine, "engine_name", "builtin")
        values["engine"] = name if isinstance(name, str) else "builtin"
        pr_info = getattr(engine, "_pr_info", None)
        if isinstance(pr_info, PRInfo):
            values.update(head_sha=pr_info.head_sha, author=pr_info.author)
            if pr_info.title:
                values["pr_title"] = pr_info.title
        if result is not None:
            drafted = result.drafted_count
            values["findings_drafted"] = len(result.comments) if drafted is None else drafted
            values["findings_posted"] = result.outcome.delivered if result.outcome else 0
        _save_report(job_id, engine, result)
        return values
    except Exception:
        logger.warning("Could not collect review job details", exc_info=True)
        return {}


def _steps(engine: Any, earlier: dict[str, Any]) -> dict[str, Any]:
    """What each step used, over all attempts and including the overview's own model."""
    total = {name: dict(used) for name, used in earlier.items()}
    sources = [getattr(engine, n, None) for n in ("claude_reviewer", "llm", "indexing_llm")]
    for source in {id(s): s for s in sources}.values():
        steps = getattr(source, "steps", None)
        for name, used in (steps if isinstance(steps, dict) else {}).items():
            before = total.get(name, {})
            total[name] = {
                key: list(dict.fromkeys([*before.get(key, []), *value]))
                if isinstance(value, list)
                else before.get(key, 0) + value
                for key, value in used.items()
            }
    return total


def _save_report(job_id: int | None, engine: Any, result: ReviewResult | None) -> None:
    """A run without a result keeps the findings an earlier attempt stored."""
    if job_id is None:
        return
    try:
        previous = _db().get_review_report(job_id) or {}
        report = {**previous, **(findings_of(result) if result is not None else {})}
        claude = getattr(engine, "claude_reviewer", None)
        if claude is not None:
            turns = claude.usage.get("turns", 0)
            report["turns"] = previous.get("turns", 0) + (turns if isinstance(turns, int) else 0)
            ran = [m for step in claude.steps.values() for m in step["models"]]
            asked = [claude.claude.review_model, claude.claude.verify_model]
            report["models"] = list(dict.fromkeys(ran or asked))
            report["steps"] = _steps(engine, previous.get("steps", {}))
        elif llm := getattr(getattr(engine, "llm", None), "config", None):
            report["models"] = [llm.model]
        report["published"] = not getattr(engine, "dry_run", False)
        _db().set_review_report(job_id, report)
        job = _db().get_review_job(job_id)
        if result is not None and job is not None:
            sha = getattr(getattr(engine, "_pr_info", None), "head_sha", "") or job.head_sha
            ledger = Ledger(_db(), job.platform, job.owner, job.repo)
            ledger.record(report["findings"], source="pr", sha=sha, pr=job.pr_number)
            for fixed in report["fixed"]:
                ledger.mark_fixed(fixed["id"], sha, redact(fixed["reason"]), job.pr_number)
    except Exception:
        logger.warning("Could not store the findings of review job %s", job_id, exc_info=True)


def _classify(result: ReviewResult) -> tuple[str, str, str]:
    """(state, reason_code, reason) of a review that returned normally."""
    if result.skipped_reason is not None:
        return "skipped", result.skip_code or "skipped", result.skipped_reason
    failed = len(result.failed_chunks)
    if failed and result.total_chunks and failed >= result.total_chunks:
        return "failed", "all_chunks_failed", "No part of the diff could be reviewed."
    outcome = result.outcome
    if (
        outcome is not None
        and result.comments
        and (outcome.delivery_error or outcome.status != DeliveryStatus.COMPLETE)
        and outcome.status != DeliveryStatus.NOT_ATTEMPTED
    ):
        return "incomplete", "delivery_failed", "Not every finding was confirmed as posted."
    if result.walkthrough_post_failed:
        return "incomplete", "walkthrough_not_posted", "The walkthrough could not be posted."
    if failed:
        return "incomplete", "chunks_failed", f"{failed} of {result.total_chunks} chunks failed."
    if result.security_failures:
        return "incomplete", "security_failed", "The security pass failed."
    if result.skipped_paths:
        total = len(result.total_paths) or len(result.skipped_paths)
        reason = f"{len(result.skipped_paths)} of {total} files were not reviewed."
        return "incomplete", "files_skipped", reason
    return "completed", "", ""


async def _dispatch_failed(repo_full: str, pr_url: str, number: int, exc: BaseException) -> None:
    from mira.outbound_webhooks import REVIEW_FAILED, dispatch_event

    await dispatch_event(
        REVIEW_FAILED,
        {"repo": repo_full, "pr_url": pr_url, "number": number, "error": redact(str(exc))},
    )


async def dispatch_completed(
    result: ReviewResult, repo_full: str, pr_url: str, number: int
) -> None:
    from mira.outbound_webhooks import REVIEW_COMPLETED, REVIEW_HIGH_SEVERITY, dispatch_event

    stats = build_review_stats(result.comments)
    data = {
        "repo": repo_full,
        "pr_url": pr_url,
        "number": number,
        "comments": len(result.comments),
        "key_issues": len(result.key_issues),
        "severities": {sev.name.lower(): n for sev, n in stats.items()},
    }
    if result.outcome is not None:
        data["outcome"] = json.loads(result.outcome.to_json())
    await dispatch_event(REVIEW_COMPLETED, data)
    if any(sev >= Severity.WARNING for sev in stats):
        await dispatch_event(REVIEW_HIGH_SEVERITY, data)


def _start_row(
    job_id: int | None,
    *,
    platform: str,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    pr_title: str,
    kind: str,
    explicit: int,
) -> int | None:
    try:
        db = _db()
        if job_id is None:
            now = time.time()
            job_id = db.create_review_job(
                platform=platform,
                owner=owner,
                repo=repo,
                pr_number=number,
                pr_url=pr_url,
                pr_title=pr_title,
                kind=kind,
                explicit=explicit,
                state="running",
                attempts=1,
                started_at=now,
            ).id
        db.supersede_review_jobs(platform, owner, repo, number, job_id, kind)
    except Exception:
        logger.warning("Could not record review job for %s", pr_url, exc_info=True)
    return job_id


def _waits_for_login(job_id: int | None, exc: BaseException) -> bool:
    """A login costs nothing to wait for, but not forever."""
    if job_id is None or not isinstance(exc, LLMError) or exc.code != "claude_not_logged_in":
        return False
    job = _db().get_review_job(job_id)
    return job is not None and time.time() - job.created_at < LOGIN_PATIENCE


def _queue_rest(job_id: int | None, engine: Any, result: ReviewResult) -> None:
    """Review what the size limits left over in further passes, until nothing is left."""
    # The built-in engine bills an API key per call, so there a person asks for the rest.
    if job_id is None or getattr(engine, "engine_name", "") != "claude_code":
        return
    # A file that is too large by itself stays too large in every pass.
    left = [
        path
        for path in result.skipped_paths
        if "limit reached" in result.skipped_reasons.get(path, "")
    ]
    if not left or not result.reviewed_paths:
        return
    try:
        db = _db()
        job = db.get_review_job(job_id)
        same_pr, _ = db.list_review_jobs(
            owner=job.owner, repo=job.repo, pr_number=job.pr_number, limit=200
        )
        passes = [j for j in same_pr if j.kind == "review_rest" and j.head_sha == job.head_sha]
        if len(passes) >= MAX_REST_PASSES:
            logger.warning("%s: %d files stay unreviewed", job.pr_url, len(left))
            return
        db.create_review_job(
            platform=job.platform,
            owner=job.owner,
            repo=job.repo,
            pr_number=job.pr_number,
            pr_url=job.pr_url,
            pr_title=job.pr_title,
            head_sha=job.head_sha,
            kind="review_rest",
            explicit=job.explicit,
            state="queued",
            reason_code="files_left",
            reason=f"{len(left)} files are left from the previous pass.",
        )
    except Exception:
        logger.warning("Could not queue the remaining files", exc_info=True)


async def run_job(
    provider: Any,
    *,
    platform: str,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    bot_name: str,
    make_engine: Callable[[], Any],
    pr_title: str = "",
    kind: str = "review",
    job_id: int | None = None,
    on_skip: SkipCallback = noop_skip,
    actor: str | None = None,
) -> ReviewResult | None:
    """Run one engine review and record how it ended.

    Returns the result when the engine finished, ``None`` when it was busy,
    paused or failed; failures are reported here and do not propagate.
    """
    repo_full = f"{owner}/{repo}"
    explicit = int(actor is not None)
    # Before the busy queue, so a refused request is never kept for later.
    try:
        blocked, pr_info = await check_pr(
            load_config(),
            provider,
            platform=platform,
            owner=owner,
            repo=repo,
            pr_url=pr_url,
            actor=actor,
        )
    except Exception as exc:
        logger.error("Could not check who may use Claude for %s", pr_url, exc_info=exc)
        job_id = _start_row(
            job_id,
            platform=platform,
            owner=owner,
            repo=repo,
            number=number,
            pr_url=pr_url,
            pr_title=pr_title,
            kind=kind,
            explicit=explicit,
        )
        _finish(job_id, "failed", _reason_code(exc), f"{type(exc).__name__}: {exc}")
        await _note_on_pr(
            provider,
            PRInfo("", "", "", "", pr_url, number, owner, repo, platform=platform),
            f"*❌ Review failed: {_public_reason(exc)}. "
            f"Comment `{_mention(bot_name)} review` to retry.*",
        )
        await _dispatch_failed(repo_full, pr_url, number, exc)
        return None
    if blocked:
        await record_policy_skip(
            provider,
            pr_info,
            blocked,
            platform=platform,
            owner=owner,
            repo=repo,
            number=number,
            pr_url=pr_url,
            kind=kind,
            pr_title=pr_title,
            job_id=job_id,
        )
        return None
    # Atomic claim so two concurrent webhooks don't stack runs.
    if not review_tracker.try_start(repo_full, number, pr_title, pr_url):
        on_skip(SkipReason.BUSY)
        logger.info("Review already in progress for %s, waiting", pr_url)
        _wait_while_busy(
            job_id,
            platform=platform,
            owner=owner,
            repo=repo,
            number=number,
            pr_url=pr_url,
            pr_title=pr_title,
            kind=kind,
            explicit=explicit,
        )
        return None

    job_id = _start_row(
        job_id,
        platform=platform,
        owner=owner,
        repo=repo,
        number=number,
        pr_url=pr_url,
        pr_title=pr_title,
        kind=kind,
        explicit=explicit,
    )
    engine: Any = None
    try:
        engine = make_engine()
        job = _db().get_review_job(job_id) if job_id is not None else None
        engine.full_review = kind == "review" and bool(explicit or (job and job.explicit))
        result = await engine.review_pr(pr_url)
    except asyncio.CancelledError:
        # The row stays "running" so the next start picks it up.
        review_tracker.fail(repo_full, number, "cancelled")
        raise
    except Exception as exc:
        review_tracker.fail(repo_full, number, redact(str(exc)))
        pr_info = getattr(engine, "_pr_info", None)
        if not isinstance(pr_info, PRInfo):
            pr_info = PRInfo("", "", "", "", pr_url, number, owner, repo, platform=platform)
        reported = getattr(engine, "_failure_reported", False) is True

        if isinstance(exc, UsageLimitError):
            logger.warning("Review of %s paused on the usage limit", pr_url)
            notice = usage_limit_notice(exc)
            details = _run_details(job_id, engine, None)
            # A paused run is not a failed attempt.
            details["attempts"] = 0
            _finish(
                job_id,
                "paused",
                "usage_limit",
                notice,
                resume_at=_resume_time(exc),
                **details,
            )
            if not reported:
                await _note_on_pr(provider, pr_info, f"*⏸️ {notice}*")
            return None

        if _waits_for_login(job_id, exc):
            logger.warning("Review of %s waits for a Claude login", pr_url)
            reason = "Claude Code is not signed in. The review starts by itself after the login."
            details = _run_details(job_id, engine, None)
            details["attempts"] = 0
            _finish(
                job_id,
                "paused",
                "claude_not_logged_in",
                reason,
                resume_at=time.time() + LOGIN_RETRY,
                **details,
            )
            if not reported:
                await _note_on_pr(provider, pr_info, f"*⏸️ {reason}*")
            return None

        logger.error("Review of %s failed", pr_url, exc_info=exc)
        if isinstance(exc, ReviewDeliveryError):
            _finish(
                job_id,
                "incomplete",
                "delivery_failed",
                str(exc),
                **_run_details(job_id, engine, exc.result),
            )
        else:
            _finish(
                job_id,
                "failed",
                _reason_code(exc),
                f"{type(exc).__name__}: {exc}",
                **_run_details(job_id, engine, None),
            )
            if not reported:
                await _note_on_pr(
                    provider,
                    pr_info,
                    f"*❌ Review failed: {_public_reason(exc)}. "
                    f"Comment `{_mention(bot_name)} review` to retry.*",
                )
        await _dispatch_failed(repo_full, pr_url, number, exc)
        return None

    review_tracker.complete(repo_full, number)
    try:
        state, code, reason = _classify(result)
        _finish(job_id, state, code, reason, **_run_details(job_id, engine, result))
    except Exception:
        logger.warning("Could not finish review job %s", job_id, exc_info=True)
    if kind in ("review", "review_rest"):
        _queue_rest(job_id, engine, result)
    return result


async def report_command_failure(
    provider: Any,
    *,
    platform: str,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    bot_name: str,
    command: str,
    exc: BaseException,
) -> None:
    """Make a mention command that died before it was dispatched visible."""
    if command in {"review", "review_rest"}:
        try:
            _db().create_review_job(
                platform=platform,
                owner=owner,
                repo=repo,
                pr_number=number,
                pr_url=pr_url,
                kind=command,
                state="failed",
                reason_code=_reason_code(exc),
                reason=f"{type(exc).__name__}: {exc}",
                finished_at=time.time(),
            )
        except Exception:
            logger.warning("Could not record review job for %s", pr_url, exc_info=True)
    if provider is None:
        return
    try:
        pr_info = PRInfo("", "", "", "", pr_url, number, owner, repo, platform=platform)
        await provider.post_comment(
            pr_info,
            f"Sorry, that command failed ({_public_reason(exc)}). Please try again with "
            f"`{_mention(bot_name)}`.",
        )
    except Exception as post_exc:
        logger.warning("Could not report on %s: %s", pr_url, redact(str(post_exc)))


def _waiting_index_job(platform: str, owner: str, repo: str) -> ReviewJob | None:
    jobs, _ = _db().list_review_jobs(state="paused", owner=owner, repo=repo, pr_number=0)
    return next((j for j in jobs if j.kind == "index" and j.platform == platform), None)


def record_permission_failure(
    *,
    platform: str,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    command: str,
    exc: BaseException,
) -> None:
    """A lookup that failed is not a refusal, and the dashboard has to say which."""
    try:
        _db().create_review_job(
            platform=platform,
            owner=owner,
            repo=repo,
            pr_number=number,
            pr_url=pr_url,
            kind=command,
            state="failed",
            reason_code="permission_check_failed",
            reason=f"Could not check permission: {type(exc).__name__}: {exc}",
            finished_at=time.time(),
        )
    except Exception:
        logger.warning("Could not record review job for %s", pr_url, exc_info=True)


def enqueue_index_retry(
    platform: str, owner: str, repo: str, resume_at: float, reason: str
) -> int | None:
    """Queue indexing to run again after ``resume_at``; one waiting row per repo."""
    try:
        db = _db()
        if waiting := _waiting_index_job(platform, owner, repo):
            db.update_review_job(waiting.id, resume_at=resume_at, reason=reason)
            return waiting.id
        return db.create_review_job(
            platform=platform,
            owner=owner,
            repo=repo,
            kind="index",
            state="paused",
            reason_code="usage_limit",
            reason=reason,
            resume_at=resume_at,
        ).id
    except Exception:
        logger.warning("Could not queue index retry for %s/%s", owner, repo, exc_info=True)
        return None


async def _run_index_job(job: ReviewJob) -> None:
    if not auto_index(f"{job.owner}/{job.repo}"):
        reason = "Automatic indexing is off. Start it from the repository page."
        _finish(job.id, "skipped", "auto_index_off", reason)
        return
    if _index_runner is None:
        _finish(job.id, "failed", "no_index_runner", "No index runner is registered.")
        return
    try:
        await _index_runner(job)
    except UsageLimitError as exc:
        # A push may have queued its own retry meanwhile; one waiting row is enough.
        if _waiting_index_job(job.platform, job.owner, job.repo):
            _finish(job.id, "skipped", "superseded", "A newer indexing retry is waiting.")
            return
        _finish(
            job.id,
            "paused",
            "usage_limit",
            exc.safe_message,
            resume_at=_resume_time(exc),
            attempts=0,
        )
    except Exception as exc:
        logger.error("Index retry for %s/%s failed", job.owner, job.repo, exc_info=exc)
        _finish(job.id, "failed", _reason_code(exc), f"{type(exc).__name__}: {exc}")
    else:
        _finish(job.id, "completed")


async def run_claimed_job(job: ReviewJob, bot_name: str) -> None:
    """Run a claimed (paused, queued or interrupted) job again on its own row."""
    from mira.platforms.handlers import build_engine

    if job.kind == "index":
        await _run_index_job(job)
        return
    factory = _provider_factories.get(job.platform)
    if factory is None:
        _finish(job.id, "failed", "no_provider", f"{job.platform} is not configured.")
        return
    try:
        provider = factory(job.owner, job.repo)
        if inspect.isawaitable(provider):
            provider = await provider
    except Exception as exc:
        logger.error("No provider for review job %s", job.id, exc_info=exc)
        _finish(job.id, "failed", _reason_code(exc), f"{type(exc).__name__}: {exc}")
        return

    only_paths: set[str] | None = None
    if job.kind == "review_rest":
        progress = _db().get_pr_review_progress(
            job.owner, job.repo, job.pr_number, platform=job.platform
        )
        if not progress or not progress.skipped_paths:
            _finish(job.id, "skipped", "no_remaining", "No files are left to review.")
            return
        only_paths = set(progress.skipped_paths)

    try:
        pr_info = await provider.get_pr_info(job.pr_url)
    except Exception:
        pr_info = None  # the engine run below fails the same way and reports it
    if pr_info is not None and pr_info.state in _CLOSED_STATES:
        reason = "The pull request was closed before the review could run."
        _finish(job.id, "skipped", "pr_closed", reason)
        await _note_on_pr(provider, pr_info, f"*{reason}*")
        return
    from mira.platforms.handlers import PAUSE_LABEL

    # The label stops automatic reviews only, as on the webhook path.
    if pr_info is not None and PAUSE_LABEL in pr_info.labels and not job.explicit:
        _finish(job.id, "skipped", "paused_label", SkipReason.PAUSED.value[1])
        return
    if (
        pr_info is not None
        and pr_info.head_sha
        and job.reason_code == "busy"
        and job.kind == "review"
        and pr_info.head_sha
        == _db().get_last_reviewed_sha(job.owner, job.repo, job.pr_number, platform=job.platform)
    ):
        reason = "The review that was running already covered this commit."
        _finish(job.id, "skipped", "already_reviewed", reason, head_sha=pr_info.head_sha)
        return

    result = await run_job(
        provider,
        platform=job.platform,
        owner=job.owner,
        repo=job.repo,
        number=job.pr_number,
        pr_url=job.pr_url,
        pr_title=job.pr_title,
        bot_name=bot_name,
        kind=job.kind,
        job_id=job.id,
        make_engine=lambda: build_engine(
            provider,
            bot_name,
            only_paths=only_paths,
            repo=(job.owner, job.repo, job.platform),
        ),
    )
    if result is not None and job.kind == "review":
        await dispatch_completed(result, f"{job.owner}/{job.repo}", job.pr_url, job.pr_number)


async def resume_once(bot_name: str, limit: int = 20) -> int:
    """Run due jobs one at a time, so an unstarted job is never marked running."""
    for done in range(limit):
        jobs = _db().claim_due_paused(time.time())
        if not jobs:
            return done
        try:
            await run_claimed_job(jobs[0], bot_name)
        except Exception as exc:
            logger.error("Review job %s failed", jobs[0].id, exc_info=exc)
            _finish(jobs[0].id, "failed", _reason_code(exc), f"{type(exc).__name__}: {exc}")
    return limit


def recover_interrupted() -> None:
    """Call once at server start, before any new job is created."""
    try:
        started = time.time()
        db = _db()
        fill_from_reports(db)
        db.requeue_interrupted(MAX_ATTEMPTS)
        failed, _ = db.list_review_jobs(state="failed", limit=200)
        _gave_up[:] = [
            j for j in failed if j.reason_code == "interrupted" and j.finished_at >= started
        ]
    except Exception:
        logger.warning("Could not recover interrupted review jobs", exc_info=True)


async def report_interrupted(bot_name: str) -> None:
    """Say on the PR that a review was given up after repeated restarts."""
    while _gave_up:
        job = _gave_up.pop()
        factory = _provider_factories.get(job.platform)
        if job.kind == "index" or factory is None:
            continue
        try:
            provider = factory(job.owner, job.repo)
            if inspect.isawaitable(provider):
                provider = await provider
            pr_info = await provider.get_pr_info(job.pr_url)
            text = f"Review failed: {job.reason}"
            await _note_on_pr(
                provider, pr_info, f"*❌ {text} Comment `{_mention(bot_name)} review` to retry.*"
            )
            await _post_check(provider, pr_info, "failure", "Code Review Failed", text)
        except Exception as exc:
            logger.warning("Could not report on %s: %s", job.pr_url, exc)


async def resume_loop(bot_name: str, interval: float = RESUME_INTERVAL) -> None:
    await report_interrupted(bot_name)
    while True:
        try:
            await resume_once(bot_name)
        except Exception:
            logger.warning("Resuming review jobs failed", exc_info=True)
        await asyncio.sleep(interval)
