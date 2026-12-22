"""Product name and links, read from ``branding.json`` (the UI imports the same file)."""

from __future__ import annotations

import json
from pathlib import Path

_DATA: dict[str, str] = json.loads(
    (Path(__file__).parent / "branding.json").read_text(encoding="utf-8")
)

PRODUCT_NAME = _DATA["product_name"]
SHORT_NAME = _DATA["short_name"]
REPO_URL = _DATA["repo_url"]
ISSUES_URL = _DATA["issues_url"]
DOCS_URL = _DATA["docs_url"]
UPSTREAM_NAME = _DATA["upstream_name"]
UPSTREAM_URL = _DATA["upstream_url"]
DEFAULT_MENTION = _DATA["default_mention"]
