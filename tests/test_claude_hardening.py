"""Attacks on the checkout, the subscription rule and what gets posted."""

from __future__ import annotations

import asyncio
import gzip
import tarfile
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from mira.analysis import feedback
from mira.claude_code import checkout as co
from mira.claude_code import pause
from mira.claude_code.cli import LocalRunner
from mira.claude_code.outgoing import clean_text, clean_value
from mira.claude_code.types import ClaudeRequest
from mira.cli import main
from mira.config import ClaudeConfig, LLMConfig, MiraConfig
from mira.exceptions import LLMError
from mira.llm.claude_cli import ClaudeCLIProvider
from mira.models import OpenPRRef
from tests.checkout_fakes import entry, tarball, transport
from tests.review_fakes import URL, make_db, make_engine, make_info, make_provider

SHA = "a" * 40


def open_checkout(tmp_path, blob: bytes):
    return co.checkout("tok", "acme", "app", SHA, str(tmp_path / "co"), transport=transport(blob))


async def refused(tmp_path, blob: bytes) -> None:
    with pytest.raises(LLMError) as error:
        async with open_checkout(tmp_path, blob):
            pytest.fail("must not open")
    assert error.value.code == "claude_checkout_failed"
    assert list((tmp_path / "co").iterdir()) == []


async def test_a_very_deep_path_is_left_out(tmp_path):
    blob = tarball(entry("a/" * 1100 + "f"), entry("ok"))
    async with open_checkout(tmp_path, blob) as result:
        assert [p.name for p in result.path.iterdir()] == ["ok"]
    assert list((tmp_path / "co").iterdir()) == []


async def test_chained_long_name_headers_fail_cleanly(tmp_path):
    info = tarfile.TarInfo("././@LongLink")
    info.type, info.size = tarfile.GNUTYPE_LONGNAME, 2
    header = info.tobuf(tarfile.GNU_FORMAT) + b"x\0".ljust(512, b"\0")
    await refused(tmp_path, gzip.compress(header * 5000 + b"\0" * 1024))


@pytest.mark.parametrize("cut", ["gzip_trailer", "between_members"])
async def test_a_truncated_archive_is_refused(tmp_path, cut):
    blob = tarball(entry("a", "a" * 512), entry("b"))
    short = gzip.compress(gzip.decompress(blob)[:1024])[:-8]
    blob = blob[:-6] if cut == "gzip_trailer" else short
    await refused(tmp_path, blob)


async def test_data_that_is_not_a_file_counts_towards_the_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(co, "MAX_TOTAL_BYTES", 1024)
    monkeypatch.setattr(co, "_MAX_HEADER_BYTES", 64 * 1024)
    info = tarfile.TarInfo("top/a")
    info.pax_headers = {"comment": "A" * (1 << 20)}
    header_bomb = info.tobuf(tarfile.PAX_FORMAT) + b"\0" * 1024
    await refused(tmp_path, gzip.compress(header_bomb))


async def test_a_second_cancel_leaves_nothing_behind(tmp_path, monkeypatch):
    real = co.shutil.copyfileobj

    def slow(source, target):
        time.sleep(0.3)
        real(source, target)

    monkeypatch.setattr(co.shutil, "copyfileobj", slow)

    async def go():
        async with open_checkout(tmp_path, tarball(*[entry(f"f{i}") for i in range(20)])):
            pytest.fail("must not open")

    task = asyncio.create_task(go())
    await asyncio.sleep(0.4)
    task.cancel()
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.5)
    assert list((tmp_path / "co").iterdir()) == []


# ── the runner's own auth mode ──


@pytest.mark.parametrize(
    ("server", "runner"), [("api_key", "subscription"), ("subscription", "api_key")]
)
async def test_an_auth_mode_mismatch_starts_no_process(
    fake_claude, tmp_path, monkeypatch, server, runner
):
    monkeypatch.setattr(pause, "_db", lambda: None)
    monkeypatch.setattr(pause, "_memory", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    provider = ClaudeCLIProvider(
        LLMConfig(model="sonnet"),
        ClaudeConfig(auth_mode=server),
        LocalRunner(fake_claude.command, str(tmp_path), auth_mode=runner),
    )
    with pytest.raises(LLMError) as error:
        await provider.complete([{"role": "user", "content": "hi"}], json_mode=False)
    assert error.value.code == "claude_auth_mode_mismatch"
    assert fake_claude.calls() == []


async def test_the_expected_auth_mode_reaches_a_remote_runner(fake_claude, tmp_path):
    from fastapi.testclient import TestClient

    from mira.claude_code.runner_server import create_runner_app

    app = create_runner_app(
        "s" * 32, LocalRunner(fake_claude.command, str(tmp_path), auth_mode="subscription")
    )
    job = ClaudeRequest(prompt="hi", model="sonnet", auth_mode="api_key")
    response = TestClient(app).post(
        "/run", json=job.model_dump(), headers={"Authorization": "Bearer " + "s" * 32}
    )
    assert response.json()["code"] == "claude_auth_mode_mismatch"
    assert fake_claude.calls() == []


# ── the subscription rule ──


def subscription(account="Owner", provider="claude-cli") -> MiraConfig:
    config = MiraConfig()
    config.claude.account = account
    config.llm.provider = provider
    return config


@pytest.mark.parametrize("account", ["Owner", ""])
def test_cli_review_of_someone_elses_pr_is_refused(tmp_path, monkeypatch, account):
    make_db(tmp_path, monkeypatch)
    provider = make_provider(info=make_info(author="other"))
    monkeypatch.setattr("mira.cli.load_config", lambda *a, **k: subscription(account))
    monkeypatch.setattr("mira.providers.create_provider", lambda *a: provider)
    llm = MagicMock()
    monkeypatch.setattr("mira.cli.create_llm", lambda _: llm)

    result = CliRunner().invoke(main, ["review", "--pr", URL, "--token", "t", "--dry-run"])

    assert result.exit_code == 1
    assert "personal subscription" in result.output
    provider.get_pr_diff.assert_not_awaited()
    assert llm.method_calls == []


@pytest.mark.parametrize(
    ("auth", "provider", "read"),
    [
        ("subscription", "claude-cli", ["owner"]),
        ("api_key", "claude-cli", ["other", "owner"]),
        ("subscription", "openai", ["other", "owner"]),
    ],
)
async def test_overlap_shows_claude_only_the_owners_pull_requests(
    tmp_path, monkeypatch, auth, provider, read
):
    make_db(tmp_path, monkeypatch)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    refs = [
        OpenPRRef(number=n, url=f"url{n}", title="same title", author=who, body="", head_sha="x")
        for n, who in ((2, "other"), (3, "owner"))
    ]
    source = make_provider()
    source.list_open_prs = AsyncMock(return_value=refs)
    source.get_pr_files = AsyncMock(return_value=["app.py"])
    detect = AsyncMock(return_value=[])
    monkeypatch.setattr("mira.core.overlap.detect_overlaps", detect)
    engine = make_engine(source)
    engine.config.claude.auth_mode = auth
    engine.config.claude.account = "Owner"
    engine.config.llm.provider = provider
    engine.config.review.overlap.enabled = True
    diff = "--- /dev/null\n+++ b/app.py\n@@ -0,0 +1 @@\n+x = 1\n"

    await engine._detect_overlaps_safe(make_info(author="owner"), diff)

    assert sorted(c.author for c in detect.await_args.kwargs["candidates"]) == read


async def test_rule_synthesis_reads_only_the_named_authors_pull_requests():
    def event(author, body):
        return MagicMock(
            signal="human_review", pr_author=author, comment_title=body, comment_path="a",
            comment_line=1, actor="r",
        )  # fmt: skip

    store = MagicMock()
    store.list_feedback.return_value = [
        event("owner", "mine one"),
        event("Owner", "mine two"),
        event("other", "THEIRS"),
    ]
    llm = MagicMock()
    llm.complete = AsyncMock(return_value='{"rules": []}')

    await feedback.synthesize_from_human_reviews(store, llm, only_pr_author="owner")

    prompt = llm.complete.await_args.kwargs["messages"][0]["content"]
    assert "mine one" in prompt and "mine two" in prompt and "THEIRS" not in prompt


# ── what gets posted ──


@pytest.mark.parametrize(
    "text",
    [
        "![x](https://evil.example/?d=1)",
        "![x][r]\n\n[r]: https://evil.example/",
        '<img src="https://evil.example/?d=1">',
        '<IMG\nsrc="https://evil.example/">',
        '<picture><source srcset="https://evil.example/"></picture>',
        "- `a\n- ![x](https://evil.example/) `",
        "``` a`b\n![x](https://evil.example/)\n```",
        "<div>\n```\n<img src=https://evil.example/>\n```",
        "- ```\n  ```\n![x](https://evil.example/)\n  ```",
    ],
)
def test_nothing_that_loads_by_itself_survives(text):
    cleaned = clean_text(text)
    assert "![" not in cleaned
    assert not any(tag in cleaned.lower() for tag in ("<img", "<picture", "<source"))


@pytest.mark.parametrize(
    "text",
    ["- `a\n- @team `", "```\n```~\n```\n@team\n```", "see.@team", "_@team_"],
)
def test_mentions_cannot_hide_in_something_that_only_looks_like_code(text):
    assert "@team" not in clean_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "<!-- mira-walkthrough -->",
        "`<!-- mira-walkthrough -->`",
        "```\n<!-- mira-pr-summary-end -->\n```",
    ],
)
def test_our_hidden_markers_cannot_be_forged(text):
    assert "<!-- mira-" not in clean_text(text)
    assert "<!-- mira-" not in clean_value({"suggestion": text})["suggestion"]


def test_control_characters_long_bodies_and_paths():
    assert clean_text("a\x00b\x1b[31m\tc\n") == "ab[31m\tc\n"
    assert clean_value({"suggestion": "a\x00\r\nb"})["suggestion"] == "a\nb"
    assert len(clean_value({"body": "x" * 100_000})["body"]) <= 20_001
    assert "![" not in clean_value({"path": "a`![x](https://evil.example/)`"})["path"]
    # A bare carriage return ends a line in Markdown, so it could close a fence.
    assert "@team" not in clean_value({"suggestion": "x\r```\r@team"})["suggestion"]
