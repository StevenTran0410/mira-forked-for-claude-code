"""Code writes all Mermaid and Markdown; model text only ever goes in escaped."""

from __future__ import annotations

import re
from urllib.parse import quote

from mira.kb.types import Book, Diagram, DiagramEdge, Evidence, Page, Statement, Table

_SOLID = ("proven", "supported")
_MERMAID_SPECIAL = frozenset('&<>"#;%`|{}[]()\\')
# Single backticks only: a longer run at the start of a line would open a fence.
_CODE_SPAN = re.compile(r"(?<!`)`[^`]+`(?!`)")
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]|~])")
_LINE_START = re.compile(r"^(\s*)(?:([#>+\-=])|(\d+)([.)]))")
_MARKS = {
    "quoted": " *(reading, not proven)*",
    "unchecked": " *(unchecked)*",
    "stale": " *(stale: the source changed)*",
}
_CAPTIONS = {"sequence": "Main path, traced by reading; it may not be complete."}


def _one_line(text: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _label(text: str, fallback: str = " ") -> str:
    """Mermaid entity codes, so no label can end a node, open a tag or add a statement."""
    text = _one_line(text)[:80] or fallback
    # A bare "end" closes a block in both diagram types.
    if text.lower() == "end":
        text = "End"
    return "".join(f"#{ord(c)};" if c in _MERMAID_SPECIAL else c for c in text)


def _sequence(diagram: Diagram, edges: list[DiagramEdge]) -> list[str]:
    ids = {n.id: f"p{i}" for i, n in enumerate(diagram.nodes)}
    lines = ["sequenceDiagram"]
    lines += [f"    participant {ids[n.id]} as {_label(n.label, ids[n.id])}" for n in diagram.nodes]
    block = ""
    for edge in edges:
        if edge.block != block:
            if block:
                lines.append("    end")
            block = edge.block
            if block:
                kind, _, condition = block.partition(":")
                if kind.strip() not in ("alt", "loop"):
                    kind, condition = "opt", block
                lines.append(f"    {kind.strip()} {_label(condition, 'condition')}")
        arrow = "->>" if edge.status in _SOLID else "-->>"
        lines.append(
            f"    {ids[edge.source]}{arrow}{ids[edge.target]}: {_label(edge.label, 'call')}"
        )
    if block:
        lines.append("    end")
    return lines


def _flowchart(diagram: Diagram, edges: list[DiagramEdge]) -> list[str]:
    ids = {n.id: f"n{i}" for i, n in enumerate(diagram.nodes)}
    shapes = {
        "box": ("[", "]"),
        "round": ("(", ")"),
        "decision": ("{", "}"),
        "store": ("[(", ")]"),
        "external": ("[[", "]]"),
    }
    lines = ["flowchart TD" if diagram.kind == "flow" else "flowchart LR"]
    groups: dict[str, list[str]] = {}
    for node in diagram.nodes:
        opening, closing = shapes[node.shape]
        text = f'{ids[node.id]}{opening}"{_label(node.label, ids[node.id])}"{closing}'
        groups.setdefault(node.group, []).append(text)
    for i, (group, members) in enumerate(groups.items()):
        if group:
            lines.append(f'    subgraph g{i}["{_label(group)}"]')
            lines += [f"        {m}" for m in members]
            lines.append("    end")
        else:
            lines += [f"    {m}" for m in members]
    for edge in edges:
        arrow = "-->" if edge.status in _SOLID else "-.->"
        label = f'|"{_label(edge.label)}"|' if edge.label.strip() else ""
        lines.append(f"    {ids[edge.source]} {arrow}{label} {ids[edge.target]}")
    return lines


def mermaid(diagram: Diagram) -> str:
    """Plain flowchart or sequence text that GitHub renders. Rejected arrows are not drawn."""
    known = {n.id for n in diagram.nodes}
    edges = [
        e
        for e in diagram.edges
        if e.status != "rejected" and e.source in known and e.target in known
    ]
    build = _sequence if diagram.kind == "sequence" else _flowchart
    return "\n".join(build(diagram, edges))


# ── Markdown ─────────────────────────────────────────────────────────────


def _plain(text: str) -> str:
    text = _MARKDOWN_SPECIAL.sub(r"\\\1", text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # No notifications and no automatic links from model or repository text.
    return text.replace("@", "@\u200b").replace("://", ":\u200b//").replace("www.", "www\u200b.")


def inline(text: str) -> str:
    """Escaped text on one line; `code spans` stay code."""
    text = _one_line(text)
    parts = []
    end = 0
    for match in _CODE_SPAN.finditer(text):
        parts.append(_plain(text[end : match.start()]))
        # A pipe inside code still splits a table cell.
        parts.append(match.group(0).replace("|", "\\|"))
        end = match.end()
    parts.append(_plain(text[end:]))
    return "".join(parts)


def _block(text: str) -> str:
    """``inline`` for text that starts a line, where `#` or `1.` would format it."""
    return _LINE_START.sub(
        lambda m: m[1] + ("\\" + m[2] if m[2] else m[3] + "\\" + m[4]), inline(text)
    )


def _code(text: str) -> str:
    return "`" + _one_line(text).replace("`", "'").replace("|", "\\|") + "`"


def _source(book: Book, evidence: Evidence) -> str:
    span = ""
    anchor = ""
    if evidence.start:
        end = max(evidence.end, evidence.start)
        span = f":{evidence.start}-{end}"
        anchor = f"#L{evidence.start}-L{end}"
    text = _code(evidence.path + span)
    # A directory without a commit id has nothing to link to.
    if book.platform != "github" or not re.fullmatch(r"[0-9a-f]{7,64}", book.commit):
        return text
    url = "/".join(quote(p, safe="") for p in (book.owner, book.repo, "blob", book.commit))
    return f"[{text}](https://github.com/{url}/{quote(evidence.path)}{anchor})"


def _sources(book: Book, evidence: list[Evidence]) -> list[str]:
    seen = dict.fromkeys(_source(book, e) for e in evidence)
    if not seen:
        return []
    return ["<details><summary>Sources</summary>", "", *(f"- {s}" for s in seen), "", "</details>"]


def _table(table: Table) -> list[str]:
    width = len(table.columns)
    if not width:
        return []

    def row(cells: list[str]) -> str:
        padded = [*cells, *[""] * width][:width]
        return "| " + " | ".join(inline(c) for c in padded) + " |"

    return [row(table.columns), "|" + " --- |" * width, *(row(r) for r in table.rows), ""]


def _diagram(book: Book, diagram: Diagram) -> list[str]:
    if not diagram.edges:
        return []
    lines = [f"### {inline(diagram.title)}", "", "```mermaid", mermaid(diagram), "```", ""]
    for caption in (_CAPTIONS.get(diagram.kind, ""), diagram.note):
        if caption:
            lines += [f"*{inline(caption)}*", ""]
    names = {n.id: n.label for n in diagram.nodes}
    lines += ["| From | To | Arrow | Status | Source |", "|" + " --- |" * 5]
    for edge in diagram.edges:
        if edge.status == "rejected":
            continue
        status = edge.status + (f": {edge.reason}" if edge.reason else "")
        cells = [
            inline(names.get(edge.source, "")),
            inline(names.get(edge.target, "")),
            inline(edge.label),
            inline(status),
            "<br>".join(_source(book, e) for e in edge.evidence),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    if diagram.omitted:
        lines += ["Not shown:", "", *(f"- {inline(o)}" for o in diagram.omitted), ""]
    return lines


def statements(page: Page) -> list[Statement]:
    return [s for section in page.sections for s in section.statements]


def _counts(pages: list[Page]) -> tuple[int, int]:
    """Checked and printed statements."""
    printed = [s for p in pages for s in statements(p) if s.status != "rejected"]
    return sum(s.status in _SOLID for s in printed), len(printed)


def _header(book: Book, pages: list[Page]) -> str:
    checked, total = _counts(pages)
    files = {f for p in pages for f in p.files_read}
    commit = _code(book.commit[:12]) if book.commit else "unknown"
    return (
        f"Commit {commit} · {checked} of {total} statements checked · "
        f"{len(files)} source files cited"
    )


def _page(book: Book, page: Page, number: str) -> str:
    lines = [f"# {number} {inline(page.title)}", "", "[Index](index.md)", ""]
    lines += [_header(book, [page]), ""]
    if book.origin == "imported":
        lines += ["> Imported from an earlier report; its statements are not checked.", ""]
    if page.state != "ok":
        lines += [f"> Page state: **{page.state}**. {inline(page.note)}".rstrip(), ""]
    elif page.note:
        lines += [f"> {inline(page.note)}", ""]
    for section in page.sections:
        kept = [s for s in section.statements if s.status != "rejected"]
        if not kept and not section.tables:
            continue
        lines += [f"## {inline(section.heading)}", ""]
        if kept:
            marked = [_block(s.text) + _MARKS.get(s.status, "") for s in kept]
            # Imported entries are separate facts, not one running text.
            if book.origin == "imported":
                lines += [*(f"- {m}" for m in marked), ""]
            else:
                lines += [" ".join(marked), ""]
        for table in section.tables:
            lines += _table(table)
        evidence = [e for s in kept for e in s.evidence]
        evidence += [e for t in section.tables for e in t.evidence]
        if sources := _sources(book, evidence):
            lines += [*sources, ""]
    for diagram in page.diagrams:
        lines += _diagram(book, diagram)
    if page.not_found:
        lines += ["## Not determined", "", *(f"- {inline(n)}" for n in page.not_found), ""]
    return "\n".join(lines).rstrip() + "\n"


def _numbered(pages: list[Page]) -> list[tuple[str, int, Page]]:
    """Depth-first tree order with numbers such as "2.1"."""
    ordered = sorted(pages, key=lambda p: p.order)
    slugs = {p.slug for p in ordered}
    result: list[tuple[str, int, Page]] = []
    seen: set[int] = set()

    def walk(parent: str, prefix: str, depth: int) -> None:
        children = [
            p
            for p in ordered
            if id(p) not in seen and (p.parent if p.parent in slugs else "") == parent
        ]
        for i, page in enumerate(children, 1):
            seen.add(id(page))
            number = f"{prefix}{i}"
            result.append((number, depth, page))
            walk(page.slug, number + ".", depth + 1)

    walk("", "", 0)
    # Pages in a parent cycle are still printed.
    for page in ordered:
        if id(page) not in seen:
            result.append((str(len(result) + 1), 0, page))
    return result


def markdown(book: Book) -> dict[str, str]:
    """Relative file name to content: an index and one file per page."""
    files: dict[str, str] = {}
    index = [f"# {inline(f'{book.owner}/{book.repo}')}", "", _header(book, book.pages), ""]
    for number, depth, page in _numbered(book.pages):
        # The slug is model text and becomes a file name.
        slug = re.sub(r"[^a-z0-9]+", "-", page.slug.lower()).strip("-")[:60] or "page"
        name = f"{number}-{slug}.md"
        state = "" if page.state == "ok" else f" ({page.state})"
        index.append(f"{'  ' * depth}- [{number} {inline(page.title)}]({name}){state}")
        files[name] = _page(book, page, number)
    if book.uncovered_modules:
        index += ["", "## Modules no page covers", ""]
        index += [f"- {_code(m)}" for m in book.uncovered_modules]
    return {"index.md": "\n".join(index) + "\n", **files}
