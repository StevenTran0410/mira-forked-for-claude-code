"""What the product already knows about some files, for whoever works on them next.

Pull request review, audit and coding agents read the same dossier: the wiki's checked
statements, open findings, and findings a person turned down.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from mira.index.hybrid import purposes
from mira.kb.check import Checker
from mira.kb.store import KnowledgeStore
from mira.kb.types import Book, Snapshot
from mira.ledger import Ledger

_STATEMENTS, _FINDINGS = 25, 20
_CHECKED = ("proven", "supported")


@dataclass
class Dossier:
    purposes: dict[str, str] = field(default_factory=dict)
    pages: list[str] = field(default_factory=list)
    # {"page", "slug", "text", "path", "line"}
    statements: list[dict[str, Any]] = field(default_factory=list)
    # The same, where the source under the statement is no longer there.
    outdated: list[dict[str, Any]] = field(default_factory=list)
    open: list[dict[str, Any]] = field(default_factory=list)
    dismissed: list[dict[str, Any]] = field(default_factory=list)

    def text(self) -> str:
        """Short sections for a prompt or an agent; "" when nothing is known."""
        parts: list[str] = []
        if self.purposes:
            lines = [f"- {path}: {text}" for path, text in sorted(self.purposes.items())]
            parts.append(
                "### What these files are for (a model's reading, not checked)\n"
                + _cap(lines, _FINDINGS)
            )
        if self.pages:
            parts.append("### Wiki pages about these files\n" + "\n".join(self.pages))
        if self.statements:
            lines = [f"- {s['text']} ({s['path']}:{s['line']})" for s in self.statements]
            parts.append("### Checked statements about this code\n" + _cap(lines, _STATEMENTS))
        if self.outdated:
            lines = [f"- {s['text']} ({s['path']})" for s in self.outdated]
            parts.append(
                "### Statements that were true before their source changed\n"
                + _cap(lines, _STATEMENTS)
            )
        if self.open:
            lines = [f"- [{f['id']}] {f['path']}:{f['line']} {f['title']}" for f in self.open]
            parts.append("### Findings already known and open\n" + _cap(lines, _FINDINGS))
        if self.dismissed:
            lines = [
                f"- {f['path']} {f['title']}: {f['verdict'] or f['state']}"
                + (f", {f['note']}" if f["note"] else "")
                for f in self.dismissed
            ]
            parts.append("### Findings a person turned down\n" + _cap(lines, _FINDINGS))
        return "\n\n".join(parts)


def _cap(lines: list[str], limit: int) -> str:
    more = [f"- and {len(lines) - limit} more"] if len(lines) > limit else []
    return "\n".join([*lines[:limit], *more])


def latest_book(db: Any, platform: str, owner: str, repo: str) -> Book | None:
    """An imported report was never checked, so nobody builds on it."""
    row = KnowledgeStore(db).latest("book", platform, owner, repo)
    book = Book.model_validate(row["body"]) if row else None
    return book if book and book.origin == "generated" else None


def _here(
    rows: list[dict[str, Any]], checker: Checker, pr: int | None, changed: Collection[tuple]
) -> list[dict[str, Any]]:
    """The findings that exist in this version of the code, at their present line."""
    kept = []
    for row in rows:
        found = checker.find(row["path"], row["quote"], row["line"]) if row["quote"] else None
        if pr not in row["prs"]:
            if row["repaired_in"] == pr and pr or (row["quote"] and not found):
                continue
            # The change itself brings this code, so it has to be reported for it as well.
            if found and any((row["path"], n) in changed for n in range(found[0], found[1] + 1)):
                continue
        kept.append({**row, "line": found[0]} if found else row)
    return kept


def _read_book(dossier: Dossier, book: Book, checker: Checker, paths: Collection[str]) -> None:
    covering = {m.name for m in checker.snapshot.modules() if any(p in paths for p in m.paths)}
    for page in book.pages:
        about = covering & set(page.modules)
        for section in page.sections:
            for statement in section.statements:
                cited = [e for e in statement.evidence if e.path in paths and e.quote]
                if statement.status not in _CHECKED or not cited:
                    continue
                about.add(page.slug)
                found = [checker.locate(e) for e in cited]
                entry = {
                    "page": page.title,
                    "slug": page.slug,
                    "text": statement.text,
                    "path": cited[0].path,
                    "line": found[0].start if found[0] else cited[0].start,
                }
                (dossier.statements if all(found) else dossier.outdated).append(entry)
        if about and page.kind not in ("overview", "architecture"):
            dossier.pages.append(f"- {page.title}: {page.purpose}")


def collect(
    db: Any,
    platform: str,
    owner: str,
    repo: str,
    snapshot: Snapshot | None,
    paths: Collection[str],
    *,
    pr: int | None = None,
    changed: Collection[tuple[str, int]] = (),
) -> Dossier:
    """``pr`` adds the open findings of that pull request wherever they are; ``changed`` are
    the (path, line) pairs it adds."""
    paths = set(paths)
    ledger = Ledger(db, platform, owner, repo)
    dossier = Dossier(open=ledger.open(pr=pr, paths=paths), dismissed=ledger.dismissed(paths))
    if snapshot is not None:
        checker = Checker(snapshot)
        dossier.open = _here(dossier.open, checker, pr, changed)
        dossier.purposes = purposes(platform, owner, repo, snapshot, paths)
        if book := latest_book(db, platform, owner, repo):
            _read_book(dossier, book, checker, paths)
    return dossier


_current: dict[tuple[int, str], Book] = {}


def current(knowledge_id: int, book: Book) -> tuple[Book, str]:
    """The book compared with the newest indexed commit of its branch, and that commit.

    Computed when read and never stored, so a reverted change makes a page fresh again.
    """
    from mira.kb.build import mark_stale
    from mira.kb.facts import FactStore
    from mira.kb.jobs import facts_path

    path = facts_path(book.platform, book.owner, book.repo)
    if book.origin != "generated" or not path.exists():
        return book, book.commit
    facts = FactStore(path)
    try:
        snapshot = facts.latest(book.ref)
        if snapshot is None or snapshot.commit == book.commit:
            return book, book.commit
        key = (knowledge_id, snapshot.commit)
        if key not in _current:
            if len(_current) > 50:
                _current.clear()
            _current[key] = mark_stale(book, snapshot)
        return _current[key].model_copy(deep=True), snapshot.commit
    finally:
        facts.close()


def team_rules(db: Any, platform: str, owner: str, repo: str) -> str:
    """The team's own review rules, as trusted text for a system prompt."""
    from mira.config import load_config
    from mira.index.store import IndexStore

    rules: list[str] = []
    for text in db.get_global_rules_text():
        title, colon, content = text.partition(": ")
        rules.append(f"### {title if colon else 'Global rule'}\n{content if colon else text}")
    store = IndexStore.open(owner, repo, platform=platform)
    try:
        rules += [f"### {c.title}\n{c.content}" for c in store.list_review_context()]
    finally:
        store.close()
    parts = ["## Review rules of this team\n" + "\n".join(rules)] if rules else []
    if instructions := (load_config().review.custom_instructions or "").strip():
        parts.append(f"## Operator instructions\n{instructions}")
    return "\n\n".join(parts)
