"""Dashboard routes of the findings ledger: one list per repository, whatever found them."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, Field

from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.ledger import Ledger
from mira.pr_status import close

State = Literal["open", "fixed", "accepted", "dismissed", "withdrawn"]


class Close(BaseModel):
    platform: str = Field(default="github", max_length=20)
    owner: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=1, max_length=100)
    id: str = Field(pattern=r"^[0-9a-f]{16}$")
    outcome: Literal["fixed", "accepted", "wrong", "trivial", "reopen"]
    note: str = Field(default="", max_length=2000)


@router.get("/api/findings")
def list_findings(state: State | None = None, repo: str = Query("", max_length=300)) -> Any:
    """Newest first with their repository; ``repo`` is "owner/name"."""
    db = _api._app_db
    found: list[dict[str, Any]] = []
    for platform, owner, name in db._job_rows(
        "SELECT DISTINCT platform, owner, repo FROM findings", ()
    ):
        if repo and repo != f"{owner}/{name}":
            continue
        where = {"platform": platform, "owner": owner, "repo": name}
        ledger = Ledger(db, platform, owner, name)
        ledger.settle()
        found += [
            {**where, **row} for row in ledger.all() if state is None or row["state"] == state
        ]
    return sorted(found, key=lambda f: -f["created_at"])


@router.post("/api/findings/close")
def close_finding(body: Close, request: Request) -> dict[str, str]:
    _require_admin(request)
    where = (_api._app_db, body.platform, body.owner, body.repo)
    if not close(*where, body.id, body.outcome, body.note):
        raise HTTPException(status_code=404, detail="Finding not found")
    return {"id": body.id, "outcome": body.outcome}
