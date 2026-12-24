"""One list of defects per repository, fed by pull request reviews and audits.

A finding is the same one when it points at the same code, whatever a model calls it and
whichever pull request or audit saw it. It is closed by a person, or by a recheck that saw the
fix; never because a later run did not mention it. A fix that is only in an open pull request
closes nothing for the others until it is merged.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Collection, Iterable
from typing import Any, Literal

from mira.evaluation import finding_id

Source = Literal["pr", "audit"]
# What a person may say -> (state, verdict used by the evaluation page)
OUTCOMES = {
    "fixed": ("fixed", "valid"),
    "accepted": ("accepted", "valid"),
    "wrong": ("dismissed", "wrong"),
    "trivial": ("dismissed", "trivial"),
}
_COLUMNS = (
    "id",
    "path",
    "symbol",
    "line",
    "quote",
    "severity",
    "title",
    "body",
    "source",
    "verification",
    "state",
    "verdict",
    "note",
    "prs",
    "repaired_in",
    "first_sha",
    "last_sha",
    "created_at",
    "updated_at",
)
_WORD = re.compile(r"[a-z0-9_]{3,}")


def alike(a: str, b: str) -> bool:
    """Whether two titles can mean the same defect on the same line."""
    x, y = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    return not x or not y or len(x & y) / min(len(x), len(y)) >= 0.3


class Ledger:
    def __init__(self, db: Any, platform: str, owner: str, repo: str) -> None:
        self._db = db
        self._key = (platform, owner, repo)

    def _rows(self, where: str = "", params: tuple = ()) -> list[dict[str, Any]]:
        rows = self._db._job_rows(
            f"SELECT {', '.join(_COLUMNS)} FROM findings "
            f"WHERE platform = ? AND owner = ? AND repo = ? {where} ORDER BY created_at, id",
            (*self._key, *params),
        )
        found = [dict(zip(_COLUMNS, row, strict=True)) for row in rows]
        for row in found:
            row["prs"] = json.loads(row["prs"])
        return found

    def all(self) -> list[dict[str, Any]]:
        return self._rows()

    def get(self, finding: str) -> dict[str, Any] | None:
        return next(iter(self._rows("AND id = ?", (finding,))), None)

    def open(
        self, *, pr: int | None = None, paths: Collection[str] | None = None
    ) -> list[dict[str, Any]]:
        """Of a pull request, or in these files, or both when either applies."""
        rows = self._rows("AND state = 'open'")
        if pr is None and paths is None:
            return rows
        return [r for r in rows if pr in r["prs"] or r["path"] in (paths or ())]

    def _pr_states(self) -> dict[int, str]:
        """open, closed or merged; a pull request nobody told us about is missing."""
        rows = self._db._job_rows(
            "SELECT number, state FROM pull_requests WHERE owner = ? AND repo = ?", self._key[1:]
        )
        return dict(rows)

    def landed(self) -> list[dict[str, Any]]:
        """Open findings of code that is on the branch, not only in a pull request."""
        states = self._pr_states()
        return [
            r
            for r in self.open()
            if r["source"] == "audit" or any(states.get(n) == "merged" for n in r["prs"])
        ]

    def settle(self) -> None:
        """Follow pull requests that were merged, given up or opened again."""
        states = self._pr_states()
        for row in self._rows("AND state IN ('open', 'withdrawn')"):
            shown = {states.get(n, "open") for n in row["prs"]}
            repair = states.get(row["repaired_in"], "")
            if repair == "merged" and "open" not in shown:
                self._update(row["id"], state="fixed")
                continue
            if repair == "closed":
                self._update(row["id"], repaired_in=0)
            state = "withdrawn" if row["source"] == "pr" and shown == {"closed"} else "open"
            if state != row["state"]:
                self._update(row["id"], state=state)

    def dismissed(self, paths: Collection[str]) -> list[dict[str, Any]]:
        return [
            r for r in self._rows("AND state IN ('dismissed', 'accepted')") if r["path"] in paths
        ]

    def history(self) -> dict[str, int]:
        """Real defects seen so far, by file."""
        counts: dict[str, int] = {}
        for row in self._rows("AND state != 'dismissed'"):
            if row["verification"] != "uncertain":
                counts[row["path"]] = counts.get(row["path"], 0) + 1
        return counts

    def turned_down(self, path: str, title: str, quote: str) -> str:
        """Why a person closed this finding before, "" when nobody did."""
        row = self.match(path, title, quote)
        if row is None or row["state"] not in ("dismissed", "accepted"):
            return ""
        return f"{row['verdict'] or row['state']} earlier: {row['note']}".rstrip(": ")

    def match(self, path: str, title: str, quote: str) -> dict[str, Any] | None:
        """The row that already describes this defect."""
        same = self.get(finding_id(path, title, quote))
        if same and alike(same["title"], title):
            return same
        return self.get(finding_id(path, title, quote, by_title=True))

    def record(
        self, findings: Iterable[dict[str, Any]], *, source: Source, sha: str, pr: int = 0
    ) -> None:
        """Add new findings and mark known ones as seen again."""
        now = time.time()
        for f in findings:
            quote = f.get("existing_code", "")
            namesake = self.get(f["id"])
            row = self.match(f["path"], f["title"], quote)
            if row is None and namesake and alike(namesake["title"], f["title"]):
                row = namesake
            if row:
                prs = sorted({*row["prs"], *([pr] if pr else [])})
                # Seen again after a fix means it is back; a person's decision stands.
                state = "open" if row["state"] in ("fixed", "withdrawn") else row["state"]
                self._update(
                    row["id"],
                    line=f["line"],
                    prs=json.dumps(prs),
                    state=state,
                    last_sha=sha,
                    repaired_in=0 if row["repaired_in"] == pr else row["repaired_in"],
                    source="audit" if source == "audit" else row["source"],
                    verification=f.get("verification", row["verification"]),
                )
                continue
            new_id = f["id"]
            if namesake:
                new_id = finding_id(f["path"], f["title"], quote, by_title=True)
            values = {
                "id": new_id,
                "path": f["path"],
                "symbol": f.get("symbol", ""),
                "line": f["line"],
                "quote": quote,
                "severity": f["severity"],
                "title": f["title"],
                "body": f["body"],
                "source": source,
                "verification": f.get("verification", ""),
                "state": "open",
                "verdict": "",
                "note": "",
                "prs": json.dumps([pr] if pr else []),
                "first_sha": sha,
                "last_sha": sha,
                "created_at": now,
                "updated_at": now,
            }
            self._db._write(
                f"INSERT INTO findings (platform, owner, repo, {', '.join(values)}) "
                f"VALUES (?, ?, ?, {', '.join('?' for _ in values)}) "
                "ON CONFLICT(platform, owner, repo, id) DO NOTHING",
                (*self._key, *values.values()),
            )

    def _update(self, finding: str, **values: Any) -> bool:
        values["updated_at"] = time.time()
        return bool(
            self._db._write(
                f"UPDATE findings SET {', '.join(f'{c} = ?' for c in values)} "
                "WHERE platform = ? AND owner = ? AND repo = ? AND id = ?",
                (*values.values(), *self._key, finding),
            )
        )

    def close(self, finding: str, outcome: str, note: str = "") -> bool:
        state, verdict = OUTCOMES[outcome]
        return self._update(finding, state=state, verdict=verdict, note=note)

    def judge(self, finding: str, verdict: str | None, note: str = "") -> bool:
        """A verdict alone: "valid" says the finding is right, not that it is dealt with."""
        state = "dismissed" if verdict in ("wrong", "trivial") else "open"
        return self._update(finding, state=state, verdict=verdict or "", note=note)

    def mark_fixed(self, finding: str, sha: str, note: str, pr: int = 0) -> bool:
        """Repaired on the branch, or at the head of ``pr``."""
        row = self.get(finding)
        if row is None:
            return False
        elsewhere = [n for n in row["prs"] if n != pr]
        if pr and (elsewhere or row["source"] == "audit"):
            return self._update(finding, prs=json.dumps(elsewhere), repaired_in=pr, note=note)
        return self._update(finding, state="fixed", last_sha=sha, note=note)


def fill_from_reports(db: Any) -> int:
    """Take over what earlier versions kept per review. Runs once, on an empty table."""
    if db._job_rows("SELECT 1 FROM findings LIMIT 1", ()):
        return 0
    verdicts = db.finding_verdicts()
    reports = db.review_reports()
    count = 0
    for job in db.all_review_jobs():
        found = (reports.get(job.id) or {}).get("findings", [])
        if job.kind not in ("review", "review_rest") or not found:
            continue
        ledger = Ledger(db, job.platform, job.owner, job.repo)
        ledger.record(found, source="pr", sha=job.head_sha, pr=job.pr_number)
        for f in found:
            given = verdicts.get((job.platform, job.owner, job.repo, job.pr_number, f["id"]))
            if not given:
                continue
            if given["resolution"]:
                ledger.close(f["id"], given["resolution"], given["note"])
            else:
                ledger.judge(f["id"], given["verdict"], given["note"])
        count += len(found)
    return count
