"""Add or check the change notice on every upstream file this fork modified (Apache-2.0 4(b)).

    python scripts/mark_modified.py          # add missing headers
    python scripts/mark_modified.py --check  # exit 1 if any are missing

Files that cannot hold a comment (JSON, lock files) must be named in NOTICE.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

BASE_COMMIT = "96f89e319131a8cecf015c9fd55340ea79b3208e"
NOTICE = "Modified by the Mira forked for Claude Code project; see NOTICE."
# The licence text stays verbatim.
EXEMPT = {"LICENSE", "NOTICE"}

_HASH = ("# ", "")
_STYLES = {
    ".py": _HASH,
    ".toml": _HASH,
    ".yaml": _HASH,
    ".yml": _HASH,
    ".sh": _HASH,
    ".example": _HASH,
    ".ts": ("// ", ""),
    ".tsx": ("// ", ""),
    ".js": ("// ", ""),
    ".mjs": ("// ", ""),
    ".css": ("/* ", " */"),
    ".html": ("<!-- ", " -->"),
    ".md": ("<!-- ", " -->"),
    ".svg": ("<!-- ", " -->"),
    # Trimmed on both sides so the rendered prompt does not change.
    ".jinja2": ("{#- ", " -#}"),
}
_HASH_NAMES = {"Dockerfile", ".gitignore", ".dockerignore", ".editorconfig"}
# Lines that only work when they come first.
_FIRST_LINES = ("#!", "# syntax=", "# escape=", "# -*- coding", "<!DOCTYPE", "<!doctype", "<?xml")


def header_for(path: str) -> str | None:
    """The notice line in the file's comment style, or None if it cannot hold one."""
    p = Path(path)
    name = p.name
    style = _HASH if name in _HASH_NAMES or name.startswith("Dockerfile.") else None
    style = style or _STYLES.get(p.suffix)
    return f"{style[0]}{NOTICE}{style[1]}" if style else None


def mark(text: str, header: str) -> str:
    """Return ``text`` with ``header`` added once, after any must-be-first lines."""
    if has_mark(text, header):
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    at = 0
    while at < len(lines) and lines[at].startswith(_FIRST_LINES):
        at += 1
    if at and not lines[at - 1].endswith(("\n", "\r")):
        lines[at - 1] += newline
    lines.insert(at, header + newline)
    return "".join(lines)


def has_mark(text: str, header: str) -> bool:
    return header in text.splitlines()[:5]


def modified_files(root: Path, base: str) -> list[str]:
    """Upstream files that differ from ``base`` (our own new files are not listed)."""
    out = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--diff-filter=MR", base],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    return [f for f in out.split("\0") if f and f not in EXEMPT]


def run(root: Path, files: list[str], check: bool) -> list[str]:
    """Mark ``files`` (or only inspect them); return the problems left."""
    notice = (root / "NOTICE").read_text(encoding="utf-8")
    problems = []
    for rel in files:
        header = header_for(rel)
        if header is None:
            if rel not in notice:
                problems.append(f"{rel}: cannot hold a comment, list it in NOTICE")
            continue
        path = root / rel
        text = path.read_bytes().decode("utf-8")
        if has_mark(text, header):
            continue
        if check:
            problems.append(f"{rel}: missing change notice")
        else:
            path.write_bytes(mark(text, header).encode("utf-8"))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="change nothing, fail if missing")
    parser.add_argument("--base", default=BASE_COMMIT, help="upstream commit to compare with")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    problems = run(root, modified_files(root, args.base), args.check)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
