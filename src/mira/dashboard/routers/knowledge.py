"""Dashboard routes for generated documentation (books) and repository audits."""

from __future__ import annotations

import io
import logging
import re
import zipfile
from collections import Counter
from collections.abc import Awaitable
from typing import Annotated, Any, Literal

from fastapi import HTTPException, Path, Query, Request, Response
from pydantic import AfterValidator, BaseModel, Field, field_validator

from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.index.setup import RepoSetup
from mira.kb.types import AuditReport, Book
from mira.ledger import Ledger

logger = logging.getLogger(__name__)

# Annotated: a shared Path() default would keep the first route's parameter name.
_Id = Annotated[int, Path(ge=1, le=2**31 - 1)]
_SEGMENT = re.compile(r"[A-Za-z0-9_~.-]+")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+-]*")


class RepoRequest(BaseModel):
    platform: Literal["github", "gitlab", "forgejo", "bitbucket"] = "github"
    # A GitLab owner can be a nested group.
    owner: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=1, max_length=100)

    @field_validator("owner", "repo")
    @classmethod
    def _names(cls, value: str) -> str:
        for part in value.split("/"):
            if part in (".", "..") or not _SEGMENT.fullmatch(part):
                raise ValueError("not a repository name")
        return value

    @field_validator("repo")
    @classmethod
    def _one_segment(cls, value: str) -> str:
        if "/" in value:
            raise ValueError("not a repository name")
        return value


def _git_ref(value: str) -> str:
    # A leading "-" would reach git as an option.
    if value and (".." in value or not _REF.fullmatch(value)):
        raise ValueError("not a branch, tag or commit")
    return value


class SetupRequest(RepoRequest):
    setup: RepoSetup

    @field_validator("setup")
    @classmethod
    def _refs(cls, value: RepoSetup) -> RepoSetup:
        _git_ref(value.branch)
        _git_ref(value.pinned)
        return value


class StartRequest(RepoRequest):
    ref: Annotated[str, AfterValidator(_git_ref)] = Field(default="", max_length=200)
    budget_usd: float = Field(gt=0, le=500, allow_inf_nan=False)


def _store() -> Any:
    from mira.kb.store import KnowledgeStore

    return KnowledgeStore()


def _row(kind: str, knowledge_id: int) -> dict[str, Any]:
    row = _store().get(knowledge_id)
    if row is None or row["kind"] != kind:
        raise HTTPException(status_code=404, detail=f"{kind.capitalize()} not found")
    return row


def _latest(kind: str) -> list[dict[str, Any]]:
    """The newest row of each repository, with its body."""
    store = _store()
    newest: dict[tuple[str, str, str], int] = {}
    # list() is newest first.
    for row in store.list(kind):
        newest.setdefault((row["platform"], row["owner"], row["repo"]), row["id"])
    return [row for i in newest.values() if (row := store.get(i))]


def _current(row: dict[str, Any]) -> tuple[Book, str]:
    from mira.kb.dossier import current

    return current(row["id"], Book.model_validate(row["body"]))


def _head(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("id", "platform", "owner", "repo", "commit", "created_at")}


def _book_summary(book: Book) -> dict[str, Any]:
    counts = Counter(s.status for p in book.pages for x in p.sections for s in x.statements)
    return {
        "origin": book.origin,
        "pages": len(book.pages),
        "stale_pages": sum(p.state == "stale" for p in book.pages),
        "statements": sum(counts.values()) - counts["rejected"],
        "checked": counts["proven"] + counts["supported"],
        "quoted": counts["quoted"],
        "rejected": counts["rejected"],
    }


def _coverage(report: AuditReport) -> dict[str, Any]:
    units = dict.fromkeys(("covered", "pending", "failed"), 0)
    lines = dict(units)
    for unit in report.units:
        if unit.state != "skipped":
            units[unit.state] += 1
            lines[unit.state] += unit.lines
    skipped = sum(len(u.paths) for u in report.units if u.state == "skipped")
    return {"units": units, "lines": lines, "skipped_files": skipped}


@router.get("/api/knowledge/books")
def list_books() -> list[dict[str, Any]]:
    return [
        {**_head(row), **_book_summary(_current(row)[0]), "head": _current(row)[1]}
        for row in _latest("book")
    ]


@router.get("/api/knowledge/books/{book_id}")
def get_book(book_id: _Id) -> dict[str, Any]:
    """The book without rejected statements and arrows, each diagram with its Mermaid text."""
    from mira.kb import render

    row = _row("book", book_id)
    book, head = _current(row)
    summary = _book_summary(book)
    ledger = Ledger(_api._app_db, row["platform"], row["owner"], row["repo"])
    open_findings = ledger.open()
    removed = {
        p.slug: sum(s.status == "rejected" for x in p.sections for s in x.statements)
        for p in book.pages
    }
    for page in book.pages:
        for section in page.sections:
            section.statements = [s for s in section.statements if s.status != "rejected"]
        for diagram in page.diagrams:
            diagram.edges = [e for e in diagram.edges if e.status != "rejected"]
    body = book.model_dump()
    for page, dumped in zip(book.pages, body["pages"], strict=True):
        for diagram, out in zip(page.diagrams, dumped["diagrams"], strict=True):
            out["mermaid"] = render.mermaid(diagram) if diagram.edges else ""
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "summary": summary,
        "removed": removed,
        # The commit the pages were compared with; the text was written at book.commit.
        "head": head,
        "findings": {
            p.slug: [f for f in open_findings if f["path"] in {*p.covers, *p.files_read}]
            for p in book.pages
        },
        "book": body,
    }


@router.get("/api/knowledge/books/{book_id}/export")
def export_book(book_id: _Id) -> Response:
    from mira.kb import render

    book, _ = _current(_row("book", book_id))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in render.markdown(book).items():
            archive.writestr(name, content)
    # The repository name comes from stored data and ends up in a header.
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", book.repo) or "book"
    return Response(
        buffer.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{stem}-wiki.zip"'},
    )


@router.get("/api/knowledge/audits")
def list_audits() -> list[dict[str, Any]]:
    result = []
    for row in _latest("audit"):
        report = AuditReport.model_validate(row["body"])
        severities = Counter(f.severity for f in report.findings if f.verdict != "rejected")
        result.append({**_head(row), "coverage": _coverage(report), "findings": severities})
    return result


@router.get("/api/knowledge/audits/{audit_id}")
def get_audit(audit_id: _Id) -> dict[str, Any]:
    row = _row("audit", audit_id)
    report = AuditReport.model_validate(row["body"])
    ledger = Ledger(_api._app_db, row["platform"], row["owner"], row["repo"])
    states = {}
    for f in report.findings:
        known = ledger.match(f.path, f.title, f.quote) or ledger.get(f.fingerprint)
        if known:
            states[f.fingerprint] = {k: known[k] for k in ("id", "state", "verdict", "note")}
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "coverage": _coverage(report),
        "report": report.model_dump(),
        # What became of each finding since, by fingerprint.
        "states": states,
    }


@router.get("/api/knowledge/code")
def get_code_map(where: Annotated[RepoRequest, Query()]) -> dict[str, Any] | None:
    """The static index of a repository; null when it was never built."""
    from mira.kb import jobs

    return jobs.code_map(where.platform, where.owner, where.repo)


@router.post("/api/knowledge/code")
async def index_code(body: RepoRequest, request: Request) -> dict[str, bool]:
    """Read the newest commit into the static index. No model is involved."""
    _require_admin(request)
    from mira.kb import jobs

    try:
        return {"changed": await jobs.index_code(body.platform, body.owner, body.repo)}
    except jobs.StartRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Indexing %s/%s failed: %s", body.owner, body.repo, type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="The repository could not be downloaded or read."
        ) from exc


async def _from_host(work: Awaitable[Any], refusal: str) -> Any:
    from mira.kb import jobs

    try:
        return await work
    except jobs.StartRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("%s %s", refusal, type(exc).__name__)
        raise HTTPException(status_code=502, detail=refusal) from exc


@router.get("/api/knowledge/branches")
async def list_branches(where: Annotated[RepoRequest, Query()]) -> list[str]:
    """The default branch first."""
    from mira.kb import jobs

    work = jobs.branches(where.platform, where.owner, where.repo)
    return await _from_host(work, "Could not list the branches.")


@router.get("/api/knowledge/setup")
def get_setup(where: Annotated[RepoRequest, Query()]) -> RepoSetup:
    from mira.kb import jobs

    return jobs.repo_setup(where.platform, where.owner, where.repo)


@router.put("/api/knowledge/setup")
def set_setup(body: SetupRequest, request: Request) -> RepoSetup:
    """Choose what the index, new wikis and audits read. Takes effect with the next index."""
    _require_admin(request)
    from mira.kb import jobs

    try:
        jobs.change_setup(body.platform, body.owner, body.repo, body.setup)
    except jobs.StartRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return body.setup


@router.post("/api/knowledge/setup/estimate")
async def estimate(body: SetupRequest, request: Request) -> dict[str, Any]:
    """Count what a setup would read, without saving it."""
    _require_admin(request)
    from mira.kb import jobs

    work = jobs.estimate(body.platform, body.owner, body.repo, body.setup)
    return await _from_host(work, "Could not read the file list. Does the branch or commit exist?")


def _start(kind: Literal["book", "audit"], body: StartRequest) -> dict[str, int]:
    from mira.kb import jobs

    try:
        job_id = jobs.start(
            kind,
            platform=body.platform,
            owner=body.owner,
            repo=body.repo,
            ref=body.ref,
            budget_usd=body.budget_usd,
        )
    except jobs.StartRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job_id": job_id}


@router.post("/api/knowledge/books")
def start_book(body: StartRequest, request: Request) -> dict[str, int]:
    _require_admin(request)
    return _start("book", body)


@router.post("/api/knowledge/audits")
def start_audit(body: StartRequest, request: Request) -> dict[str, int]:
    _require_admin(request)
    return _start("audit", body)
