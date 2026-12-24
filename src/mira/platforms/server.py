# Modified by the Perspecular project; see NOTICE.
"""FastAPI webhook server — serves GitHub, GitLab, Forgejo and/or Bitbucket
plus the dashboard UI.

Each platform's events are verified and dispatched by its own module
(``platforms.github.webhook`` / ``platforms.gitlab.webhook``); this file is just
the thin wiring: two symmetric routes (verify → dispatch → response), the
background lifespan, and the dashboard + SPA mount.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from mira.branding import DEFAULT_MENTION, PRODUCT_NAME
from mira.claude_code.checkout import sweep_stale
from mira.config import load_config
from mira.exceptions import ProviderError
from mira.kb.jobs import loop as knowledge_loop
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.github.poller import cancel_and_wait
from mira.platforms.github.poller import run_forever as run_github_poller
from mira.platforms.github.webhook import (
    _verify_signature,
    backfill_missing_indexes,
    dispatch_github_event,
)
from mira.platforms.index_handlers import reconcile_repo_index_statuses, resume_index
from mira.platforms.review_jobs import (
    recover_interrupted,
    register_index_runner,
    register_provider_factory,
    resume_loop,
)
from mira.providers import create_provider
from mira.redact import install_log_scrubber

logger = logging.getLogger(__name__)

_SAFE_BOT_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")


def _json_status(status: str) -> Response:
    return Response(
        content=f'{{"status": "{status}"}}', status_code=200, media_type="application/json"
    )


def _register_provider_factories(
    app_auth: GitHubAppAuth | None, gitlab_auth: Any, forgejo_auth: Any, bitbucket_auth: Any
) -> None:
    """Resumed jobs rebuild providers the same way each webhook module does."""
    if app_auth is not None:

        def github(owner: str, repo: str) -> Any:
            from mira.dashboard.api import _app_db

            record = _app_db.get_repo(owner, repo, platform="github")
            if record is None or not record.installation_id:
                raise ProviderError(f"No GitHub App installation recorded for {owner}/{repo}")
            return create_provider(
                "github", partial(app_auth.get_installation_token, record.installation_id)
            )

        register_provider_factory("github", github)

    for platform, auth in (
        ("gitlab", gitlab_auth),
        ("forgejo", forgejo_auth),
        ("bitbucket", bitbucket_auth),
    ):
        if auth is None:
            continue

        async def static(owner: str, repo: str, platform: str = platform, auth: Any = auth) -> Any:
            return create_provider(platform, await auth.get_token())

        register_provider_factory(platform, static)


def create_app(
    app_auth: GitHubAppAuth | None = None,
    webhook_secret: str | None = None,
    bot_name: str = DEFAULT_MENTION,
    *,
    gitlab_auth: Any = None,
    gitlab_webhook_secret: str | None = None,
    forgejo_auth: Any = None,
    forgejo_webhook_secret: str | None = None,
    bitbucket_auth: Any = None,
    bitbucket_webhook_secret: str | None = None,
) -> FastAPI:
    """Create the FastAPI app. GitHub (``app_auth``; its webhook route also needs
    ``webhook_secret``, polling does not) and
    GitLab (``gitlab_auth`` + ``gitlab_webhook_secret``) routes each activate
    only when their creds are supplied, so a deployment can serve one or both.
    """
    if not _SAFE_BOT_NAME.match(bot_name):
        raise ValueError(f"Invalid bot_name {bot_name!r}: must match [a-zA-Z0-9_-]+")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(reconcile_repo_index_statuses)

        # Backfill is a GitHub-installation concept; skip it on GitLab-only.
        backfill_task = (
            asyncio.create_task(backfill_missing_indexes(app_auth))
            if app_auth is not None
            else None
        )
        if backfill_task is not None:
            backfill_task.add_done_callback(
                lambda t: (
                    logger.warning("Backfill failed: %s", t.exception()) if t.exception() else None
                )
            )

        # GitLab's equivalent: discover the projects the token can access and
        # register them so they're in the dashboard ready to index up front.
        if gitlab_auth is not None:
            from mira.platforms.gitlab.webhook import backfill_gitlab_projects

            gl_task = asyncio.create_task(backfill_gitlab_projects(gitlab_auth))
            gl_task.add_done_callback(
                lambda t: (
                    logger.warning("GitLab discovery failed: %s", t.exception())
                    if t.exception()
                    else None
                )
            )

        # Forgejo's equivalent: discover repos the token can access and
        # register them so they're in the dashboard ready to index up front.
        if forgejo_auth is not None:
            from mira.platforms.forgejo.webhook import backfill_forgejo_repos

            fj_task = asyncio.create_task(backfill_forgejo_repos(forgejo_auth))
            fj_task.add_done_callback(
                lambda t: (
                    logger.warning("Forgejo discovery failed: %s", t.exception())
                    if t.exception()
                    else None
                )
            )

        # Bitbucket's equivalent: discover the repos the credential can access.
        bb_task = None
        if bitbucket_auth is not None:
            from mira.platforms.bitbucket.webhook import backfill_bitbucket_repos

            bb_task = asyncio.create_task(backfill_bitbucket_repos(bitbucket_auth))
            bb_task.add_done_callback(
                lambda t: (
                    logger.warning("Bitbucket discovery failed: %s", t.exception())
                    if not t.cancelled() and t.exception()
                    else None
                )
            )

        from mira.security.poller import run_forever as run_vuln_poller

        vuln_task = asyncio.create_task(run_vuln_poller())
        vuln_task.add_done_callback(
            lambda t: (
                logger.warning("Vuln poller crashed: %s", t.exception())
                if not t.cancelled() and t.exception()
                else None
            )
        )

        recover_interrupted()
        sweep_stale(load_config().claude.checkout_dir)
        resume_task = asyncio.create_task(resume_loop(bot_name))
        knowledge_task = asyncio.create_task(knowledge_loop())
        # Runs even while polling is off, so the dashboard can turn it on.
        poll_task = (
            asyncio.create_task(run_github_poller(app_auth, bot_name))
            if app_auth is not None
            else None
        )

        yield
        running = (poll_task, resume_task, knowledge_task)
        await cancel_and_wait(task for task in running if task is not None)
        if backfill_task is not None and not backfill_task.done():
            backfill_task.cancel()
        if forgejo_auth is not None and not fj_task.done():
            fj_task.cancel()
        if bb_task is not None and not bb_task.done():
            bb_task.cancel()
        if not vuln_task.done():
            vuln_task.cancel()

    install_log_scrubber()
    _register_provider_factories(app_auth, gitlab_auth, forgejo_auth, bitbucket_auth)
    auths = {"gitlab": gitlab_auth, "forgejo": forgejo_auth, "bitbucket": bitbucket_auth}
    register_index_runner(partial(resume_index, app_auth=app_auth, auths=auths))

    app = FastAPI(title=PRODUCT_NAME, lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        db_url = os.environ.get("DATABASE_URL", "")
        if db_url.startswith("postgresql://") or db_url.startswith("postgres://"):
            from mira.db.postgres import connect

            conn = None
            try:
                conn = connect(db_url)
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            except Exception:
                logger.exception("Health check: database unavailable")
                raise HTTPException(status_code=503, detail="database unavailable") from None
            finally:
                if conn is not None:
                    with suppress(Exception):
                        conn.close()
        return {"status": "ok"}

    # `/webhook` is a deprecated alias from before the `/github/webhook` rename.
    @app.post("/github/webhook")
    @app.post("/webhook")
    async def github_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
        if app_auth is None or webhook_secret is None:
            raise HTTPException(status_code=404)
        payload_bytes = await request.body()
        signature = request.headers.get("X-Hub-Signature-256", "")
        if not _verify_signature(payload_bytes, signature, webhook_secret):
            return Response(
                content='{"error": "invalid signature"}',
                status_code=401,
                media_type="application/json",
            )
        event = request.headers.get("X-GitHub-Event", "")
        payload: dict[str, Any] = await request.json()
        status = await dispatch_github_event(
            event,
            payload,
            app_auth,
            bot_name,
            background_tasks,
            delivery_id=request.headers.get("X-GitHub-Delivery", ""),
        )
        return _json_status(status)

    if gitlab_auth is not None and gitlab_webhook_secret is not None:
        from mira.platforms.gitlab.webhook import dispatch_gitlab_event, verify_gitlab_token

        @app.post("/gitlab/webhook")
        async def gitlab_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
            token = request.headers.get("X-Gitlab-Token", "")
            if not verify_gitlab_token(token, gitlab_webhook_secret):
                return Response(
                    content='{"error": "invalid token"}',
                    status_code=401,
                    media_type="application/json",
                )
            event = request.headers.get("X-Gitlab-Event", "")
            payload = await request.json()
            status = await dispatch_gitlab_event(
                event,
                payload,
                gitlab_auth,
                bot_name,
                background_tasks,
                # Recursive events can share X-Gitlab-Event-UUID.
                delivery_id=request.headers.get("webhook-id")
                or request.headers.get("Idempotency-Key", ""),
            )
            return _json_status(status)

    if forgejo_auth is not None and forgejo_webhook_secret is not None:
        from mira.platforms.forgejo.webhook import (
            dispatch_forgejo_event,
            verify_forgejo_signature,
        )

        @app.post("/forgejo/webhook")
        async def forgejo_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
            body = await request.body()
            signature = request.headers.get("X-Forgejo-Signature", "")
            if not verify_forgejo_signature(signature, body, forgejo_webhook_secret):
                return Response(
                    content='{"error": "invalid signature"}',
                    status_code=401,
                    media_type="application/json",
                )
            event = request.headers.get("X-Forgejo-Event", "")
            payload = await request.json()
            status = await dispatch_forgejo_event(
                event,
                payload,
                forgejo_auth,
                bot_name,
                background_tasks,
                delivery_id=request.headers.get("X-Forgejo-Delivery", ""),
            )
            return _json_status(status)

    if bitbucket_auth is not None and bitbucket_webhook_secret is not None:
        from mira.platforms.bitbucket.webhook import (
            dispatch_bitbucket_event,
            verify_bitbucket_signature,
        )

        @app.post("/bitbucket/webhook")
        async def bitbucket_webhook(
            request: Request, background_tasks: BackgroundTasks
        ) -> Response:
            body = await request.body()
            signature = request.headers.get("X-Hub-Signature", "")
            if not verify_bitbucket_signature(signature, body, bitbucket_webhook_secret):
                return Response(
                    content='{"error": "invalid signature"}',
                    status_code=401,
                    media_type="application/json",
                )
            event = request.headers.get("X-Event-Key", "")
            payload = await request.json()
            status = await dispatch_bitbucket_event(
                event,
                payload,
                bitbucket_auth,
                bot_name,
                background_tasks,
                delivery_id=request.headers.get("X-Request-UUID", ""),
            )
            return _json_status(status)

    from mira.dashboard.api import register_dashboard

    register_dashboard(app)

    # UI dist resolution order: env override → Docker image path → repo-local.
    ui_dist_env = os.environ.get("MIRA_UI_DIST")
    candidates: list[Path] = []
    if ui_dist_env:
        candidates.append(Path(ui_dist_env))
    candidates.extend(
        [
            Path("/app/ui_dist"),
            Path(__file__).resolve().parents[3] / "ui" / "mira" / "dist",
        ]
    )
    ui_dist = next((p for p in candidates if p.is_dir()), None)

    if ui_dist is not None:
        assets_dir = ui_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        index_html = ui_dist / "index.html"

        ui_root = ui_dist.resolve()

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str) -> Response:
            # Don't let the SPA shell swallow misspelled API/webhook paths.
            if full_path.startswith("api/") or full_path in {"webhook", "health"}:
                raise HTTPException(status_code=404)
            file_path = (ui_dist / full_path).resolve()
            # Keep `..` traversal from escaping the dist dir into arbitrary files.
            if file_path.is_relative_to(ui_root) and file_path.is_file():
                return FileResponse(file_path)
            return FileResponse(index_html)

    return app
