"""``FakeGitHub`` made strict for the end-to-end simulation.

Requests need a token the App was actually given, pull requests have real file
trees (so diffs, tarballs and comparisons agree), inline comments outside the
diff are refused like GitHub does, and every write is recorded.
"""

from __future__ import annotations

import difflib
import io
import json
import re
import secrets
import tarfile
import time
from typing import Any

import jwt
from tests.fakes.fake_github import FakeGitHub

_CONCLUSIONS = frozenset(
    {
        "action_required",
        "cancelled",
        "failure",
        "neutral",
        "success",
        "skipped",
        "stale",
        "timed_out",
    }
)


def patch_of(old: str, new: str) -> str:
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=3))
    return "\n".join(lines[2:])


def commentable_lines(patch: str) -> set[int]:
    """Lines of the new file that the diff shows, the only ones GitHub accepts."""
    lines: set[int] = set()
    number = 0
    for line in patch.splitlines():
        if match := re.match(r"@@ -\S+ \+(\d+)", line):
            number = int(match[1])
        elif not line.startswith("-"):
            lines.add(number)
            number += 1
    return lines


def _diff_text(old: dict[str, str], new: dict[str, str]) -> str:
    parts = []
    for path in sorted(set(old) | set(new)):
        if old.get(path) == new.get(path):
            continue
        head = f"diff --git a/{path} b/{path}\n"
        if path not in old:
            head += "new file mode 100644\n--- /dev/null\n"
        else:
            head += f"--- a/{path}\n"
        head += f"+++ b/{path}\n" if path in new else "+++ /dev/null\n"
        parts.append(head + patch_of(old.get(path, ""), new.get(path, "")) + "\n")
    return "".join(parts)


class SimGitHub(FakeGitHub):
    def __init__(self, public_key: str) -> None:
        super().__init__(bot="mira-bot")
        self.public_key = public_key
        self.tokens: set[str] = set()
        self.writes: list[dict[str, Any]] = []
        self.rejected: list[tuple[str, str]] = []

    def serve(self, port: int = 18000) -> str:
        url = super().serve(port)
        # A server killed on purpose drops its connections; that is no news.
        self._server.handle_error = lambda *args: None  # type: ignore[union-attr, method-assign]
        return url

    # The base class moves time by hand; this run is in real time.
    @property
    def now(self) -> float:
        return time.time()

    @now.setter
    def now(self, value: float) -> None:
        pass

    # ── Building the world ──

    def add_tree(self, name: str, files: dict[str, str]) -> None:
        self.add_repo(name)
        self.repos[name]["files"] = dict(files)

    def open_change(
        self,
        name: str,
        author: str,
        changes: dict[str, str],
        *,
        title: str,
        body: str = "",
        extras: list[tuple[str, bytes, bytes, str]] | None = None,
        conflict: bool = False,
    ) -> int:
        """A pull request whose head is the default branch with ``changes`` applied."""
        with self._lock:
            number = self.open_pr(name, author, title=title, body=body)
            pr = self.repos[name]["pulls"][number]
            pr["base_tree"] = dict(self.repos[name]["files"])
            pr["extras"] = extras or []
            pr["conflict"] = conflict
            pr["trees"] = {}
            self._set_head(pr, pr["head"], {**pr["base_tree"], **changes})
            return number

    def commit_change(self, name: str, number: int, changes: dict[str, str]) -> str:
        with self._lock:
            pr = self.repos[name]["pulls"][number]
            tree = {**pr["trees"][pr["head"]], **changes}
            sha = self.commit_to_pr(name, number)
            self._set_head(pr, sha, tree)
            return sha

    def _set_head(self, pr: dict, sha: str, tree: dict[str, str]) -> None:
        pr["trees"][sha] = tree
        pr["files"] = (
            {}
            if pr["conflict"]
            else {
                path: patch_of(pr["base_tree"].get(path, ""), text)
                for path, text in tree.items()
                if pr["base_tree"].get(path) != text
            }
        )

    # ── What the app wrote ──

    def issue_comments(self, name: str, number: int) -> list[str]:
        return [c["body"] for c in self.repos[name]["issue_comments"] if c["number"] == number]

    def inline(self, name: str, number: int) -> list[dict[str, Any]]:
        return [c for c in self.repos[name]["review_comments"] if c["number"] == number]

    def bot_reviews(self, name: str, number: int) -> list[dict[str, Any]]:
        return [
            r
            for r in self.repos[name]["reviews"]
            if r["number"] == number and r["user"]["login"].endswith("[bot]")
        ]

    def checks(self, sha: str) -> list[dict[str, Any]]:
        return [r for r in self.check_runs if r["head_sha"] == sha]

    def written_text(self) -> str:
        return json.dumps(self.writes)

    # ── Requests ──

    def _authorised(self, path: str, headers: dict[str, str]) -> bool:
        scheme, _, value = headers.get("authorization", "").partition(" ")
        if path == "/app" or path.startswith("/app/"):
            try:
                jwt.decode(value, self.public_key, algorithms=["RS256"])
            except jwt.PyJWTError:
                return False
            return True
        return scheme.lower() in ("token", "bearer") and value in self.tokens

    def _respond(self, method, path, query, headers, content):  # type: ignore[no-untyped-def]
        if not self._authorised(path, headers):
            self.rejected.append((method, path))
            return 401, {}, b'{"message": "Bad credentials"}'
        data = json.loads(content) if content else {}
        problem = self._invalid(method, path, data)
        is_write = method != "GET" and not path.endswith("/access_tokens")
        if path == "/graphql":
            is_write = data.get("query", "").lstrip().startswith("mutation")
        if problem:
            status, extra, body = 422, {}, json.dumps({"message": problem}).encode()
        else:
            status, extra, body = super()._respond(method, path, query, headers, content)
        if is_write:
            self.writes.append({"method": method, "path": path, "data": data, "status": status})
        return status, extra, body

    def _invalid(self, method: str, path: str, data: Any) -> str:
        """Why GitHub would answer 422."""
        if method in ("POST", "PATCH") and "/check-runs" in path:
            conclusion = data.get("conclusion")
            if conclusion is not None and conclusion not in _CONCLUSIONS:
                return f"Invalid conclusion {conclusion!r}"
        match = re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls/(\d+)/(reviews|comments)", path)
        if method != "POST" or not match:
            return ""
        pr = self.repos[match[1]]["pulls"][int(match[2])]
        for comment in data.get("comments", []) if match[3] == "reviews" else [data]:
            lines = commentable_lines(pr["files"].get(comment.get("path"), ""))
            wanted = {comment.get("line"), comment.get("start_line", comment.get("line"))}
            if not wanted <= lines:
                return "Unprocessable Entity: line must be part of the diff"
        return ""

    def _route(self, method, path, query, accept, data):  # type: ignore[no-untyped-def]
        if match := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path):
            token = f"ghs_{secrets.token_hex(18)}-{match[1]}"
            self.tokens.add(token)
            return {"token": token}
        if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/tarball/(.+)", path):
            return self._archive(match[1], match[2])
        if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/contents/(.+)", path):
            text = self._tree(match[1], query.get("ref", ""))[match[2]]
            return text if "raw" in accept else _encoded(text)
        return super()._route(method, path, query, accept, data)

    def _tree(self, name: str, ref: str) -> dict[str, str]:
        for number, pr in self.repos[name]["pulls"].items():
            if ref in pr.get("trees", {}):
                return pr["trees"][ref]
            if ref == f"feature-{number}":
                return pr["trees"][pr["head"]]
        return self.repos[name]["files"]

    def _pull_route(self, method, name, pr, rest, accept, data):  # type: ignore[no-untyped-def]
        if rest == "" and method == "GET" and "diff" in accept:
            if pr["conflict"]:
                return ""
            return _diff_text(pr["base_tree"], pr["trees"][pr["head"]])
        if rest == "/files":
            return [
                {
                    "filename": path,
                    "status": "modified" if path in pr["base_tree"] else "added",
                    "patch": patch,
                }
                for path, patch in pr["files"].items()
            ]
        return super()._pull_route(method, name, pr, rest, accept, data)

    def _pull(self, name, pr, *, full=True):  # type: ignore[no-untyped-def]
        shape = super()._pull(name, pr, full=full)
        if full and pr.get("conflict"):
            shape.update(mergeable=False, mergeable_state="dirty")
        return shape

    def _compare(self, repo, base, head, accept):  # type: ignore[no-untyped-def]
        if "diff" in accept:
            for pr in repo["pulls"].values():
                trees = pr.get("trees", {})
                if base in trees and head in trees:
                    return _diff_text(trees[base], trees[head])
        return super()._compare(repo, base, head, accept)

    def _archive(self, name: str, ref: str) -> bytes:
        tree = self._tree(name, ref)
        extras = next(
            (
                pr["extras"]
                for pr in self.repos[name]["pulls"].values()
                if ref in pr.get("trees", {})
            ),
            [],
        )
        top = f"{name.replace('/', '-')}-{ref[:7]}"
        entries = [(path, text.encode(), tarfile.REGTYPE, "") for path, text in tree.items()]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for path, payload, kind, link in [*entries, *extras]:
                info = tarfile.TarInfo(f"{top}/{path}")
                info.type, info.linkname = kind, link
                info.size = len(payload) if kind == tarfile.REGTYPE else 0
                archive.addfile(info, io.BytesIO(payload) if info.size else None)
        return buffer.getvalue()


def _encoded(text: str) -> dict[str, str]:
    import base64

    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}
