# Modified by the Mira forked for Claude Code project; see NOTICE.
"""Platform-neutral webhook handlers — shared by the GitHub and GitLab
webhook layers. Each takes a provider/auth and operates through the engine;
none is tied to a specific platform's payload shape."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from mira.branding import DEFAULT_MENTION, DOCS_URL, SHORT_NAME
from mira.claude_code.policy import check_pr, only_author, repo_engine
from mira.claude_code.settings import claude_config, engine_for
from mira.config import load_config
from mira.core.claude_reviewer import ClaudeReviewer
from mira.core.engine import ReviewEngine, usage_limit_notice
from mira.core.review_status import tracker as review_tracker  # noqa: F401 - public here
from mira.dashboard.db import redact
from mira.dashboard.models_config import llm_config_for
from mira.deployment import local_only
from mira.exceptions import UsageLimitError
from mira.index.store import IndexStore
from mira.llm import create_llm
from mira.llm.prompts.operator import with_operator_instructions
from mira.llm.prompts.review import build_conversation_prompt
from mira.llm.tool_schemas import SUBMIT_THREAD_REPLY_TOOL
from mira.llm.utils import strip_code_fences, strip_think_blocks
from mira.models import PRInfo
from mira.platforms.command_policy import is_command_allowed
from mira.platforms.mentions import strip_mentions
from mira.platforms.review_jobs import (
    dispatch_completed,
    publish_skip_check,
    record_permission_failure,
    record_policy_skip,
    run_job,
)
from mira.platforms.webhook_skips import SkipCallback, SkipReason, noop_skip

logger = logging.getLogger(__name__)

_REVIEW_KEYWORDS = {"review", "review this", "review this pr"}

_REJECT_KEYWORDS = {"reject", "dismiss", "resolve", "ignore"}

_REVIEW_REST_KEYWORDS = {"review-rest", "review rest", "rest", "continue"}

_HELP_KEYWORDS = {"help", "?", "commands"}

_THREAD_REPLY_ENV = Environment(
    loader=FileSystemLoader(
        str(Path(__file__).resolve().parents[1] / "llm" / "prompts" / "templates")
    ),
    trim_blocks=True,
    lstrip_blocks=True,
)

_THREAD_REPLY_TEMPLATE = _THREAD_REPLY_ENV.get_template("thread_reply.jinja2")

PAUSE_LABEL = "mira-paused"

_PAUSE_KEYWORDS = {"pause"}

_RESUME_KEYWORDS = {"resume"}


def classify_command(text: str, names: list[str], *, inline: bool = False) -> str:
    """Map a comment body to the command key used by command authorization."""
    normalized = strip_mentions(text, names).lower().strip()
    first_word = normalized.split()[0] if normalized.split() else ""
    if inline:
        return "reject" if first_word in _REJECT_KEYWORDS else "ask"
    if normalized in _REVIEW_KEYWORDS:
        return "review"
    if normalized in _REVIEW_REST_KEYWORDS:
        return "review_rest"
    if normalized in _HELP_KEYWORDS:
        return "help"
    if first_word in _PAUSE_KEYWORDS:
        return "pause"
    if first_word in _RESUME_KEYWORDS:
        return "resume"
    return "ask"


def _open_store(owner: str, repo: str, platform: str = "github") -> IndexStore:
    """Open an IndexStore for the given owner/repo."""
    return IndexStore.open(owner, repo, platform=platform)


def _help_message(bot_name: str) -> str:
    """Markdown help comment listing every command Mira understands."""
    return (
        f"### {SHORT_NAME} commands\n\n"
        f"Mention `@{bot_name}` in a PR comment followed by one of these verbs:\n\n"
        f"| Command | What it does |\n"
        f"|---|---|\n"
        f"| `@{bot_name} review` | Re-run the full review on this PR. Useful after force-pushes or when you want a fresh pass. |\n"
        f"| `@{bot_name} review-rest` | Review files that were skipped or not reviewed because a chunk failed. Aliases: `rest`, `continue`. |\n"
        f"| `@{bot_name} pause` | Pause {SHORT_NAME} on this PR. No more reviews until you resume. Adds a `mira-paused` label. |\n"
        f"| `@{bot_name} resume` | Resume {SHORT_NAME} on a paused PR and re-review the latest diff. |\n"
        f"| `@{bot_name} help` | Show this message. Aliases: `?`, `commands`. |\n"
        f"| `@{bot_name} <anything else>` | Ask a free-form question about the PR. {SHORT_NAME} will reply inline using the PR diff as context. |\n\n"
        f"On an inline review comment {SHORT_NAME} posted, reply with `@{bot_name} reject` "
        f"(aliases: `dismiss`, `resolve`, `ignore`) to mark the thread resolved and "
        f"teach {SHORT_NAME} not to make similar suggestions in the future.\n\n"
        f"To skip a PR entirely, include `@{bot_name} ignore` in the PR body.\n\n"
        f"Docs: {DOCS_URL}"
    )


def build_engine(
    provider: Any,
    bot_name: str,
    *,
    config: Any = None,
    only_paths: set[str] | None = None,
    repo: tuple[str, str, str] | None = None,
) -> ReviewEngine:
    """Engine with per-purpose LLMs; ``only_paths`` makes it a review-rest run."""
    config = config or load_config()
    # ``repo`` is (owner, repo, platform). Walkthrough and the other small calls stay on
    # the configured llm provider under either engine.
    reviewer = (
        ClaudeReviewer(claude_config(config), config)
        if engine_for(config, repo_engine(*repo) if repo else "") == "claude_code"
        else None
    )
    engine = ReviewEngine(
        claude_reviewer=reviewer,
        config=config,
        llm=create_llm(llm_config_for("review", config.llm)),
        provider=provider,
        bot_name=bot_name,
        indexing_llm=create_llm(llm_config_for("indexing", config.llm)),
        security_llm=create_llm(llm_config_for("security", config.llm)),
    )
    if only_paths is not None:
        engine._review_only_paths = only_paths  # type: ignore[attr-defined]
    return engine


async def _skip_check(provider: Any, pr_url: str, platform: str, reason: str) -> None:
    """Best effort: show why a command was not run on the PR's head commit."""
    if platform != "github":
        return
    try:
        await publish_skip_check(provider, await provider.get_pr_info(pr_url), reason)
    except Exception as exc:
        logger.warning("Could not report on %s: %s", pr_url, exc)


async def run_pr_review(
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    is_private: bool,
    bot_name: str,
    platform: str = "github",
    pr_title: str = "",
    on_skip: SkipCallback = noop_skip,
) -> None:
    """Platform-neutral review core: review a PR/MR and post the result.

    Shared by the GitHub and GitLab webhook handlers — everything here goes
    through the ``provider`` abstraction and the engine, so it's the same for
    every platform.
    """
    repo_full = f"{owner}/{repo}"
    config = load_config()

    from mira.dashboard.api import _app_db

    # Keep visibility current — the blast-radius filter relies on it to avoid
    # naming private repos in a public repo's review.
    try:
        _app_db.set_repo_visibility(owner, repo, is_private, platform=platform)
    except sqlite3.OperationalError as exc:
        logger.debug("set_repo_visibility failed (ignored): %s", exc)

    repo_record = _app_db.get_repo(owner, repo, platform=platform)
    is_indexed = bool(repo_record and repo_record.status == "ready")

    logger.info("Reviewing %s (indexed=%s)", pr_url, is_indexed)
    result = await run_job(
        provider,
        platform=platform,
        owner=owner,
        repo=repo,
        number=number,
        pr_url=pr_url,
        pr_title=pr_title,
        bot_name=bot_name,
        on_skip=on_skip,
        make_engine=lambda: build_engine(
            provider, bot_name, config=config, repo=(owner, repo, platform)
        ),
    )
    if result is None:
        return

    # The walkthrough comment already carries the "more accurate after indexing"
    # nudge for unindexed repos, so we don't post a separate note here — that
    # would repeat on every push.

    logger.info("Review complete for %s", pr_url)
    await dispatch_completed(result, repo_full, pr_url, number)


async def run_pr_command(
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    question: str,
    actor: str,
    bot_name: str,
    platform: str = "github",
    pr_title: str = "",
    user_id: int | str | None = None,
    on_skip: SkipCallback = noop_skip,
) -> None:
    """Platform-neutral handler for an @-mention command on a PR/MR.

    Dispatches help / review / review-rest / free-form Q&A through the provider
    and engine. Shared by the GitHub and GitLab comment handlers.
    """
    config = load_config()

    command = classify_command(question, [])
    if command not in {"review", "review_rest"} and local_only():
        return  # the answer could not be posted, so no model call either
    lookup_errors: list[Exception] = []
    if not await is_command_allowed(
        config,
        command,
        actor,
        provider=provider,
        owner=owner,
        repo=repo,
        user_id=user_id,
        on_error=lookup_errors.append,
    ):
        if command not in {"review", "review_rest"}:
            return
        if lookup_errors:
            record_permission_failure(
                platform=platform,
                owner=owner,
                repo=repo,
                number=number,
                pr_url=pr_url,
                command=command,
                exc=lookup_errors[0],
            )
            why = "Could not check whether this command is allowed."
        else:
            on_skip(SkipReason.DENIED)
            why = SkipReason.DENIED.value[1]
        await _skip_check(provider, pr_url, platform, why)
        return

    # Pause/resume/reject have dedicated handlers; never fall through to a
    # paid free-form answer if one is misrouted here.
    if command not in {"review", "review_rest", "help", "ask"}:
        logger.warning("Command %r cannot run through run_pr_command", command)
        return

    if command == "help":
        pr_info_for_help = await provider.get_pr_info(pr_url)
        await provider.post_comment(pr_info_for_help, _help_message(bot_name))
        logger.info("Help requested on %s by @%s", pr_url, actor)
        return

    if command in {"review", "review_rest"}:
        only_paths: set[str] | None = None
        if command == "review_rest":
            from mira.dashboard.api import _app_db

            progress = _app_db.get_pr_review_progress(owner, repo, number, platform=platform)
            if not progress or not progress.skipped_paths:
                on_skip(SkipReason.NO_REMAINING)
                pr_info_for_reply = await provider.get_pr_info(pr_url)
                await provider.post_comment(
                    pr_info_for_reply,
                    f"> @{actor}: nothing left to review — every file in this "
                    "PR has already been covered. 🎉",
                )
                await publish_skip_check(
                    provider, pr_info_for_reply, SkipReason.NO_REMAINING.value[1]
                )
                return
            only_paths = set(progress.skipped_paths)
            logger.info("review-rest on %s by @%s — %d file(s)", pr_url, actor, len(only_paths))
        else:
            logger.info("Re-review triggered for %s by @%s", pr_url, actor)
        await run_job(
            provider,
            platform=platform,
            owner=owner,
            repo=repo,
            number=number,
            pr_url=pr_url,
            pr_title=pr_title,
            bot_name=bot_name,
            kind=command,
            on_skip=on_skip,
            actor=actor,
            make_engine=lambda: build_engine(
                provider,
                bot_name,
                config=config,
                only_paths=only_paths,
                repo=(owner, repo, platform),
            ),
        )
        return

    pr_info = None
    try:
        blocked, pr_info = await check_pr(
            config,
            provider,
            platform=platform,
            owner=owner,
            repo=repo,
            pr_url=pr_url,
            actor=actor,
        )
        if blocked:
            await record_policy_skip(
                provider,
                pr_info,
                blocked,
                platform=platform,
                owner=owner,
                repo=repo,
                number=number,
                pr_url=pr_url,
                kind=command,
            )
            return
        llm = create_llm(llm_config_for("review", config.llm))
        pr_info = pr_info or await provider.get_pr_info(pr_url)
        diff_text = await provider.get_pr_diff(pr_info)
        messages = build_conversation_prompt(
            question=question,
            diff_text=diff_text,
            pr_title=pr_info.title,
            pr_description=pr_info.description,
            custom_instructions=config.review.custom_instructions,
        )
        response = await llm.complete(messages, json_mode=False)
        await provider.post_comment(pr_info, f"> @{actor} asked: {question}\n\n{response}")
        logger.info("Replied to comment on %s", pr_url)
    except Exception as exc:
        logger.error("Could not answer the question on %s: %s", pr_url, redact(str(exc)))
        why = (
            usage_limit_notice(exc).replace(
                "Review paused: usage limit reached, continues automatically after",
                "the usage limit is reached, please ask again after",
            )
            if isinstance(exc, UsageLimitError)
            else f"something went wrong ({type(exc).__name__}), please try again"
        )
        target = pr_info or PRInfo("", "", "", "", pr_url, number, owner, repo, platform=platform)
        try:
            await provider.post_comment(target, f"> @{actor}: I couldn't answer that: {why}.")
        except Exception as post_exc:
            logger.warning("Could not report on %s: %s", pr_url, redact(str(post_exc)))


async def run_thread_reply(
    provider: Any,
    pr_info: Any,
    human_reply: str,
    comment_id: int,
    *,
    original_suggestion: str = "",
    thread_id: str | None = None,
    comment_node_id: str | None = None,
    comment_path: str = "",
    comment_line: int = 0,
    actor: str = "",
    bot_name: str = DEFAULT_MENTION,
    platform: str = "github",
    user_id: int | str | None = None,
) -> None:
    """Platform-neutral free-form thread reply with intent classification.

    The LLM classifies the human's message and we respond accordingly:
    ``disagreement`` → reply + resolve the thread + record a ``rejected``
    feedback signal (same learning signal as an explicit reject); ``question``
    → answer, leave open; ``agreement`` / ``other`` → acknowledge, leave open.
    """
    if local_only():
        return
    config = load_config()
    if not await is_command_allowed(
        config,
        "ask",
        actor,
        provider=provider,
        owner=pr_info.owner,
        repo=pr_info.repo,
        user_id=user_id,
    ):
        return
    blocked, full_info = await check_pr(
        config,
        provider,
        platform=platform,
        owner=pr_info.owner,
        repo=pr_info.repo,
        pr_url=pr_info.url,
        actor=actor,
        pr_info=pr_info,
    )
    if blocked:
        logger.info("Thread reply on %s skipped: %s", pr_info.url, blocked.code)
        if platform == "github" and full_info is not None:
            await publish_skip_check(provider, full_info, blocked.reason)
        return
    llm = create_llm(llm_config_for("indexing", config.llm))
    prompt = _THREAD_REPLY_TEMPLATE.render(
        user_reply=human_reply or "(empty)",
        original_suggestion=original_suggestion,
    )
    # Tool calling forces a schema-valid result — more reliable than parsing
    # free-form JSON. The provider's tenacity decorator retries transient fails.
    try:
        raw = await llm.complete_with_tools(
            messages=with_operator_instructions(
                [{"role": "user", "content": prompt}], config.review.custom_instructions
            ),
            tools=[SUBMIT_THREAD_REPLY_TOOL],
            temperature=0.0,
        )
        data = json.loads(strip_think_blocks(strip_code_fences(raw))) if raw else {}
    except Exception as exc:
        logger.warning("Free-form thread reply LLM call failed: %s", exc)
        return

    intent = str(data.get("intent", "other")).lower()
    reply_text = str(data.get("reply", "")).strip()
    if not reply_text:
        logger.warning("Free-form thread reply: empty reply (intent=%s). Skipping.", intent)
        return

    try:
        await provider.reply_to_review_comment(pr_info, comment_id, reply_text)
    except Exception as exc:
        logger.warning("Failed to post thread reply: %s", exc)
        return

    # A free-form disagreement is an implicit ``reject``: resolving the thread
    # and recording feedback must honour the reject policy, not just ``ask``.
    if intent == "disagreement" and await is_command_allowed(
        config,
        "reject",
        actor,
        provider=provider,
        owner=pr_info.owner,
        repo=pr_info.repo,
        user_id=user_id,
    ):
        try:
            tid = thread_id
            if tid is None and comment_node_id:
                tid = await provider.get_thread_id_for_comment(comment_node_id, pr_info)
            if tid:
                await provider.resolve_threads(pr_info, [tid])
        except Exception as exc:
            logger.warning("Failed to resolve disagreement thread: %s", exc)
        try:
            store = _open_store(pr_info.owner, pr_info.repo, platform)
            try:
                store.record_feedback(
                    pr_number=pr_info.number,
                    pr_url=pr_info.url,
                    comment_path=comment_path,
                    comment_line=comment_line,
                    comment_category="",
                    comment_severity="",
                    comment_title="",
                    signal="rejected",
                    actor=actor,
                )
            finally:
                store.close()
        except Exception as fb_err:
            logger.debug("Failed to record disagreement feedback: %s", fb_err)

    logger.info("Thread reply (%s) on %s: %s", intent, pr_info.url, reply_text[:80])


async def run_pr_merged_learning(
    provider: Any,
    pr_info: Any,
    bot_name: str,
    merged_by: str,
    platform: str = "github",
) -> None:
    """Platform-neutral merge-time learning: record accept/reject + human-review
    signals and synthesize rules. Shared by GitHub and GitLab."""
    from mira.providers.formatting import parse_bot_comment_metadata

    owner, repo, number, pr_url = pr_info.owner, pr_info.repo, pr_info.number, pr_info.url
    store = _open_store(owner, repo, platform)
    accepted = 0
    human_recorded = 0
    deterministic_rules = 0
    llm_rules = 0
    try:
        existing = store.list_feedback(limit=2000)
        if any(
            e.signal in ("accepted", "human_review") and e.pr_number == number for e in existing
        ):
            logger.info("PR %s already processed for merge-time learning", pr_url)
            return
        rejected_locations = {
            (e.comment_path, e.comment_line)
            for e in existing
            if e.signal == "rejected" and e.pr_number == number
        }

        try:
            bot_threads = await provider.get_all_bot_threads(pr_info)
        except Exception as exc:
            logger.warning("Failed to fetch bot threads for %s: %s", pr_url, exc)
            bot_threads = []

        bot_events: list[dict] = []
        for thread in bot_threads:
            if (thread.path, thread.line) in rejected_locations:
                continue
            meta = parse_bot_comment_metadata(thread.body)
            if not meta["category"]:
                continue
            bot_events.append(
                {
                    "pr_number": number,
                    "pr_url": pr_url,
                    "comment_path": thread.path,
                    "comment_line": thread.line,
                    "comment_category": meta["category"],
                    "comment_severity": meta["severity"],
                    "comment_title": meta["title"],
                    "signal": "accepted",
                    "actor": merged_by,
                    "pr_author": pr_info.author,
                }
            )

        try:
            human_comments = await provider.get_human_review_comments(pr_info, bot_name)
        except Exception as exc:
            logger.warning("Failed to fetch human review comments for %s: %s", pr_url, exc)
            human_comments = []

        human_events: list[dict] = []
        for hc in human_comments:
            body = (hc.body or "").strip()
            if not body:
                continue
            human_events.append(
                {
                    "pr_number": number,
                    "pr_url": pr_url,
                    "comment_path": hc.path,
                    "comment_line": hc.line,
                    "comment_category": "human_review",
                    "comment_severity": "",
                    "comment_title": body[:2000],
                    "signal": "human_review",
                    "actor": hc.author,
                    "pr_author": pr_info.author,
                }
            )

        if bot_events:
            store.record_bulk_feedback(bot_events)
            accepted = len(bot_events)
        if human_events:
            store.record_bulk_feedback(human_events)
            human_recorded = len(human_events)

        from mira.analysis.feedback import synthesize_from_human_reviews, synthesize_rules

        deterministic_rules = synthesize_rules(store)

        if human_recorded > 0:
            try:
                config = load_config()
                from mira.dashboard.models_config import llm_config_for

                # The other learning above needs no model and always runs.
                blocked, _ = await check_pr(
                    config,
                    provider,
                    platform=platform,
                    owner=owner,
                    repo=repo,
                    pr_url=pr_url,
                    pr_info=pr_info,
                )
                if blocked:
                    logger.info("Rule synthesis on %s skipped: %s", pr_url, blocked.code)
                else:
                    indexing_llm = create_llm(llm_config_for("indexing", config.llm))
                    llm_rules = await synthesize_from_human_reviews(
                        store,
                        indexing_llm,
                        include_author_metadata=config.llm.include_author_metadata,
                        only_pr_author=only_author(config),
                    )
            except Exception as exc:
                logger.warning("LLM rule synthesis failed for %s: %s", pr_url, exc)
    finally:
        store.close()

    logger.info(
        "PR merged %s: recorded %d accepted + %d human review events; "
        "upserted %d deterministic + %d LLM rules",
        pr_url,
        accepted,
        human_recorded,
        deterministic_rules,
        llm_rules,
    )
