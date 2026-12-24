"""Build a book from facts and a checkout, and mark what a new commit made stale."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from mira.claude_code.checkout import Checkout
from mira.claude_code.types import Runner
from mira.config import ClaudeConfig, LLMConfig
from mira.exceptions import UsageLimitError
from mira.kb import prompts
from mira.kb.check import Checker
from mira.kb.diagrams import module_map
from mira.kb.plan import PLAN_SCHEMA, Plan, PlanPage, page_range, plan_facts, verify_plan
from mira.kb.types import Book, DiagramEdge, Evidence, Page, Snapshot, Statement
from mira.kb.writer import Calls, Steps, write_page
from mira.llm.claude_cli import ClaudeCLIProvider

# (pages done, pages in all, slug, page state)
Progress = Callable[[int, int, str, str], None]


async def make_plan(
    calls: Calls,
    snapshot: Snapshot,
    max_pages: int | None = None,
    purposes: dict[str, str] | None = None,
) -> Plan:
    low, high = page_range(snapshot)
    high = min(high, max_pages or high)
    system = prompts.PLAN.replace("{low}", str(min(low, high))).replace("{high}", str(high))
    answer = await calls.ask(
        system=system,
        task="Plan the pages for the repository described in the data block above.",
        data=plan_facts(snapshot, purposes),
        schema=PLAN_SCHEMA,
        model=calls.claude.review_model,
    )
    return verify_plan(snapshot, Plan.model_validate(answer), max_pages)


def new_calls(
    snapshot: Snapshot,
    checkout: Checkout | None,
    claude_config: ClaudeConfig,
    store: Steps,
    budget_usd: float,
    runner: Runner | None = None,
) -> Calls:
    claude = claude_config
    if checkout and not claude.checkout_dir:
        # The runner only reads directories directly below this one.
        claude = claude.model_copy(update={"checkout_dir": str(checkout.path.parent)})
    client = ClaudeCLIProvider(LLMConfig(), claude, runner)
    return Calls(client, claude, store, snapshot, checkout, budget_usd)


def _plan_of(book: Book) -> Plan:
    return Plan(
        pages=[
            PlanPage(
                slug=p.slug,
                title=p.title,
                kind=p.kind,
                parent=p.parent,
                purpose=p.purpose,
                modules=p.modules,
            )
            for p in sorted(book.pages, key=lambda p: p.order)
        ]
    )


async def build_book(
    snapshot: Snapshot,
    checkout: Checkout,
    claude_config: ClaudeConfig,
    store: Steps,
    *,
    owner: str,
    repo: str,
    platform: str = "github",
    ref: str = "",
    plan: Plan | None = None,
    max_pages: int | None = None,
    budget_usd: float,
    previous: Book | None = None,
    on_progress: Progress | None = None,
    purposes: dict[str, str] | None = None,
    runner: Runner | None = None,
) -> Book:
    """Pages of ``previous`` whose evidence still stands are kept without a model call."""
    calls = new_calls(snapshot, checkout, claude_config, store, budget_usd, runner)
    if previous and previous.origin != "generated":
        previous = None
    if plan:
        plan = verify_plan(snapshot, plan, max_pages)
    elif previous:
        plan = verify_plan(snapshot, _plan_of(previous), max_pages)
    else:
        plan = await make_plan(calls, snapshot, max_pages, purposes)

    old = {p.slug: p for p in mark_stale(previous, snapshot).pages} if previous else {}
    limit = asyncio.Semaphore(calls.claude.concurrency)
    done = 0
    stopped: list[UsageLimitError] = []

    def kept(page: PlanPage, order: int) -> Page | None:
        before = old.get(page.slug)
        if not before or before.state not in ("ok", "thin"):
            return None
        if (before.title, before.kind, before.modules) != (page.title, page.kind, page.modules):
            return None
        update: dict[str, object] = {"order": order, "parent": page.parent}
        if page.kind == "architecture":
            fresh = module_map(snapshot)
            update["diagrams"] = [
                *([fresh] if fresh.edges else []),
                *(d for d in before.diagrams if d.kind != "module_map"),
            ]
        return before.model_copy(update=update)

    async def one(page: PlanPage, order: int, checked: list[Page] | None = None) -> Page | None:
        nonlocal done
        result = kept(page, order)
        if result is None:
            async with limit:
                if stopped:
                    return None
                try:
                    result = await write_page(
                        calls,
                        snapshot,
                        page,
                        order,
                        others=plan.pages,
                        checked_pages=checked,
                    )
                except UsageLimitError as exc:
                    # Pages already running finish and are stored before this is raised.
                    stopped.append(exc)
                    return None
        done += 1
        if on_progress:
            on_progress(done, len(plan.pages), result.slug, result.state)
        return result

    numbered = list(enumerate(plan.pages))
    first = [one(p, i) for i, p in numbered if p.kind != "architecture"]
    pages = [p for p in await asyncio.gather(*first) if p]
    # Written last: it is built from the statements that passed.
    for i, page in numbered:
        is_last = page.kind == "architecture" and not stopped
        if is_last and (result := await one(page, i, list(pages))):
            pages.append(result)
    if stopped:
        raise stopped[0]
    return Book(
        owner=owner,
        repo=repo,
        platform=platform,
        ref=ref,
        commit=snapshot.commit,
        pages=sorted(pages, key=lambda p: p.order),
        uncovered_modules=plan.uncovered,
        cost_usd=calls.client.total_cost_usd,
    )


# ── Staleness ────────────────────────────────────────────────────────────


def _relocate(checker: Checker, evidence: list[Evidence]) -> tuple[list[Evidence], bool]:
    """New line numbers where the quote moved, and whether any of it is gone."""
    result = []
    gone = False
    for item in evidence:
        found = checker.locate(item)
        gone = gone or found is None
        result.append(found or item)
    return result, gone


def mark_stale(book: Book, snapshot: Snapshot) -> Book:
    """The book at ``snapshot``: quotes still there move, lost ones make their text stale."""
    checker = Checker(snapshot)
    book = book.model_copy(deep=True)

    def update(item: Statement | DiagramEdge) -> bool:
        if item.status == "rejected":
            return False
        item.evidence, gone = _relocate(checker, item.evidence)
        if gone:
            item.status, item.reason = "stale", "the quoted source changed"
        return item.status == "stale"

    for page in book.pages:
        stale = False
        for section in page.sections:
            for statement in section.statements:
                stale = update(statement) or stale
            for table in section.tables:
                table.evidence, gone = _relocate(checker, table.evidence)
                stale = stale or gone
        for diagram in page.diagrams:
            # The module map is rebuilt from facts, its one example line may change freely.
            if diagram.kind == "module_map":
                continue
            for edge in diagram.edges:
                stale = update(edge) or stale
        inside = {p for m in snapshot.modules() if m.name in page.modules for p in m.paths}
        added = sorted(inside - set(page.covers)) if page.covers else []
        if added:
            names = ", ".join(added[:5]) + (" and more" if len(added) > 5 else "")
            page.note = f"New files are not described yet: {names}. {page.note}".strip()
        if stale or added:
            page.state = "stale"
    book.commit = snapshot.commit
    return book
