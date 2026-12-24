"""Book and audit jobs: fetch one commit, index it, run the pipeline, store the result."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

from mira.claude_code.checkout import checkout, default_checkout_dir
from mira.claude_code.settings import claude_config
from mira.config import load_config
from mira.dashboard.db import ReviewJob
from mira.deployment import repo_allowed
from mira.exceptions import ProviderError, UsageLimitError
from mira.index import setup as setups
from mira.index.hybrid import purposes
from mira.index.setup import RepoSetup
from mira.kb.dossier import collect, team_rules
from mira.kb.store import Kind, KnowledgeStore
from mira.kb.types import AuditReport, Book, Snapshot
from mira.ledger import Ledger
from mira.platforms import review_jobs

logger = logging.getLogger(__name__)

INTERVAL = 15.0
SYNC_INTERVAL = 600.0


class StartRefused(Exception):
    """Why a book or audit may not start here."""


def facts_path(platform: str, owner: str, repo: str) -> Path:
    """One deletable cache file per repository."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{platform}__{owner}__{repo}")
    return Path(os.environ.get("MIRA_INDEX_DIR", "/data/indexes")) / "facts" / f"{name}.db"


def _check_served(platform: str, owner: str, repo: str) -> None:
    if platform != "github":
        raise StartRefused("Only GitHub repositories can be read by Claude Code.")
    known = review_jobs._db().get_repo(owner, repo, platform=platform)
    if known is None or not repo_allowed(f"{owner}/{repo}"):
        raise StartRefused(f"{owner}/{repo} is not served by this installation.")


def start(
    kind: Kind, *, platform: str, owner: str, repo: str, ref: str = "", budget_usd: float
) -> int:
    db = review_jobs._db()
    _check_served(platform, owner, repo)
    claude = claude_config(load_config())
    # A subscription serves its owner's own work only, so somebody must have said whose it is.
    if claude.auth_mode == "subscription" and not claude.account.strip():
        raise StartRefused("Set the Claude account first, or use API key mode.")
    waiting, _ = db.list_review_jobs(owner=owner, repo=repo, pr_number=0, limit=1000)
    if any(j.kind == kind and j.state in ("queued", "running", "paused") for j in waiting):
        raise StartRefused(f"This repository already has an unfinished {kind} job.")
    job = db.create_review_job(
        platform=platform,
        owner=owner,
        repo=repo,
        kind=kind,
        engine="claude_code",
        pr_title=f"{'Wiki' if kind == 'book' else 'Audit'} of {owner}/{repo} {ref}".strip(),
        explicit=1,
        state="paused",  # not claimable before its parameters are stored
        resume_at=time.time() + 60,
    )
    db.set_review_report(job.id, {"ref": ref, "budget_usd": budget_usd})
    db.update_review_job(job.id, state="queued", resume_at=0.0)
    return job.id


def repo_setup(platform: str, owner: str, repo: str) -> RepoSetup:
    return setups.load(review_jobs._db(), platform, owner, repo)


def change_setup(platform: str, owner: str, repo: str, setup: RepoSetup) -> None:
    from mira.kb.facts import FactStore

    _check_served(platform, owner, repo)
    before = repo_setup(platform, owner, repo)
    setups.save(review_jobs._db(), platform, owner, repo, setup)
    path = facts_path(platform, owner, repo)
    if before.ignore != setup.ignore and path.is_file():
        # The same commit has to be read again; parsed files stay cached.
        facts = FactStore(path)
        try:
            facts.forget_branches()
        finally:
            facts.close()


async def _fetcher(provider: Any) -> Any:
    from mira.platforms.fetch import GitHubRepoFetcher
    from mira.providers import github

    return GitHubRepoFetcher(await provider._resolve_token(), github._GITHUB_API_URL)


async def branches(platform: str, owner: str, repo: str) -> list[str]:
    """The branches to choose from, the default one first."""
    _check_served(platform, owner, repo)
    provider = await _provider(ReviewJob(id=0, platform=platform, owner=owner, repo=repo))
    fetcher = await _fetcher(provider)
    default, names = await asyncio.gather(
        fetcher.default_branch(owner, repo), fetcher.branch_names(owner, repo)
    )
    return [default, *(n for n in names if n != default)]


async def estimate(platform: str, owner: str, repo: str, setup: RepoSetup) -> dict[str, Any]:
    """What an index of this setup would read, from the file list alone."""
    from mira.index.indexer import _should_index
    from mira.kb.facts import is_test_path

    _check_served(platform, owner, repo)
    provider = await _provider(ReviewJob(id=0, platform=platform, owner=owner, repo=repo))
    fetcher = await _fetcher(provider)
    ref = setup.ref or await fetcher.default_branch(owner, repo)
    commit = await fetcher.commit_of(owner, repo, ref)
    patterns = load_config().filter.exclude_patterns
    paths = [p for p in await fetcher.repo_tree(owner, repo, commit) if _should_index(p, patterns)]
    by_pattern = Counter(found for p in paths if (found := setup.ignored_by(p)))
    kept = [p for p in paths if not setup.ignores(p)]
    tests = sum(is_test_path(p) for p in kept)
    folders = Counter("/".join(p.split("/")[:-1][:2]) for p in kept)
    described = len(kept) - (0 if setup.include_tests else tests)
    return {
        "ref": ref,
        "commit": commit,
        "files": len(kept),
        "ignored": len(paths) - len(kept),
        "tests": tests,
        "described": described,
        # Measured: about seven digests fit into one call.
        "calls": -(-described // 7),
        "patterns": [{"pattern": p, "files": by_pattern[p]} for p in setup.ignore],
        "folders": [{"path": p, "files": n} for p, n in folders.most_common(15) if p],
    }


async def _provider(job: ReviewJob) -> Any:
    factory = review_jobs._provider_factories.get(job.platform)
    if factory is None:
        raise ProviderError(f"{job.platform} is not configured")
    provider = factory(job.owner, job.repo)
    return await provider if inspect.isawaitable(provider) else provider


async def _commit(job: ReviewJob, provider: Any, ref: str) -> tuple[str, str]:
    fetcher = await _fetcher(provider)
    ref = ref or repo_setup(job.platform, job.owner, job.repo).ref
    branch = ref or await fetcher.default_branch(job.owner, job.repo)
    return branch, await fetcher.commit_of(job.owner, job.repo, branch)


async def _run(job: ReviewJob, params: dict[str, Any]) -> tuple[int, Any]:
    from mira.kb.audit import Known, run_audit
    from mira.kb.build import build_book
    from mira.kb.facts import FactStore

    provider = await _provider(job)
    # A resumed job stays on its commit, or every finished step would be paid again.
    branch, commit = params.get("branch", ""), job.head_sha
    if not commit:
        branch, commit = await _commit(job, provider, params.get("ref", ""))
        review_jobs._save(job.id, head_sha=commit)
        params["branch"] = branch
        review_jobs._db().set_review_report(job.id, params)

    def progress(done: int, total: int, *_: Any) -> None:
        params["progress"] = {"done": done, "total": total}
        review_jobs._db().set_review_report(job.id, params)

    progress(0, 0)
    claude = claude_config(load_config())
    if not claude.checkout_dir:
        claude = claude.model_copy(update={"checkout_dir": default_checkout_dir()})
    store = KnowledgeStore(review_jobs._db())
    path = facts_path(job.platform, job.owner, job.repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    async with checkout(provider, job.owner, job.repo, commit, claude.checkout_dir) as tree:
        facts = FactStore(path)
        try:
            ignores = repo_setup(job.platform, job.owner, job.repo).ignores
            await asyncio.to_thread(facts.index_tree, tree.path, commit, branch, ignores)
            snapshot = facts.snapshot(commit)
            result: Any
            if job.kind == "book":
                before = store.latest("book", job.platform, job.owner, job.repo)
                previous = Book.model_validate(before["body"]) if before else None
                result = await build_book(
                    snapshot,
                    tree,
                    claude,
                    store,
                    owner=job.owner,
                    repo=job.repo,
                    platform=job.platform,
                    ref=branch,
                    budget_usd=params["budget_usd"],
                    previous=previous if previous and previous.origin == "generated" else None,
                    on_progress=progress,
                    purposes=purposes(job.platform, job.owner, job.repo, snapshot),
                )
            else:
                ledger = Ledger(review_jobs._db(), job.platform, job.owner, job.repo)
                where = (review_jobs._db(), job.platform, job.owner, job.repo)
                known = Known(
                    rules=team_rules(*where),
                    history=ledger.history(),
                    about=lambda paths: collect(*where, snapshot, paths).text(),
                    turned_down=ledger.turned_down,
                )
                result = await run_audit(
                    snapshot,
                    tree,
                    claude,
                    store,
                    owner=job.owner,
                    repo=job.repo,
                    platform=job.platform,
                    budget_usd=params["budget_usd"],
                    known=known,
                    on_progress=progress,
                )
                await _settle(ledger, result, snapshot, tree, claude)
        finally:
            facts.close()
    kind: Kind = "book" if job.kind == "book" else "audit"
    return store.save(kind, job.platform, job.owner, job.repo, commit, result), result


async def _settle(
    ledger: Ledger, report: AuditReport, snapshot: Snapshot, tree: Any, claude: Any
) -> None:
    """Put the audit's findings into the ledger and close earlier ones that are gone."""
    from mira.config import MiraConfig
    from mira.core.claude_reviewer import ClaudeReviewer
    from mira.kb.check import Checker

    before = ledger.landed()
    ledger.record(
        [
            {
                **f.model_dump(include={"path", "line", "symbol", "severity", "title", "body"}),
                "id": f.fingerprint,
                "existing_code": f.quote,
                "verification": f.verdict,
            }
            for f in report.findings
            if f.verdict != "rejected"
        ],
        source="audit",
        sha=report.commit,
    )
    checker = Checker(snapshot)
    # Changed code is not a proven fix, so somebody has to look.
    changed = [f for f in before if f["quote"] and not checker.find(f["path"], f["quote"])]
    if not changed:
        return
    reviewer = ClaudeReviewer(claude, MiraConfig())
    try:
        fixed = await reviewer.recheck(changed[:20], tree)
    except UsageLimitError:
        raise
    except Exception as exc:
        logger.warning("Earlier findings were not rechecked: %s", exc)
        return
    for f in fixed:
        ledger.mark_fixed(f["id"], report.commit, f["reason"])


async def sync(platform: str, owner: str, repo: str, ref: str) -> bool:
    """Index the newest commit of a branch. No model is involved."""
    from mira.kb.facts import FactStore

    job = ReviewJob(id=0, platform=platform, owner=owner, repo=repo)
    provider = await _provider(job)
    branch, commit = await _commit(job, provider, ref)
    path = facts_path(platform, owner, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    facts = FactStore(path)
    try:
        newest = facts.latest(branch)
        if newest and newest.commit == commit and facts.ref_of(commit) == branch:
            return False
        folder = claude_config(load_config()).checkout_dir or default_checkout_dir()
        async with checkout(provider, owner, repo, commit, folder) as tree:
            ignores = repo_setup(platform, owner, repo).ignores
            await asyncio.to_thread(facts.index_tree, tree.path, commit, branch, ignores)
        return True
    finally:
        facts.close()


async def index_code(platform: str, owner: str, repo: str) -> bool:
    """Bring the code map of the chosen branch or commit up to date; False when it already was."""
    _check_served(platform, owner, repo)
    return await sync(platform, owner, repo, "")


def code_map(platform: str, owner: str, repo: str) -> dict[str, Any] | None:
    """What the static index knows about a repository, or None before its first run."""
    from mira.kb import render
    from mira.kb.diagrams import module_map
    from mira.kb.facts import FactStore

    path = facts_path(platform, owner, repo)
    if not path.is_file():
        return None
    facts = FactStore(path)
    try:
        snapshot = facts.latest(repo_setup(platform, owner, repo).ref)
        if snapshot is None:
            return None
        files, symbols = snapshot.files(), snapshot.symbols()
        languages: dict[str, list[int]] = {}
        for f in files:
            if f.language:
                languages.setdefault(f.language, []).append(f.lines)
        uses: dict[str, list[str]] = {}
        for edge in snapshot.module_edges():
            uses.setdefault(edge.source, []).append(edge.target)
        diagram = module_map(snapshot)
        return {
            "commit": snapshot.commit,
            "ref": facts.ref_of(snapshot.commit),
            "files": len(files),
            "lines": sum(f.lines for f in files),
            "tests": sum(f.is_test for f in files),
            "functions": sum(s.kind in ("function", "method") for s in symbols),
            "classes": sum(s.kind == "class" for s in symbols),
            "imports": sum(bool(i.target) for i in snapshot.imports()),
            "languages": [
                {"name": name, "files": len(lines), "lines": sum(lines)}
                for name, lines in sorted(languages.items(), key=lambda x: -sum(x[1]))
            ],
            "unread": [f.path for f in files if f.language and not f.parsed],
            "modules": [
                {
                    "name": m.name,
                    "files": len(m.paths),
                    "lines": m.lines,
                    "uses": uses.get(m.name, []),
                }
                for m in snapshot.modules()
            ],
            "entry_points": [
                {"path": s.path, "line": s.start, "name": s.qualname}
                for s in snapshot.entry_points()
            ],
            "diagram": {
                **diagram.model_dump(),
                "mermaid": render.mermaid(diagram) if diagram.edges else "",
            },
        }
    finally:
        facts.close()


def indexed(platform: str, owner: str, repo: str) -> tuple[str, str]:
    """Branch and commit of the present code map, or empty strings."""
    from mira.kb.facts import FactStore

    path = facts_path(platform, owner, repo)
    if not path.is_file():
        return "", ""
    facts = FactStore(path)
    try:
        snapshot = facts.latest(repo_setup(platform, owner, repo).ref)
        return (facts.ref_of(snapshot.commit), snapshot.commit) if snapshot else ("", "")
    finally:
        facts.close()


async def sync_all() -> None:
    """Follow pull requests in the ledger, the branch of every wiki and every code map."""
    db = review_jobs._db()
    for key in db._job_rows("SELECT DISTINCT platform, owner, repo FROM findings", ()):
        Ledger(db, *key).settle()
    seen = set()
    for row in KnowledgeStore(review_jobs._db()).list("book"):
        key = (row["platform"], row["owner"], row["repo"])
        if key in seen or key[0] != "github" or not repo_allowed(f"{key[1]}/{key[2]}"):
            continue
        seen.add(key)
        book = KnowledgeStore(review_jobs._db()).get(row["id"])
        if book is None or book["body"]["origin"] != "generated":
            continue
        try:
            await sync(*key, book["body"]["ref"])
        except Exception as exc:
            logger.warning("Could not follow %s/%s: %s", key[1], key[2], type(exc).__name__)
    for record in db.list_repos():
        key = (record.platform, record.owner, record.repo)
        # Only a map somebody asked for is kept up to date.
        if key[0] != "github" or not facts_path(*key).is_file():
            continue
        try:
            await index_code(*key)
        except Exception as exc:
            logger.warning("Could not follow %s/%s: %s", key[1], key[2], type(exc).__name__)


def _unfinished(kind: str, result: Any) -> str:
    if kind == "book":
        failed = sum(page.state == "failed" for page in result.pages)
        return f"{failed} of {len(result.pages)} pages could not be written." if failed else ""
    left = sum(unit.state in ("pending", "failed") for unit in result.units)
    return f"{left} of {len(result.units)} units were not covered." if left else ""


async def run_job(job: ReviewJob) -> None:
    db = review_jobs._db()
    params = db.get_review_report(job.id) or {}
    try:
        if "budget_usd" not in params:
            raise ValueError("the job has no parameters")
        knowledge_id, result = await _run(job, params)
    except UsageLimitError as exc:
        review_jobs._finish(
            job.id,
            "paused",
            "usage_limit",
            "Usage limit reached. Finished parts are kept.",
            resume_at=review_jobs._resume_time(exc),
            attempts=0,
        )
        return
    except Exception as exc:
        logger.error("%s job %s failed", job.kind, job.id, exc_info=exc)
        review_jobs._finish(
            job.id, "failed", review_jobs._reason_code(exc), f"{type(exc).__name__}: {exc}"
        )
        return
    db.set_review_report(job.id, {**params, "knowledge_id": knowledge_id})
    left = _unfinished(job.kind, result)
    review_jobs._finish(
        job.id,
        "incomplete" if left else "completed",
        "budget_or_failures" if left else "",
        left,
        cost_usd=result.cost_usd,
    )


async def run_due() -> bool:
    jobs = review_jobs._db().claim_due_paused(time.time(), knowledge=True)
    if jobs:
        await run_job(jobs[0])
    return bool(jobs)


async def loop(interval: float = INTERVAL) -> None:
    """One long job at a time, beside the review queue."""
    synced = 0.0
    while True:
        try:
            if await run_due():
                continue
            if time.monotonic() - synced > SYNC_INTERVAL:
                synced = time.monotonic()
                await sync_all()
        except Exception:
            logger.warning("Knowledge jobs failed", exc_info=True)
        await asyncio.sleep(interval)
