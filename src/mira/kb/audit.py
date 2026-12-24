"""Whole-repository audit: units, risk order, find and refute, then a code gate."""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from mira.claude_code.checkout import Checkout
from mira.claude_code.types import ClaudeRequest, Runner
from mira.config import ClaudeConfig, LLMConfig
from mira.core.claude_reviewer import EXAMINED, _data_block, _new_tag, corrected
from mira.evaluation import finding_id
from mira.exceptions import UsageLimitError
from mira.kb import prompts
from mira.kb.check import Checker, normalise
from mira.kb.types import (
    AuditFinding,
    AuditReport,
    AuditUnit,
    Evidence,
    FileFact,
    Snapshot,
    Symbol,
)
from mira.ledger import alike
from mira.llm.claude_cli import ClaudeCLIProvider, claude_model

logger = logging.getLogger(__name__)

PROMPT_VERSION = "audit-3"
# One reader finds less in a larger part; with 150 functions each got half a sentence.
UNIT_LINES = 1000
_WALKED = 50
_LARGE_FUNCTION_LINES = 150
_MANY_IMPORTERS = 5
_MAX_CALLERS = 60
_MAX_TESTS = 20
# Rough and unmeasured: USD for one full-size unit, find plus verify.
_COST_PER_UNIT = (0.7, 1.5)
_SEVERITY = {"blocker": 0, "warning": 1, "suggestion": 2}
_VERDICT = {"confirmed": 0, "uncertain": 1, "rejected": 2}

_SENSITIVE = {
    "auth": r"(?i)\b(password|passwd|authenticat\w*|authoriz\w*|jwt|api_?key|secret_?key|oauth)\b",
    "SQL": r"\b(SELECT\s.+\sFROM|INSERT INTO|DELETE FROM|UPDATE \w+ SET)\b|\.execute(many)?\(",
    "subprocess": r"\bsubprocess\.|\bos\.system\(|create_subprocess|\bchild_process\b",
    "eval": r"(?<![\w.])(eval|exec)\(|\bnew Function\(",
    "deserialisation": r"\bpickle\.loads?\(|\byaml\.(unsafe_)?load\(|\bmarshal\.loads\(|\btarfile\.|"
    r"\bzipfile\.|\bObjectInputStream\b",
    "file writes": r"\.write_(text|bytes)\(|\bopen\([^)\n]*['\"][wax]b?\+?['\"]|\bwriteFileSync\b|"
    r"\bshutil\.(rmtree|move|copy)|\bos\.(remove|unlink|rename|replace)\(",
    "network": r"\b(httpx|requests|aiohttp|urllib|socket|websockets)\.|\bfetch\(|\baxios\b|"
    r"@(app|router)\.(get|post|put|delete|patch)\(",
    "crypto": r"\b(hashlib|hmac|bcrypt|createHash)\b|\bsecrets\.|\bfrom cryptography\b",
    "locks/threads": r"\b(threading|multiprocessing)\.|\bconcurrent\.futures\b|"
    r"\basyncio\.(Lock|Semaphore|create_task)\(|\bgo func\b",
}
_SENSITIVE_RE = {name: re.compile(pattern) for name, pattern in _SENSITIVE.items()}


def _object(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required}


_STRING, _INTEGER = {"type": "string"}, {"type": "integer"}

_FIND_SCHEMA = _object(
    {
        "examined": EXAMINED,
        "findings": {
            "type": "array",
            "items": _object(
                {
                    "path": _STRING,
                    "line": _INTEGER,
                    "severity": {"type": "string", "enum": list(_SEVERITY)},
                    "title": _STRING,
                    "body": _STRING,
                    "existing_code": _STRING,
                },
                ["path", "line", "severity", "title", "body", "existing_code"],
            ),
        },
    },
    ["examined", "findings"],
)

_VERIFY_SCHEMA = _object(
    {
        "verdicts": {
            "type": "array",
            "items": _object(
                {
                    "index": _INTEGER,
                    "verdict": {"type": "string", "enum": list(_VERDICT)},
                    "reason": _STRING,
                    "severity": {"type": "string", "enum": list(_SEVERITY)},
                    "unsupported": {"type": "array", "items": _STRING},
                    "evidence": {
                        "type": ["object", "null"],
                        "properties": {
                            "path": _STRING,
                            "line": _INTEGER,
                            "existing_code": _STRING,
                        },
                    },
                },
                ["index", "verdict", "reason"],
            ),
        }
    },
    ["verdicts"],
)


class _Found(BaseModel):
    path: str
    line: int
    severity: Literal["blocker", "warning", "suggestion"]
    title: str
    body: str
    existing_code: str


class _Proof(BaseModel):
    path: str = ""
    line: int = 0
    existing_code: str = ""


class _Verdict(BaseModel):
    index: int
    verdict: Literal["confirmed", "uncertain", "rejected"]
    reason: str
    severity: Literal["blocker", "warning", "suggestion"] | None = None
    unsupported: list[str] = Field(default_factory=list)
    evidence: _Proof | None = None


class _Find(BaseModel):
    examined: list[dict[str, str]] = Field(default_factory=list)
    findings: list[_Found]


class _Verify(BaseModel):
    verdicts: list[_Verdict]


class StepStore(Protocol):
    def get_step(self, key: str) -> dict | None: ...
    def save_step(self, key: str, output: dict, cost_usd: float) -> None: ...
    def latest(
        self, kind: Literal["audit"], platform: str, owner: str, repo: str
    ) -> dict | None: ...


Progress = Callable[[int, int, AuditUnit], None]


@dataclass(frozen=True)
class StructuralNote:
    """A fact about the shape of the code, not a defect."""

    kind: Literal["import cycle", "large function", "untested hub"]
    detail: str


@dataclass
class Comparison:
    new: list[AuditFinding] = field(default_factory=list)
    still_open: list[AuditFinding] = field(default_factory=list)
    gone: list[AuditFinding] = field(default_factory=list)


# ── Units and risk ───────────────────────────────────────────────────────


def _is_large(symbol: Symbol) -> bool:
    return (
        symbol.kind in ("function", "method")
        and symbol.end - symbol.start + 1 > _LARGE_FUNCTION_LINES
    )


def _skip_reason(fact: FileFact, snapshot: Snapshot) -> str:
    if fact.is_test:
        return "test"
    if fact.is_generated:
        return "generated"
    if not fact.language:
        return "unsupported"
    return "unreadable" if snapshot.text(fact.path) is None else ""


def _groups(snapshot: Snapshot, facts: dict[str, FileFact]) -> list[tuple[str, list[str]]]:
    """The snapshot's modules over the auditable files, oversized ones split."""
    left = set(facts)
    named: list[tuple[str, list[str]]] = []
    for module in snapshot.modules():
        paths = sorted(p for p in set(module.paths) if p in left)
        left.difference_update(paths)
        named.append((module.name, paths))
    orphans: dict[str, list[str]] = {}
    for path in sorted(left):
        orphans.setdefault(posixpath.dirname(path) or ".", []).append(path)
    groups: list[tuple[str, list[str]]] = []
    for name, paths in [*named, *orphans.items()]:
        parts: list[list[str]] = []
        size = 0
        for path in paths:
            if not parts or size + facts[path].lines > UNIT_LINES:
                parts.append([])
                size = 0
            parts[-1].append(path)
            size += facts[path].lines
        for i, part in enumerate(parts, 1):
            groups.append((name if len(parts) == 1 else f"{name} ({i}/{len(parts)})", part))
    return groups


def _assess(
    snapshot: Snapshot,
    paths: list[str],
    facts: dict[str, FileFact],
    entry_points: list[tuple[str, str, int]],
) -> tuple[float, list[str]]:
    lines = sum(facts[p].lines for p in paths)
    reasons = [f"{lines} lines"]
    risk = min(lines / UNIT_LINES, 1.0)

    longest = max(
        (s for p in paths for s in snapshot.symbols(p) if _is_large(s)),
        key=lambda s: s.end - s.start,
        default=None,
    )
    if longest:
        length = longest.end - longest.start + 1
        reasons.append(f"{length}-line function ({longest.path}:{longest.start})")
        risk += min(length / 300, 3)

    entries = [e for e in entry_points if e[0] in paths]
    if entries:
        path, name, line = entries[0]
        more = f", {len(entries) - 1} more" if len(entries) > 1 else ""
        reasons.append(f"entry point {name} ({path}:{line}{more})")
        risk += 3

    hits: dict[str, str] = {}
    for path in paths:
        for number, text in enumerate((snapshot.text(path) or "").splitlines(), 1):
            for name, pattern in _SENSITIVE_RE.items():
                if name not in hits and pattern.search(text):
                    hits[name] = f"{path}:{number}"
    reasons += [f"{name} ({hits[name]})" for name in _SENSITIVE if name in hits]
    risk += min(len(hits), 5)

    outside: set[str] = set()
    untested = 0
    # A tree indexed without its tests says nothing about what they cover.
    has_tests = any(f.is_test for f in facts.values())
    for path in paths:
        importers = {i.path for i in snapshot.importers(path)}
        tests = {p for p in importers if p in facts and facts[p].is_test}
        untested += has_tests and not tests
        outside |= importers - tests - set(paths)
    if outside:
        reasons.append(f"imported by {len(outside)} files of other units")
        risk += min(len(outside), 20) / 10
    if untested:
        reasons.append(f"no test imports {untested} of {len(paths)} files")
        risk += 1.5 * untested / len(paths)
    return round(risk, 2), reasons


@dataclass
class Known:
    """What reviews, the wiki and people already established about the repository."""

    # A team's own review rules, trusted.
    rules: str = ""
    # Real defects found earlier, by file.
    history: dict[str, int] = field(default_factory=dict)
    about: Callable[[list[str]], str] = lambda _paths: ""
    # (path, title, code) -> why a person turned this finding down, "" when nobody did.
    turned_down: Callable[[str, str, str], str] = lambda *_finding: ""


def plan_units(snapshot: Snapshot, history: dict[str, int] | None = None) -> list[AuditUnit]:
    """Pending units in risk order, then one skipped unit per reason. No model."""
    every = {f.path: f for f in snapshot.files()}
    skipped: dict[str, list[str]] = {}
    auditable: set[str] = set()
    for path, fact in sorted(every.items()):
        if reason := _skip_reason(fact, snapshot):
            skipped.setdefault(reason, []).append(path)
        else:
            auditable.add(path)
    entries = [(s.path, s.qualname, s.start) for s in snapshot.entry_points()]
    units = []
    for name, paths in _groups(snapshot, {p: every[p] for p in auditable}):
        risk, reasons = _assess(snapshot, paths, every, entries)
        if past := sum((history or {}).get(p, 0) for p in paths):
            # Defects gather where defects were.
            reasons.append(f"{past} real defects found here before")
            risk = round(risk + min(past, 6) / 2, 2)
        units.append(
            AuditUnit(
                module=name,
                paths=paths,
                risk=risk,
                lines=sum(every[p].lines for p in paths),
                reasons=reasons,
            )
        )
    units.sort(key=lambda u: (-u.risk, u.module))
    units += [
        AuditUnit(
            module=f"skipped: {r}",
            paths=p,
            risk=0,
            lines=sum(every[q].lines for q in p),
            state="skipped",
            note=r,
        )
        for r, p in sorted(skipped.items())
    ]
    return units


def estimate_cost(units: list[AuditUnit]) -> tuple[float, float]:
    weight = sum(max(u.lines / UNIT_LINES, 0.25) for u in units if u.state != "skipped")
    low, high = _COST_PER_UNIT
    return round(low * weight, 2), round(high * weight, 2)


def coverage_summary(report: AuditReport) -> str:
    units = [u for u in report.units if u.state != "skipped"]
    covered = [u for u in units if u.state == "covered"]
    failed = sum(u.state == "failed" for u in units)
    skipped = sum(len(u.paths) for u in report.units if u.state == "skipped")
    confirmed = sum(f.verdict == "confirmed" for f in report.findings)
    uncertain = sum(f.verdict == "uncertain" for f in report.findings)
    return (
        f"{len(covered)} of {len(units)} units, {sum(u.lines for u in covered)} of "
        f"{sum(u.lines for u in units)} lines covered; {failed} units failed; "
        f"{skipped} files skipped. Findings: {confirmed} confirmed, {uncertain} uncertain."
    )


# ── Gate and identity ────────────────────────────────────────────────────


def _unnumbered(quote: str) -> str:
    """Drop the line numbers a model copied from the prompt."""
    lines = quote.strip("\n").splitlines()
    if lines and all(re.match(r"\s*\d+\| ?", line) for line in lines):
        return "\n".join(line.split("|", 1)[1] for line in lines)
    return quote


def _gate(checker: Checker, unit: AuditUnit, found: _Found) -> AuditFinding:
    path = found.path.strip().removeprefix("./")
    quote = _unnumbered(found.existing_code)
    line, symbol, reason = found.line, "", ""
    if path not in unit.paths:
        reason = "dropped: the file is not part of the audited unit"
    elif not (at := checker.find(path, quote, found.line)):
        reason = "dropped: the quoted code is not in the file"
    else:
        line = at[0]
        enclosing = checker.snapshot.enclosing(path, line)
        symbol = enclosing.qualname if enclosing else ""
    return AuditFinding(
        fingerprint=finding_id(path, found.title, quote),
        path=path,
        symbol=symbol,
        line=line,
        severity=found.severity,
        title=found.title,
        body=found.body,
        quote=quote,
        verdict="rejected" if reason else "uncertain",
        reason=reason,
    )


def _proof(checker: Checker, proof: _Proof | None) -> Evidence | None:
    if proof is None:
        return None
    path = proof.path.strip().removeprefix("./")
    quote = _unnumbered(proof.existing_code)
    at = checker.find(path, quote, proof.line)
    return Evidence(path=path, start=at[0], end=at[1], quote=quote) if at else None


def _judge(checker: Checker, findings: list[AuditFinding], verdicts: list[_Verdict]) -> None:
    by_index: dict[int, list[_Verdict]] = {}
    for verdict in verdicts:
        by_index.setdefault(verdict.index, []).append(verdict)
    for index, finding in enumerate(findings):
        given = by_index.get(index, [])
        if not given:
            finding.reason = "no verdict"
        elif len({v.verdict for v in given}) > 1:
            finding.reason = "contradicting verdicts"
        else:
            finding.verdict, finding.reason = given[0].verdict, given[0].reason
            if finding.verdict != "confirmed":
                continue
            proofs = [p for v in given if (p := _proof(checker, v.evidence))]
            finding.body = corrected(finding.body, given[0].unsupported) or finding.body
            # Drafts tend to be rated too high, not too low.
            if (level := given[0].severity) and _SEVERITY[level] > _SEVERITY[finding.severity]:
                finding.severity = level
            if proofs:
                finding.reason = f"{finding.reason} [{proofs[0].path}:{proofs[0].start}]"
            else:
                finding.verdict = "uncertain"
                finding.reason = f"confirmed without checkable evidence: {finding.reason}"


def _rank(finding: AuditFinding) -> tuple[int, int]:
    return _VERDICT[finding.verdict], _SEVERITY[finding.severity]


def _dedupe(findings: list[AuditFinding]) -> list[AuditFinding]:
    best: dict[str, AuditFinding] = {}
    for finding in findings:
        kept = best.get(finding.fingerprint)
        if kept is None or _rank(finding) < _rank(kept):
            best[finding.fingerprint] = finding
    return sorted(best.values(), key=lambda f: (*_rank(f), f.path, f.line))


def _still_there(checker: Checker, finding: AuditFinding) -> int:
    """The line the quoted code is on now, 0 when it no longer exists."""
    at = checker.find(finding.path, finding.quote, finding.line)
    return at[0] if at else 0


def _same(a: AuditFinding, b: AuditFinding) -> bool:
    # A renamed enclosing symbol changes the fingerprint but not the code.
    return a.fingerprint == b.fingerprint or (a.path, normalise(a.quote)) == (
        b.path,
        normalise(b.quote),
    )


def compare(previous: AuditReport, current: AuditReport, snapshot: Snapshot) -> Comparison:
    """Gone means the quoted code no longer exists, never that a run did not mention it."""
    checker = Checker(snapshot)
    before = [f for f in previous.findings if f.verdict != "rejected"]
    result = Comparison(
        new=[
            f
            for f in current.findings
            if f.verdict != "rejected" and not any(_same(f, old) for old in before)
        ]
    )
    for old in before:
        (result.still_open if _still_there(checker, old) else result.gone).append(old)
    return result


def _carry(
    checker: Checker, previous: AuditReport, findings: list[AuditFinding]
) -> list[AuditFinding]:
    """Keep earlier open findings, or the next comparison would lose them."""
    result = list(findings)
    for old in previous.findings:
        if old.verdict == "rejected" or not (line := _still_there(checker, old)):
            continue
        same = [i for i, f in enumerate(result) if _same(f, old)]
        if not same:
            result.append(old.model_copy(update={"line": line}))
        elif all(result[i].verdict == "rejected" for i in same):
            result[same[0]] = old.model_copy(
                update={
                    "line": line,
                    "verdict": "uncertain",
                    "reason": "reported earlier, refuted by this run",
                }
            )
    return _dedupe(result)


# ── Structural notes ─────────────────────────────────────────────────────


def _cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected groups of two or more modules."""
    reach: dict[str, set[str]] = {}
    for start in graph:
        seen: set[str] = set()
        todo = list(graph[start])
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(graph.get(node, ()))
        reach[start] = seen
    groups = {tuple(sorted({a} | {b for b in reach[a] if a in reach.get(b, set())})) for a in graph}
    return sorted(list(g) for g in groups if len(g) > 1)


def static_findings(snapshot: Snapshot) -> list[StructuralNote]:
    facts = {f.path: f for f in snapshot.files()}
    own = {p for p, f in facts.items() if not (f.is_test or f.is_generated)}
    modules = snapshot.modules()
    home = {p: m.name for m in modules for p in m.paths}
    # Not module_edges(): a test beside the code would close a cycle that is not there.
    graph: dict[str, set[str]] = {}
    for fact in snapshot.imports():
        # An import inside a function is how a cycle is avoided, not one.
        scope = snapshot.enclosing(fact.path, fact.line)
        if scope and scope.kind in ("function", "method"):
            continue
        source, target = home.get(fact.path), home.get(fact.target)
        if source and target and source != target and {fact.path, fact.target} <= own:
            graph.setdefault(source, set()).add(target)
    notes = [StructuralNote("import cycle", ", ".join(g)) for g in _cycles(graph)]
    large = [s for s in snapshot.symbols() if _is_large(s) and s.path in own]
    notes += [
        StructuralNote("large function", f"{s.path}:{s.start} {s.qualname} {s.end - s.start + 1}")
        for s in sorted(large, key=lambda s: s.start - s.end)
    ]

    has_tests = any(f.is_test for f in facts.values())
    for module in modules if has_tests else []:
        inside = set(module.paths)
        importers = {i.path for p in inside & own for i in snapshot.importers(p)}
        tested = any(p in facts and facts[p].is_test for p in importers)
        outside = importers - inside
        if not tested and len(outside) >= _MANY_IMPORTERS:
            notes.append(
                StructuralNote("untested hub", f"{module.name}: {len(outside)} importing files")
            )
    return notes


# ── Model calls ──────────────────────────────────────────────────────────


def _context(snapshot: Snapshot, unit: AuditUnit) -> tuple[str, str]:
    """Pointers to callers outside the unit and to the tests of its files."""
    inside = set(unit.paths)
    tests = {f.path for f in snapshot.files() if f.is_test}
    callers: dict[tuple[str, int, str], tuple[bool, int]] = {}
    importing: set[str] = set()
    for path in unit.paths:
        importing |= {i.path for i in snapshot.importers(path)} & tests
        for symbol in snapshot.symbols(path):
            for caller in snapshot.callers(symbol):
                site = caller.site
                if site.path in inside or site.path in tests:
                    continue
                key = (site.path, site.line, symbol.qualname)
                rank = (caller.level != "exact", caller.definitions)
                callers[key] = min(rank, callers.get(key, rank))
    ordered = sorted(callers.items(), key=lambda item: (item[1], item[0]))
    lines = [
        f"- {path}:{line} [{'candidate' if candidate else 'exact'}] calls {name}"
        for (path, line, name), (candidate, _) in ordered[:_MAX_CALLERS]
    ]
    if len(ordered) > _MAX_CALLERS:
        lines.append(f"- {len(ordered) - _MAX_CALLERS} more, search for them")
    return "\n".join(lines) or "none found", "\n".join(
        f"- {p}" for p in sorted(importing)[:_MAX_TESTS]
    ) or "none found"


def _numbered(snapshot: Snapshot, path: str) -> str:
    lines = (snapshot.text(path) or "").splitlines()
    return f"### {path}\n" + "\n".join(f"{n}| {text}" for n, text in enumerate(lines, 1))


def _step_key(
    unit: AuditUnit, blobs: dict[str, str], claude: ClaudeConfig, scope: list[str]
) -> str:
    raw = json.dumps(
        [
            PROMPT_VERSION,
            claude.review_model,
            claude.verify_model,
            claude.effort,
            scope,
            [(p, blobs[p]) for p in unit.paths],
        ]
    )
    return "audit:" + hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


async def run_audit(
    snapshot: Snapshot,
    checkout: Checkout,
    claude_config: ClaudeConfig,
    store: StepStore,
    *,
    owner: str,
    repo: str,
    platform: str,
    budget_usd: float,
    max_units: int | None = None,
    on_progress: Progress | None = None,
    runner: Runner | None = None,
    known: Known | None = None,
) -> AuditReport:
    """Audit units in risk order. A finished model call is stored and never paid twice."""
    client = ClaudeCLIProvider(LLMConfig(), claude_config, runner)
    blobs = {f.path: f.blob for f in snapshot.files()}
    known = known or Known()
    units = plan_units(snapshot, known.history)
    system_rules = prompts.AUDIT + (f"\n\n{known.rules}" if known.rules else "")
    planned = [u for u in units if u.state != "skipped"]
    findings: list[AuditFinding] = []
    checker = Checker(snapshot)

    async def step(
        key: str, model: str, system: str, data: str, task: str, schema: dict, shape: Any
    ) -> Any:
        if (stored := store.get_step(key)) is not None:
            return shape.model_validate(stored)
        if client.total_cost_usd >= budget_usd:
            return None
        tag = _new_tag()
        before = client.total_cost_usd
        result = await client.send(
            ClaudeRequest(
                prompt=f"{_data_block(tag, data)}\n\n{task}",
                system_prompt=prompts.fill(system, tag, max_turns=claude_config.review_max_turns),
                model=claude_model(model),
                effort=claude_config.effort,
                json_schema=schema,
                checkout=checkout.id,
                max_turns=claude_config.review_max_turns,
                timeout_seconds=claude_config.timeout_seconds,
            )
        )
        answer = shape.model_validate(result.structured)
        store.save_step(key, answer.model_dump(), client.total_cost_usd - before)
        return answer

    async def audit(unit: AuditUnit) -> list[AuditFinding] | None:
        """None when the budget stopped the unit."""
        dossier = known.about(unit.paths)
        # Without the dossier: a new finding elsewhere is no reason to read the same code again.
        key = _step_key(unit, blobs, claude_config, [platform, owner, repo, system_rules])
        callers, tests = _context(snapshot, unit)
        files = "\n\n".join(_numbered(snapshot, p) for p in unit.paths)
        every = [s for p in unit.paths for s in snapshot.symbols(p) if s.kind != "class"]
        longest = sorted(every, key=lambda s: s.start - s.end)[:_WALKED]
        walk = sorted(longest, key=lambda s: (s.path, s.start))
        functions = [f"- {s.path}:{s.start} {s.qualname}" for s in walk]
        found = await step(
            f"{key}:find",
            claude_config.review_model,
            system_rules,
            f"## Unit files\n{chr(10).join(unit.paths)}\n\n## Callers outside the unit\n{callers}"
            f"\n\n## Tests of these files\n{tests}"
            f"\n\n## What is already known about these files\n{dossier or 'nothing'}"
            f"\n\n## Functions to go through\n{chr(10).join(functions) or 'take them from the code'}"
            f"\n\n## Code\n{files}",
            "Audit the unit shown in the data block above.",
            _FIND_SCHEMA,
            _Find,
        )
        if found is None:
            return None
        if (walked := min(len(found.examined), len(walk))) < len(every):
            unit.note = f"{walked} of {len(every)} functions were followed one by one"
        gated = [_gate(checker, unit, f) for f in found.findings]
        first: dict[str, AuditFinding] = {}
        for f in gated:
            # Two defects can sit on the same line.
            same = first.setdefault(f.fingerprint, f)
            if not (alike(same.title, f.title) or alike(same.body, f.body)):
                f.fingerprint = finding_id(f.path, f.title, f.quote, by_title=True)
            if f.verdict != "rejected" and (why := known.turned_down(f.path, f.title, f.quote)):
                f.verdict, f.reason = "rejected", why
        # Identical findings are judged once.
        open_ = list({f.fingerprint: f for f in gated if f.verdict != "rejected"}.values())
        if open_:
            listed = [
                {
                    "index": i,
                    **f.model_dump(include={"path", "line", "severity", "title", "body"}),
                    "existing_code": f.quote,
                }
                for i, f in enumerate(open_)
            ]
            checked = await step(
                f"{key}:verify",
                claude_config.verify_model,
                prompts.AUDIT_VERIFY,
                f"## Findings\n{json.dumps(listed, indent=1)}\n\n"
                f"## Callers outside the unit\n{callers}",
                "Check every finding in the data block above.",
                _VERIFY_SCHEMA,
                _Verify,
            )
            if checked is None:
                return None
            _judge(checker, open_, checked.verdicts)
        return open_ + [f for f in gated if f.verdict == "rejected"]

    for number, unit in enumerate(planned[:max_units], 1):
        try:
            found = await audit(unit)
        except UsageLimitError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad unit must not end the run
            logger.warning("Audit unit failed: %s", type(exc).__name__)
            unit.state, unit.note = "failed", type(exc).__name__
        else:
            if found is None:
                unit.note = "not reached: budget used up"
            else:
                unit.state = "covered"
                findings += found
        if on_progress:
            on_progress(number, len(planned[:max_units]), unit)

    findings = _dedupe(findings)
    if row := store.latest("audit", platform, owner, repo):
        findings = _carry(checker, AuditReport.model_validate(row["body"]), findings)
    return AuditReport(
        owner=owner,
        repo=repo,
        platform=platform,
        commit=snapshot.commit,
        units=units,
        findings=findings,
        structural_notes=[f"{n.kind}: {n.detail}" for n in static_findings(snapshot)],
        cost_usd=round(client.total_cost_usd, 4),
    )
