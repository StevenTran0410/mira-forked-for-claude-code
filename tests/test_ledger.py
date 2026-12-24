"""The repository's list of defects: what is the same finding, and what closes it."""

from __future__ import annotations

import pytest

from mira.dashboard.db import AppDatabase
from mira.evaluation import finding_id
from mira.ledger import Ledger, fill_from_reports


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path):
    url = str(tmp_path / "app.db")
    if request.param == "postgres":
        url = request.getfixturevalue("postgres_url")
    return AppDatabase(url, admin_password="x")


@pytest.fixture
def ledger(db):
    return Ledger(db, "github", "acme", "app")


def finding(title="Loses the last row", code="rows[:-1]", path="a.py", line=4, **values):
    return {
        "id": finding_id(path, title, code),
        "path": path,
        "line": line,
        "severity": "warning",
        "title": title,
        "body": "Body.",
        "existing_code": code,
        "verification": "confirmed",
        **values,
    }


def test_the_same_code_is_the_same_finding_in_another_pull_request(ledger):
    ledger.record([finding()], source="pr", sha="s1", pr=1)
    again = finding("The last row is lost", "rows[:-1]\n", line=9)
    ledger.record([again], source="pr", sha="s2", pr=2)
    [row] = ledger.all()
    assert (row["prs"], row["line"], row["first_sha"], row["last_sha"]) == ([1, 2], 9, "s1", "s2")
    assert ledger.open(pr=2) == ledger.open(pr=1) == ledger.open(paths=["a.py"]) == [row]
    assert ledger.open(pr=3) == [] and ledger.open(paths=["b.py"]) == []


def test_another_defect_on_the_same_code_stays_apart(ledger):
    ledger.record([finding()], source="pr", sha="s1", pr=1)
    ledger.close(ledger.all()[0]["id"], "wrong", "slicing is intended")
    other = finding("Unbounded memory use for huge input")
    ledger.record([other], source="audit", sha="s1")
    assert [r["state"] for r in ledger.all()] == ["dismissed", "open"]
    assert ledger.match("a.py", "Loses last row", "rows[:-1]")["state"] == "dismissed"


def test_a_decision_stands_but_a_fixed_finding_can_return(ledger):
    ledger.record([finding()], source="pr", sha="s1", pr=1)
    [row] = ledger.all()
    ledger.close(row["id"], "accepted", "known limit")
    ledger.record([finding()], source="pr", sha="s2", pr=1)
    assert ledger.get(row["id"])["state"] == "accepted"
    assert ledger.dismissed(["a.py"])[0]["note"] == "known limit"

    ledger.mark_fixed(row["id"], "s3", "guard added")
    assert ledger.open() == []
    ledger.record([finding()], source="pr", sha="s4", pr=1)
    assert ledger.get(row["id"])["state"] == "open"


def test_earlier_reports_are_taken_over_once(db, ledger):
    job = db.create_review_job(owner="acme", repo="app", pr_number=1, head_sha="s1")
    old = [finding(id="1" * 16), finding("Other", "", id="2" * 16)]
    for f in old:
        del f["existing_code"]
    db.set_review_report(job.id, {"findings": old})
    db.set_finding_verdict(job, "2" * 16, "wrong", "no")
    assert fill_from_reports(db) == 2 and fill_from_reports(db) == 0
    assert {r["id"]: r["state"] for r in ledger.all()} == {"1" * 16: "open", "2" * 16: "dismissed"}


def test_a_repair_in_an_open_pull_request_closes_nothing_elsewhere(db, ledger):
    ledger.record([finding()], source="pr", sha="s1", pr=1)
    ledger.record([finding()], source="pr", sha="s2", pr=2)
    [row] = ledger.all()
    ledger.mark_fixed(row["id"], "s3", "guard added", pr=2)
    assert ledger.open(pr=2) == [] and ledger.open(pr=1)[0]["repaired_in"] == 2

    db.upsert_pull_request("acme", "app", 1, state="open")
    db.upsert_pull_request("acme", "app", 2, state="merged")
    ledger.settle()
    assert ledger.open(pr=1), "the first pull request still brings the defect"

    # The repair can be undone before the merge.
    ledger.record([finding()], source="pr", sha="s4", pr=2)
    assert ledger.open(pr=2)[0]["repaired_in"] == 0


def test_a_defect_of_the_branch_is_fixed_when_the_repair_is_merged(db, ledger):
    ledger.record([finding()], source="audit", sha="s1")
    [row] = ledger.all()
    ledger.mark_fixed(row["id"], "s2", "guard added", pr=2)
    ledger.settle()
    assert ledger.get(row["id"])["state"] == "open"
    db.upsert_pull_request("acme", "app", 2, state="closed")
    ledger.settle()
    assert (ledger.get(row["id"])["state"], ledger.get(row["id"])["repaired_in"]) == ("open", 0)

    ledger.mark_fixed(row["id"], "s2", "guard added", pr=3)
    db.upsert_pull_request("acme", "app", 3, state="merged")
    ledger.settle()
    assert ledger.get(row["id"])["state"] == "fixed"


def test_findings_leave_and_return_with_their_pull_request(db, ledger):
    ledger.record([finding()], source="pr", sha="s1", pr=1)
    ledger.settle()
    assert ledger.open(pr=1), "an unknown pull request counts as open"
    db.upsert_pull_request("acme", "app", 1, state="closed")
    ledger.settle()
    assert ledger.all()[0]["state"] == "withdrawn"
    db.upsert_pull_request("acme", "app", 1, state="open")
    ledger.settle()
    assert ledger.open(pr=1)

    db.upsert_pull_request("acme", "app", 1, state="merged")
    ledger.settle()
    assert ledger.landed() == ledger.open(pr=1) != []
