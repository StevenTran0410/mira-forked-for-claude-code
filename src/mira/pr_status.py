"""Whether a pull request is reviewed and which findings are still open."""

from __future__ import annotations

import os
from typing import Any

from mira.ledger import OUTCOMES, Ledger

_REVIEWS = ("review", "review_rest")
_ACTIVE = ("queued", "running", "paused")
_DONE = ("completed", "incomplete")


def _jobs(db: Any, platform: str, owner: str, repo: str, number: int) -> list[Any]:
    """Review jobs of the pull request, newest first."""
    jobs, _ = db.list_review_jobs(owner=owner, repo=repo, pr_number=number, limit=1000)
    return [j for j in jobs if j.platform == platform and j.kind in _REVIEWS]


def state_of(
    db: Any, platform: str, owner: str, repo: str, number: int, sha: str = ""
) -> dict[str, Any]:
    jobs = _jobs(db, platform, owner, repo, number)
    # The poller stores "open <sha>" for every pull request it watches.
    polled = db.get_poll_state(f"{owner}/{repo}").get(f"pr:{number}", "").partition(" ")[2]
    head = sha or polled or next((j.head_sha for j in jobs if j.head_sha), "")
    done = [j for j in jobs if j.state in _DONE]
    reviewed = bool(head) and any(j.head_sha.startswith(head) for j in done if j.head_sha)
    newest = jobs[0] if jobs else None
    progress = db.get_pr_review_progress(owner, repo, number, platform=platform)
    missing = sorted(progress.skipped_paths) if progress else []

    ledger = Ledger(db, platform, owner, repo)
    ledger.settle()
    rows = ledger.open(pr=number)
    open_ = [f for f in rows if f["verification"] != "uncertain"]
    unproven = [f for f in rows if f["verification"] == "uncertain"]
    last_report = db.get_review_report(done[0].id) if done else None

    waiting = [j for j in jobs if j.state in _ACTIVE]
    if not jobs:
        why = "No review of this pull request is known here."
    elif waiting:
        why = f"A review is {waiting[0].state}. {waiting[0].reason}".strip()
    elif not reviewed:
        assert newest is not None
        why = f"This commit is not reviewed (last job: {newest.state}). {newest.reason}".strip()
    elif missing:
        why = f"{len(missing)} files were not reviewed."
    else:
        why = ""
    return {
        "repo": f"{owner}/{repo}",
        "pr": number,
        "head_sha": head,
        "fully_reviewed": not why,
        "not_reviewed_because": why,
        "files_not_reviewed": missing,
        "open_findings": open_,
        "unproven_findings": unproven,
        "outdated_statements": (last_report or {}).get("outdated_statements", []),
        "exit_code": 1 if open_ else 2 if why else 0,
    }


def describe(state: dict[str, Any]) -> str:
    lines = [f"{state['repo']}#{state['pr']} at {state['head_sha'][:12] or 'unknown commit'}"]
    lines.append(state["not_reviewed_because"] or "Fully reviewed.")
    lines += [f"  not reviewed: {path}" for path in state["files_not_reviewed"]]
    lines.append(f"{len(state['open_findings'])} open findings")
    for f in state["open_findings"]:
        lines += ["", f"[{f['id']}] {f['severity']} {f['path']}:{f['line']}  {f['title']}"]
        lines += [f"    {line}" for line in f["body"].splitlines()]
    if state["unproven_findings"]:
        lines += ["", "Could not be proven, look at them yourself:"]
        lines += [
            f"[{f['id']}] {f['path']}:{f['line']}  {f['title']}" for f in state["unproven_findings"]
        ]
    if state["outdated_statements"]:
        lines += ["", "The wiki no longer matches this change:"]
        lines += [f"- {s['page']}: {s['text']}" for s in state["outdated_statements"]]
    return "\n".join(lines)


def close(
    db: Any, platform: str, owner: str, repo: str, finding_id: str, outcome: str, note: str = ""
) -> bool:
    """Close a finding, whichever review or audit found it, or "reopen" it."""
    from mira.dashboard.db import redact

    ledger = Ledger(db, platform, owner, repo)
    row = ledger.get(finding_id)
    if row is None:
        return False
    note = redact(note.strip())
    verdict = None if outcome == "reopen" else OUTCOMES[outcome][1]
    resolution = outcome if verdict == "valid" else ""
    # The evaluation page counts verdicts per pull request.
    for number in row["prs"]:
        jobs = _jobs(db, platform, owner, repo, number)
        if jobs:
            db.set_finding_verdict(jobs[0], finding_id, verdict, note, resolution)
    if verdict is None:
        return ledger.judge(finding_id, None, note)
    return ledger.close(finding_id, outcome, note)


def request_review(db: Any, owner: str, repo: str, number: int) -> int | None:
    if db.get_repo(owner, repo, platform="github") is None:
        return None
    web = "https://github.com"
    if api := os.environ.get("MIRA_GITHUB_API_URL", ""):
        web = api.rstrip("/").removesuffix("/api/v3")
    job = db.create_review_job(
        platform="github",
        owner=owner,
        repo=repo,
        pr_number=number,
        pr_url=f"{web}/{owner}/{repo}/pull/{number}",
        kind="review",
        state="queued",
        explicit=1,
    )
    return job.id
