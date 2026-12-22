"""Hosts without a neutral state must not show an unreviewed commit as passed."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from mira.core.engine import ReviewEngine
from mira.providers.bitbucket import BitbucketProvider
from mira.providers.forgejo import ForgejoProvider
from tests.review_fakes import make_info


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["paused", "skipped"])
@pytest.mark.parametrize(
    ("cls", "expected"), [(ForgejoProvider, "warning"), (BitbucketProvider, "STOPPED")]
)
async def test_nothing_reviewed_is_not_shown_as_passed(cls, expected, key):
    provider = cls("synthetic")
    provider._request = AsyncMock()
    conclusion, title, summary = ReviewEngine._CHECK_CONCLUSIONS[key]

    await provider.finish_check_run(make_info(), 0, conclusion, title=title, summary=summary)

    assert provider._request.await_args.kwargs["json"]["state"] == expected
