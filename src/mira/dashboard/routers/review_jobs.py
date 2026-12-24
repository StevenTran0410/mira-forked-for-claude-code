"""Dashboard review job routes"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict
from typing import Any

from fastapi import HTTPException, Path, Query, Request

from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.dashboard.db import JOB_USAGE_COLUMNS, ReviewJob
from mira.index.store import IndexStore
from mira.ledger import Ledger
from mira.models import severity_name

logger = logging.getLogger(__name__)

_RETRYABLE = ("paused", "incomplete", "failed", "skipped")
_RETRYABLE_KINDS = ("review", "review_rest", "index", "book", "audit")
# Larger values overflow the database's integers.
_MAX_INT = 2**31 - 1
_WINDOWS = {"24h": 1, "7d": 7, "30d": 30}
_ACTIVE = ("queued", "running")


def _window(since: float) -> dict[str, Any]:
    states: dict[str, int] = {}
    usage: dict[str, float] = dict.fromkeys(JOB_USAGE_COLUMNS, 0)
    for state, count, *sums in _api._app_db.review_job_totals(since):
        states[state] = int(count)
        for column, value in zip(JOB_USAGE_COLUMNS, sums, strict=True):
            # Postgres sums integers as Decimal.
            usage[column] += float(value) if column == "cost_usd" else int(value)
    return {"jobs": sum(states.values()), "states": states, **usage}


def _findings(job: ReviewJob) -> list[dict[str, Any]] | None:
    """Comments of the review events this run recorded; None when they cannot be told.

    Events carry no job id. One review runs per pull request at a time, so the run's
    own time span identifies them.
    """
    if job.kind not in ("review", "review_rest") or not job.started_at or not job.finished_at:
        return None
    if _api._app_db.get_repo(job.owner, job.repo, platform=job.platform) is None:
        return None
    try:
        store = IndexStore.open(job.owner, job.repo, platform=job.platform)
        try:
            events = {
                e.id
                for e in store.list_review_events_for_pr(job.pr_number)
                if job.started_at <= e.created_at <= job.finished_at
                and (not e.pr_url or e.pr_url == job.pr_url)
            }
            if not events:
                return None
            return [
                {
                    "id": c.id,
                    "path": c.path,
                    "line": c.line,
                    "severity": severity_name(c.severity),
                    "category": c.category,
                    "title": c.title,
                    "body": c.body,
                }
                for c in store.list_review_comments(job.pr_number)
                if c.review_id in events
            ]
        finally:
            store.close()
    except Exception:
        logger.warning("Could not read the findings of review job %s", job.id, exc_info=True)
        return None


def _get_job(job_id: int) -> ReviewJob:
    job = _api._app_db.get_review_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Review job not found")
    return job


@router.get("/api/review-jobs")
def list_review_jobs(
    state: str = "",
    repo: str = "",
    pr: int | None = Query(None, ge=0, le=_MAX_INT),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=_MAX_INT),
) -> dict[str, Any]:
    """Newest first; ``repo`` is "owner/repo"."""
    owner, _, name = repo.rpartition("/")
    jobs, total = _api._app_db.list_review_jobs(
        state=state, owner=owner, repo=name, pr_number=pr, limit=limit, offset=offset
    )
    return {"jobs": [asdict(job) for job in jobs], "total": total}


# Declared before the {job_id} route, which would otherwise claim the path.
@router.get("/api/review-jobs/summary")
def review_job_summary() -> dict[str, Any]:
    now = time.time()
    return {
        "windows": {name: _window(now - days * 86400) for name, days in _WINDOWS.items()},
        "active": sum(_api._app_db.list_review_jobs(state=s, limit=1)[1] for s in _ACTIVE),
    }


@router.get("/api/review-jobs/{job_id}")
def get_review_job(job_id: int = Path(ge=1, le=_MAX_INT)) -> dict[str, Any]:
    """The job, the findings of that run (null when unknown) and its stored report."""
    job = _get_job(job_id)
    report = _api._app_db.get_review_report(job_id)
    if report is not None:
        verdicts = _api._app_db.finding_verdicts()
        ledger = Ledger(_api._app_db, job.platform, job.owner, job.repo)
        for finding in report.get("findings", []):
            key = (job.platform, job.owner, job.repo, job.pr_number, finding["id"])
            finding.update(verdicts.get(key, {"verdict": None, "note": ""}))
            row = ledger.match(finding["path"], finding["title"], finding.get("existing_code", ""))
            row = row or ledger.get(finding["id"])
            finding["ledger_id"] = row["id"] if row else ""
            finding["state"] = row["state"] if row else ""
            if row and row["note"]:
                finding["note"] = row["note"]
    return {**asdict(job), "findings": _findings(job), "report": report}


@router.post("/api/review-jobs/{job_id}/retry")
def retry_review_job(request: Request, job_id: int = Path(ge=1, le=_MAX_INT)) -> ReviewJob:
    """Queue the job again; the server's resume loop picks it up."""
    _require_admin(request)
    job = _get_job(job_id)
    if job.state not in _RETRYABLE:
        raise HTTPException(status_code=409, detail=f"A {job.state} job cannot be retried")
    # A question has no stored text: running it again would start a full review.
    if job.kind not in _RETRYABLE_KINDS:
        raise HTTPException(status_code=409, detail="Ask the question again on the pull request")
    if job.kind in ("review", "review_rest") and not job.pr_url:
        raise HTTPException(status_code=409, detail="This job has no pull request to review")
    if not _api._app_db.requeue_review_job(job_id, job.state):
        raise HTTPException(status_code=409, detail="The job changed, reload and try again")
    return _get_job(job_id)
