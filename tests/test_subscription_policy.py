from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.claude_code import policy
from mira.claude_code.policy import claude_allowed
from mira.config import MiraConfig
from mira.platforms import handlers, review_jobs
from mira.platforms.review_jobs import register_provider_factory, resume_once, run_job
from tests.review_fakes import URL, check, make_db, make_info, make_provider


def config(auth="subscription", account="Owner", provider="claude-cli", engine="builtin"):
    result = MiraConfig()
    result.claude.auth_mode = auth
    result.claude.account = account
    result.llm.provider = provider
    result.review.engine = engine
    return result


@pytest.fixture
def db(tmp_path, monkeypatch):
    return make_db(tmp_path, monkeypatch)


def use(monkeypatch, value: MiraConfig) -> MiraConfig:
    monkeypatch.setattr(review_jobs, "load_config", lambda: value)
    monkeypatch.setattr(handlers, "load_config", lambda: value)
    monkeypatch.setattr(handlers, "is_command_allowed", AsyncMock(return_value=True))
    return value


@pytest.fixture
def llm(monkeypatch):
    fake = MagicMock()
    fake.complete = AsyncMock(return_value="answer")
    fake.complete_with_tools = AsyncMock(
        return_value=json.dumps({"intent": "question", "reply": "because"})
    )
    create = MagicMock(return_value=fake)
    monkeypatch.setattr(handlers, "create_llm", create)
    return create


@pytest.mark.parametrize(
    ("auth", "account", "author", "actor", "allowed"),
    [
        ("subscription", "Owner", "owner", None, True),
        ("subscription", "Owner", "OWNER", "owner", True),
        ("subscription", "Owner", "other", None, False),
        ("subscription", "Owner", "owner", "other", False),
        ("subscription", "Owner", "other", "owner", False),
        ("subscription", "Owner", "owner", "", False),
        ("subscription", "Owner", "", None, False),
        ("subscription", "", "owner", None, False),
        ("api_key", "", "other", "another", True),
    ],
)
def test_claude_allowed(auth, account, author, actor, allowed):
    result, reason = claude_allowed(auth, account, author, actor)
    assert result is allowed and bool(reason) is not allowed


@pytest.mark.parametrize(
    ("provider", "engine", "repo", "used"),
    [
        ("openrouter", "builtin", "", False),
        ("claude-cli", "builtin", "", True),
        ("openrouter", "claude_code", "", True),
        ("openrouter", "builtin", "claude_code", True),
        ("openrouter", "claude_code", "builtin", False),
    ],
)
def test_when_claude_is_used(db, provider, engine, repo, used):
    db.set_repo_review_engine("acme", "app", repo)
    value = config(provider=provider, engine=engine)
    assert policy.claude_is_used(value, "acme", "app") is used


async def review(provider, make_engine, platform="github", **kwargs):
    return await run_job(
        provider,
        platform=platform,
        owner="acme",
        repo="app",
        number=1,
        pr_url=URL,
        bot_name="my-bot",
        make_engine=make_engine,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("account", "platform", "code"),
    [
        ("Owner", "github", "subscription_author"),
        ("", "github", "subscription_account_missing"),
        # The same login on another host is not the account.
        ("dev", "gitlab", "subscription_author"),
    ],
)
async def test_a_blocked_review_is_a_skipped_row_and_a_neutral_check(
    db, monkeypatch, account, platform, code
):
    use(monkeypatch, config(account=account))
    provider, engine = make_provider(), MagicMock()
    assert await review(provider, engine, platform=platform) is None

    engine.assert_not_called()
    [row] = db.list_review_jobs()[0]
    assert (row.state, row.reason_code, row.author) == ("skipped", code, "dev")
    provider.post_comment.assert_not_awaited()
    if platform == "github":
        assert check(provider) == ("neutral", row.reason)


async def test_the_account_owner_is_reviewed(db, monkeypatch):
    use(monkeypatch, config(account="DEV"))
    engine = MagicMock()
    engine.return_value.review_pr = AsyncMock(side_effect=RuntimeError("ran"))
    await review(make_provider(), engine)
    engine.assert_called_once()


async def test_an_unknown_author_is_not_reviewed(db, monkeypatch):
    use(monkeypatch, config())
    provider, engine = make_provider(), MagicMock()
    provider.get_pr_info = AsyncMock(side_effect=RuntimeError("down"))
    await review(provider, engine)
    engine.assert_not_called()
    assert db.list_review_jobs()[0][0].state == "failed"


async def test_a_resumed_job_is_checked_again(db, monkeypatch):
    use(monkeypatch, config())
    provider = make_provider()
    register_provider_factory("github", lambda owner, repo: provider)
    built = MagicMock()
    monkeypatch.setattr(handlers, "build_engine", built)
    row = db.create_review_job(
        platform="github",
        owner="acme",
        repo="app",
        pr_number=1,
        pr_url=URL,
        kind="review",
        state="paused",
        resume_at=1.0,
    )
    assert await resume_once("my-bot") == 1
    built.assert_not_called()
    row = db.get_review_job(row.id)
    assert (row.state, row.reason_code) == ("skipped", "subscription_author")
    assert len(db.list_review_jobs()[0]) == 1


async def command(provider, text, actor):
    await handlers.run_pr_command(provider, "acme", "app", 1, URL, text, actor, "my-bot")


@pytest.mark.parametrize("text", ["review", "what does this do?"])
@pytest.mark.parametrize(("author", "actor"), [("owner", "other"), ("other", "owner")])
async def test_commands_need_the_author_and_the_commenter(
    db, monkeypatch, llm, text, author, actor
):
    use(monkeypatch, config())
    built = MagicMock()
    monkeypatch.setattr(handlers, "build_engine", built)
    provider = make_provider(info=make_info(author=author))
    await command(provider, text, actor)

    built.assert_not_called()
    llm.assert_not_called()
    provider.post_comment.assert_not_awaited()
    [row] = db.list_review_jobs()[0]
    assert (row.state, row.reason_code) == ("skipped", "subscription_author")
    assert check(provider)[0] == "neutral"


async def test_the_owner_may_ask(db, monkeypatch, llm):
    use(monkeypatch, config())
    provider = make_provider(info=make_info(author="owner"))
    await command(provider, "why?", "Owner")
    provider.post_comment.assert_awaited_once()


@pytest.mark.parametrize(("actor", "replies"), [("owner", 1), ("other", 0)])
async def test_thread_replies(db, monkeypatch, llm, actor, replies):
    use(monkeypatch, config())
    provider = make_provider(info=make_info(author="owner"))
    provider.reply_to_review_comment = AsyncMock()
    webhook_info = make_info(author="", head_sha="")
    await handlers.run_thread_reply(provider, webhook_info, "why?", 5, actor=actor)
    assert llm.call_count == replies
    assert provider.reply_to_review_comment.await_count == replies


@pytest.mark.parametrize(("author", "synthesised"), [("owner", True), ("other", False)])
async def test_merge_learning(db, monkeypatch, llm, author, synthesised):
    from mira.analysis import feedback
    from mira.models import HumanReviewComment

    use(monkeypatch, config())
    synthesis = AsyncMock(return_value=0)
    monkeypatch.setattr(feedback, "synthesize_from_human_reviews", synthesis)
    provider = make_provider()
    provider.get_human_review_comments = AsyncMock(
        return_value=[HumanReviewComment(path="app.py", line=1, body="nit", author="x")]
    )
    await handlers.run_pr_merged_learning(provider, make_info(author=author), "my-bot", "m")
    assert synthesis.await_count == int(synthesised)


async def test_api_key_mode_needs_no_lookup(db, monkeypatch):
    use(monkeypatch, config(auth="api_key", account=""))
    provider = make_provider()
    engine = MagicMock()
    engine.return_value.review_pr = AsyncMock(side_effect=RuntimeError("ran"))
    await review(provider, engine)
    engine.assert_called_once()
    provider.get_pr_info.assert_not_awaited()


async def test_failed_author_lookup_reaches_the_thread_reply_caller(db, monkeypatch, llm):
    # The caller releases the event claim, so the reply is not silently dropped.
    use(monkeypatch, config())
    provider = make_provider()
    provider.get_pr_info.side_effect = RuntimeError("down")
    webhook_info = make_info(author="", head_sha="")
    with pytest.raises(RuntimeError):
        await handlers.run_thread_reply(provider, webhook_info, "why?", 5, actor="owner")
    llm.assert_not_called()
