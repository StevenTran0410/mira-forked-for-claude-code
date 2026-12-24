"""The page tree: one model call over static facts, then checked and editable by a person."""

from __future__ import annotations

import re
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from mira.kb.types import Snapshot

MAX_PAGES = 30
_MAX_README_CHARS = 8_000
_MAX_LIST = 60
_MAX_EDGES = 100
_CENTRAL = 3
_DESCRIBED = 3

PageKind = Literal["overview", "architecture", "subsystem", "flow", "guide"]


class PlanPage(BaseModel):
    slug: str
    title: str
    kind: PageKind = "subsystem"
    parent: str = ""
    purpose: str = ""
    modules: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)


class Plan(BaseModel):
    pages: list[PlanPage]
    uncovered: list[str] = Field(default_factory=list)


_STRINGS = {"type": "array", "items": {"type": "string"}}
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": ["overview", "architecture", "subsystem", "flow", "guide"],
                    },
                    "parent": {"type": "string"},
                    "purpose": {"type": "string"},
                    "modules": _STRINGS,
                    "symbols": _STRINGS,
                },
                "required": ["slug", "title", "kind", "purpose", "modules"],
            },
        }
    },
    "required": ["pages"],
}


def page_range(snapshot: Snapshot) -> tuple[int, int]:
    lines = sum(f.lines for f in snapshot.files() if f.parsed and not f.is_test)
    for limit, pages in ((5_000, (5, 8)), (20_000, (8, 14)), (80_000, (12, 20))):
        if lines < limit:
            return pages
    return (18, MAX_PAGES)


def plan_facts(snapshot: Snapshot, purposes: dict[str, str] | None = None) -> str:
    """The static facts the planner sees, bounded in size; ``purposes`` say what files are for."""
    size = {f.path: f.lines for f in snapshot.files()}
    modules = snapshot.modules()
    imported: dict[str, int] = {}
    for fact in snapshot.imports():
        if fact.target:
            for name in fact.names or ("",):
                key = f"{fact.target}:{name}" if name else fact.target
                imported[key] = imported.get(key, 0) + 1
    readme = next(
        (f.path for f in snapshot.files() if f.path.lower() in ("readme.md", "readme.rst")), ""
    )
    parts: list[str] = []
    listed = []
    for m in modules:
        names = ", ".join(p.rsplit("/", 1)[-1] for p in m.paths[:4])
        listed.append(f"- {m.name} ({m.lines} lines): {names}{' …' if len(m.paths) > 4 else ''}")
        # Without real names to copy, the planner guesses where a writer should start.
        central = [s for p in m.paths for s in snapshot.symbols(p) if s.kind == "class"]
        central.sort(key=lambda s: s.start - s.end)
        listed += [f"  - {s.path}:{s.qualname}" for s in central[:_CENTRAL]]
        described = [p for p in m.paths if p in (purposes or {})]
        described.sort(key=lambda p: -size[p])
        listed += [f"  - {p}: {(purposes or {})[p][:200]}" for p in described[:_DESCRIBED]]
    parts.append("## Modules\n" + "\n".join(listed))
    parts.append(
        "## Entry points\n"
        + "\n".join(f"- {s.path}:{s.qualname}" for s in snapshot.entry_points()[:_MAX_LIST])
    )
    edges = sorted(snapshot.module_edges(), key=lambda e: (-e.count, e.source, e.target))
    parts.append(
        "## Imports between modules\n"
        + "\n".join(f"- {e.source} -> {e.target} ({e.count})" for e in edges[:_MAX_EDGES])
    )
    top = sorted(imported.items(), key=lambda i: (-i[1], i[0]))[:_MAX_LIST]
    parts.append("## Most imported\n" + "\n".join(f"- {name} ({count})" for name, count in top))
    if readme:
        parts.append("## README\n" + (snapshot.text(readme) or "")[:_MAX_README_CHARS])
    return "\n\n".join(parts)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "page"


def verify_plan(snapshot: Snapshot, plan: Plan, max_pages: int | None = None) -> Plan:
    """Drop what names nothing, make slugs unique and list the modules no page covers."""
    modules = [m.name for m in snapshot.modules()]
    symbols = {f"{s.path}:{s.qualname}" for s in snapshot.symbols()}
    limit = min(max_pages or MAX_PAGES, MAX_PAGES)
    pages: list[PlanPage] = []
    renamed: dict[str, str] = {}
    used: set[str] = set()
    wanted = plan.pages[:limit]
    # The architecture page is always there, even if it costs the last one.
    if not any(p.kind == "architecture" for p in wanted):
        wanted = wanted[: limit - 1] + [
            PlanPage(slug="architecture", title="Architecture", kind="architecture")
        ]
    for page in wanted:
        slug = base = _slug(page.slug or page.title)
        number = 2
        while slug in used:
            slug = f"{base}-{number}"
            number += 1
        used.add(slug)
        renamed.setdefault(page.slug, slug)
        pages.append(
            page.model_copy(
                update={
                    "slug": slug,
                    "modules": [m for m in dict.fromkeys(page.modules) if m in modules],
                    "symbols": [s for s in dict.fromkeys(page.symbols) if s in symbols],
                }
            )
        )
    for page in pages:
        parent = renamed.get(page.parent, "")
        page.parent = "" if parent == page.slug else parent
    covered = {m for p in pages if p.kind != "architecture" for m in p.modules}
    return Plan(pages=pages, uncovered=[m for m in modules if m not in covered])


def dump_plan(plan: Plan) -> str:
    return yaml.safe_dump(plan.model_dump(exclude_defaults=True), sort_keys=False, width=100)


def load_plan(text: str) -> Plan:
    """A plan file a person may have edited; raises ValueError when it is not one."""
    try:
        return Plan.model_validate(yaml.safe_load(text))
    except yaml.YAMLError as exc:
        raise ValueError(f"not a YAML plan: {exc}") from exc
