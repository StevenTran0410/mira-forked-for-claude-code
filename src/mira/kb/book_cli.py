"""The `book` commands: import, export, check and build."""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import click

from mira.claude_code.checkout import _BANNED, Checkout
from mira.claude_code.settings import claude_config
from mira.config import load_config
from mira.exceptions import LLMError, UsageLimitError
from mira.kb.build import build_book, make_plan, mark_stale, new_calls
from mira.kb.facts import FactStore
from mira.kb.legacy import import_codespectra
from mira.kb.plan import dump_plan, load_plan, page_range
from mira.kb.render import markdown, statements
from mira.kb.store import KnowledgeStore
from mira.kb.types import Book, Snapshot
from mira.kb.writer import BudgetExceededError

# A guess for the confirmation prompt, not measured: one Sonnet run and one small check.
_USD_PER_PAGE = 0.5
_DIR = click.Path(exists=True, file_okay=False, path_type=Path)
_FILE = click.Path(exists=True, dir_okay=False, path_type=Path)
_OUT = click.Path(file_okay=False, path_type=Path)


def _store() -> KnowledgeStore:
    return KnowledgeStore()


@contextmanager
def _snapshot(repo_dir: Path, commit: str = "") -> Iterator[Snapshot]:
    with tempfile.TemporaryDirectory() as tmp:
        facts = FactStore(Path(tmp) / "facts.db")
        try:
            yield facts.snapshot(facts.index_tree(repo_dir, commit).commit)
        finally:
            facts.close()


@contextmanager
def _checkout(snapshot: Snapshot, checkout_dir: str) -> Iterator[Checkout]:
    """A copy of the indexed files, without what Claude would take as instructions."""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(checkout_dir or tmp).resolve()
        checkout_id = secrets.token_hex(16)
        root = base / checkout_id
        root.mkdir(parents=True)
        try:
            for fact in snapshot.files():
                if any(part.casefold() in _BANNED for part in fact.path.split("/")):
                    continue
                target = root / fact.path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((snapshot.text(fact.path) or "").encode())
            yield Checkout(checkout_id, root)
        finally:
            shutil.rmtree(root, ignore_errors=True)


def _write(book: Book, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    files = markdown(book)
    for name, content in files.items():
        (out / name).write_text(content, encoding="utf-8", newline="\n")
    click.echo(f"Wrote {len(files)} files to {out}")


def _save(book: Book) -> int:
    return _store().save("book", book.platform, book.owner, book.repo, book.commit, book)


def _load(book_id: int) -> Book:
    row = _store().get(book_id)
    if not row or row["kind"] != "book":
        raise click.ClickException(f"No book with id {book_id}")
    return Book.model_validate(row["body"])


@click.group("book")
def book() -> None:
    """Documentation of a repository, checked against its source."""


@book.command("import-codespectra")
@click.argument("file", type=_FILE)
@click.option("--repo-dir", type=_DIR, required=True)
@click.option("--owner", required=True)
@click.option("--repo", required=True)
@click.option("--out", type=_OUT, help="Also write Markdown here")
def import_report(file: Path, repo_dir: Path, owner: str, repo: str, out: Path | None) -> None:
    """Import a report of the predecessor app. No model is used."""
    try:
        report = json.loads(file.read_text(encoding="utf-8"))
        with _snapshot(repo_dir) as snapshot:
            result = import_codespectra(report, snapshot, owner, repo)
    except (ValueError, AttributeError) as exc:
        raise click.ClickException(f"Cannot read the report ({type(exc).__name__})") from exc
    click.echo(f"Book {_save(result)}: {len(result.pages)} pages")
    if out:
        _write(result, out)


@book.command("export")
@click.argument("book_id", type=int)
@click.option("--out", type=_OUT, required=True)
def export(book_id: int, out: Path) -> None:
    """Write a stored book as Markdown."""
    _write(_load(book_id), out)


@book.command("check")
@click.argument("book_id", type=int)
@click.option("--repo-dir", type=_DIR, help="Compare the quotes with these files")
def check(book_id: int, repo_dir: Path | None) -> None:
    """Show statement states; exit code 1 when a source changed."""
    result = _load(book_id)
    if repo_dir:
        with _snapshot(repo_dir) as snapshot:
            result = mark_stale(result, snapshot)
    total: Counter[str] = Counter()
    for page in result.pages:
        counts = Counter(s.status for s in statements(page))
        total += counts
        summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
        click.echo(f"{page.slug} [{page.state}]: {summary}")
    click.echo("Total: " + ", ".join(f"{n} {status}" for status, n in sorted(total.items())))
    if any(p.state == "stale" for p in result.pages):
        raise SystemExit(1)


@book.command("build")
@click.option("--repo-dir", type=_DIR, required=True, help="Checkout to document")
@click.option("--owner", required=True)
@click.option("--repo", required=True)
@click.option("--commit", default="", help="Commit id of the checkout, for source links")
@click.option("--ref", default="")
@click.option("--plan", "plan_file", type=_FILE, help="Use this page tree")
@click.option(
    "--write-plan",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Only plan the pages and write the tree here to edit",
)
@click.option("--max-pages", type=click.IntRange(2, 30))
@click.option("--budget", type=click.FloatRange(min=0.0), default=15.0, show_default=True)
@click.option("--out", type=_OUT, help="Also write Markdown here")
def build(
    repo_dir: Path,
    owner: str,
    repo: str,
    commit: str,
    ref: str,
    plan_file: Path | None,
    write_plan: Path | None,
    max_pages: int | None,
    budget: float,
    out: Path | None,
) -> None:
    """Write a book with Claude. Asks before the first model call."""
    config = load_config()
    store = _store()
    try:
        plan = load_plan(plan_file.read_text(encoding="utf-8")) if plan_file else None
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    with _snapshot(repo_dir, commit) as snapshot:
        row = store.latest("book", "github", owner, repo)
        previous = Book.model_validate(row["body"]) if row else None
        pages = len(plan.pages) if plan else min(page_range(snapshot)[1], max_pages or 30)
        if write_plan:
            question = "One model call will plan the pages. Continue?"
        else:
            estimate = min(pages * _USD_PER_PAGE, budget)
            question = (
                f"Up to {pages} pages, about ${estimate:.2f} (rough estimate, "
                f"limit ${budget:.2f}). Continue?"
            )
        click.confirm(question, abort=True)
        claude = claude_config(config)
        try:
            if write_plan:
                calls = new_calls(snapshot, None, claude, store, budget)
                planned = asyncio.run(make_plan(calls, snapshot, max_pages))
                write_plan.write_text(dump_plan(planned), encoding="utf-8", newline="\n")
                click.echo(f"Wrote {write_plan}")
                return
            with _checkout(snapshot, claude.checkout_dir) as checkout:
                result = asyncio.run(
                    build_book(
                        snapshot,
                        checkout,
                        claude,
                        store,
                        owner=owner,
                        repo=repo,
                        ref=ref,
                        plan=plan,
                        max_pages=max_pages,
                        budget_usd=budget,
                        previous=previous,
                        on_progress=lambda done, total, slug, state: click.echo(
                            f"[{done}/{total}] {slug}: {state}"
                        ),
                    )
                )
        except UsageLimitError as exc:
            raise click.ClickException(
                "Usage limit reached. Finished steps are stored; run the same command later."
            ) from exc
        except BudgetExceededError as exc:
            raise click.ClickException("The budget does not allow the planning call.") from exc
        except (LLMError, ValueError) as exc:
            raise click.ClickException(f"Claude failed ({type(exc).__name__})") from exc
    click.echo(f"Book {_save(result)}: {len(result.pages)} pages, ${result.cost_usd:.2f}")
    if result.uncovered_modules:
        click.echo("Not covered: " + ", ".join(result.uncovered_modules))
    if out:
        _write(result, out)
