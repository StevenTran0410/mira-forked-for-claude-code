"""A failure or usage limit injected at every step of a review stays visible."""

from __future__ import annotations

import json
import time
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from mira.core import engine as engine_module
from mira.core.chunker import ReviewChunk
from mira.core.engine import ReviewEngine
from mira.exceptions import LLMError, ProviderError, UsageLimitError
from mira.index.store import IndexStore
from mira.models import BotThreadRecord, UnresolvedThread
from mira.platforms import handlers, review_jobs
from mira.platforms.review_jobs import register_provider_factory, resume_once, run_job
from tests.review_fakes import (
    DIFF,
    URL,
    check,
    make_db,
    make_engine,
    make_info,
    make_llm,
    make_provider,
)

TWO_FILES = "".join(
    f"diff --git a/{name} b/{name}\nnew file mode 100644\n{DIFF.replace('app.py', name)}"
    for name in ("app.py", "b.py")
)
ERROR = ProviderError("boom")
MODEL_ERROR = LLMError("completion_failed", model="m", error="x")


class Rig:
    """Every optional pass on, one fake model per purpose."""

    def __init__(self, db, monkeypatch):
        self.db = db
        self.monkeypatch = monkeypatch
        self.provider = make_provider(diff=TWO_FILES)
        self.provider.get_pr_description = AsyncMock(return_value="")
        self.provider.update_pr_description = AsyncMock()
        self.provider.get_file_content = AsyncMock(return_value="first = 1\n")
        thread = UnresolvedThread(thread_id="T1", path="app.py", line=1, body="**Old**")
        self.provider.get_unresolved_bot_threads = AsyncMock(return_value=[thread])
        self.llm, self.indexing, self.security = make_llm(), make_llm(), make_llm()
        self.llm.complete = AsyncMock(
            return_value=json.dumps({"results": [{"id": "T1", "fixed": True}]})
        )
        self.indexing.complete = AsyncMock(return_value="Looks fine.")
        self.indexing.complete_with_tools = AsyncMock(return_value="{}")
        self.security.complete_with_tools = AsyncMock(return_value='{"comments": []}')
        self.walkthrough = True

    def engine(self) -> ReviewEngine:
        base = make_engine(
            self.provider,
            self.llm,
            walkthrough=self.walkthrough,
            security_pass=True,
            self_critique=True,
            include_summary=True,
            auto_resolve_conversations=True,
            pr_summary="append",
            code_context=False,
        )
        return ReviewEngine(
            base.config,
            self.llm,
            self.provider,
            bot_name="my-bot",
            indexing_llm=self.indexing,
            security_llm=self.security,
        )

    async def run(self):
        return await run_job(
            self.provider,
            platform="github",
            owner="acme",
            repo="app",
            number=1,
            pr_url=URL,
            bot_name="my-bot",
            make_engine=self.engine,
        )

    def job(self):
        jobs, total = self.db.list_review_jobs()
        assert total == 1
        return jobs[0]

    def two_chunks(self):
        self.monkeypatch.setattr(
            engine_module,
            "chunk_files",
            lambda files, **_: [ReviewChunk(files=[f]) for f in files],
        )

    def second_round(self):
        record = BotThreadRecord(
            thread_id="T1", path="app.py", line=1, body="**Old**", is_resolved=True
        )
        self.provider.get_all_bot_threads.return_value = [record]
        self.db.set_last_reviewed_sha("acme", "app", 1, "b" * 40)
        self.provider.get_compare_diff = AsyncMock(return_value=TWO_FILES)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())
    monkeypatch.setattr(review_jobs, "_provider_factories", {})
    return Rig(make_db(tmp_path, monkeypatch), monkeypatch)


def token(r):
    for name in ("get_pr_info", "find_bot_comment", "post_comment", "start_check_run"):
        getattr(r.provider, name).side_effect = ProviderError("cannot mint token")


def pr_info(r):
    r.provider.get_pr_info.side_effect = ERROR


def thread_fetch(r):
    r.provider.get_all_bot_threads.side_effect = ERROR
    r.provider.get_unresolved_bot_threads.side_effect = ERROR


def diff(r):
    r.provider.get_pr_diff.side_effect = ERROR


def placeholder(r):
    post = r.provider.post_comment.side_effect
    calls = []

    async def fail_first(info, body):
        calls.append(body)
        if len(calls) == 1:
            raise ERROR
        await post(info, body)

    r.provider.post_comment.side_effect = fail_first


def compare_diff(r):
    r.second_round()
    r.provider.get_compare_diff.side_effect = ERROR


def walkthrough(r):
    r.llm.walkthrough.side_effect = MODEL_ERROR


def one_chunk(r):
    r.two_chunks()
    r.llm.review.side_effect = [r.llm.review.return_value, MODEL_ERROR]


def every_chunk(r):
    r.llm.review.side_effect = MODEL_ERROR


def every_chunk_unannounced(r):
    every_chunk(r)
    r.walkthrough = False
    placeholder(r)


def security(r):
    r.security.complete_with_tools.side_effect = MODEL_ERROR


def critique(r):
    r.indexing.complete_with_tools.side_effect = MODEL_ERROR


def summary(r):
    r.indexing.complete.side_effect = MODEL_ERROR


def pr_description(r):
    r.provider.update_pr_description.side_effect = ERROR


def post_walkthrough(r):
    update = r.provider.update_comment.side_effect

    async def refuse_walkthrough(info, index, body):
        if "Adds two values." in body:
            raise ERROR
        await update(info, index, body)

    r.provider.update_comment.side_effect = refuse_walkthrough


def _deliver(r, acknowledged, rejected, raises=None):
    async def post_review(_info, result, **_kwargs):
        receipt = result.begin_delivery()
        receipt.begin(*range(len(result.comments)))
        receipt.acknowledge(*acknowledged)
        receipt.reject(*rejected)
        if raises:
            raise raises

    r.provider.post_review.side_effect = post_review


def findings_all_fail(r):
    _deliver(r, (), (0,))


def findings_some_fail(r):
    comment = json.loads(r.llm.review.return_value)["comments"][0]
    other = {**comment, "path": "b.py", "title": "Other", "body": "Another thing."}
    r.llm.review.return_value = json.dumps({"comments": [comment, other]})
    _deliver(r, (0,), (1,))


def findings_unknown(r):
    _deliver(r, (), (), raises=ERROR)


def record_event(r):
    def broken(*_a, **_k):
        raise RuntimeError("disk full")

    r.monkeypatch.setattr(IndexStore, "record_review", broken)


def last_sha(r):
    def broken(*_a, **_k):
        raise RuntimeError("disk full")

    r.monkeypatch.setattr(r.db, "set_last_reviewed_sha", broken)


# step, text the PR must show, check conclusion, job state, reason_code
FAILURES = [
    (token, None, None, "failed", "provider_error"),
    (pr_info, "Review failed: ProviderError", None, "failed", "provider_error"),
    (thread_fetch, "Adds two values.", "success", "completed", ""),
    (diff, "Review failed: ProviderError", "failure", "failed", "provider_error"),
    (placeholder, "Adds two values.", "success", "completed", ""),
    (compare_diff, "Adds two values.", "success", "completed", ""),
    (walkthrough, "Walkthrough was not generated.", "neutral", "completed", ""),
    (one_chunk, "Review incomplete", "neutral", "incomplete", "chunks_failed"),
    (every_chunk, "Review failed", "failure", "failed", "all_chunks_failed"),
    (every_chunk_unannounced, "Review failed", "failure", "failed", "all_chunks_failed"),
    (security, "Adds two values.", "neutral", "incomplete", "security_failed"),
    (critique, "Adds two values.", "success", "completed", ""),
    (summary, "Adds two values.", "success", "completed", ""),
    (pr_description, "Adds two values.", "success", "completed", ""),
    (
        post_walkthrough,
        "walkthrough could not be posted",
        "neutral",
        "incomplete",
        "walkthrough_not_posted",
    ),
    (findings_all_fail, "could not be confirmed", "failure", "incomplete", "delivery_failed"),
    (findings_some_fail, "could not be confirmed", "neutral", "incomplete", "delivery_failed"),
    (findings_unknown, "could not be confirmed", "failure", "incomplete", "delivery_failed"),
    (record_event, "Adds two values.", "success", "completed", ""),
    (last_sha, "Adds two values.", "success", "completed", ""),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "text", "conclusion", "state", "code"), FAILURES, ids=[f[0].__name__ for f in FAILURES]
)
async def test_failure_at_each_step(rig, step, text, conclusion, state, code):
    step(rig)

    await rig.run()

    finished = rig.provider.finish_check_run.await_args
    shown = "\n".join(rig.provider.comments)
    job = rig.job()
    assert (job.state, job.reason_code) == (state, code)
    assert (finished.args[2] if finished else None) == conclusion
    if text is None:
        assert rig.provider.comments == []
    else:
        assert text in shown
    assert "Reviewing this PR" not in shown


@pytest.mark.asyncio
async def test_a_review_where_nothing_was_reviewed_keeps_the_last_sha(rig):
    every_chunk(rig)

    await rig.run()

    assert rig.db.get_last_reviewed_sha("acme", "app", 1) == ""


def _limit(r, mock):
    llm, name = mock
    limit = UsageLimitError(resets_at=time.time() + 600, message="limit")

    async def hit(*_a, **_k):
        llm.usage_limit = limit
        raise limit

    getattr(llm, name).side_effect = hit
    return limit


def overlap(r):
    async def hit(*_a, **_k):
        r.llm.usage_limit = UsageLimitError(resets_at=time.time() + 600, message="limit")
        return []

    r.monkeypatch.setattr(ReviewEngine, "_detect_overlaps_safe", hit)


LLM_STEPS = {
    "thread_verification": lambda r: _limit(r, (r.llm, "complete")),
    "walkthrough": lambda r: _limit(r, (r.llm, "walkthrough")),
    "chunk": lambda r: _limit(r, (r.llm, "review")),
    "security": lambda r: _limit(r, (r.security, "complete_with_tools")),
    "critique": lambda r: _limit(r, (r.indexing, "complete_with_tools")),
    "summary": lambda r: _limit(r, (r.indexing, "complete")),
    "overlap": overlap,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("step", LLM_STEPS)
async def test_usage_limit_at_each_model_step_pauses_then_delivers_once(rig, step):
    rig.second_round()
    LLM_STEPS[step](rig)

    await rig.run()

    job = rig.job()
    assert (job.state, job.reason_code, job.attempts) == ("paused", "usage_limit", 0)
    assert check(rig.provider)[0] == "neutral"
    [body] = rig.provider.comments
    assert "Review paused" in body
    rig.provider.post_review.assert_not_awaited()
    rig.provider.resolve_threads.assert_not_awaited()
    rig.provider.update_pr_description.assert_not_awaited()
    assert rig.db.get_last_reviewed_sha("acme", "app", 1) == "b" * 40
    with closing(IndexStore.open("acme", "app")) as store:
        assert store.list_review_events_for_pr(1) == []
    first_input = job.input_tokens
    assert first_input > 0

    fresh = Rig.__new__(Rig)
    fresh.__dict__.update(rig.__dict__)
    for name in ("llm", "indexing", "security"):
        getattr(rig, name).usage_limit = None
    rig.llm.walkthrough = make_llm().walkthrough
    rig.llm.review = make_llm().review
    rig.llm.complete = AsyncMock(
        return_value=json.dumps({"results": [{"id": "T1", "fixed": True}]})
    )
    rig.indexing.complete = AsyncMock(return_value="Looks fine.")
    rig.indexing.complete_with_tools = AsyncMock(return_value="{}")
    rig.security.complete_with_tools = AsyncMock(return_value='{"comments": []}')
    rig.monkeypatch.setattr(ReviewEngine, "_detect_overlaps_safe", AsyncMock(return_value=[]))
    register_provider_factory("github", lambda owner, repo: rig.provider)
    rig.monkeypatch.setattr(handlers, "build_engine", lambda *_a, **_k: rig.engine())
    rig.db.update_review_job(job.id, resume_at=1.0)

    assert await resume_once("my-bot") == 1

    row = rig.job()
    assert (row.state, row.input_tokens) == ("completed", 2 * first_input)
    rig.provider.post_review.assert_awaited_once()
    [body] = rig.provider.comments
    assert "Adds two values." in body and "Review paused" not in body


@pytest.mark.asyncio
async def test_usage_limit_wins_over_the_conflict_note(rig):
    rig.provider.get_pr_info.return_value = make_info(mergeable_state="dirty")
    rig.provider.get_pr_diff.return_value = ""
    _limit(rig, (rig.llm, "complete"))

    await rig.run()

    assert rig.job().state == "paused"
    [body] = rig.provider.comments
    assert "Review paused" in body and "conflict" not in body
