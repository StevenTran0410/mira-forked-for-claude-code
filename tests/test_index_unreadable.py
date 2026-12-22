"""Files that can never be read must not keep a repo incomplete without saying why."""

import base64
import io
import tarfile
from unittest.mock import AsyncMock

import httpx
import pytest

from mira.config import MiraConfig
from mira.index import indexer
from mira.index.indexer import IndexingRecoveryPending, index_diff, index_repo
from mira.index.store import IndexStore
from mira.platforms.fetch import ForgejoRepoFetcher, _strip_tarball
from tests.test_index_usage_limit import Fetcher, Model

_BIG = "# padding\n" * 600


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(indexer, "_queue_vulnerability_scan", lambda *args: None)
    store = IndexStore.open("example", "repo")
    yield store
    store.close()


def _archive(files):
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(f"root/{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return _strip_tarball(blob.getvalue(), 0, "example/repo")


async def test_a_non_utf8_file_is_left_out_on_purpose(store):
    contents = _archive({"f0.py": _BIG.encode(), "f1.py": "# caf\xe9\n".encode("latin-1") * 200})
    assert contents.excluded_paths == {"f1.py"}
    fetcher = Fetcher({"f0.py": _BIG, "f1.py": _BIG})
    fetcher.repo_tarball = AsyncMock(return_value=contents)
    fetcher.file_content = AsyncMock(return_value=None)

    await index_repo(
        "example", "repo", config=MiraConfig(), store=store, llm=Model(), fetcher=fetcher
    )

    fetcher.file_content.assert_not_awaited()
    assert store.all_paths() == {"f0.py"}
    assert not store.claim_index_run().needs_reconciliation


async def test_forgejo_reads_a_non_utf8_file_like_the_other_platforms(monkeypatch):
    body = {"content": base64.b64encode(b"caf\xe9").decode()}
    monkeypatch.setattr(
        httpx.AsyncClient,
        "get",
        AsyncMock(return_value=httpx.Response(200, json=body, request=httpx.Request("GET", "x:/"))),
    )
    assert await ForgejoRepoFetcher("t").file_content("o", "r", "a.py", "main") == "caf\ufffd"


@pytest.mark.parametrize("incremental", [False, True], ids=["full", "push"])
async def test_the_reason_names_up_to_three_unreadable_files(store, incremental):
    paths = [f"gone{n}.py" for n in range(5)]
    fetcher = Fetcher(dict.fromkeys(paths, _BIG))
    fetcher.repo_tarball = AsyncMock(return_value={})
    fetcher.file_content = AsyncMock(return_value=None)

    with pytest.raises(IndexingRecoveryPending) as error:
        if incremental:
            await index_diff(
                "example",
                "repo",
                config=MiraConfig(),
                store=store,
                llm=Model(),
                changed_paths=paths,
                fetcher=fetcher,
            )
        else:
            await index_repo(
                "example", "repo", config=MiraConfig(), store=store, llm=Model(), fetcher=fetcher
            )

    assert "gone0.py, gone1.py, gone2.py and 2 more" in str(error.value)


async def test_the_reason_names_an_unreadable_manifest(store):
    fetcher = Fetcher({"f0.py": _BIG, "package.json": "{}"})
    fetcher.repo_tarball = AsyncMock(return_value={"f0.py": _BIG})
    fetcher.file_content = AsyncMock(return_value=None)

    with pytest.raises(IndexingRecoveryPending, match="package.json"):
        await index_repo(
            "example", "repo", config=MiraConfig(), store=store, llm=Model(), fetcher=fetcher
        )
