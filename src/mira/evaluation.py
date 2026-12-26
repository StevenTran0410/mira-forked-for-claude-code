"""What a review run leaves behind to be judged by a person, and the totals of those judgements."""

from __future__ import annotations

import hashlib
import statistics
from datetime import UTC, datetime
from typing import Any

from mira.models import ReviewComment, ReviewResult

VERDICTS = ("valid", "wrong", "trivial")
_REVIEWS = ("review", "review_rest")
_DONE = ("completed", "incomplete")


def finding_id(path: str, title: str, existing_code: str = "", *, by_title: bool = False) -> str:
    """Path and code, so it survives moved lines and another wording of the same defect.

    ``by_title`` separates a second defect on the same code, and one without any code.
    """
    code = " ".join(existing_code.split())
    key = "\0".join((path, title if by_title or not code else "", code))
    return hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:16]


def _finding(c: ReviewComment, verification: str, reason: str) -> dict[str, Any]:
    return {
        "id": finding_id(c.path, c.title, c.existing_code),
        "path": c.path,
        "line": c.line,
        "end_line": c.end_line,
        "severity": c.severity.name.lower(),
        "category": c.category,
        "title": c.title,
        "body": c.body,
        "existing_code": c.existing_code,
        "suggestion": c.suggestion or "",
        "confidence": c.confidence,
        "pass": c.source_pass,
        "verification": verification,
        "verification_reason": reason,
    }


def findings_of(result: ReviewResult) -> dict[str, Any]:
    """The findings of a run with their verification, and the files it did not cover."""
    checks = {
        (a["path"], a["line"], a["title"]): a for a in result.audit if a.get("stage") == "verify"
    }

    def entry(c: ReviewComment) -> dict[str, Any]:
        check = checks.get((c.path, c.line, c.title))
        if check is None:
            return _finding(c, "not_checked", "")
        return _finding(c, check["verdict"], check["reason"].partition(": ")[2])

    findings: list[dict[str, Any]] = []
    for c in [*result.comments, *result.unverified_findings]:
        found = entry(c)
        if any(f["id"] == found["id"] for f in findings):
            found["id"] = finding_id(c.path, c.title, c.existing_code, by_title=True)
        findings.append(found)

    return {
        # Uncertain ones would not be posted, but they are part of what the reviewer found.
        "findings": findings,
        "rejected": [
            {k: a[k] for k in ("path", "line", "title", "reason")}
            for a in checks.values()
            if a["verdict"] == "rejected"
        ],
        "too_small": [
            {k: a[k] for k in ("path", "line", "title", "reason")}
            for a in result.audit
            if a.get("stage") == "too_small"
        ],
        "tests_not_read": [
            path for a in result.audit if a.get("stage") == "tests_not_read" for path in a["paths"]
        ],
        "skipped_files": [
            {"path": path, "reason": result.skipped_reasons.get(path, "")}
            for path in sorted(result.skipped_paths)
        ],
        "failed_files": sorted(result.failed_paths),
        "drafted": result.drafted_count,
        "fixed": result.fixed_findings,
        "outdated_statements": result.outdated_statements,
    }


def _week(epoch: float) -> str:
    year, week, _ = datetime.fromtimestamp(epoch, UTC).isocalendar()
    return f"{year}-W{week:02d}"


def _totals(rows: list[tuple[Any, dict[str, Any] | None]], verdicts: dict) -> dict[str, Any]:
    durations: list[float] = []
    # One entry per finding of a pull request: a new push reports the same ones again.
    found: dict[tuple, str] = {}
    reviews = failures = tokens = 0
    for job, report in rows:
        tokens += job.input_tokens + job.output_tokens
        failures += job.state == "failed"
        if job.state in _DONE:
            reviews += 1
            if job.started_at and job.finished_at:
                durations.append(job.finished_at - job.started_at)
        pr = (job.platform, job.owner, job.repo, job.pr_number)
        for finding in (report or {}).get("findings", []):
            found[(*pr, finding["id"])] = verdicts.get((*pr, finding["id"]), {}).get("verdict", "")
    counts = {name: sum(v == name for v in found.values()) for name in VERDICTS}
    judged = sum(counts.values())
    return {
        "reviews": reviews,
        "failures": failures,
        "median_seconds": statistics.median(durations) if durations else None,
        "tokens": tokens,
        "findings": len(found),
        "judged": judged,
        **counts,
        "share_valid": counts["valid"] / judged if judged else None,
    }


def statistics_of(jobs: list[Any], reports: dict[int, dict], verdicts: dict) -> dict[str, Any]:
    """Totals overall, per week (UTC, newest first) and per repository."""
    rows = [(job, reports.get(job.id)) for job in jobs if job.kind in _REVIEWS]
    weeks: dict[str, list] = {}
    repos: dict[str, list] = {}
    for job, report in rows:
        weeks.setdefault(_week(job.created_at), []).append((job, report))
        repos.setdefault(f"{job.owner}/{job.repo}", []).append((job, report))
    return {
        "total": _totals(rows, verdicts),
        "weeks": [{"name": k, **_totals(weeks[k], verdicts)} for k in sorted(weeks, reverse=True)],
        "repos": [{"name": k, **_totals(repos[k], verdicts)} for k in sorted(repos)],
    }
