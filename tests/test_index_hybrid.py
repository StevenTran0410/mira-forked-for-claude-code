"""The hybrid index: code records the structure, a model only says what a file is for."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.config import LLMConfig, MiraConfig
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.index import hybrid, indexer, setup
from mira.index.setup import RepoSetup
from mira.index.store import IndexStore
from mira.kb import jobs
from mira.kb.dossier import Dossier
from mira.kb.facts import FactStore
from mira.kb.plan import plan_facts
from mira.platforms import review_jobs

BODY = "    secret_body = 1\n" * 40
FILES = {
    "app/price.py": f'def total(items):\n    """Adds up a cart."""\n{BODY}    return items\n',
    "app/shop.py": f"from app.price import total\n\n\ndef checkout(cart):\n{BODY}    return total(cart)\n",
    "tests/test_price.py": f"from app.price import total\n\n\ndef test_total():\n{BODY}    assert total(1)\n",
}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "idx"))
    monkeypatch.setattr(api, "_app_db", AppDatabase(str(tmp_path / "app.db"), admin_password="x"))
    monkeypatch.setattr(indexer, "_queue_vulnerability_scan", lambda *_: None)

    async def index_code(platform, owner, repo):
        root = tmp_path / "tree"
        for name, text in FILES.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8", newline="\n")
        path = jobs.facts_path(platform, owner, repo)
        store = FactStore(path)
        store.index_tree(root, "c1", "main", jobs.repo_setup(platform, owner, repo).ignores)
        store.close()
        return True

    monkeypatch.setattr(jobs, "index_code", index_code)
    monkeypatch.setitem(review_jobs._provider_factories, "github", lambda *_: object())
    fetcher = SimpleNamespace(
        default_branch=AsyncMock(return_value="main"),
        repo_tree=AsyncMock(return_value=list(FILES)),
        repo_tarball=AsyncMock(return_value=dict(FILES)),
        file_content=AsyncMock(return_value=None),
    )
    prompts: list[str] = []

    async def complete(messages, **_):
        prompts.append(messages[0]["content"])
        if "each directory" in prompts[-1]:
            both = [{"path": p, "summary": "Shop."} for p in ("app", "tests")]
            return json.dumps({"directories": both})
        listed = [{"path": p, "summary": f"Purpose of {p}."} for p in FILES if p in prompts[-1]]
        return json.dumps({"files": listed})

    llm = SimpleNamespace(config=LLMConfig(model="synthetic"), complete=complete)

    async def run():
        return await indexer.index_repo(
            "acme", "app", fetcher=fetcher, llm=llm, config=MiraConfig(), full=True, reset=True
        )

    return SimpleNamespace(run=run, prompts=prompts)


async def test_code_gives_the_structure_and_the_model_only_the_purpose(world):
    assert await world.run() == 3
    asked = world.prompts[0]
    assert "Adds up a cart." in asked and "app/shop.py" in asked
    assert len(asked) < sum(map(len, FILES.values())) + 3_000
    assert "### tests/test_price.py" not in asked, "a test is not worth a model's reading"

    store = IndexStore.open("acme", "app")
    shop, test = store.get_summary("app/shop.py"), store.get_summary("tests/test_price.py")
    store.close()
    assert shop.summary == "Purpose of app/shop.py."
    assert [s.name for s in shop.symbols] == ["checkout"]
    assert shop.imports == ["app/price.py"]
    assert shop.symbol_refs == [("checkout", "app/price.py", "total")]
    assert test.summary == "" and test.imports == ["app/price.py"], "known without a model"


async def test_the_purpose_reaches_the_planner_and_whoever_works_on_the_file(world):
    await world.run()
    facts = FactStore(jobs.facts_path("github", "acme", "app"))
    snapshot = facts.snapshot("c1")
    known = hybrid.purposes("github", "acme", "app", snapshot)
    assert set(known) == {"app/price.py", "app/shop.py"}
    assert "Purpose of app/shop.py." in plan_facts(snapshot, known)
    assert "not checked" in Dossier(purposes=known).text()

    changed = SimpleNamespace(text=lambda path: "something else")
    assert hybrid.purposes("github", "acme", "app", changed) == {}, "outdated text is not repeated"
    facts.close()


async def test_without_a_code_map_a_model_reads_the_files(world, monkeypatch):
    async def refused(*_):
        raise jobs.StartRefused("not served")

    monkeypatch.setattr(jobs, "index_code", refused)
    await world.run()
    assert "secret_body = 1\n    secret_body" in world.prompts[0]
    assert await hybrid.open_index("gitlab", "acme", "app", RepoSetup()) is None


async def test_a_failed_download_stops_instead_of_paying_for_every_file(world, monkeypatch):
    async def offline(*_):
        raise OSError("download failed")

    monkeypatch.setattr(jobs, "index_code", offline)
    with pytest.raises(OSError):
        await world.run()
    assert world.prompts == []


async def test_files_left_out_are_neither_indexed_nor_described(world):
    await world.run()
    where = (api._app_db, "github", "acme", "app")
    setup.save(*where, RepoSetup(ignore=["/app/shop.py"], include_tests=True))
    world.prompts.clear()
    await world.run()

    assert "### app/shop.py" not in world.prompts[0]
    assert "### tests/test_price.py" in world.prompts[0], "asked for in the setup"
    store = IndexStore.open("acme", "app")
    assert store.all_paths() == {"app/price.py", "tests/test_price.py"}
    store.close()
