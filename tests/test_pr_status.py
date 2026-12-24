"""The merge gate: what is open, what was not reviewed, and the exit codes built on it."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from mira.cli import main
from mira.dashboard import api
from mira.dashboard.db import AppDatabase, PRReviewProgress
from mira.kb.store import KnowledgeStore
from mira.kb.types import Book
from mira.ledger import Ledger
from mira.pr_status import close, request_review, state_of

HEAD, OLD = "b" * 40, "a" * 40


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path, monkeypatch):
    url = str(tmp_path / "app.db")
    if request.param == "postgres":
        url = request.getfixturevalue("postgres_url")
    db = AppDatabase(url, admin_password="x")
    monkeypatch.setattr(api, "_app_db", db)
    return db


@pytest.fixture
def repo(db):
    name = f"r{db.create_review_job(owner='acme', repo='seed').id}"
    db.register_repo("acme", name, 7)
    return name


def add(db, repo, state="completed", sha=HEAD, findings=(), **values):
    job = db.create_review_job(
        owner="acme", repo=repo, pr_number=3, state=state, head_sha=sha, **values
    )
    entries = [
        {
            "id": i * 16,
            "path": "a.py",
            "line": 4,
            "severity": "warning",
            "title": f"Finding {i}",
            "body": "Body.",
            "verification": verification,
        }
        for i, verification in findings
    ]
    db.set_review_report(job.id, {"findings": entries})
    Ledger(db, "github", "acme", repo).record(entries, source="pr", sha=sha, pr=3)
    return job


def state(db, repo, sha=""):
    return state_of(db, "github", "acme", repo, 3, sha)


def test_unknown_and_unreviewed_are_never_clear(db, repo):
    assert state(db, repo)["exit_code"] == 2
    add(db, repo, "failed", reason="It broke.")
    result = state(db, repo)
    assert result["exit_code"] == 2 and "It broke." in result["not_reviewed_because"]


def test_a_reviewed_head_without_findings_is_clear(db, repo):
    add(db, repo)
    assert (state(db, repo)["exit_code"], state(db, repo)["fully_reviewed"]) == (0, True)
    assert state(db, repo, sha="c" * 40)["exit_code"] == 2


def test_the_polled_head_counts_when_no_commit_is_given(db, repo):
    add(db, repo)
    db.set_poll_state(f"acme/{repo}", "pr:3", f"open {OLD}")
    assert state(db, repo)["exit_code"] == 2


def test_a_finding_of_an_older_round_stays_open(db, repo):
    add(db, repo, sha=OLD, findings=[("a", "confirmed"), ("c", "uncertain")])
    add(db, repo, sha=HEAD)
    result = state(db, repo)
    assert result["exit_code"] == 1
    assert [f["id"] for f in result["open_findings"]] == ["a" * 16]
    assert [f["id"] for f in result["unproven_findings"]] == ["c" * 16]


@pytest.mark.parametrize("outcome", ["fixed", "accepted", "wrong", "trivial"])
def test_closing_clears_the_gate(db, repo, outcome):
    job = add(db, repo, findings=[("a", "confirmed")])
    assert not close(db, "github", "acme", repo, "0" * 16, outcome)
    assert close(db, "github", "acme", repo, "a" * 16, outcome, "because")
    assert state(db, repo)["exit_code"] == 0
    key = ("github", "acme", repo, 3, "a" * 16)
    assert db.finding_verdicts()[key]["note"] == "because", "the evaluation page counts it too"
    # "valid" alone says the finding is right, not that somebody dealt with it.
    Ledger(db, "github", "acme", repo).judge("a" * 16, "valid")
    assert state(db, repo)["exit_code"] == 1 and job.id


def test_files_left_over_and_running_jobs_keep_it_shut(db, repo):
    add(db, repo)
    db.upsert_pr_review_progress(
        PRReviewProgress("acme", repo, 3, ["a", "b"], ["a"], ["b"], chunk_index=1)
    )
    assert state(db, repo)["files_not_reviewed"] == ["b"] and state(db, repo)["exit_code"] == 2
    db.upsert_pr_review_progress(
        PRReviewProgress("acme", repo, 3, ["a", "b"], ["a", "b"], [], chunk_index=2)
    )
    assert state(db, repo)["exit_code"] == 0
    add(db, repo, "queued")
    assert state(db, repo)["exit_code"] == 2


def test_commands(db, repo):
    add(db, repo, findings=[("a", "confirmed")])
    run = CliRunner().invoke
    shown = run(main, ["pr", "status", "3", "--repo", f"acme/{repo}"])
    assert shown.exit_code == 1 and "a" * 16 in shown.output and "a.py:4" in shown.output
    closed = run(main, ["pr", "close", "3", "a" * 16, "--repo", f"acme/{repo}", "--as", "fixed"])
    assert closed.exit_code == 0
    done = run(main, ["pr", "status", "3", "--repo", f"acme/{repo}", "--json"])
    assert done.exit_code == 0 and json.loads(done.output)["open_findings"] == []
    assert run(main, ["pr", "status", "3", "--repo", "nonsense"]).exit_code == 2


def test_requesting_a_review(db, repo):
    job = db.get_review_job(request_review(db, "acme", repo, 9))
    assert (job.state, job.kind, job.explicit) == ("queued", "review", 1)
    assert job.pr_url == f"https://github.com/acme/{repo}/pull/9"
    assert request_review(db, "acme", "unknown", 9) is None


def test_knowledge_store(db, repo):
    store = KnowledgeStore(db)
    first = store.save("book", "github", "acme", repo, OLD, Book(owner="acme", repo=repo))
    second = store.save("book", "github", "acme", repo, HEAD, Book(owner="acme", repo=repo))
    assert store.latest("book", "github", "acme", repo)["id"] == second
    assert store.get(first)["commit"] == OLD and store.get(first)["body"]["repo"] == repo
    assert store.latest("audit", "github", "acme", repo) is None
    assert [r["id"] for r in store.list("book") if r["repo"] == repo] == [second, first]
    assert store.get_step(repo) is None
    store.save_step(repo, {"a": 1}, 0.5)
    assert store.get_step(repo) == {"a": 1}
