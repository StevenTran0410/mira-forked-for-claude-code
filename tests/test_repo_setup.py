"""What a person chose for a repository: branch, version and files to leave out."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers.knowledge import SetupRequest
from mira.index.setup import RepoSetup
from mira.kb import jobs
from mira.platforms import review_jobs

WHERE = ("github", "acme", "app")
FILES = {"app/a.py": "def a():\n    return 1\n", "legacy/b.py": "def b():\n    return 2\n"}


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("vendor/", "lib/vendor/x/a.py", True),
        ("vendor/", "lib/vendor", False),
        ("/vendor/", "lib/vendor/a.py", False),
        ("/docs/old/", "docs/old/a.md", True),
        ("docs/old", "docs/old/deep/a.md", True),
        ("vendor/**", "vendor/a/b.js", True),
        ("**/*.gen.ts", "a.gen.ts", True),
        ("**/*.gen.ts", "src/x/a.gen.ts", True),
        ("*.sql", "db/x.sql", True),
        ("*.sql", "db/x.sql.py", False),
        ("src/*.py", "src/deep/a.py", False),
        ("a/**/z.py", "a/b/c/z.py", True),
        ("app", "application/a.py", False),
    ],
)
def test_patterns_work_as_in_gitignore(pattern, path, expected):
    assert RepoSetup(ignore=[pattern]).ignores(path) is expected


def test_a_setup_is_checked():
    assert RepoSetup(ignore=[" a ", "", "# note", "a"]).ignore == ["a"]
    for bad in ({"ignore": ["!keep"]}, {"branch": "--upload-pack=x"}, {"pinned": "a..b"}):
        with pytest.raises(ValidationError):
            SetupRequest(owner="acme", repo="app", setup=bad)


class Host:
    """A code host with two branches."""

    heads = {"main": "a" * 40, "dev": "b" * 40}

    async def default_branch(self, *_):
        return "main"

    async def branch_names(self, *_):
        return ["dev", "main"]

    async def commit_of(self, _owner, _repo, ref):
        return self.heads.get(ref, "c" * 40)

    async def repo_tree(self, *_):
        return [*FILES, "tests/test_a.py", "logo.png"]


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "idx"))
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="x")
    db.register_repo("acme", "app", 7)
    monkeypatch.setattr(api, "_app_db", db)
    for name, text in FILES.items():
        (tmp_path / "tree" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "tree" / name).write_text(text, encoding="utf-8")

    @asynccontextmanager
    async def checkout(*_args, **_kwargs):
        yield SimpleNamespace(path=tmp_path / "tree")

    async def fetcher(_provider):
        return Host()

    monkeypatch.setattr(jobs, "checkout", checkout)
    monkeypatch.setattr(jobs, "_fetcher", fetcher)
    monkeypatch.setitem(review_jobs._provider_factories, "github", lambda *_: object())
    return db


async def test_the_index_reads_the_chosen_branch_without_the_files_left_out(host):
    assert await jobs.branches(*WHERE) == ["main", "dev"]
    await jobs.index_code(*WHERE)
    assert jobs.indexed(*WHERE) == ("main", "a" * 40)
    assert jobs.code_map(*WHERE)["files"] == 2

    jobs.change_setup(*WHERE, RepoSetup(branch="dev"))
    assert await jobs.index_code(*WHERE) is True
    assert jobs.indexed(*WHERE) == ("dev", "b" * 40)

    jobs.change_setup(*WHERE, RepoSetup(branch="dev", ignore=["legacy/"]))
    assert await jobs.index_code(*WHERE) is True, "the same commit is read again"
    assert jobs.code_map(*WHERE)["files"] == 1
    assert await jobs.index_code(*WHERE) is False

    jobs.change_setup(*WHERE, RepoSetup(branch="dev", pinned="v1"))
    await jobs.index_code(*WHERE)
    assert jobs.indexed(*WHERE) == ("v1", "c" * 40)


async def test_the_estimate_counts_without_saving(host):
    seen = await jobs.estimate(*WHERE, RepoSetup(branch="dev", ignore=["legacy/", "nothing/"]))
    assert (seen["ref"], seen["files"], seen["ignored"], seen["tests"]) == ("dev", 2, 1, 1)
    assert (seen["described"], seen["calls"]) == (1, 1)
    assert [p["files"] for p in seen["patterns"]] == [1, 0]
    assert jobs.repo_setup(*WHERE) == RepoSetup()


async def test_code_maps_follow_their_branch_without_a_wiki(host):
    await jobs.sync_all()
    assert jobs.indexed(*WHERE) == ("", ""), "nobody asked for this map"
    await jobs.index_code(*WHERE)
    Host.heads = {**Host.heads, "main": "d" * 40}
    try:
        await jobs.sync_all()
        assert jobs.indexed(*WHERE) == ("main", "d" * 40)
    finally:
        Host.heads = {**Host.heads, "main": "a" * 40}
