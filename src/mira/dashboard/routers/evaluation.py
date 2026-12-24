"""Dashboard evaluation routes: verdicts on findings and their totals."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import HTTPException, Path, Request
from pydantic import BaseModel, Field

from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.dashboard.db import redact
from mira.evaluation import statistics_of
from mira.ledger import Ledger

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
    note = redact(body.note.strip())
    _api._app_db.set_finding_verdict(job, finding, body.verdict, note)
    ledger = Ledger(_api._app_db, job.platform, job.owner, job.repo)
    known = next(f for f in report["findings"] if f["id"] == finding)
    row = ledger.match(known["path"], known["title"], known.get("existing_code", ""))
    ledger.judge(row["id"] if row else finding, body.verdict, note)
    return {"verdict": body.verdict, "note": body.note.strip()}


@router.get("/api/evaluation")
def evaluation() -> dict[str, Any]:
    db = _api._app_db
    jobs = db.all_review_jobs()
    return statistics_of(jobs, db.review_reports(), db.finding_verdicts())
