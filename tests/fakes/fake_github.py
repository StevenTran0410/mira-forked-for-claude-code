"""A small stateful GitHub, in-process or as a local HTTP server.

``FakeGitHub().transport()`` plugs into httpx. ``serve(port)`` starts a real
server whose address goes into ``MIRA_GITHUB_API_URL``. Time is ``self.now`` and
only moves with ``tick()``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import tarfile
import threading
from datetime import UTC, datetime
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _user(login: str, kind: str = "User") -> dict[str, Any]:
    number = int(hashlib.sha1(login.encode()).hexdigest()[:6], 16)
    return {"login": login, "id": number, "type": kind, "node_id": f"U_{number}", "avatar_url": ""}


class _NotFound(Exception):
    pass


class FakeGitHub:
    def __init__(self, base_url: str = "https://api.github.com", bot: str = "mira-bot") -> None:
        self.base_url = base_url
        self.bot = bot
        self.now = 1_750_000_000.0
        self.installations: dict[int, list[str]] = {}
        self.repos: dict[str, dict[str, Any]] = {}
        self.check_runs: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []
        self.statuses: list[int] = []
        self._faults: list[dict[str, Any]] = []
        self.check_jwt = False  # reject app JWTs whose times are off by GitHub's clock
        self._next_id = 1000
        self._server: ThreadingHTTPServer | None = None
        self._lock = threading.RLock()

    # ── Building the world ──

    def tick(self, seconds: float = 120) -> None:
        self.now += seconds

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _sha(self) -> str:
        return hashlib.sha1(str(self._id()).encode()).hexdigest()

    def add_repo(
        self,
        full_name: str,
        installation: int = 1,
        *,
        private: bool = False,
        default_branch: str = "main",
        archived: bool = False,
        empty: bool = False,
    ) -> None:
        self.installations.setdefault(installation, []).append(full_name)
        head = "" if empty else self._sha()
        self.repos[full_name] = {
            "private": private,
            "default_branch": default_branch,
            "archived": archived,
            "disabled": False,
            "history": [] if empty else [{"sha": head, "files": [], "author": "alice"}],
            "files": {"app.py": "print('hello')\n"},
            "pulls": {},
            "issues": {},
            "issue_comments": [],
            "review_comments": [],
            "reviews": [],
        }

    def rename_repo(self, old: str, new: str) -> None:
        repo = self.repos.pop(old)
        repo.setdefault("first_name", old)  # GitHub keeps the id across a rename
        self.repos[new] = repo
        for repos in self.installations.values():
            repos[:] = [new if name == old else name for name in repos]

    def remove_repo(self, full_name: str) -> None:
        for repos in self.installations.values():
            if full_name in repos:
                repos.remove(full_name)

    def open_pr(
        self,
        full_name: str,
        author: str = "alice",
        *,
        title: str = "Change",
        body: str = "",
        draft: bool = False,
        labels: tuple[str, ...] = (),
    ) -> int:
        repo = self.repos[full_name]
        number = len(repo["pulls"]) + len(repo["issues"]) + 1
        repo["pulls"][number] = {
            "number": number,
            "title": title,
            "body": body,
            "author": author,
            "draft": draft,
            "labels": list(labels),
            "state": "open",
            "merged_by": None,
            "created": self.now,
            "updated": self.now,
            "closed": None,
            "merged": None,
            "head": self._sha(),
            "files": {"app.py": "@@ -1 +1 @@\n-print('hello')\n+print('bye')"},
        }
        return number

    def open_issue(self, full_name: str, title: str = "Bug") -> int:
        repo = self.repos[full_name]
        number = len(repo["pulls"]) + len(repo["issues"]) + 1
        repo["issues"][number] = {"number": number, "title": title}
        return number

    def commit_to_pr(self, full_name: str, number: int) -> str:
        pr = self.repos[full_name]["pulls"][number]
        pr["head"], pr["updated"] = self._sha(), self.now
        return pr["head"]

    def head_of(self, full_name: str, number: int) -> str:
        return self.repos[full_name]["pulls"][number]["head"]

    def close_pr(self, full_name: str, number: int, *, merged_by: str = "") -> None:
        pr = self.repos[full_name]["pulls"][number]
        pr.update(state="closed", closed=self.now, updated=self.now)
        if merged_by:
            pr.update(merged=self.now, merged_by=merged_by)

    def reopen_pr(self, full_name: str, number: int) -> None:
        self.repos[full_name]["pulls"][number].update(state="open", closed=None, updated=self.now)

    def comment(
        self, full_name: str, number: int, body: str, user: str = "alice", kind: str = "User"
    ) -> int:
        repo = self.repos[full_name]
        comment_id = self._id()
        repo["issue_comments"].append(
            {
                "id": comment_id,
                "number": number,
                "body": body,
                "user": _user(user, kind),
                "created": self.now,
                "updated": self.now,
            }
        )
        if number in repo["pulls"]:
            repo["pulls"][number]["updated"] = self.now
        return comment_id

    def review_comment(
        self,
        full_name: str,
        number: int,
        body: str,
        user: str = "alice",
        *,
        path: str = "app.py",
        line: int = 1,
        in_reply_to: int | None = None,
    ) -> int:
        repo = self.repos[full_name]
        comment_id = self._id()
        kind = "Bot" if user.endswith("[bot]") else "User"
        repo["review_comments"].append(
            {
                "id": comment_id,
                "number": number,
                "body": body,
                "user": _user(user, kind),
                "path": path,
                "line": line,
                "in_reply_to_id": in_reply_to,
                "review_id": None,
                "resolved": False,
                "created": self.now,
                "updated": self.now,
            }
        )
        repo["pulls"][number]["updated"] = self.now
        return comment_id

    def review(
        self,
        full_name: str,
        number: int,
        user: str = "bob",
        *,
        state: str = "APPROVED",
        body: str = "",
    ) -> int:
        repo = self.repos[full_name]
        review_id = self._id()
        repo["reviews"].append(
            {
                "id": review_id,
                "number": number,
                "user": _user(user),
                "state": state,
                "body": body,
                "submitted": self.now,
            }
        )
        repo["pulls"][number]["updated"] = self.now
        return review_id

    def push(
        self,
        full_name: str,
        changes: list[tuple[str, ...]],
        author: str = "alice",
        *,
        force: bool = False,
    ) -> str:
        """``changes`` are ``(status, path)`` or ``("renamed", path, previous)``."""
        repo = self.repos[full_name]
        sha = self._sha()
        if force:
            repo["history"] = []
        files = []
        for status, path, *previous in changes:
            entry = {"filename": path, "status": status}
            if previous:
                entry["previous_filename"] = previous[0]
                repo["files"].pop(previous[0], None)
            if status == "removed":
                repo["files"].pop(path, None)
            else:
                repo["files"][path] = f"# {sha[:8]}\n"
            files.append(entry)
        repo["history"].append({"sha": sha, "files": files, "author": author})
        return sha

    def fail(
        self,
        path: str,
        status: int = 502,
        *,
        times: int = 1,
        headers: dict[str, str] | None = None,
        message: str = "injected",
    ) -> None:
        """The next ``times`` requests whose path contains ``path`` get ``status``."""
        self._faults.append(
            {
                "path": path,
                "status": status,
                "times": times,
                "headers": headers or {},
                "body": json.dumps({"message": message}).encode(),
            }
        )

    # ── Transport ──

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            status, headers, body = self.handle(
                request.method, str(request.url), dict(request.headers), request.content
            )
            return httpx.Response(status, headers=headers, content=body)

        return httpx.MockTransport(handler)

    def serve(self, port: int = 18000) -> str:
        """Listen on the first free port from ``port`` to 18099; returns the base URL."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                status, headers, body = fake.handle(
                    self.command,
                    fake.base_url + self.path,
                    {k.lower(): v for k, v in self.headers.items()},
                    self.rfile.read(length),
                )
                self.send_response_only(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _any  # noqa: N815

            def log_message(self, *args: Any) -> None:
                pass

        for candidate in range(port, 18100):
            try:
                self._server = ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
                break
            except OSError:
                continue
        else:
            raise OSError("No free port up to 18099")
        self.base_url = f"http://127.0.0.1:{candidate}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self.base_url

    def close(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ── Requests ──

    def handle(
        self, method: str, url: str, headers: dict[str, str], content: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(url)
        path = unquote(parts.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        with self._lock:
            status, extra, body = self._respond(method, path, query, headers, content)
            self.requests.append((method, path))
            self.statuses.append(status)
        response = {
            "date": formatdate(self.now, usegmt=True),
            "content-type": "application/json",
            "x-ratelimit-remaining": "4999",
            "x-ratelimit-reset": str(int(self.now + 3600)),
            **extra,
        }
        return status, response, body

    def _respond(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        headers: dict[str, str],
        content: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        for fault in self._faults:
            if fault["times"] > 0 and fault["path"] in path:
                fault["times"] -= 1
                return fault["status"], fault["headers"], fault["body"]
        if self.check_jwt and path.startswith("/app") and not self._jwt_ok(headers):
            return 401, {}, b'{"message": "Bad credentials"}'
        data = json.loads(content) if content else {}
        accept = headers.get("accept", "")
        try:
            if path == "/installation/repositories":
                installation = int(headers.get("authorization", "").rsplit("-", 1)[-1])
                repos = [self._repo(name) for name in self.installations[installation]]
                result: Any = {"total_count": len(repos), "repositories": repos}
            else:
                result = self._route(method, path, query, accept, data)
        except (_NotFound, KeyError, ValueError):
            return 404, {}, b'{"message": "Not Found"}'
        extra: dict[str, str] = {}
        if isinstance(result, bytes):
            return 200, {"content-type": "application/octet-stream"}, result
        if isinstance(result, str):
            return 200, {"content-type": "text/plain"}, result.encode()
        if method == "GET" and (isinstance(result, list) or "repositories" in result):
            items = result if isinstance(result, list) else result["repositories"]
            size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
            if page * size < len(items):
                rest = "&".join(f"{k}={v}" for k, v in query.items() if k != "page")
                extra["link"] = f'<{self.base_url}{path}?{rest}&page={page + 1}>; rel="next"'
            items = items[(page - 1) * size : page * size]
            result = items if isinstance(result, list) else {**result, "repositories": items}
        body = json.dumps(result).encode()
        if method == "GET":
            extra["etag"] = f'"{hashlib.sha1(body).hexdigest()}"'
            if headers.get("if-none-match") == extra["etag"]:
                return 304, extra, b""
        return (201 if method == "POST" and path != "/graphql" else 200), extra, body

    def _jwt_ok(self, headers: dict[str, str]) -> bool:
        parts = headers.get("authorization", "").split(".")
        if len(parts) != 3:
            return False
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
        return self.now < claims["exp"] <= self.now + 660 and claims["iat"] <= self.now

    def _route(self, method: str, path: str, query: dict[str, str], accept: str, data: Any) -> Any:
        if path == "/app":
            return {"slug": self.bot, "id": 1}
        if path == "/app/installations":
            return [{"id": i, "account": _user("acme")} for i in self.installations]
        if match := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path):
            return {"token": f"token-{match[1]}"}
        if path == "/graphql":
            return self._graphql(data)
        match = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)?", path)
        if not match:
            raise _NotFound
        name, rest = match[1], match[2] or ""
        repo = self.repos[name]
        since = (
            datetime.fromisoformat(query["since"].replace("Z", "+00:00")).timestamp()
            if "since" in query
            else 0.0
        )

        if rest == "":
            return self._repo(name)
        if m := re.fullmatch(r"/branches/(.+)", rest):
            if not repo["history"] or m[1] != repo["default_branch"]:
                raise _NotFound
            sha = repo["history"][-1]["sha"]
            tree = hashlib.sha1(sha.encode()).hexdigest()
            return {"name": m[1], "commit": {"sha": sha, "commit": {"tree": {"sha": tree}}}}
        if m := re.fullmatch(r"/commits/(.+)", rest):
            shas = [c["sha"] for c in repo["history"]]
            if not shas or m[1] not in (repo["default_branch"], *shas):
                raise _NotFound
            sha = m[1] if m[1] in shas else shas[-1]
            tree = hashlib.sha1(sha.encode()).hexdigest()
            return {"sha": sha, "commit": {"tree": {"sha": tree}}}
        if m := re.fullmatch(r"/compare/(\w+)\.\.\.(\w+)", rest):
            return self._compare(repo, m[1], m[2], accept)
        if rest.startswith("/git/trees/"):
            return {
                "truncated": False,
                "tree": [{"path": p, "type": "blob"} for p in repo["files"]],
            }
        if m := re.fullmatch(r"/contents/(.+)", rest):
            text = repo["files"][m[1]]
            if "raw" in accept:
                return text
            return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}
        if rest.startswith("/tarball/"):
            return self._tarball(name)
        if rest == "/commits":
            return []
        if re.fullmatch(r"/collaborators/[^/]+/permission", rest):
            return {"permission": "write", "user": _user("alice")}

        if rest == "/check-runs" and method == "POST":
            run = {"id": self._id(), "repo": name, **data}
            self.check_runs.append(run)
            return run
        if m := re.fullmatch(r"/check-runs/(\d+)", rest):
            run = next(r for r in self.check_runs if r["id"] == int(m[1]))
            run.update(data)
            return run

        if rest == "/pulls":
            state = query.get("state", "open")
            found = [p for p in repo["pulls"].values() if state in ("all", p["state"])]
            found.sort(key=lambda p: p["updated"], reverse=True)
            return [self._pull(name, p, full=False) for p in found]
        if rest == "/pulls/comments":
            return [
                self._review_comment(name, c)
                for c in repo["review_comments"]
                if c["updated"] >= since
            ]
        if m := re.fullmatch(r"/pulls/comments/(\d+)", rest):
            return next(
                self._review_comment(name, c)
                for c in repo["review_comments"]
                if c["id"] == int(m[1])
            )
        if m := re.fullmatch(r"/pulls/(\d+)(/.*)?", rest):
            return self._pull_route(
                method, name, repo["pulls"][int(m[1])], m[2] or "", accept, data
            )

        if rest == "/issues/comments":
            return [
                self._issue_comment(name, c)
                for c in repo["issue_comments"]
                if c["updated"] >= since
            ]
        if m := re.fullmatch(r"/issues/comments/(\d+)", rest):
            comment = next(c for c in repo["issue_comments"] if c["id"] == int(m[1]))
            if method == "PATCH":
                comment.update(body=data["body"], updated=self.now)
            return self._issue_comment(name, comment)
        if m := re.fullmatch(r"/issues/(\d+)(/.*)?", rest):
            return self._issue_route(method, name, int(m[1]), m[2] or "", data)
        raise _NotFound

    def _pull_route(
        self, method: str, name: str, pr: dict, rest: str, accept: str, data: Any
    ) -> Any:
        repo = self.repos[name]
        number = pr["number"]
        if rest == "":
            if method == "PATCH":
                pr.update({k: data[k] for k in ("body", "title") if k in data})
            if "diff" in accept:
                return "".join(
                    f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n{patch}\n"
                    for p, patch in pr["files"].items()
                )
            return self._pull(name, pr)
        if rest == "/files":
            return [
                {"filename": p, "status": "modified", "patch": patch}
                for p, patch in pr["files"].items()
            ]
        if rest == "/commits":
            url = f"{self.base_url}/repos/{name}/commits/{pr['head']}"
            return [{"sha": pr["head"], "url": url}]
        if rest == "/reviews":
            if method == "POST":
                review_id = self.review(
                    name, number, f"{self.bot}[bot]", state="COMMENTED", body=data.get("body", "")
                )
                for c in data.get("comments", []):
                    cid = self.review_comment(
                        name,
                        number,
                        c["body"],
                        f"{self.bot}[bot]",
                        path=c["path"],
                        line=c.get("line", 1),
                    )
                    repo["review_comments"][-1]["review_id"] = review_id
                    assert cid
                return self._review(name, repo["reviews"][-1])
            return [self._review(name, r) for r in repo["reviews"] if r["number"] == number]
        if m := re.fullmatch(r"/reviews/(\d+)/comments", rest):
            return [
                self._review_comment(name, c)
                for c in repo["review_comments"]
                if c["review_id"] == int(m[1])
            ]
        if rest == "/comments":
            if method == "POST":
                self.review_comment(
                    name,
                    number,
                    data["body"],
                    f"{self.bot}[bot]",
                    path=data["path"],
                    line=data.get("line", 1),
                )
                return self._review_comment(name, repo["review_comments"][-1])
            return [
                self._review_comment(name, c)
                for c in repo["review_comments"]
                if c["number"] == number
            ]
        if m := re.fullmatch(r"/comments/(\d+)/replies", rest):
            self.review_comment(
                name, number, data["body"], f"{self.bot}[bot]", in_reply_to=int(m[1])
            )
            return self._review_comment(name, repo["review_comments"][-1])
        raise _NotFound

    def _issue_route(self, method: str, name: str, number: int, rest: str, data: Any) -> Any:
        repo = self.repos[name]
        pr = repo["pulls"].get(number)
        if pr is None and number not in repo["issues"]:
            raise _NotFound
        if rest == "":
            title = (pr or repo["issues"][number])["title"]
            url = f"{self.base_url}/repos/{name}/issues/{number}"
            return {"number": number, "title": title, "url": url}
        if rest == "/comments":
            if method == "POST":
                self.comment(name, number, data["body"], f"{self.bot}[bot]", "Bot")
                return self._issue_comment(name, repo["issue_comments"][-1])
            return [
                self._issue_comment(name, c)
                for c in repo["issue_comments"]
                if c["number"] == number
            ]
        if pr is not None and rest.startswith("/labels"):
            if method == "POST":
                pr["labels"] += data["labels"] if isinstance(data, dict) else data
            elif method == "DELETE":
                pr["labels"].remove(rest.rsplit("/", 1)[1])
            return [{"name": label} for label in pr["labels"]]
        raise _NotFound

    def _graphql(self, data: dict[str, Any]) -> dict[str, Any]:
        variables = data.get("variables", {})
        if "resolveReviewThread" in data["query"]:
            comment_id = int(variables["threadId"].removeprefix("thread-"))
            for repo in self.repos.values():
                for c in repo["review_comments"]:
                    if c["id"] == comment_id:
                        c["resolved"] = True
            return {"data": {"resolveReviewThread": {"thread": {"id": variables["threadId"]}}}}
        repo = self.repos[f"{variables['owner']}/{variables['repo']}"]
        nodes = []
        for root in repo["review_comments"]:
            if root["number"] != variables["number"] or root["in_reply_to_id"]:
                continue
            replies = [root] + [
                c for c in repo["review_comments"] if c["in_reply_to_id"] == root["id"]
            ]
            nodes.append(
                {
                    "id": f"thread-{root['id']}",
                    "isResolved": root["resolved"],
                    "isOutdated": False,
                    "comments": {
                        "nodes": [
                            {
                                "id": f"RC_{c['id']}",
                                "author": {"login": c["user"]["login"].removesuffix("[bot]")},
                                "body": c["body"],
                                "path": c["path"],
                                "line": c["line"],
                                "originalLine": c["line"],
                            }
                            for c in replies
                        ]
                    },
                }
            )
        page = {"hasNextPage": False, "endCursor": None}
        threads = {"pageInfo": page, "nodes": nodes}
        return {
            "data": {
                "viewer": {"login": f"{self.bot}[bot]"},
                "repository": {"pullRequest": {"reviewThreads": threads}},
            }
        }

    # ── Shapes ──

    def _repo(self, name: str) -> dict[str, Any]:
        repo = self.repos[name]
        owner, short = name.split("/")
        return {
            "id": int(hashlib.sha1(repo.get("first_name", name).encode()).hexdigest()[:6], 16),
            "name": short,
            "full_name": name,
            "private": repo["private"],
            "default_branch": repo["default_branch"],
            "archived": repo["archived"],
            "disabled": repo["disabled"],
            "owner": _user(owner),
            "url": f"{self.base_url}/repos/{name}",
        }

    def _pull(self, name: str, pr: dict[str, Any], *, full: bool = True) -> dict[str, Any]:
        base = f"{self.base_url}/repos/{name}"
        number = pr["number"]
        shape = {
            "number": number,
            "title": pr["title"],
            "body": pr["body"],
            "state": pr["state"],
            "draft": pr["draft"],
            "user": _user(pr["author"]),
            "labels": [{"name": label} for label in pr["labels"]],
            "created_at": _iso(pr["created"]),
            "updated_at": _iso(pr["updated"]),
            "closed_at": _iso(pr["closed"]) if pr["closed"] else None,
            "merged_at": _iso(pr["merged"]) if pr["merged"] else None,
            "head": {"ref": f"feature-{number}", "sha": pr["head"]},
            "base": {"ref": self.repos[name]["default_branch"], "sha": "0" * 40},
            "url": f"{base}/pulls/{number}",
            "issue_url": f"{base}/issues/{number}",
            "html_url": f"https://github.com/{name}/pull/{number}",
        }
        if full:  # GitHub leaves these out of listings
            shape.update(
                merged=bool(pr["merged"]),
                merged_by=_user(pr["merged_by"]) if pr["merged_by"] else None,
                mergeable=True,
                mergeable_state="clean",
                additions=1,
                deletions=1,
                changed_files=len(pr["files"]),
            )
        return shape

    def _issue_comment(self, name: str, c: dict[str, Any]) -> dict[str, Any]:
        kind = "pull" if c["number"] in self.repos[name]["pulls"] else "issues"
        base = f"{self.base_url}/repos/{name}"
        return {
            "id": c["id"],
            "node_id": f"IC_{c['id']}",
            "body": c["body"],
            "user": c["user"],
            "created_at": _iso(c["created"]),
            "updated_at": _iso(c["updated"]),
            "url": f"{base}/issues/comments/{c['id']}",
            "issue_url": f"{base}/issues/{c['number']}",
            "html_url": f"https://github.com/{name}/{kind}/{c['number']}#issuecomment-{c['id']}",
        }

    def _review_comment(self, name: str, c: dict[str, Any]) -> dict[str, Any]:
        base = f"{self.base_url}/repos/{name}"
        return {
            "id": c["id"],
            "node_id": f"RC_{c['id']}",
            "body": c["body"],
            "user": c["user"],
            "path": c["path"],
            "line": c["line"],
            "original_line": c["line"],
            "in_reply_to_id": c["in_reply_to_id"],
            "pull_request_review_id": c["review_id"],
            "created_at": _iso(c["created"]),
            "updated_at": _iso(c["updated"]),
            "url": f"{base}/pulls/comments/{c['id']}",
            "pull_request_url": f"{base}/pulls/{c['number']}",
        }

    def _review(self, name: str, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": r["id"],
            "user": r["user"],
            "state": r["state"],
            "body": r["body"],
            "submitted_at": _iso(r["submitted"]),
            "pull_request_url": f"{self.base_url}/repos/{name}/pulls/{r['number']}",
        }

    def _compare(self, repo: dict[str, Any], base: str, head: str, accept: str) -> Any:
        history = repo["history"]
        shas = [c["sha"] for c in history]
        if "diff" in accept:
            return ""
        if base not in shas:  # history was rewritten
            return {"status": "diverged", "files": [], "commits": []}
        newer = history[shas.index(base) + 1 : shas.index(head) + 1]
        return {
            "status": "ahead" if newer else "identical",
            "files": [f for c in newer for f in c["files"]][:300],
            "commits": [
                {
                    "sha": c["sha"],
                    "author": _user(c["author"]),
                    "commit": {"message": "Change", "author": {"date": _iso(self.now)}},
                }
                for c in newer
            ],
        }

    def _tarball(self, name: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for path, text in self.repos[name]["files"].items():
                info = tarfile.TarInfo(f"{name.replace('/', '-')}-head/{path}")
                info.size = len(text.encode())
                archive.addfile(info, io.BytesIO(text.encode()))
        return buffer.getvalue()
