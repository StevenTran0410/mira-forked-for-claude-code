"""Dashboard review job routes"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import HTTPException, Query, Request

from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.dashboard.db import ReviewJob

_RETRYABLE = ("paused", "incomplete", "failed", "skipped")


def _get_job(job_id: int) -> ReviewJob:
    job = _api._app_db.get_review_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Review job not found")
    return job


@router.get("/api/review-jobs")
def list_review_jobs(
    state: str = "",
    repo: str = "",
    pr: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Newest first; ``repo`` is "owner/repo"."""
    owner, _, name = repo.rpartition("/")
    jobs, total = _api._app_db.list_review_jobs(
        state=state, owner=owner, repo=name, pr_number=pr, limit=limit, offset=offset
    )
    return {"jobs": [asdict(job) for job in jobs], "total": total}


@router.get("/api/review-jobs/{job_id}")
def get_review_job(job_id: int) -> ReviewJob:
    return _get_job(job_id)


@router.post("/api/review-jobs/{job_id}/retry")
def retry_review_job(job_id: int, request: Request) -> ReviewJob:
    """Queue the job again; the server's resume loop picks it up."""
    _require_admin(request)
    job = _get_job(job_id)
    if job.state not in _RETRYABLE:
        raise HTTPException(status_code=409, detail=f"A {job.state} job cannot be retried")
    if job.kind != "index" and not job.pr_url:
        raise HTTPException(status_code=409, detail="This job has no pull request to review")
    _api._app_db.update_review_job(
        job_id,
        state="queued",
        reason_code="",
        reason="",
        attempts=0,
        resume_at=0,
        finished_at=0,
    )
    return _get_job(job_id)
