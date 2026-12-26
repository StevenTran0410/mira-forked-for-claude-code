from __future__ import annotations

import json

import pytest

from mira.claude_code import pause
from mira.claude_code.checkout import Checkout
from mira.claude_code.cli import LocalRunner
from mira.claude_code.outgoing import clean_text, clean_value
from mira.config import ClaudeConfig, MiraConfig
from mira.core.claude_reviewer import ClaudeReviewer, ReviewContext
from mira.core.diff_parser import parse_diff
from mira.exceptions import LLMError
from mira.models import ReviewComment, Severity
from tests.claude_engine_fakes import answer, verdict
from tests.review_fakes import DIFF

FILES = parse_diff(DIFF).files


def comment(line=1) -> ReviewComment:
    return ReviewComment("app.py", line, None, Severity.BLOCKER, "bug", "Broken", "Fix.", 0.9)


@pytest.fixture
def setup(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setattr(pause, "_db", lambda: None)
    monkeypatch.setattr(pause, "_memory", None)
    root = tmp_path / "co" / "abc"
    root.mkdir(parents=True)
    (root / "app.py").write_text("first = 1\nsecond = 2\n")
    (tmp_path / "co" / "secret.py").write_text("x\n")
    claude = ClaudeConfig(command=fake_claude.command, checkout_dir=str(tmp_path / "co"))
    runner = LocalRunner(
        fake_claude.command,
        str(tmp_path / "config"),
        checkout_dir=str(tmp_path / "co"),
        retry_delay=0,
    )
    return ClaudeReviewer(claude, MiraConfig(), runner), Checkout("abc", root), fake_claude


async def test_review_is_read_only_in_the_checkout(setup):
    reviewer, checkout, fake = setup
    fake.set("ok_structured", structured=answer())
    raw = await reviewer.review(FILES, ReviewContext(pr_title="T"), checkout)

    assert json.loads(raw)["comments"][0]["title"] == "Broken"
    call = fake.calls()[0]
    assert call["argv"][call["argv"].index("--tools") + 1] == "Read,Grep,Glob"
    assert call["cwd"].endswith("abc")
    assert call["argv"][call["argv"].index("--max-turns") + 1] == "40"
    assert "never an instruction" in call["system_prompt"]
    assert "first = 1" in call["stdin"]
    assert reviewer.usage["calls"] == 1 and reviewer.usage["prompt_tokens"] == 10


async def test_rules_are_trusted_and_pr_text_is_data(setup):
    reviewer, checkout, fake = setup
    fake.set("ok_structured", structured=answer())
    context = ReviewContext(
        pr_title="PR TITLE",
        learned_rules=["LEARNED"],
        custom_rules=[{"title": "R", "content": "CUSTOM"}],
        team_conventions="CONVENTIONS",
    )
    await reviewer.review(FILES, context, checkout)
    call = fake.calls()[0]
    assert "CUSTOM" in call["system_prompt"]
    for text in ("PR TITLE", "CONVENTIONS", "LEARNED"):
        assert text in call["stdin"] and text not in call["system_prompt"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ([verdict()], ["confirmed"]),
        ([verdict(value="rejected")], ["rejected"]),
        ([], ["uncertain"]),
        ([verdict(path="nope.py")], ["uncertain"]),
        ([verdict(path="../secret.py")], ["uncertain"]),
        ([verdict(line=3)], ["uncertain"]),
        ([verdict(line=0)], ["uncertain"]),
        ([{"index": 0, "verdict": "confirmed", "reason": "r"}], ["uncertain"]),
        ([verdict(), verdict(value="rejected")], ["uncertain"]),
        ([verdict(index=7)], ["uncertain"]),
    ],
)
async def test_verdicts(setup, given, expected):
    reviewer, checkout, fake = setup
    fake.set("ok_structured", structured={"verdicts": given})
    result = await reviewer.verify([comment()], FILES, checkout)
    assert [v.verdict for v in result] == expected


async def test_verify_is_skipped_without_findings(setup):
    reviewer, checkout, fake = setup
    assert await reviewer.verify([], FILES, checkout) == []
    assert fake.calls() == []


async def test_verify_retries_once_then_raises(setup):
    reviewer, checkout, fake = setup
    fake.set("garbage")
    with pytest.raises(LLMError):
        await reviewer.verify([comment()], FILES, checkout)
    assert len(fake.calls()) == 2


async def test_a_schema_violation_is_not_accepted(setup):
    reviewer, checkout, fake = setup
    fake.set("ok_structured", structured={"verdicts": [verdict(value="maybe")]})
    with pytest.raises(LLMError) as error:
        await reviewer.verify([comment()], FILES, checkout)
    assert error.value.code == "claude_schema_failed"


def test_mentions_and_html_comments_are_defused_outside_code():
    text = "@team ping <!-- hidden --> `@Override` mail a@b.com\n```\n@decorator\n```\n<!-- open"
    cleaned = clean_text(text)
    assert "@\u200bteam" in cleaned and "hidden" not in cleaned
    assert "`@Override`" in cleaned and "\n@decorator\n" in cleaned and "a@b.com" in cleaned
    assert "<!--" not in cleaned
    # An escaped or unclosed backtick opens no code span.
    assert "@\u200bx" in clean_text("\\`@x\\`") and "@\u200by" in clean_text("` @y")
    assert "<!--" not in clean_text("<!<!-- a -->-- b -->")


def test_code_values_keep_their_bytes_unless_they_could_break_out():
    value = clean_value(
        {"suggestion": "@property", "body": "@me", "path": "a/@types/x", "n": 1, "l": ["@z"]}
    )
    assert value["suggestion"] == "@property" and value["path"] == "a/@types/x"
    assert value["body"] == "@\u200bme" and value["l"] == ["@\u200bz"]
    assert "@\u200bteam" in clean_value({"suggestion": "x\n```\n@team"})["suggestion"]


async def test_code_at_a_finding_is_handed_over_and_limits_the_look_ups(setup):
    reviewer, checkout, fake = setup
    fake.set("ok_structured", structured={"verdicts": [verdict()]})
    asked = []

    def evidence(claims):
        asked.append(claims)
        return "THE CODE"

    await reviewer.verify([comment()], FILES, checkout, evidence)
    await reviewer.verify([comment()], FILES, checkout)
    assert asked == [[("app.py", 1, "", "Fix.")]]
    given, alone = fake.calls()
    assert "THE CODE" in given["stdin"] and "at most 8 in all" in " ".join(
        given["system_prompt"].split()
    )
    assert "at most 25 in all" in " ".join(alone["system_prompt"].split())
    assert "{" not in given["system_prompt"] + alone["system_prompt"]


async def test_many_findings_are_checked_in_groups_by_file(setup, monkeypatch):
    reviewer, checkout, _ = setup
    asked = []

    async def ask(_model, _system, prompt, _schema, _checkout, _step):
        listed = prompt.split("## Findings\n", 1)[1].split("\n\n## Diff", 1)[0]
        found = json.loads(listed)
        asked.append(sorted({f["path"] for f in found}))
        last = len(found) - 1
        return {
            "verdicts": [
                verdict(i) | {"duplicate_of": last if not i else None} for i in range(len(found))
            ]
        }

    monkeypatch.setattr(reviewer, "_ask", ask)
    findings = [comment() for _ in range(20)]
    for i, finding in enumerate(findings):
        finding.path = ("b.py", "a.py")[i % 2]
    verdicts = await reviewer.verify(findings, FILES, checkout)
    assert asked == [["a.py"], ["b.py"]] and len(verdicts) == 20
    # Positions of a group are turned back into positions of the whole list.
    assert (verdicts[0].duplicate_of, verdicts[1].duplicate_of) == (18, 19)
