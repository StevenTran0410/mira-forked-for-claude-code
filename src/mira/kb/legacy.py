"""Turn a report of the predecessor app into a book, without a model."""

from __future__ import annotations

import re
from typing import Any

from mira.kb.plan import PageKind
from mira.kb.types import Book, Evidence, Page, Section, Snapshot, Statement
from mira.redact import redact

# Section letter, page title, kind. K is the report's verdict on itself and is left out.
_SECTIONS: tuple[tuple[str, str, PageKind], ...] = (
    ("A", "Overview", "overview"),
    ("L", "Summary", "guide"),
    ("B", "Architecture", "architecture"),
    ("C", "Repository layout", "guide"),
    ("F", "Features", "subsystem"),
    ("G", "Key files", "guide"),
    ("H", "Reading path", "guide"),
    ("D", "Conventions", "guide"),
    ("E", "Team rules", "guide"),
    ("I", "Glossary", "guide"),
    ("J", "Risks", "guide"),
)
# Bookkeeping of the old app, and diagrams it drew without evidence.
_SKIPPED = frozenset(
    {
        "confidence",
        "blind_spots",
        "evidence_files",
        "retrieved_chunk_ids",
        "mermaid_diagram",
        "sequence_diagram",
    }
)
_PATH_KEYS = (
    "evidence_files",
    "evidence",
    "file",
    "path",
    "entrypoint",
    "key_files",
    "reading_order",
)
_LEAD_KEYS = ("title", "name", "term", "rule", "path", "file", "category")
_PATH = re.compile(r"^(?P<path>[\w@.\-/\[\]()+ ]*?)(?::(?P<line>\d+))?(?::.*)?$")


def _humanise(key: str) -> str:
    return key.replace("_", " ").capitalize()


def _cited(value: Any) -> list[tuple[str, int]]:
    """(path, line) pairs from strings such as "a/b.py:12" or "a.py, c.py (startup)"."""
    if isinstance(value, list):
        return [c for v in value for c in _cited(v)]
    if not isinstance(value, str):
        return []
    found = []
    for part in value.split(", "):
        match = _PATH.match(part.split(" (")[0].strip().replace("\\", "/").removeprefix("./"))
        if not match:
            continue
        path = match["path"].strip()
        if " " not in path and ("/" in path or re.search(r"\.\w{1,6}$", path)):
            found.append((path, int(match["line"] or 0)))
    return found


class _Importer:
    def __init__(self, snapshot: Snapshot | None) -> None:
        self.files = {f.path for f in snapshot.files()} if snapshot else None
        self.dirs = {
            p.rsplit("/", i)[0] for p in self.files or () for i in range(1, p.count("/") + 1)
        }
        self.dropped = 0

    def entry(self, text: str, cited: list[tuple[str, int]]) -> Statement:
        cited = list(dict.fromkeys(cited))
        statement = Statement(text=redact(text))
        if self.files is not None:
            known = [(p, n) for p, n in cited if p in self.files or p.rstrip("/") in self.dirs]
            if cited and not known:
                self.dropped += 1
                statement.status = "rejected"
                statement.reason = "cited files are not in the repository"
                return statement
            if missing := len(cited) - len(known):
                statement.reason = f"{missing} cited files are not in the repository"
            cited = [(p, n) for p, n in known if p in self.files]
        statement.evidence = [Evidence(path=p, start=n, end=n) for p, n in cited]
        return statement

    def item(self, value: Any) -> Statement | None:
        """One line of text for a string or a small object, whatever its keys are."""
        if isinstance(value, str):
            return self.entry(value, _cited(value)) if value.strip() else None
        if not isinstance(value, dict):
            return None
        cited = [c for k in _PATH_KEYS for c in _cited(value.get(k))]
        lead = next((k for k in _LEAD_KEYS if isinstance(value.get(k), str) and value[k]), "")
        plain: list[str] = []
        labelled: list[str] = []
        for key, field in value.items():
            # The cited files are shown as sources, not repeated in the text.
            if key == lead or key in _SKIPPED or key in ("order", "evidence"):
                continue
            if field in ("", [], None):
                continue
            if isinstance(field, list):
                field = ", ".join(str(f) for f in field if isinstance(f, str))
            if not isinstance(field, str | int | float) or field == "":
                continue
            if key in ("description", "definition", "reason", "role"):
                plain.append(str(field))
            else:
                labelled.append(f"{_humanise(key)}: {field}")
        text = ". ".join(r.rstrip(".") for r in plain + labelled)
        if lead:
            head = value[lead]
            text = f"{head}: {text}" if text else head
        return self.entry(text, cited) if text else None

    def sections(self, title: str, body: dict[str, Any]) -> list[Section]:
        overall = _cited(body.get("evidence_files"))
        result = []
        loose: list[Statement] = []
        for key, value in body.items():
            if key in _SKIPPED:
                continue
            if isinstance(value, str):
                if value.strip():
                    loose.append(self.entry(f"{_humanise(key)}: {value}", overall))
            elif isinstance(value, dict):
                # Named single objects, such as "entrypoint" or "naming_style".
                if found := self.item(value):
                    found.text = f"{_humanise(key)}: {found.text}"
                    loose.append(found)
            elif isinstance(value, list):
                items = [s for s in map(self.item, value) if s]
                if items:
                    result.append(Section(heading=_humanise(key), statements=items))
        if loose:
            result.insert(0, Section(heading=title, statements=loose))
        return result


def import_codespectra(
    report: dict[str, Any], snapshot: Snapshot | None, owner: str, repo: str
) -> Book:
    """Nothing is checked beyond the files existing, so entries stay "unchecked"."""
    sections = report.get("sections")
    if not isinstance(sections, dict):
        raise ValueError("not a CodeSpectra report: no sections")
    pages: list[Page] = []
    for letter, title, kind in _SECTIONS:
        body = sections.get(letter)
        if not isinstance(body, dict):
            continue
        importer = _Importer(snapshot)
        content = importer.sections(title, body)
        if not content:
            continue
        cited = {e.path for s in content for st in s.statements for e in st.evidence}
        blind = body.get("blind_spots")
        pages.append(
            Page(
                slug=title.lower().replace(" ", "-"),
                title=title,
                kind=kind,
                order=len(pages),
                sections=content,
                not_found=[redact(str(b)) for b in blind] if isinstance(blind, list) else [],
                files_read=sorted(cited),
                note=f"{importer.dropped} entries dropped: cited files not found."
                if importer.dropped
                else "",
            )
        )
    return Book(
        owner=owner,
        repo=repo,
        commit=snapshot.commit if snapshot else "",
        origin="imported",
        pages=pages,
    )
