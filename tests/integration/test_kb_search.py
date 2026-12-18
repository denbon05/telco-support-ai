"""The knowledge base search without an embedding model, on the real table."""

import asyncio

import pytest

from core import db
from mock_carrier import kb
from tests.integration.pool import await_with_pool

ARTICLES = [
    ("plan_basic.md", "The Basic plan", "Basic: 10 GB, €15/month."),
    ("plan_family.md", "The Family plan", "Family: shared data, €30/month."),
    ("addon_rules.md", "Add-ons", "Add-ons are billed monthly."),
]


async def no_query_vector(_query: str) -> None:
    """Stands in for an embedding model that doesn't answer."""


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_word_search_returns_at_most_the_limit(monkeypatch, limit):
    """Without a query vector the search goes by words and keeps the limit."""
    monkeypatch.setattr(kb, "_query_vector", no_query_vector)

    async def search() -> dict:
        for source, title, body in ARTICLES:
            await db.execute(
                "insert into kb_chunks(source, title, body) values (%s, %s, %s)",
                (source, title, body),
            )
        return await kb.search_kb("which plan", limit=limit)

    found = asyncio.run(await_with_pool(search()))

    assert len(found["results"]) == limit
