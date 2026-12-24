"""`audit` command group: plan, run and show a whole-repository review."""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import click

from mira.claude_code.checkout import Checkout, _safe_parts
from mira.claude_code.settings import claude_config
from mira.config import load_config
from mira.exceptions import MiraError, UsageLimitError
from mira.kb.audit import (
    Comparison,
    compare,
    coverage_summary,
    estimate_cost,
    plan_units,
    run_audit,
    static_findings,
)
from mira.kb.facts import FactSnapshot, FactStore
from mira.kb.facts_cli import db_option
from mira.kb.store import KnowledgeStore
from mira.kb.types import AuditReport, AuditUnit, Snapshot

_SHOWN = 10

path_argument = click.argument(
    "path", type=click.Path(exists=True, file_okay=False, path_type=Path), default="."
)
json_option = click.option("--json", "as_json", is_flag=True, help="Print JSON.")
units_option = click.option("--max-units", type=click.IntRange(min=1), help="Only the riskiest N.")


@contextmanager
def _indexed(path: Path, db: str) -> Iterator[FactSnapshot]:
    store = FactStore(db)
    try:
        stats = store.index_tree(path, "")
        yield store.snapshot(stats.commit)
    finally:
        store.close()


@contextmanager
def _checkout(snapshot: Snapshot, directory: str) -> Iterator[Checkout]:
    """The indexed text written out for Claude to read, without agent settings files."""
    checkout_id = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        # A shared runner looks directly below its own directory, not ours.
        root = Path(directory or temp) / checkout_id
        root.mkdir(parents=True)
        try:
            for fact in snapshot.files():
                parts = _safe_parts(f"root/{fact.path}")
                text = snapshot.text(fact.path)
                if parts is None or text is None:
                    continue
                target = root.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8", errors="replace", newline="")
            yield Checkout(checkout_id, root)
        finally:
            shutil.rmtree(root, ignore_errors=True)


def _unit_line(number: int, unit: AuditUnit) -> str:
    return f"{number:>3}. {unit.module}  risk {unit.risk:g}  {'; '.join(unit.reasons)}"


def _report_text(report: AuditReport, changes: Comparison | None = None) -> str:
    lines = [coverage_summary(report), f"Cost of this run: {report.cost_usd:.2f} USD"]
    if changes is not None:
        lines.append(
            f"Since the last audit: {len(changes.new)} new, "
            f"{len(changes.still_open)} still open, {len(changes.gone)} gone."
        )
    shown = [f for f in report.findings if f.verdict != "rejected"]
    for f in shown[:_SHOWN]:
        lines.append(f"\n[{f.severity}, {f.verdict}] {f.path}:{f.line} {f.title}")
        lines.append(f"   {f.body}")
    if len(shown) > _SHOWN:
        lines.append(f"\n{len(shown) - _SHOWN} more findings: use --json")
    for unit in report.units:
        if unit.state == "failed":
            lines.append(f"\nFailed: {unit.module} ({unit.note})")
    return "\n".join(lines)


def _exit_code(report: AuditReport) -> int:
    if any(f.severity == "blocker" and f.verdict == "confirmed" for f in report.findings):
        return 1
    return 2 if any(u.state in ("pending", "failed") for u in report.units) else 0


@click.group(name="audit")
def audit() -> None:
    """Review a whole repository, unit by unit."""


@audit.command()
@path_argument
@units_option
@db_option
@json_option
def plan(path: Path, max_units: int | None, db: str, as_json: bool) -> None:
    """Units in risk order and a cost estimate for PATH. No model is called."""
    with _indexed(path, db) as snapshot:
        units = plan_units(snapshot)
        notes = static_findings(snapshot)
    planned = [u for u in units if u.state != "skipped"]
    skipped = [u for u in units if u.state == "skipped"]
    low, high = estimate_cost(planned[:max_units])
    if as_json:
        click.echo(
            json.dumps(
                {
                    "units": [u.model_dump() for u in units],
                    "structural_notes": [{"kind": n.kind, "detail": n.detail} for n in notes],
                    "estimate_usd": [low, high],
                },
                indent=2,
            )
        )
        return
    for number, unit in enumerate(planned[:max_units], 1):
        click.echo(_unit_line(number, unit))
    for unit in skipped:
        click.echo(f"skipped ({unit.note}): {len(unit.paths)} files")
    click.echo(
        f"{len(planned)} units, {sum(u.lines for u in planned)} lines. Estimate for "
        f"{len(planned[:max_units])}: {low:g}-{high:g} USD nominal (rough, not measured)."
    )
    if notes:
        click.echo("\nStructural notes (facts about code shape, not defects):")
        for note in notes:
            click.echo(f"  {note.kind}: {note.detail}")


@audit.command()
@path_argument
@click.option("--budget", type=click.FloatRange(min=0), required=True, help="Stop after N USD.")
@units_option
@click.option("--owner", default="local", show_default=True)
@click.option("--repo", default="", help="Default: the directory name.")
@click.option("--platform", default="local", show_default=True)
@db_option
@json_option
def run(
    path: Path,
    budget: float,
    max_units: int | None,
    owner: str,
    repo: str,
    platform: str,
    db: str,
    as_json: bool,
) -> None:
    """Audit PATH with Claude, after you confirm the estimate."""
    repo = repo or path.resolve().name
    try:
        claude = claude_config(load_config())
        with _indexed(path, db) as snapshot:
            planned = [u for u in plan_units(snapshot) if u.state != "skipped"][:max_units]
            low, high = estimate_cost(planned)
            click.confirm(
                f"Audit {len(planned)} units ({sum(u.lines for u in planned)} lines) with "
                f"{claude.review_model}: about {low:g}-{high:g} USD nominal (rough, not "
                f"measured; finished units are free), stopping after {budget:g} USD. Continue?",
                abort=True,
                err=True,
            )
            store = KnowledgeStore()
            previous = store.latest("audit", platform, owner, repo)
            shared = claude.checkout_dir if claude.runner_url else ""
            with _checkout(snapshot, shared) as checkout:
                report = asyncio.run(
                    run_audit(
                        snapshot,
                        checkout,
                        claude.model_copy(update={"checkout_dir": str(checkout.path.parent)}),
                        store,
                        owner=owner,
                        repo=repo,
                        platform=platform,
                        budget_usd=budget,
                        max_units=max_units,
                        on_progress=lambda n, total, unit: click.echo(
                            f"[{n}/{total}] {unit.module}: {unit.state}", err=True
                        ),
                    )
                )
            changes = (
                compare(AuditReport.model_validate(previous["body"]), report, snapshot)
                if previous
                else None
            )
            number = store.save("audit", platform, owner, repo, report.commit, report)
    except UsageLimitError as exc:
        click.echo(f"{exc}\nFinished steps are stored; run again to resume.", err=True)
        raise SystemExit(2) from exc
    except MiraError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(report.model_dump_json(indent=2))
    else:
        click.echo(_report_text(report, changes))
    click.echo(f"Saved as audit {number}.", err=True)
    raise SystemExit(_exit_code(report))


@audit.command()
@click.argument("audit_id", metavar="ID", type=int)
@json_option
def show(audit_id: int, as_json: bool) -> None:
    """Print a stored audit."""
    row = KnowledgeStore().get(audit_id)
    if row is None or row["kind"] != "audit":
        raise click.ClickException(f"no audit with id {audit_id}")
    report = AuditReport.model_validate(row["body"])
    click.echo(report.model_dump_json(indent=2) if as_json else _report_text(report))
    raise SystemExit(_exit_code(report))
