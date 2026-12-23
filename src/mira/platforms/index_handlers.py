# Modified by the Mira forked for Claude Code project; see NOTICE.
"""Platform-neutral indexing handlers (incremental push indexing)."""

from __future__ import annotations

import logging
import os
import time
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from mira.claude_code.pause import raise_if_paused
from mira.config import load_config
from mira.deployment import auto_index
from mira.exceptions import ProviderError, UsageLimitError
from mira.index.indexer import IndexingRecoveryPending, index_diff, index_repo
from mira.index.store import IndexingSuperseded, IndexStore
from mira.llm import create_llm
from mira.platforms.fetch import EmptyRepoError, IncompleteTreeError, RepoFetcher
from mira.platforms.review_jobs import enqueue_index_retry

if TYPE_CHECKING:
    from mira.dashboard.db import AppDatabase, ReviewJob

logger = logging.getLogger(__name__)

_INCREMENTAL_FILE_CAP = 50  # Above this, queue a full re-index instead


def _get_app_db():
    """Get the app database instance. Lazy import to avoid circular deps."""
    from mira.dashboard.api import _app_db

    return _app_db


def reconcile_repo_index_statuses() -> None:
    """Recover stalled publication using the store's durable run marker."""
    app_db = _get_app_db()
    for repo in app_db.list_repos():
        # "ready" too: an interrupted push index never leaves that status.
        if repo.status not in ("indexing", "ready"):
            continue
        try:
            with (
                closing(
                    IndexStore.open(
                        repo.owner, repo.repo, platform=repo.platform, allow_fallback=False
                    )
                ) as store,
                store.index_restart_status(assume_pending=repo.status == "indexing") as pending,
            ):
                current = app_db.get_repo(repo.owner, repo.repo, platform=repo.platform)
                if current is None or current.status != repo.status:
                    continue
                if repo.status == "ready" and not pending:
                    continue
                status = "incomplete" if pending else "ready"
                error = "Indexing was interrupted. Update the index to resume." if pending else ""
                app_db.set_repo_status(
                    repo.owner,
                    repo.repo,
                    status,
                    files_indexed=len(store.all_paths()),
                    error=error,
                    platform=repo.platform,
                )
        except Exception:
            logger.exception("Failed to reconcile index status for %s/%s", repo.owner, repo.repo)


def publish_incomplete_index(
    app_db: AppDatabase, store: IndexStore, owner: str, repo: str, platform: str, reason: str
) -> None:
    """Publish the retained count without advancing the last completed index time."""
    app_db.set_repo_status(
        owner,
        repo,
        "incomplete",
        files_indexed=len(store.all_paths()),
        error=reason,
        platform=platform,
    )


def incomplete_reason(exc: Exception) -> str:
    """The reason stored with an ``incomplete`` status."""
    if isinstance(exc, UsageLimitError):
        until = datetime.fromtimestamp(exc.resets_at, UTC).strftime("%Y-%m-%d %H:%M UTC")
        then = (
            "It then resumes by itself." if load_config().auto_index else "Then update the index."
        )
        return f"Indexing is paused until the usage limit resets at {until}. {then}"
    return str(exc)


def queue_index_retry(platform: str, owner: str, repo: str, exc: Exception) -> None:
    """Have indexing run again after the reset; other errors queue nothing."""
    if isinstance(exc, UsageLimitError) and auto_index(f"{owner}/{repo}"):
        enqueue_index_retry(
            platform, owner, repo, exc.resets_at or time.time() + 1800, incomplete_reason(exc)
        )


async def index_registered_repo(
    app_db: AppDatabase, owner: str, repo: str, platform: str, fetcher: RepoFetcher
) -> None:
    """Index what is missing and publish how it ended; errors still reach the caller."""
    store = None
    run = None
    try:
        store = IndexStore.open(owner, repo, platform=platform, allow_fallback=False)
        run = store.claim_index_run()
        with store.index_write(run):
            app_db.set_repo_status(owner, repo, "indexing", platform=platform)
        await index_repo(
            owner=owner, repo=repo, store=store, fetcher=fetcher, run=run, platform=platform
        )
        with store.index_write(run):
            app_db.set_repo_status(
                owner,
                repo,
                "ready",
                files_indexed=len(store.all_paths()),
                bump_last_indexed=True,
                platform=platform,
            )
    except IndexingSuperseded:
        logger.info("Indexing superseded for %s/%s", owner, repo)
    except Exception as exc:
        try:
            with store.index_write(run) if store is not None and run else nullcontext():
                if (
                    isinstance(exc, (IndexingRecoveryPending, UsageLimitError))
                    and store is not None
                ):
                    publish_incomplete_index(
                        app_db, store, owner, repo, platform, incomplete_reason(exc)
                    )
                else:
                    status = "empty" if isinstance(exc, EmptyRepoError) else "failed"
                    app_db.set_repo_status(owner, repo, status, error=str(exc), platform=platform)
        except IndexingSuperseded:
            logger.info("Indexing superseded for %s/%s", owner, repo)
            return
        raise
    finally:
        if store is not None:
            store.close()


async def resume_index(job: ReviewJob, app_auth: Any = None, auths: dict | None = None) -> None:
    """The index job runner: finish a repo that stopped on the usage limit."""
    app_db = _get_app_db()
    record = app_db.get_repo(job.owner, job.repo, platform=job.platform)
    # Removed, or finished by a push or a manual update in the meantime.
    if record is None or record.status == "ready":
        return
    raise_if_paused()  # before downloading anything

    from mira.platforms.fetch import make_fetcher

    auth = (auths or {}).get(job.platform)
    if job.platform == "github":
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token and app_auth is not None and record.installation_id:
            token = await app_auth.get_installation_token(record.installation_id)
    elif auth is not None:
        token = await auth.get_token()
    else:
        token = os.environ.get(f"MIRA_{job.platform.upper()}_TOKEN", "")
    if not token:
        raise ProviderError(f"No {job.platform} token to index {job.owner}/{job.repo}")
    await index_registered_repo(
        app_db, job.owner, job.repo, job.platform, make_fetcher(job.platform, token)
    )


async def run_incremental_index(
    owner: str,
    repo: str,
    fetcher: RepoFetcher,
    changed_paths: list[str],
    removed_paths: list[str],
    default_branch: str,
    platform: str = "github",
    full: bool = False,
) -> None:
    """Platform-neutral push-indexing core, shared by GitHub and GitLab.

    Re-indexes changed files (or a full re-index past the file cap) using the
    given ``RepoFetcher`` and bumps the repo's last-indexed timestamp.
    """
    if not auto_index(f"{owner}/{repo}"):
        logger.info("Automatic indexing is off: push to %s/%s not indexed", owner, repo)
        return
    app_db = _get_app_db()
    config = load_config()
    from mira.dashboard.models_config import llm_config_for

    llm = create_llm(llm_config_for("indexing", config.llm))
    store = IndexStore.open(owner, repo, platform=platform, allow_fallback=False)

    run = None

    def publish(reason: str) -> None:
        with store.index_write(run):
            publish_incomplete_index(app_db, store, owner, repo, platform, reason)

    try:
        run = store.claim_index_run()
        total_affected = len(changed_paths) + len(removed_paths)
        full_reindex = full or total_affected > _INCREMENTAL_FILE_CAP or run.needs_reconciliation
        ref = default_branch
        tree_paths = None
        try:
            if removed_paths:
                # Resolve the current head after claiming so a newer run can fence its writes.
                ref = await fetcher.branch_head(owner, repo, default_branch)
            if removed_paths or full_reindex:
                tree_paths = await fetcher.repo_tree(owner, repo, ref)
        except (EmptyRepoError, IncompleteTreeError, httpx.HTTPError) as exc:
            logger.warning(
                "Index tree unavailable for %s/%s: %s. Indexing changed paths and leaving recovery pending.",
                owner,
                repo,
                exc,
            )
            await index_diff(
                owner=owner,
                repo=repo,
                config=config,
                store=store,
                llm=llm,
                changed_paths=changed_paths,
                branch=ref,
                fetcher=fetcher,
                run=run,
                platform=platform,
                changes_only=True,
            )
            publish("The repository tree was unavailable. Update the index to resume.")
            return

        if full_reindex:
            if run.needs_reconciliation:
                logger.info("Reconciling unfinished index for %s/%s", owner, repo)
            else:
                logger.info(
                    "Push to %s/%s touched %d files (cap=%d), running full re-index",
                    owner,
                    repo,
                    total_affected,
                    _INCREMENTAL_FILE_CAP,
                )
            count = await index_repo(
                owner=owner,
                repo=repo,
                config=config,
                store=store,
                llm=llm,
                branch=ref,
                fetcher=fetcher,
                run=run,
                platform=platform,
                tree_paths=tree_paths,
            )
        else:
            if tree_paths is not None:
                tree = set(tree_paths)
                candidates = set(removed_paths)
                removed = candidates - tree
                changed_paths = sorted((set(changed_paths) | (candidates & tree)) - removed)
                removed_paths = sorted(removed)
            count = await index_diff(
                owner=owner,
                repo=repo,
                config=config,
                store=store,
                llm=llm,
                changed_paths=changed_paths,
                removed_paths=removed_paths,
                branch=ref,
                fetcher=fetcher,
                run=run,
                platform=platform,
            )

        # A push can supersede a completed manual run before that run gets
        # to publish ready. Refresh status even when the push indexes no files.
        try:
            with store.index_write(run):
                app_db.set_repo_status(
                    owner,
                    repo,
                    "ready",
                    files_indexed=len(store.all_paths()),
                    bump_last_indexed=count > 0 or run.needs_reconciliation,
                    platform=platform,
                )
        except IndexingSuperseded:
            raise
        except Exception as exc:
            logger.warning("Failed to update repo status after push: %s", exc)
        logger.info("Incremental index for %s/%s: %d files", owner, repo, count)
    except IndexingSuperseded:
        logger.info("Indexing superseded for %s/%s", owner, repo)
    except (IndexingRecoveryPending, UsageLimitError) as exc:
        try:
            publish(incomplete_reason(exc))
        except IndexingSuperseded:
            return
        queue_index_retry(platform, owner, repo, exc)
        logger.warning("Index recovery still pending for %s/%s: %s", owner, repo, exc)
    except Exception as exc:
        if run is not None:
            try:
                publish(str(exc))
            except IndexingSuperseded:
                return
        raise
    finally:
        store.close()
