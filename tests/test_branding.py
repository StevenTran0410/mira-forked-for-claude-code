"""The product name and links come from one file."""

from __future__ import annotations

from mira import branding
from mira.llm import provider_profiles
from mira.providers.base import CHECK_RUN_NAME


def test_values_are_used() -> None:
    assert branding.PRODUCT_NAME == "Mira forked for Claude Code"
    assert CHECK_RUN_NAME == branding.SHORT_NAME
    assert branding.ISSUES_URL.startswith(branding.REPO_URL)


def test_openrouter_attribution_is_ours() -> None:
    headers = provider_profiles.get("openrouter")["extra_headers"]
    assert headers["HTTP-Referer"] == branding.REPO_URL
    assert headers["X-Title"] == branding.PRODUCT_NAME
