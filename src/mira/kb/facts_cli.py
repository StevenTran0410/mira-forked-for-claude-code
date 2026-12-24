"""`facts` command group: index a directory and query what was found."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import click

from mira.kb.facts import FactSnapshot, FactStore

DEFAULT_DB = ".perspecular/facts.db"

db_option = click.option("--db", default=DEFAULT_DB, show_default=True, help="Index file.")
commit_option = click.option("--commit", default="", help="Commit or ref; default: the latest.")


@contextmanager
def _snapshot(db: str, commit: str) -> Iterator[FactSnapshot]:
    if not Path(db).is_file():
        raise click.ClickException(f"no index at {db}; run `facts index` first")
    store = FactStore(db)
    try:
        snapshot = store.snapshot(commit) if commit else store.latest()
        if snapshot is None:
            raise click.ClickException("the index is empty")
        yield snapshot
    except KeyError as error:
        raise click.ClickException(str(error.args[0])) from error
    finally:
        store.close()


@click.group(name="facts")
def facts() -> None:
    """Static facts of a repository: no model, no network."""


@facts.command()
@click.argument("path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--commit", default="", help="Name of this state; default: a content hash.")
@db_option
def index(path: Path, commit: str, db: str) -> None:
    """Index the directory PATH."""
    store = FactStore(db)
    try:
        stats = store.index_tree(path, commit)
    finally:
        store.close()
    click.echo(
        f"{stats.commit}: {stats.files} files, {stats.parsed} parsed, {stats.reused} reused, "
        f"{stats.symbols} symbols, {len(stats.failed)} failed, {stats.seconds:.1f}s"
    )
    for name in stats.failed:
        click.echo(f"  failed: {name}")


@facts.command()
@click.argument("query")
@click.option("--limit", default=10, show_default=True)
@commit_option
@db_option
def search(query: str, limit: int, commit: str, db: str) -> None:
    """Search symbols and text."""
    with _snapshot(db, commit) as snapshot:
        for hit in snapshot.search(query, limit):
            click.echo(f"{hit.path}:{hit.start}-{hit.end}  {hit.symbol}")


@facts.command()
@click.argument("name")
@commit_option
@db_option
def callers(name: str, commit: str, db: str) -> None:
    """Who calls NAME (a name or Class.method)."""
    with _snapshot(db, commit) as snapshot:
        found = [
            s
            for s in snapshot.symbols(name=name.rpartition(".")[2])
            if f".{s.qualname}".endswith(f".{name}")
        ]
        if not found:
            raise click.ClickException(f"no symbol named {name}")
        for symbol in found:
            click.echo(f"{symbol.path}:{symbol.start}  {symbol.qualname}")
            for caller in snapshot.callers(symbol):
                site = caller.site
                note = "" if caller.level == "exact" else f", {caller.definitions} definitions"
                click.echo(f"  [{caller.level}{note}] {site.path}:{site.line}  {site.text}")


@facts.command(name="map")
@commit_option
@db_option
def map_(commit: str, db: str) -> None:
    """Modules, the imports between them, and entry points."""
    with _snapshot(db, commit) as snapshot:
        click.echo("modules:")
        for module in snapshot.modules():
            click.echo(f"  {module.name}  ({len(module.paths)} files, {module.lines} lines)")
        click.echo("edges:")
        for edge in snapshot.module_edges():
            click.echo(f"  {edge.source} -> {edge.target}  x{edge.count}  {edge.example}")
        click.echo("entry points:")
        for symbol in snapshot.entry_points():
            click.echo(f"  {symbol.path}:{symbol.start}  {symbol.qualname}")
