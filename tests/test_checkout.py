from __future__ import annotations

import asyncio
import os
import tarfile
import time

import httpx
import pytest

from mira.claude_code import checkout as co
from mira.claude_code.cli import resolve_checkout
from mira.exceptions import LLMError
from tests.checkout_fakes import entry, tarball, transport

SHA = "a" * 40


def open_checkout(tmp_path, blob: bytes, **kwargs):
    kwargs.setdefault("transport", transport(blob))
    return co.checkout("tok", "acme", "app", SHA, str(tmp_path / "co"), **kwargs)


def files_of(root) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


async def test_plain_files_are_extracted_without_the_top_folder(tmp_path):
    async with open_checkout(tmp_path, tarball(entry("src/app.py", "a = 1\n"))) as result:
        assert files_of(result.path) == ["src/app.py"]
        assert (result.path / "src/app.py").read_text() == "a = 1\n"
        assert not os.access(result.path / "src/app.py", os.W_OK) or os.name != "nt"
        assert resolve_checkout(str(tmp_path / "co"), result.id) == result.path
    assert list((tmp_path / "co").iterdir()) == []


async def test_hostile_entries_are_dropped_and_nothing_lands_outside(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    blob = tarball(
        entry("ok.py"),
        entry("../escape.py"),
        entry("a/../../escape2.py"),
        entry("=/abs.py"),
        entry("=../escape3.py"),
        entry("C:/drive.py"),
        entry("back\\slash.py"),
        entry("bad\nname"),
        entry("NUL"),
        entry("com1.txt"),
        entry("trailing."),
        entry("sym", kind=tarfile.SYMTYPE, link=str(outside)),
        entry("sym/through.py", "pwned\n"),
        entry("hard", kind=tarfile.LNKTYPE, link="ok.py"),
        entry("dev", kind=tarfile.CHRTYPE),
        entry("fifo", kind=tarfile.FIFOTYPE),
    )
    async with open_checkout(tmp_path, blob) as result:
        # "sym" was a link, so the later entry below it is an ordinary file in a new folder.
        assert files_of(result.path) == ["ok.py", "sym/through.py"]
        assert not (result.path / "sym").is_symlink()
    assert list(outside.iterdir()) == []
    assert not list(tmp_path.rglob("escape*"))


async def test_repository_settings_files_are_dropped_in_any_case(tmp_path):
    names = [
        ".git/config",
        ".GIT/hooks/x",
        "sub/.Claude/settings.json",
        ".mcp.json",
        "a/b/claude.MD",
        "CLAUDE.local.md",
        "docs/Agents.md",
        ".codex/config.toml",
        ".Cursor/rules",
    ]
    blob = tarball(*[entry(n) for n in names], entry(".github/ci.yml"), entry(".gitignore"))
    async with open_checkout(tmp_path, blob) as result:
        assert files_of(result.path) == [".github/ci.yml", ".gitignore"]


async def test_duplicates_never_overwrite(tmp_path):
    blob = tarball(entry("a", "first\n"), entry("a", "second\n"), entry("a/b", "third\n"))
    async with open_checkout(tmp_path, blob) as result:
        assert (result.path / "a").read_text() == "first\n"
        assert len(result.notes) == 2


async def test_a_large_file_is_left_out_and_noted(tmp_path, monkeypatch):
    monkeypatch.setattr(co, "MAX_FILE_BYTES", 10)
    blob = tarball(entry("big.bin", "x" * 11), entry("small", "x"))
    async with open_checkout(tmp_path, blob) as result:
        assert files_of(result.path) == ["small"]
        assert "big.bin" in result.notes[0]


@pytest.mark.parametrize(
    ("limit", "value"),
    [("MAX_FILES", 2), ("MAX_TOTAL_BYTES", 3), ("MAX_DOWNLOAD_BYTES", 10)],
)
async def test_limits_stop_the_checkout_and_clean_up(tmp_path, monkeypatch, limit, value):
    monkeypatch.setattr(co, limit, value)
    blob = tarball(entry("a", "aa"), entry("b", "bb"), entry("c", "cc"))
    with pytest.raises(LLMError) as error:
        async with open_checkout(tmp_path, blob):
            pytest.fail("must not open")
    assert error.value.code == "claude_checkout_failed"
    assert list((tmp_path / "co").iterdir()) == []


async def test_a_broken_archive_fails_cleanly(tmp_path):
    with pytest.raises(LLMError):
        async with open_checkout(tmp_path, b"not a tarball"):
            pytest.fail("must not open")
    assert list((tmp_path / "co").iterdir()) == []


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_removed_when_the_review_fails_or_is_cancelled(tmp_path, error):
    with pytest.raises(error):
        async with open_checkout(tmp_path, tarball(entry("a"))):
            raise error
    assert list((tmp_path / "co").iterdir()) == []


async def test_a_checkout_still_in_use_is_removed_once_it_is_free(tmp_path, monkeypatch):
    # Windows refuses to delete the directory a dying claude process still stands in.
    remove, busy = co._remove, [True, True]

    def held(path):
        if path.is_dir() and busy:
            busy.pop()
        else:
            remove(path)

    monkeypatch.setattr(co, "_remove", held)
    async with open_checkout(tmp_path, tarball(entry("a"))):
        pass
    assert list((tmp_path / "co").iterdir()) == []


async def test_a_second_cancel_does_not_leave_a_busy_checkout_behind(tmp_path, monkeypatch):
    remove, busy = co._remove, [True, True]
    waiting = asyncio.Event()

    def held(path):
        if path.is_dir() and busy:
            busy.pop()
            waiting.set()
        else:
            remove(path)

    monkeypatch.setattr(co, "_remove", held)

    async def review():
        async with open_checkout(tmp_path, tarball(entry("a"))):
            await asyncio.sleep(3600)

    task = asyncio.create_task(review())
    while not list((tmp_path / "co").glob("*/a")):
        await asyncio.sleep(0.01)
    task.cancel()
    await waiting.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert list((tmp_path / "co").iterdir()) == []


async def test_the_token_is_not_sent_to_the_redirect_target(tmp_path):
    seen: list[httpx.Request] = []

    def handle(request):
        seen.append(request)
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": "https://codeload.example/x.tar.gz"})
        return httpx.Response(200, content=tarball(entry("a")))

    async with open_checkout(tmp_path, b"", transport=httpx.MockTransport(handle)) as result:
        assert files_of(result.path) == ["a"]
        stored = b"".join(p.read_bytes() for p in (tmp_path / "co").rglob("*") if p.is_file())
        assert b"tok" not in stored
    assert seen[0].url.path == f"/repos/acme/app/tarball/{SHA}"
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert "authorization" not in seen[1].headers


async def test_a_missing_commit_says_so(tmp_path):
    missing = httpx.MockTransport(lambda _: httpx.Response(404))
    with pytest.raises(LLMError) as error:
        async with open_checkout(tmp_path, b"", transport=missing):
            pytest.fail("must not open")
    assert "head commit was not found" in error.value.safe_message


@pytest.mark.parametrize(("owner", "sha"), [("..", SHA), ("a/b", SHA), ("acme", "main")])
async def test_names_that_could_change_the_url_are_refused(tmp_path, owner, sha):
    with pytest.raises(LLMError):
        async with co.checkout("tok", owner, "app", sha, str(tmp_path)):
            pytest.fail("must not open")


def test_sweep_removes_only_old_checkouts(tmp_path):
    old, fresh, other = tmp_path / ("a" * 32), tmp_path / ("b" * 32), tmp_path / "keep"
    for path in (old, fresh, other):
        path.mkdir()
    (old / "f").write_text("x")
    os.chmod(old / "f", 0o444)
    download = tmp_path / ".download-x"
    download.write_text("x")
    past = time.time() - 2 * co.STALE_SECONDS
    for path in (old, other, download):
        os.utime(path, (past, past))
    assert co.sweep_stale(str(tmp_path)) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b" * 32, "keep"]


def test_default_dir_is_below_the_index_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    assert co.default_checkout_dir() == os.path.join(str(tmp_path), "checkouts")


async def test_a_signed_download_url_is_not_logged(tmp_path, caplog):
    blob = tarball(entry("ok.py"))

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host != "files.example":
            return httpx.Response(302, headers={"location": "https://files.example/a?token=SECRET"})
        return httpx.Response(200, content=blob)

    caplog.set_level("INFO", logger="httpx")
    async with open_checkout(tmp_path, blob, transport=httpx.MockTransport(handle)):
        pass
    assert "files.example/a" in caplog.text
    assert "SECRET" not in caplog.text
