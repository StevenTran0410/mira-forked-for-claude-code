"""Credentials inside exception texts never reach the PR, the API, webhooks or logs."""

from __future__ import annotations

import logging
from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest

from mira.exceptions import LLMError, ProviderError
from mira.platforms.review_jobs import run_job
from mira.redact import install_log_scrubber
from tests.review_fakes import URL, make_db, make_engine, make_llm, make_provider

# (text in an exception, the part that must not survive)
SECRETS = [
    ("ghs_abcdefghij1234567890", "abcdefghij1234"),
    ("sk-ant-api03-abc_DEF-123", "api03"),
    ("sk-proj-Zz9aaaaaaaaaaaaa", "Zz9aaaa"),
    ("glpat-AbCdEf123456789012", "AbCdEf1234"),
    ("ATATT3xFfGF0abcdefgh=1234", "3xFfGF0"),
    ("Authorization: token 0123456789abcdef0123456789abcdef01234567", "0123456789abcdef"),
    ("eyJhbGciOi.eyJpc3MiOiIx.c2lnbmF0dXJl", "c2lnbmF0"),
    ("Basic dXNlcjpodW50ZXIyMTIz", "dXNlcjpo"),
    ("https://host.invalid/api?private_token=hunter2secret&x=1", "hunter2secret"),
    ("https://user:hunter2secret@host.invalid/x", "hunter2secret"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("secret", "part"), SECRETS)
@pytest.mark.parametrize("where", ["fetch", "model", "placeholder"])
async def test_no_secret_leaves_the_process(tmp_path, monkeypatch, caplog, secret, part, where):
    install_log_scrubber()  # the server does this at start
    db = make_db(tmp_path, monkeypatch)
    events = AsyncMock()
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", events)
    provider, llm = make_provider(), make_llm()
    engine = make_engine(provider, llm)
    if where == "fetch":
        provider.get_pr_diff.side_effect = ProviderError(f"GET failed: {secret}")
    elif where == "model":
        engine._review_diff_internal = AsyncMock(
            side_effect=LLMError("completion_failed", model="m", error=secret)
        )
    else:
        provider.post_comment.side_effect = ProviderError(f"POST failed: {secret}")
        provider.get_pr_diff.side_effect = RuntimeError(secret)
    caplog.set_level(logging.DEBUG)

    await run_job(
        provider,
        platform="github",
        owner="acme",
        repo="app",
        number=1,
        pr_url=URL,
        bot_name="my-bot",
        make_engine=lambda: engine,
    )

    [job] = db.list_review_jobs()[0]
    for text in (
        "\n".join(provider.comments),
        str(asdict(job)),
        str(events.await_args_list),
        str(provider.finish_check_run.await_args_list),
        caplog.text,
    ):
        assert part not in text
    assert job.state == "failed"
