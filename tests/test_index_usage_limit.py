"""A partial index is never ready: usage limits, directory failures, interrupted runs."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, Mock

import pytest

from mira.config import LLMConfig, MiraConfig
from mira.dashboard import models_config
from mira.exceptions import UsageLimitError
from mira.index import indexer
from mira.index.indexer import IndexingRecoveryPending, index_diff, index_repo
from mira.index.store import IndexStore
from mira.platforms import index_handlers

_BIG = "# padding\n" * 600  # over the large-file threshold: one batch per file


class Fetcher:
    def __init__(self, files):
        self.files = files

    async def default_branch(self, owner, repo):
        return "main"

    async def repo_tree(self, owner, repo, ref):
        return list(self.files)

    async def repo_tarball(self, owner, repo, ref, **kwargs):
        return dict(self.files)

    async def file_content(self, owner, repo, path, ref, **kwargs):
        return self.files.get(path)


class Model:
    """Answers both passes; hits the usage limit after ``limit_after`` calls."""

    config = LLMConfig(model="synthetic-model")

    def __init__(self, limit_after=None, *, raises=True, directories=True):
        self.usage_limit = None
        self.limit_after = limit_after
        self.raises = raises
        self.directories = directories
        self.prompts: list[str] = []

    async def complete(self, messages, **kwargs):
        prompt = messages[0]["content"]
        if self.limit_after is not None and len(self.prompts) >= self.limit_after:
            self.usage_limit = UsageLimitError(resets_at=time.time() + 3600, message="limit")
            self.prompts.append(prompt)
            if self.raises:
                raise self.usage_limit
        else:
            self.prompts.append(prompt)
        if "## Files to Summarize" not in prompt:
            if not self.directories:
                raise RuntimeError("directory pass failed")
            return json.dumps(
                {"summary": "Root.", "directories": [{"path": "(root)", "summary": "Root."}]}
            )
        return json.dumps(
            {
                "files": [
                    {"path": f"f{n}.py", "summary": "done"}
                    for n in range(4)
                    if f"### f{n}.py\n" in prompt
                ]
            }
        )


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(indexer, "_queue_vulnerability_scan", lambda *args: None)
    store = IndexStore.open("example", "repo")
    yield store
    store.close()


def _config():
    config = MiraConfig()
    config.index.llm_concurrency = 1
    return config


def _files():
    return {f"f{n}.py": _BIG for n in range(4)}


async def _index(store, llm, files=None):
    return await index_repo(
        "example",
        "repo",
        config=_config(),
        store=store,
        llm=llm,
        fetcher=Fetcher(files or _files()),
    )


@pytest.mark.parametrize("raises", [True, False], ids=["raised", "attribute-only"])
async def test_usage_limit_stops_new_batches_and_keeps_stored(store, raises):
    llm = Model(limit_after=1, raises=raises)
    with pytest.raises(UsageLimitError):
        await _index(store, llm)
    assert len(llm.prompts) == 2
    # A call that still answered keeps its result.
    assert len(store.all_paths()) == (1 if raises else 2)

    resumed = Model()
    await _index(store, resumed)
    assert len(store.all_paths()) == 4
    file_calls = [p for p in resumed.prompts if "## Files to Summarize" in p]
    assert len(file_calls) == (3 if raises else 2)
    assert not store.claim_index_run().needs_reconciliation


async def test_usage_limit_is_not_wrapped_during_reconciliation(store):
    store.claim_index_run()  # leaves the run pending
    with pytest.raises(UsageLimitError):
        await _index(store, Model(limit_after=0))


@pytest.mark.parametrize("limit_after", [None, 4], ids=["failed", "usage-limit"])
async def test_directory_pass_failure_is_not_ready(store, limit_after):
    llm = Model(limit_after=limit_after, directories=False)
    if limit_after:
        llm.directories = True
    error = UsageLimitError if limit_after else IndexingRecoveryPending
    with pytest.raises(error):
        await _index(store, llm)
    assert len(store.all_paths()) == 4
    assert store.claim_index_run().needs_reconciliation


@pytest.mark.parametrize("limit_after", [0, 1], ids=["files", "directories"])
async def test_incremental_usage_limit_is_raised(store, limit_after):
    with pytest.raises(UsageLimitError):
        await index_diff(
            "example",
            "repo",
            config=_config(),
            store=store,
            llm=Model(limit_after=limit_after),
            changed_paths=["f0.py"],
            fetcher=Fetcher(_files()),
        )
    assert len(store.all_paths()) == limit_after
    assert store.claim_index_run().needs_reconciliation


@pytest.fixture
def app_db(monkeypatch):
    app_db = Mock()
    monkeypatch.setattr(index_handlers, "_get_app_db", lambda: app_db)
    monkeypatch.setattr(index_handlers, "load_config", _config)
    monkeypatch.setattr(models_config, "llm_config_for", lambda purpose, llm: llm)
    return app_db


async def _push(files, changed):
    await index_handlers.run_incremental_index(
        "example", "repo", Fetcher(files), changed, [], "main"
    )


async def test_push_publishes_paused_status(store, app_db, monkeypatch):
    monkeypatch.setattr(index_handlers, "create_llm", lambda _: Model(limit_after=0))
    await _push(_files(), ["f0.py"])
    status = app_db.set_repo_status
    status.assert_called_once()
    assert status.call_args.args[2] == "incomplete"
    assert "paused until the usage limit resets at" in status.call_args.kwargs["error"]


async def test_push_that_crashes_publishes_incomplete(store, app_db, monkeypatch):
    monkeypatch.setattr(index_handlers, "create_llm", lambda _: Model())
    fetcher = Fetcher(_files())
    fetcher.file_content = AsyncMock(side_effect=OSError("network down"))
    with pytest.raises(OSError):
        await index_handlers.run_incremental_index(
            "example", "repo", fetcher, ["f0.py"], [], "main"
        )
    assert app_db.set_repo_status.call_args.args[2] == "incomplete"


@pytest.mark.parametrize(
    ("status", "marker", "expected"),
    [
        ("ready", "interrupted", "incomplete"),
        ("ready", "finished", None),
        ("ready", "none", None),
        ("indexing", "interrupted", "incomplete"),
        ("indexing", "none", "incomplete"),
        ("indexing", "finished", "ready"),
    ],
)
def test_restart_reconcile(store, app_db, status, marker, expected):
    record = Mock(owner="example", repo="repo", platform="github", status=status)
    app_db.list_repos.return_value = [record]
    app_db.get_repo.return_value = record
    if marker != "none":
        # A killed process leaves exactly this: claimed, never finished.
        run = store.claim_index_run()
        if marker == "finished":
            store.finish_index_run(run)

    index_handlers.reconcile_repo_index_statuses()

    if expected is None:
        app_db.set_repo_status.assert_not_called()
    else:
        assert app_db.set_repo_status.call_args.args[2] == expected
