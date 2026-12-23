"""Dashboard evaluation routes: verdicts on findings, totals and another reviewer's comments."""

from __future__ import annotations

import inspect
import logging
from typing import Any, Literal

from fastapi import HTTPException, Path, Request
from pydantic import BaseModel, Field

from mira.claude_code.settings import load_settings
from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.dashboard.db import redact
from mira.evaluation import statistics_of
from mira.platforms import review_jobs

logger = logging.getLogger(__name__)

_MAX_INT = 2**31 - 1


class Verdict(BaseModel):
    # None takes the verdict back.
    verdict: Literal["valid", "wrong", "trivial"] | None
    note: str = Field(default="", max_length=2000)


def _job(job_id: int) -> Any:
    job = _api._app_db.get_review_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Review job not found")
    return job


@router.put("/api/review-jobs/{job_id}/findings/{finding}/verdict")
def set_verdict(
    body: Verdict,
    request: Request,
    job_id: int = Path(ge=1, le=_MAX_INT),
    finding: str = Path(pattern=r"^[0-9a-f]{16}$"),
) -> dict[str, Any]:
    _require_admin(request)
    job = _job(job_id)
    report = _api._app_db.get_review_report(job_id) or {}
    if not any(f["id"] == finding for f in report.get("findings", [])):
        raise HTTPException(status_code=404, detail="Finding not found")
    _api._app_db.set_finding_verdict(job, finding, body.verdict, redact(body.note.strip()))
    return {"verdict": body.verdict, "note": body.note.strip()}


@router.get("/api/evaluation")
def evaluation() -> dict[str, Any]:
    db = _api._app_db
    jobs = db.all_review_jobs()
    return statistics_of(jobs, db.review_reports(), db.finding_verdicts())


@router.get("/api/review-jobs/{job_id}/comparison")
async def comparison(job_id: int = Path(ge=1, le=_MAX_INT)) -> dict[str, Any]:
    """What the other bot wrote on this pull request, read from GitHub each time."""
    job = _job(job_id)
    bot = load_settings().compare_bot or ""
    answer: dict[str, Any] = {"bot": bot, "inline": [], "general": [], "error": ""}
    if not bot or not job.pr_number:
        return answer
    factory = review_jobs._provider_factories.get(job.platform)
    if factory is None or job.platform != "github":
        answer["error"] = "GitHub is not connected, so the comments cannot be read."
        return answer
    try:
        provider = factory(job.owner, job.repo)
        if inspect.isawaitable(provider):
            provider = await provider
        answer.update(await provider.get_comments_by(job.owner, job.repo, job.pr_number, bot))
    except Exception as exc:  # noqa: BLE001 - a read-only extra must not break the page
        logger.warning("Could not read the comments of %s: %s", bot, redact(str(exc)))
        answer["error"] = f"The comments could not be read ({type(exc).__name__})."
    return answer
