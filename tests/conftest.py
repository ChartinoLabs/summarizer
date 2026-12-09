"""Shared test fixtures."""

from collections.abc import Iterator

import pytest

from summarizer.common import grouping


@pytest.fixture(autouse=True)
def _fresh_dm_partner_cache() -> Iterator[None]:
    """Keep one test's remembered DM partners from leaking into the next."""
    grouping._dm_partner_cache.clear()
    yield
    grouping._dm_partner_cache.clear()
