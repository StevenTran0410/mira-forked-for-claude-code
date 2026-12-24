"""What a person chose for one repository: which commit to read and which files to leave out."""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any

from pydantic import BaseModel, Field, field_validator

MAX_PATTERNS = 200


class RepoSetup(BaseModel):
    # "" is the repository's default branch.
    branch: str = Field(default="", max_length=200)
    # A tag or commit to stay on instead of following the branch.
    pinned: str = Field(default="", max_length=200)
    ignore: list[str] = Field(default_factory=list, max_length=MAX_PATTERNS)
    include_tests: bool = False

    @field_validator("ignore")
    @classmethod
    def _patterns(cls, value: list[str]) -> list[str]:
        kept = [p.strip() for p in value if p.strip() and not p.strip().startswith("#")]
        for pattern in kept:
            if len(pattern) > 200:
                raise ValueError("a pattern is longer than 200 characters")
            if pattern.startswith("!"):
                raise ValueError("patterns that start with ! are not supported")
        return list(dict.fromkeys(kept))

    @property
    def ref(self) -> str:
        return self.pinned or self.branch

    def ignored_by(self, path: str) -> str:
        """The first pattern that leaves the file out, or ""."""
        parts = tuple(path.split("/"))
        return next((p for p in self.ignore if _matches(p, parts)), "")

    def ignores(self, path: str) -> bool:
        return bool(self.ignored_by(path))


def _matches(pattern: str, parts: tuple[str, ...]) -> bool:
    """As in .gitignore: a name counts at any depth, and a folder takes its content along."""
    segments = [s for s in pattern.split("/") if s]
    if "/" not in pattern.rstrip("/"):
        segments.insert(0, "**")
    reached = {0}
    for segment in segments:
        if segment == "**":
            reached = set(range(min(reached), len(parts) + 1))
        else:
            reached = {i + 1 for i in reached if i < len(parts) and fnmatchcase(parts[i], segment)}
        if not reached:
            return False
    # "docs/" names a folder, never a file.
    return any(0 < i < len(parts) + (not pattern.endswith("/")) for i in reached)


def _key(platform: str, owner: str, repo: str) -> str:
    return f"repo_setup:{platform}/{owner}/{repo}"


def load(db: Any, platform: str, owner: str, repo: str) -> RepoSetup:
    raw = db.get_setting(_key(platform, owner, repo))
    return RepoSetup.model_validate_json(raw) if raw else RepoSetup()


def save(db: Any, platform: str, owner: str, repo: str, setup: RepoSetup) -> None:
    db.set_setting(_key(platform, owner, repo), setup.model_dump_json())
