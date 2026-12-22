"""The change-notice script (Apache-2.0 4(b))."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "mark_modified", Path(__file__).parents[1] / "scripts" / "mark_modified.py"
)
mm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mm)


@pytest.mark.parametrize(
    ("path", "start"),
    [
        ("a/b.py", "# "),
        ("Dockerfile", "# "),
        (".env.example", "# "),
        ("x.tsx", "// "),
        ("x.css", "/* "),
        ("x.html", "<!-- "),
        ("README.md", "<!-- "),
        ("p.jinja2", "{#- "),
    ],
)
def test_comment_style(path: str, start: str) -> None:
    assert mm.header_for(path).startswith(start)


def test_json_and_lock_files_cannot_be_marked() -> None:
    assert mm.header_for("a.json") is None
    assert mm.header_for("uv.lock") is None


def test_mark_goes_before_docstring_and_is_idempotent() -> None:
    header = mm.header_for("a.py")
    once = mm.mark('"""Doc."""\n', header)
    assert once == f'{header}\n"""Doc."""\n'
    assert mm.mark(once, header) == once


def test_mark_goes_after_shebang_and_keeps_crlf() -> None:
    header = mm.header_for("a.sh")
    assert mm.mark("#!/bin/sh\r\necho\r\n", header) == f"#!/bin/sh\r\n{header}\r\necho\r\n"


def test_jinja_mark_renders_to_nothing() -> None:
    jinja2 = pytest.importorskip("jinja2")
    marked = mm.mark("You are here.", mm.header_for("p.jinja2"))
    assert jinja2.Template(marked).render() == "You are here."


def test_check_reports_without_writing_then_run_fixes(tmp_path: Path) -> None:
    (tmp_path / "NOTICE").write_text("listed.json\n", encoding="utf-8")
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    files = ["a.py", "listed.json", "other.json"]

    problems = mm.run(tmp_path, files, check=True)
    assert [p.split(":")[0] for p in problems] == ["a.py", "other.json"]
    assert (tmp_path / "a.py").read_bytes() == b"x = 1\n"

    assert [p.split(":")[0] for p in mm.run(tmp_path, files, check=False)] == ["other.json"]
    assert [p.split(":")[0] for p in mm.run(tmp_path, files, check=True)] == ["other.json"]
