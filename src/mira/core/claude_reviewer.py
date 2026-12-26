"""Review with Claude Code: it reads a checkout, then tries to refute what it found."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import secrets
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mira.claude_code.checkout import Checkout, checkout, default_checkout_dir
from mira.claude_code.types import ClaudeRequest, Runner
from mira.config import ClaudeConfig, LLMConfig, MiraConfig
from mira.core.context import build_file_context_string
from mira.exceptions import UsageLimitError
from mira.kb import prompts
from mira.kb.check import find_quote
from mira.llm.claude_cli import ClaudeCLIProvider, claude_model
from mira.llm.prompts.verify_fixes import _extract_issue_description
from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL
from mira.models import FileDiff, PRInfo, ReviewComment, UnresolvedThread

_MAX_VERIFY_DIFF_CHARS = 1_000_000
# With more, the check has too few turns left to read the code for each one.
_VERIFY_AT_ONCE = 12
# Look-ups the prompt allows: with the code handed over, and when the index has none to give.
_LOOK_UPS, _LOOK_UPS_ALONE = 8, 25
_CHANGED_CODE = "the diff, the changed functions, places that call them and functions they call"
_CODE_AT = "the findings, the code at each of them, its callers and what it calls"
CONFIRMED, REJECTED, UNCERTAIN = "confirmed", "rejected", "uncertain"
_LEVELS = ["blocker", "warning", "suggestion"]


_TEXT = {"type": "string"}
EXAMINED = {
    "type": "array",
    "description": "One entry per listed function.",
    "items": {
        "type": "object",
        "properties": {
            "function": _TEXT,
            "tried": _TEXT,
            "result": _TEXT,
            "outcome": {"type": "string", "enum": ["holds", "fails", "doubtful"]},
        },
        "required": ["function", "tried", "result", "outcome"],
    },
}


def _review_schema() -> dict[str, Any]:
    """The shared review schema without what this engine's prompt does not use."""
    schema: dict[str, Any] = copy.deepcopy(SUBMIT_REVIEW_TOOL["function"]["parameters"])  # type: ignore[index]
    del schema["properties"]["metadata"]
    schema["properties"]["key_issues"]["description"] = "The zero to three most important ones."
    comment = schema["properties"]["comments"]["items"]["properties"]
    del comment["agent_prompt"]
    comment["severity"]["enum"] = _LEVELS
    # First, so that the comments follow from it.
    schema["properties"] = {"examined": EXAMINED, **schema["properties"]}
    schema["required"] = ["examined", *schema["required"]]
    return schema


_PLACE = {
    "type": ["object", "null"],
    "properties": {
        "path": {"type": "string"},
        "line": {"type": "integer"},
        "existing_code": {"type": "string"},
    },
}
REVIEW_SCHEMA = _review_schema()
_VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "verdict": {"type": "string", "enum": [CONFIRMED, REJECTED, UNCERTAIN]},
                    "reason": {"type": "string"},
                    "duplicate_of": {"type": ["integer", "null"]},
                    "severity": {"type": "string", "enum": _LEVELS},
                    "unsupported": {"type": "array", "items": {"type": "string"}},
                    "evidence": _PLACE,
                },
                "required": ["index", "verdict", "reason"],
            },
        }
    },
    "required": ["verdicts"],
}
_RECHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "state": {"type": "string", "enum": ["fixed", "open", "unclear"]},
                    "reason": {"type": "string"},
                    "evidence": _PLACE,
                },
                "required": ["index", "state", "reason"],
            },
        }
    },
    "required": ["answers"],
}


@dataclass
class ReviewContext:
    """What the review is told besides the diff. Only custom rules are trusted."""

    pr_title: str = ""
    pr_description: str = ""
    learned_rules: list[str] = field(default_factory=list)
    custom_rules: list[dict[str, str]] = field(default_factory=list)
    open_threads: list[UnresolvedThread] = field(default_factory=list)
    resolved_threads: list[dict] = field(default_factory=list)
    team_conventions: str = ""
    file_history: dict = field(default_factory=dict)
    impact: str = ""
    # What the wiki and earlier findings say about these files.
    known: str = ""
    # "path:line name" of what the change adds or modifies.
    functions: list[str] = field(default_factory=list)
    # Code around the change, from the index.
    code: str = ""
    # Changed test files, which are named and not read.
    tests: list[str] = field(default_factory=list)
    review_round: int = 1


@dataclass
class Verdict:
    verdict: str = UNCERTAIN
    reason: str = "no verdict"
    path: str = ""
    line: int = 0
    duplicate_of: int | None = None
    severity: str = ""
    # Sentences of the finding's text the code does not support.
    unsupported: list[str] = field(default_factory=list)


def _data_block(tag: str, text: str) -> str:
    token = tag.rsplit("-", 1)[1]
    # Until gone: removing one copy must not join another.
    while token in text:
        text = text.replace(token, "")
    return f"<{tag}>\n{text}\n</{tag}>"


def _new_tag() -> str:
    return f"data-{secrets.token_hex(16)}"


def _trusted_rules(context: ReviewContext, config: MiraConfig) -> str:
    parts: list[str] = []
    if context.custom_rules:
        parts.append("## Review rules of this team")
        parts.extend(
            f"### {r.get('title', '')}\n{r.get('content', '')}" for r in context.custom_rules
        )
    if instructions := (config.review.custom_instructions or "").strip():
        parts.append(f"## Operator instructions\n{instructions}")
    if config.review.focus_only_on_problems:
        parts.append("Report only critical problems, bugs and security issues.")
    if context.review_round > 1:
        parts.append(
            "This is a follow-up review of new commits. Report only warnings and blockers, "
            "and do not repeat earlier findings."
        )
    return "\n\n".join(parts)


def _review_data(files: list[FileDiff], context: ReviewContext, notes: list[str]) -> str:
    parts: list[str] = []
    if context.pr_title:
        parts.append(f"## Pull request title\n{context.pr_title}")
    if context.pr_description:
        parts.append(f"## Pull request description\n{context.pr_description}")
    if context.team_conventions:
        parts.append(f"## Team conventions from the repository\n{context.team_conventions}")
    # Derived from review comments anyone can write, so data and not instructions.
    if context.learned_rules:
        lines = [f"- {rule}" for rule in context.learned_rules]
        parts.append("## Preferences learned from review feedback\n" + "\n".join(lines))
    if context.open_threads:
        lines = [
            f"- {t.path}:{t.line} {_extract_issue_description(t.body)}"
            for t in context.open_threads
        ]
        parts.append("## Open findings on this pull request\n" + "\n".join(lines))
    if context.resolved_threads:
        lines = [
            f"- {t.get('path')}:{t.get('line')} {t.get('description')}"
            for t in context.resolved_threads
        ]
        parts.append("## Findings already addressed\n" + "\n".join(lines))
    if context.file_history:
        lines = [
            f"- {path}: {e.sha} {e.message}"
            for path, entries in context.file_history.items()
            for e in entries
        ]
        parts.append("## Recent commits of the changed files\n" + "\n".join(lines))
    if context.impact:
        parts.append(
            "## Known uses of the changed code (from a static index, incomplete)\n" + context.impact
        )
    if context.known:
        parts.append(f"## What is already known about these files\n{context.known}")
    if context.functions:
        lines = [f"- {name}" for name in context.functions]
        parts.append("## Functions this change adds or modifies\n" + "\n".join(lines))
    if notes:
        parts.append("## Files missing from the checkout\n" + "\n".join(notes))
    parts.append("## Changed files\n" + "\n".join(f.path for f in files))
    if context.tests:
        parts.append("## Changed test files (not shown)\n" + "\n".join(context.tests))
    parts.append("## Diff\n" + "\n\n".join(build_file_context_string(f) for f in files))
    if context.code:
        parts.append(f"## Code around the change\n{context.code}")
    return "\n\n".join(parts)


def _proof(root: Path, evidence: dict[str, Any]) -> int:
    """The line that proves something, 0 when the place or the quoted code is not there."""
    path, line = str(evidence.get("path") or ""), evidence.get("line")
    try:
        base = root.resolve()
        target = (base / path).resolve()
        if not path or not target.is_relative_to(base) or not target.is_file():
            return 0
        text = target.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return 0
    line = line if isinstance(line, int) else 0
    if quote := str(evidence.get("existing_code") or "").strip():
        found = find_quote(text, quote, line)
        return found[0] if found else 0
    return line if 1 <= line <= len(text.splitlines()) else 0


def _instructions(prompt: str, tag: str, given: str, code: str, count: int = 0) -> str:
    look_ups = max(_LOOK_UPS, count) if code else _LOOK_UPS_ALONE
    return prompts.fill(prompt, tag, given=given if code else "the diff", lookups=look_ups)


def _verdicts(structured: Any, count: int, root: Path) -> list[Verdict]:
    result = [Verdict() for _ in range(count)]
    seen: set[int] = set()
    for item in structured.get("verdicts", []):
        index = item["index"]
        if not 0 <= index < count:
            continue
        evidence = item.get("evidence") or {}
        line = _proof(root, evidence)
        verdict = Verdict(
            item["verdict"],
            item["reason"],
            str(evidence.get("path") or ""),
            line,
            item.get("duplicate_of"),
            item.get("severity") or "",
            item.get("unsupported") or [],
        )
        if verdict.verdict == CONFIRMED and not line:
            verdict.verdict = UNCERTAIN
            verdict.reason = f"confirmed without valid evidence: {verdict.reason}"
        # Contradicting answers for one finding prove nothing.
        if index in seen and result[index].verdict != verdict.verdict:
            verdict = Verdict(UNCERTAIN, "contradicting verdicts")
        seen.add(index)
        result[index] = verdict
    return result


def _groups(paths: list[str], limit: int) -> list[list[int]]:
    """Indexes in groups of about ``limit``; findings of one file stay together, as two may
    be the same defect."""
    groups: list[list[int]] = []
    for path in dict.fromkeys(sorted(paths)):
        same = [i for i, p in enumerate(paths) if p == path]
        if groups and len(groups[-1]) + len(same) <= limit:
            groups[-1] += same
        else:
            groups.append(same)
    return groups


def corrected(body: str, unsupported: list[str]) -> str:
    """``body`` without the sentences a check could not support."""
    for sentence in unsupported:
        if words := sentence.split():
            pattern = r"\s+".join(map(re.escape, words))
            body = re.sub(rf"[ \t]*{pattern}", "", body, count=1)
    return body.strip()


def _fixed(structured: Any, earlier: list[dict[str, Any]], root: Path) -> list[dict]:
    answers: dict[int, list[dict]] = {}
    for answer in structured.get("answers", []):
        answers.setdefault(answer["index"], []).append(answer)
    result = []
    for index, finding in enumerate(earlier):
        given = answers.get(index, [])
        if len(given) != 1 or given[0]["state"] != "fixed":
            continue
        evidence = given[0].get("evidence") or {}
        path, line = str(evidence.get("path") or ""), _proof(root, evidence)
        if path and not line:
            continue
        # Only code that is really gone can do without a place that shows the fix.
        if not path and (
            not finding["quote"] or _has_code(root, finding["path"], finding["quote"])
        ):
            continue
        where = f" ({path}:{line})" if path else ""
        result.append(
            {
                "id": finding["id"],
                "title": finding["title"],
                "path": finding["path"],
                "reason": f"{given[0]['reason']}{where}",
            }
        )
    return result


def _has_code(root: Path, path: str, quote: str) -> bool:
    target = root / path
    if not target.is_file():
        return False
    return bool(find_quote(target.read_text(encoding="utf-8", errors="replace"), quote))


# Gives the code at findings: path, line, quoted code and text of each.
Evidence = Callable[[list[tuple[str, int, str, str]]], str]


def _no_evidence(_claims: list[tuple[str, int, str, str]]) -> str:
    return ""


class ClaudeReviewer:
    """One per review run: owns the checkout and counts what Claude used."""

    def __init__(
        self, claude: ClaudeConfig, config: MiraConfig, runner: Runner | None = None
    ) -> None:
        if not claude.checkout_dir:
            claude = claude.model_copy(update={"checkout_dir": default_checkout_dir()})
        self.claude = claude
        self.config = config
        self._client = ClaudeCLIProvider(LLMConfig(), claude, runner)
        self._checkout: Checkout | None = None
        self._context: AbstractAsyncContextManager[Checkout] | None = None

    @property
    def usage(self) -> dict[str, Any]:
        return self._client.usage

    @property
    def steps(self) -> dict[str, dict[str, Any]]:
        return self._client.steps

    @property
    def usage_limit(self) -> UsageLimitError | None:
        return self._client.usage_limit

    async def checkout(self, source: Any, pr_info: PRInfo) -> Checkout:
        """The head commit of the pull request, downloaded once per run."""
        if self._checkout is None:
            context = checkout(
                source,
                pr_info.owner,
                pr_info.repo,
                pr_info.head_sha,
                self.claude.checkout_dir,
            )
            self._checkout = await context.__aenter__()
            self._context = context
        return self._checkout

    async def close(self) -> None:
        context, self._context, self._checkout = self._context, None, None
        if context is not None:
            await context.__aexit__(None, None, None)

    async def _ask(
        self, model: str, system: str, prompt: str, schema: dict, checkout_id: str, step: str
    ) -> Any:
        request = ClaudeRequest(
            prompt=prompt,
            system_prompt=system,
            model=claude_model(model),
            effort=self.claude.effort,
            json_schema=schema,
            checkout=checkout_id,
            max_turns=self.claude.review_max_turns,
            timeout_seconds=self.claude.timeout_seconds,
        )
        return (await self._client.send(request, step)).structured

    async def review(
        self,
        files: list[FileDiff],
        context: ReviewContext,
        checkout: Checkout,
    ) -> str:
        """Findings as the JSON the built-in review returns."""
        tag = _new_tag()
        system = _instructions(prompts.REVIEW, tag, _CHANGED_CODE, context.code)
        # Appended after filling in, so a team's own rules are taken as they are.
        if rules := _trusted_rules(context, self.config):
            system = f"{system}\n\n{rules}"
        prompt = (
            f"{_data_block(tag, _review_data(files, context, checkout.notes))}\n\n"
            "Review the change shown in the data block above."
        )
        structured = await self._ask(
            self.claude.review_model, system, prompt, REVIEW_SCHEMA, checkout.id, "review"
        )
        return json.dumps(structured)

    async def verify(
        self,
        findings: list[ReviewComment],
        files: list[FileDiff],
        checkout: Checkout,
        evidence: Evidence = _no_evidence,
    ) -> list[Verdict]:
        """One verdict per finding, in order. A failure raises."""
        groups = _groups([f.path for f in findings], _VERIFY_AT_ONCE)
        answers = await asyncio.gather(
            *(self._verify([findings[i] for i in g], files, checkout, evidence) for g in groups)
        )
        result = [Verdict() for _ in findings]
        for group, verdicts in zip(groups, answers, strict=True):
            for i, verdict in zip(group, verdicts, strict=True):
                twin = verdict.duplicate_of
                if twin is not None:
                    verdict.duplicate_of = group[twin] if 0 <= twin < len(group) else None
                result[i] = verdict
        return result

    async def _verify(
        self,
        findings: list[ReviewComment],
        files: list[FileDiff],
        checkout: Checkout,
        evidence: Evidence,
    ) -> list[Verdict]:
        tag = _new_tag()
        listed = [
            {
                "index": i,
                "path": f.path,
                "line": f.line,
                "severity": f.severity.name,
                "title": f.title,
                "body": f.body,
                "existing_code": f.existing_code,
            }
            for i, f in enumerate(findings)
        ]
        paths = {f.path for f in findings}
        diff = "\n\n".join(build_file_context_string(f) for f in files if f.path in paths)
        code = await asyncio.to_thread(
            evidence, [(f.path, f.line, f.existing_code, f.body) for f in findings]
        )
        data = (
            f"## Findings\n{json.dumps(listed, indent=1)}\n\n"
            f"## Diff\n{diff[:_MAX_VERIFY_DIFF_CHARS]}"
        )
        if code:
            data = f"{data}\n\n## Code\n{code}"
        structured = await self._ask(
            self.claude.verify_model,
            _instructions(prompts.VERIFY, tag, f"{_CODE_AT}, and the diff", code),
            f"{_data_block(tag, data)}\n\nCheck every finding in the data block above.",
            _VERIFY_SCHEMA,
            checkout.id,
            "check",
        )
        return await asyncio.to_thread(_verdicts, structured, len(findings), checkout.path)

    async def recheck(
        self, earlier: list[dict[str, Any]], checkout: Checkout, evidence: Evidence = _no_evidence
    ) -> list[dict]:
        """Those of ``earlier`` that the current code no longer has, with the reason."""
        tag = _new_tag()
        listed = [
            {
                "index": i,
                **{k: f[k] for k in ("path", "line", "title", "body")},
                "code_then": f["quote"],
            }
            for i, f in enumerate(earlier)
        ]
        code = await asyncio.to_thread(
            evidence, [(f["path"], f["line"], f["quote"], f["body"]) for f in earlier]
        )
        data = f"## Earlier findings\n{json.dumps(listed, indent=1)}"
        if code:
            data = f"{data}\n\n## Code\n{code}"
        structured = await self._ask(
            self.claude.verify_model,
            _instructions(prompts.RECHECK, tag, _CODE_AT, code, len(earlier)),
            f"{_data_block(tag, data)}\n\nCheck every finding in the data block above.",
            _RECHECK_SCHEMA,
            checkout.id,
            "recheck",
        )
        return await asyncio.to_thread(_fixed, structured, earlier, checkout.path)
