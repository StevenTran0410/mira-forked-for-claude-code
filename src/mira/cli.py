# Modified by the Perspecular project; see NOTICE.
"""Click CLI for Mira."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import UTC

import click

from mira import __version__
from mira.branding import DEFAULT_MENTION, PRODUCT_NAME, SHORT_NAME
from mira.claude_code.policy import check_pr
from mira.claude_code.settings import claude_config, engine_for
from mira.config import load_config
from mira.core.claude_reviewer import ClaudeReviewer
from mira.core.engine import ReviewEngine
from mira.core.git_snapshot import GitSnapshot
from mira.exceptions import MiraError
from mira.kb.audit_cli import audit
from mira.kb.book_cli import book
from mira.kb.facts_cli import facts
from mira.llm import create_llm
from mira.llm.claude_cli import ClaudeCLIProvider
from mira.models import ReviewResult, Severity


def _format_text(result: ReviewResult) -> str:
    """Format review result as human-readable text."""
    lines: list[str] = []

    if result.thread_decisions:
        from mira.llm.prompts.verify_fixes import _extract_issue_description

        lines.append("Thread resolution:")
        for d in result.thread_decisions:
            status = "RESOLVE" if d.fixed else "KEEP"
            desc = _extract_issue_description(d.body)
            if len(desc) > 80:
                desc = desc[:77] + "..."
            lines.append(f"  [{status}] {d.path}:{d.line} — {desc}")
        fixed = sum(1 for d in result.thread_decisions if d.fixed)
        lines.append(f"  {fixed}/{len(result.thread_decisions)} thread(s) would be resolved.")
        lines.append("")

    if result.walkthrough:
        lines.append(result.walkthrough.to_markdown())
        lines.append("")
        lines.append("---")
        lines.append("")

    if result.summary:
        lines.append(result.summary)
        lines.append("")

    if result.skipped_paths:
        lines.append(f"Coverage incomplete, {len(result.skipped_paths)} files skipped:")
        lines += [f"  {p} ({result.skipped_reasons.get(p, '')})" for p in result.skipped_paths]
        lines.append("")

    if not result.comments:
        if result.failed_chunks or result.security_failures or result.dependency_failures:
            lines.append("Review incomplete: one or more review chunks failed.")
        else:
            lines.append("No issues found.")
        return "\n".join(lines)

    for i, c in enumerate(result.comments, 1):
        lines.append(f"{i}. [{c.severity.name}] {c.path}:{c.line} — {c.title}")
        lines.append(f"   {c.body}")
        if c.suggestion:
            lines.append(f"   Suggestion: {c.suggestion}")
        lines.append("")

    lines.append(f"Reviewed {result.reviewed_files} files, {len(result.comments)} comments.")
    if result.token_usage:
        lines.append(f"Tokens used: {result.token_usage.get('total_tokens', 0)}")

    return "\n".join(lines)


def _format_json(result: ReviewResult) -> str:
    """Format review result as JSON."""
    walkthrough_data = None
    if result.walkthrough:
        # Group file changes by their group label for JSON output
        groups: dict[str, list[dict[str, str]]] = {}
        for fc in result.walkthrough.file_changes:
            label = fc.group or "Other"
            groups.setdefault(label, []).append(
                {
                    "path": fc.path,
                    "change_type": fc.change_type.value,
                    "description": fc.description,
                }
            )
        effort_data = None
        if result.walkthrough.effort:
            effort_data = {
                "level": result.walkthrough.effort.level,
                "label": result.walkthrough.effort.label,
                "minutes": result.walkthrough.effort.minutes,
            }
        walkthrough_data = {
            "summary": result.walkthrough.summary,
            "change_groups": [{"label": label, "files": files} for label, files in groups.items()],
            "effort": effort_data,
            "sequence_diagram": result.walkthrough.sequence_diagram,
        }

    data = {
        "summary": result.summary,
        "walkthrough": walkthrough_data,
        "comments": [
            {
                "path": c.path,
                "line": c.line,
                "end_line": c.end_line,
                "severity": c.severity.name.lower(),
                "category": c.category,
                "title": c.title,
                "body": c.body,
                "confidence": c.confidence,
                "suggestion": c.suggestion,
            }
            for c in result.comments
        ],
        "reviewed_files": result.reviewed_files,
        "skipped_files": [
            {"path": p, "reason": result.skipped_reasons.get(p, "")} for p in result.skipped_paths
        ],
        "token_usage": result.token_usage,
    }
    return json.dumps(data, indent=2)


@click.group(help=f"{PRODUCT_NAME}: AI-powered PR reviewer.")
@click.version_option(version=__version__, prog_name="mira")
def main() -> None:
    pass


@main.command()
@click.option("--pr", "pr_url", default=None, help="PR/MR URL (GitHub PR or GitLab MR)")
@click.option("--stdin", "use_stdin", is_flag=True, help="Read diff from stdin")
@click.option("--base", "base_ref", help="Review committed HEAD changes since this Git ref")
@click.option("--model", envvar="MIRA_MODEL", default=None, help="LLM model to use")
@click.option("--max-comments", envvar="MIRA_MAX_COMMENTS", type=int, default=None)
@click.option("--confidence", envvar="MIRA_CONFIDENCE_THRESHOLD", type=float, default=None)
@click.option("--token", envvar="MIRA_GIT_TOKEN", default=None, help="Git platform API token")
@click.option(
    "--github-token",
    envvar="GITHUB_TOKEN",
    default=None,
    help="GitHub API token (alias for --token)",
)
@click.option("--dry-run", is_flag=True, help="Don't post review, just print results")
@click.option("--output", "output_format", type=click.Choice(["text", "json"]), default="text")
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
@click.option("--config", "config_path", default=None, help="Path to .mira.yaml")
@click.option(
    "--trust-execution-settings",
    is_flag=True,
    help="Operator-only: allow --config to set Codex and Claude Code execution settings",
)
@click.option(
    "--no-walkthrough",
    is_flag=True,
    help="Skip walkthrough generation. Useful in dry-run loops where only the "
    "inline review is needed and the extra LLM call should be saved.",
)
def review(
    pr_url: str | None,
    use_stdin: bool,
    base_ref: str | None,
    model: str | None,
    max_comments: int | None,
    confidence: float | None,
    token: str | None,
    github_token: str | None,
    dry_run: bool,
    output_format: str,
    verbose: bool,
    config_path: str | None,
    trust_execution_settings: bool,
    no_walkthrough: bool,
) -> None:
    """Review a pull request or diff."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if base_ref is not None and (pr_url or use_stdin):
        raise click.UsageError("--base cannot be combined with --pr or --stdin")
    if not pr_url and not use_stdin and base_ref is None:
        raise click.UsageError("Provide --pr <url>, --stdin, or --base <ref>")
    if trust_execution_settings and config_path is None:
        raise click.UsageError("--trust-execution-settings requires --config")

    use_dashboard = base_ref is None
    overrides: dict[str, object] = {}
    if model:
        overrides["llm.model"] = model
    if max_comments is not None:
        overrides["filter.max_comments"] = max_comments
    if confidence is not None:
        overrides["filter.confidence_threshold"] = confidence
    if no_walkthrough:
        overrides["review.walkthrough"] = False

    try:
        snapshot = GitSnapshot(base_ref) if base_ref is not None else None
        local_diff = snapshot.diff() if snapshot is not None else ""
        config = load_config(
            config_path,
            overrides,
            trust_execution_settings=trust_execution_settings,
            use_dashboard=use_dashboard,
        )
    except MiraError as e:
        raise click.ClickException(str(e)) from e

    from mira.dashboard.models_config import llm_config_for

    llm = create_llm(llm_config_for("review", config.llm, use_dashboard=use_dashboard))
    indexing_llm = create_llm(llm_config_for("indexing", config.llm, use_dashboard=use_dashboard))
    security_llm = create_llm(llm_config_for("security", config.llm, use_dashboard=use_dashboard))
    # Otherwise the provider reloads config without the --config file.
    for provider in (llm, indexing_llm, security_llm):
        if isinstance(provider, ClaudeCLIProvider):
            provider.claude = config.claude

    git_token = token or github_token
    github_provider = None
    if pr_url:
        if not git_token:
            raise click.UsageError(
                "--token (or --github-token / GITHUB_TOKEN / MIRA_GIT_TOKEN) is required for PR review"
            )
        # Infer the platform from the URL shape; fall back to the configured default.
        if "/pull-requests/" in pr_url or "bitbucket" in pr_url:
            provider_type = "bitbucket"
        elif "/-/merge_requests/" in pr_url or "gitlab" in pr_url:
            provider_type = "gitlab"
        elif "/pulls/" in pr_url or "forgejo" in pr_url:
            provider_type = "forgejo"
        elif "/pull/" in pr_url or "github" in pr_url:
            provider_type = "github"
        else:
            provider_type = config.provider.type
        from mira.providers import create_provider, get_available_providers

        try:
            github_provider = create_provider(provider_type, git_token)
        except ValueError as err:
            available = ", ".join(get_available_providers()) or "(none)"
            raise click.UsageError(
                f"Unknown provider type {provider_type!r}. Available providers: {available}"
            ) from err

        # No owner or repo: the CLI takes the engine from the config, not from a repo.
        try:
            blocked, _ = asyncio.run(
                check_pr(
                    config,
                    github_provider,
                    platform=provider_type,
                    owner="",
                    repo="",
                    pr_url=pr_url,
                )
            )
        except MiraError as e:
            raise click.ClickException(str(e)) from e
        if blocked:
            raise click.ClickException(blocked.reason)

    reviewer = None
    # A local review (--base) must not read the dashboard.
    engine_name = engine_for(config) if use_dashboard else config.review.engine
    if engine_name == "claude_code":
        reviewer = ClaudeReviewer(claude_config(config) if use_dashboard else config.claude, config)

    engine = ReviewEngine(
        config=config,
        llm=llm,
        provider=github_provider,
        dry_run=dry_run,
        indexing_llm=indexing_llm,
        security_llm=security_llm,
        claude_reviewer=reviewer,
    )

    try:
        if snapshot is not None:
            result = asyncio.run(engine.review_diff(local_diff, local_snapshot=snapshot))
        elif use_stdin:
            diff_text = sys.stdin.read()
            result = asyncio.run(engine.review_diff(diff_text))
        else:
            result = asyncio.run(engine.review_pr(pr_url))  # type: ignore[arg-type]
    except MiraError as e:
        raise click.ClickException(str(e)) from e

    if output_format == "json":
        click.echo(_format_json(result))
    else:
        click.echo(_format_text(result))

    # Exit with non-zero if blockers found
    if any(c.severity >= Severity.BLOCKER for c in result.comments):
        sys.exit(1)


@main.command(
    help=f"Run the {SHORT_NAME} webhook server for GitHub, GitLab, Forgejo and Bitbucket."
)
@click.option("--host", default="0.0.0.0", help="Host to bind to")
@click.option("--port", envvar="PORT", default=8000, type=int, help="Port to bind to")
@click.option(
    "--app-id",
    envvar="MIRA_GITHUB_APP_ID",
    default=None,
    help="GitHub App ID (enables the GitHub webhook route)",
)
@click.option(
    "--private-key",
    envvar="MIRA_GITHUB_PRIVATE_KEY",
    default=None,
    help="PEM contents or @path/to/key.pem",
)
@click.option(
    "--webhook-secret",
    envvar="MIRA_WEBHOOK_SECRET",
    default=None,
    help="Webhook secret from GitHub App settings",
)
@click.option(
    "--gitlab-token",
    envvar="MIRA_GITLAB_TOKEN",
    default=None,
    help="GitLab group/project access token (enables the GitLab webhook route)",
)
@click.option(
    "--gitlab-webhook-secret",
    envvar="MIRA_GITLAB_WEBHOOK_SECRET",
    default=None,
    help="Secret string configured on the GitLab project webhook (X-Gitlab-Token)",
)
@click.option(
    "--gitlab-base-url",
    envvar="MIRA_GITLAB_API_URL",
    default=None,
    help="GitLab API base for self-managed instances, e.g. https://gitlab.acme.com/api/v4",
)
@click.option(
    "--forgejo-token",
    envvar="MIRA_FORGEJO_TOKEN",
    default=None,
    help="Forgejo access token (enables the Forgejo webhook route)",
)
@click.option(
    "--forgejo-webhook-secret",
    envvar="MIRA_FORGEJO_WEBHOOK_SECRET",
    default=None,
    help="HMAC-SHA256 secret for verifying Forgejo webhook signatures (X-Forgejo-Signature header)",
)
@click.option(
    "--forgejo-base-url",
    envvar="MIRA_FORGEJO_API_URL",
    default=None,
    help="Forgejo API base, e.g. https://forgejo.example.com/api/v1",
)
@click.option(
    "--bitbucket-token",
    envvar="MIRA_BITBUCKET_TOKEN",
    default=None,
    help=(
        "Bitbucket Cloud credential (enables the Bitbucket webhook route): a workspace/"
        "project/repository access token, or an API token given as email:token"
    ),
)
@click.option(
    "--bitbucket-webhook-secret",
    envvar="MIRA_BITBUCKET_WEBHOOK_SECRET",
    default=None,
    help="Secret set on the Bitbucket webhook (verifies the X-Hub-Signature header)",
)
@click.option(
    "--bitbucket-bot-user",
    envvar="MIRA_BITBUCKET_BOT_USER",
    default=None,
    help="The bot's Bitbucket nickname, when the credential can't read GET /user",
)
@click.option(
    "--bot-name",
    envvar="MIRA_BOT_NAME",
    default=None,
    help="Bot @mention name. If unset, auto-detected from the platform's own identity.",
)
@click.option(
    "--config",
    "config_path",
    envvar="MIRA_CONFIG",
    type=click.Path(dir_okay=False),
    default=None,
    help=(
        "Path to a deployment-wide config YAML (model defaults, filter, review). "
        "Per-repo `.mira.yaml` files, when present, deep-merge over these defaults."
    ),
)
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
def serve(
    host: str,
    port: int,
    app_id: str | None,
    private_key: str | None,
    webhook_secret: str | None,
    gitlab_token: str | None,
    gitlab_webhook_secret: str | None,
    gitlab_base_url: str | None,
    forgejo_token: str | None,
    forgejo_webhook_secret: str | None,
    forgejo_base_url: str | None,
    bitbucket_token: str | None,
    bitbucket_webhook_secret: str | None,
    bitbucket_bot_user: str | None,
    bot_name: str | None,
    config_path: str | None,
    verbose: bool,
) -> None:
    try:
        import asyncio

        import uvicorn

        from mira.config import set_global_defaults
        from mira.platforms.bitbucket.auth import BitbucketTokenAuth
        from mira.platforms.forgejo.auth import ForgejoTokenAuth
        from mira.platforms.github.auth import GitHubAppAuth
        from mira.platforms.gitlab.auth import GitLabTokenAuth
        from mira.platforms.server import create_app
    except ImportError as exc:
        raise click.ClickException(
            f"Missing dependency: {exc}. Install with: pip install mira-reviewer[serve]"
        ) from exc

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if config_path:
        try:
            set_global_defaults(config_path)
            click.echo(f"Loaded deployment config: {config_path}")
        except Exception as exc:
            raise click.ClickException(f"Invalid --config file: {exc}") from exc

    from mira.claude_code.settings import polling_config
    from mira.config import load_config

    webhook_secret = webhook_secret or None
    config = load_config()
    # Either source counts, so switching polling off in the dashboard cannot stop a
    # deployment without a webhook secret from starting.
    polling = config.polling.enabled or polling_config(config).enabled
    github_configured = bool(app_id and private_key and (webhook_secret or polling))
    gitlab_configured = bool(gitlab_token and gitlab_webhook_secret)
    forgejo_configured = bool(forgejo_token and forgejo_webhook_secret)
    bitbucket_configured = bool(bitbucket_token and bitbucket_webhook_secret)
    if not (github_configured or gitlab_configured or forgejo_configured or bitbucket_configured):
        raise click.ClickException(
            "No platform configured. Provide GitHub App creds (--app-id, --private-key, "
            "--webhook-secret or MIRA_POLLING=1), GitLab creds (--gitlab-token, --gitlab-webhook-secret), "
            "Forgejo creds (--forgejo-token, --forgejo-webhook-secret) and/or Bitbucket "
            "creds (--bitbucket-token, --bitbucket-webhook-secret)."
        )

    app_auth = None
    gitlab_auth = None
    forgejo_auth = None
    bitbucket_auth = None

    if github_configured:
        assert private_key is not None
        assert app_id is not None
        if private_key.startswith("@"):
            key_path = private_key[1:]
            try:
                with open(key_path) as f:
                    private_key = f.read()
            except FileNotFoundError:
                raise click.ClickException(f"Private key file not found: {key_path}") from None
        app_auth = GitHubAppAuth(app_id=app_id, private_key=private_key)

    if gitlab_configured:
        assert gitlab_token is not None
        gitlab_auth = GitLabTokenAuth(gitlab_token, gitlab_base_url or "https://gitlab.com/api/v4")

    if forgejo_configured:
        assert forgejo_token is not None
        forgejo_auth = ForgejoTokenAuth(
            forgejo_token, forgejo_base_url or "https://codeberg.org/api/v1"
        )

    if bitbucket_configured:
        assert bitbucket_token is not None
        from mira.platforms import profiles

        bitbucket_auth = BitbucketTokenAuth(
            bitbucket_token,
            profiles.resolve("bitbucket")["api_url"] or "https://api.bitbucket.org/2.0",
            bot_identity=bitbucket_bot_user,
        )

    # Auto-detect the bot @mention from whichever platform's own identity when
    # the user didn't override it. Falls back to the default mention on a lookup blip.
    if not bot_name:
        identity_auth = app_auth or gitlab_auth or forgejo_auth or bitbucket_auth
        if identity_auth is not None:
            bot_name = asyncio.run(identity_auth.get_bot_identity()) or DEFAULT_MENTION
            # Bitbucket nicknames may contain characters the server rejects.
            if not all(c.isascii() and (c.isalnum() or c in "_-") for c in bot_name):
                click.echo(f"Detected bot identity {bot_name!r} is not a valid @mention name")
                bot_name = DEFAULT_MENTION
            click.echo(f"Detected bot @mention: @{bot_name}")
        else:
            bot_name = DEFAULT_MENTION

    # Persist the resolved name so the dashboard UI can show the real handle.
    try:
        from mira.dashboard.api import _app_db

        _app_db.set_setting("bot_name", bot_name)
    except Exception as exc:
        click.echo(f"Warning: could not persist bot_name for the dashboard: {exc}")

    app = create_app(
        app_auth=app_auth,
        webhook_secret=webhook_secret,
        bot_name=bot_name,
        gitlab_auth=gitlab_auth,
        gitlab_webhook_secret=gitlab_webhook_secret,
        forgejo_auth=forgejo_auth,
        forgejo_webhook_secret=forgejo_webhook_secret,
        bitbucket_auth=bitbucket_auth,
        bitbucket_webhook_secret=bitbucket_webhook_secret,
    )

    platforms = ", ".join(
        p
        for p, on in [
            ("GitHub", github_configured),
            ("GitLab", gitlab_configured),
            ("Forgejo", forgejo_configured),
            ("Bitbucket", bitbucket_configured),
        ]
        if on
    )
    if github_configured:
        current = polling_config(config)
        if not current.enabled:
            mode = "webhook (polling is off; it can be turned on in the dashboard)"
        elif webhook_secret:
            mode = f"webhook and polling every {current.interval_seconds}s"
        else:
            mode = (
                f"polling every {current.interval_seconds}s "
                "(no webhook secret, the webhook route answers 404)"
            )
        click.echo(f"GitHub mode: {mode}")
    click.echo(f"Starting {SHORT_NAME} webhook server ({platforms}) on {host}:{port}")
    uvicorn.run(app, host=host, port=port)


@main.command("mcp")
def mcp_command() -> None:
    """Serve findings, wiki and code facts to a coding agent over stdio (MCP)."""
    try:
        from mira.mcp_server import create_server
    except ImportError as exc:
        raise click.ClickException("Install the 'mcp' extra first") from exc

    # stdout belongs to the protocol.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    create_server().run()


main.add_command(facts)
main.add_command(book)
main.add_command(audit)


@main.command("claude-runner")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind address")
@click.option("--port", default=8100, show_default=True, type=int, help="Bind port")
def claude_runner(host: str, port: int) -> None:
    """Serve the Claude Code runner (needs MIRA_RUNNER_SECRET)."""
    import uvicorn

    from mira.claude_code.runner_server import create_runner_app

    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s: %(message)s")
    try:
        app = create_runner_app()
    except MiraError as e:
        raise click.ClickException(str(e)) from e
    uvicorn.run(app, host=host, port=port)


@main.group("pr")
def pr() -> None:
    """Review state of a pull request on this server, for people, scripts and coding agents."""


_repo_option = click.option("--repo", required=True, help="owner/name")
_platform_option = click.option("--platform", default="github", show_default=True)


def _split_repo(repo: str) -> tuple[str, str]:
    owner, _, name = repo.rpartition("/")
    if not owner or not name:
        raise click.UsageError("--repo must be in the form owner/name")
    return owner, name


@pr.command("status")
@click.argument("number", type=int)
@_repo_option
@_platform_option
@click.option("--sha", default="", help="Head commit to check; default: the newest one known here")
@click.option("--json", "as_json", is_flag=True, help="Print JSON")
def pr_status(number: int, repo: str, platform: str, sha: str, as_json: bool) -> None:
    """Print open findings. Exit 0: reviewed and clear, 1: open findings, 2: not fully reviewed."""
    from mira.dashboard.api import _app_db
    from mira.pr_status import describe, state_of

    state = state_of(_app_db, platform, *_split_repo(repo), number, sha)
    click.echo(json.dumps(state, indent=2) if as_json else describe(state))
    sys.exit(state["exit_code"])


@pr.command("close")
@click.argument("number", type=int)
@click.argument("finding")
@_repo_option
@_platform_option
@click.option(
    "--as",
    "outcome",
    required=True,
    type=click.Choice(["fixed", "accepted", "wrong", "trivial"]),
    help="fixed / accepted: the finding is right. wrong / trivial: it is not worth a change.",
)
@click.option("--note", default="", help="Why, in one sentence")
def pr_close(number: int, finding: str, repo: str, platform: str, outcome: str, note: str) -> None:
    """Close one finding of a pull request."""
    from mira.dashboard.api import _app_db
    from mira.pr_status import close

    if not close(_app_db, platform, *_split_repo(repo), finding, outcome, note):
        raise click.ClickException(f"No finding {finding} on pull request {number}")
    click.echo(f"{finding}: {outcome}")


@pr.command("review")
@click.argument("number", type=int)
@_repo_option
def pr_review(number: int, repo: str) -> None:
    """Queue a review of a GitHub pull request; the running server picks it up."""
    from mira.dashboard.api import _app_db
    from mira.pr_status import request_review

    job_id = request_review(_app_db, *_split_repo(repo), number)
    if job_id is None:
        raise click.ClickException(f"{repo} is not registered on this server")
    click.echo(f"queued as job {job_id}")


@main.command("backfill-contributors")
@click.option(
    "--repo",
    "repo_spec",
    default=None,
    help="owner/repo to backfill. Omit to backfill every registered repo.",
)
@click.option("--app-id", envvar="MIRA_GITHUB_APP_ID", required=True, help="GitHub App ID")
@click.option(
    "--private-key",
    envvar="MIRA_GITHUB_PRIVATE_KEY",
    required=True,
    help="PEM contents or @path/to/key.pem",
)
@click.option(
    "--since",
    default=None,
    help="Only events on/after this ISO date (e.g. 2024-01-01). Enables an incremental top-up.",
)
@click.option(
    "--no-commits",
    is_flag=True,
    help="Skip the per-commit phase (much lighter on the GitHub API).",
)
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
def backfill_contributors(
    repo_spec: str | None,
    app_id: str,
    private_key: str,
    since: str | None,
    no_commits: bool,
    verbose: bool,
) -> None:
    """Backfill historical contributor activity (PRs, reviews, commits) from GitHub."""
    import asyncio
    from datetime import datetime

    from mira.platforms.github.auth import GitHubAppAuth
    from mira.platforms.github.contributor_backfill import (
        backfill_all_repos,
        backfill_repo_contributions,
    )

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if private_key.startswith("@"):
        key_path = private_key[1:]
        try:
            with open(key_path) as f:
                private_key = f.read()
        except FileNotFoundError:
            raise click.ClickException(f"Private key file not found: {key_path}") from None

    app_auth = GitHubAppAuth(app_id=app_id, private_key=private_key)

    since_epoch: float | None = None
    if since:
        try:
            since_epoch = datetime.fromisoformat(since).replace(tzinfo=UTC).timestamp()
        except ValueError:
            raise click.ClickException("--since must be an ISO date, e.g. 2024-01-01") from None

    include_commits = not no_commits
    if repo_spec:
        if "/" not in repo_spec:
            raise click.UsageError("--repo must be in the form owner/repo")
        owner, repo = repo_spec.split("/", 1)
        counts = asyncio.run(
            backfill_repo_contributions(
                owner, repo, app_auth, since=since_epoch, include_commits=include_commits
            )
        )
        click.echo(f"Backfilled {owner}/{repo}: {counts}")
    else:
        totals = asyncio.run(
            backfill_all_repos(app_auth, since=since_epoch, include_commits=include_commits)
        )
        click.echo(f"Backfill complete: {totals}")
