"""The mock carrier: the issuer, the mocks and the read MCP servers.

The MCP servers get real tokens from the issuer.
"""

import asyncio

import jwt
import pytest

from core import config
from tests.e2e.clients import (
    ANNA_SUB,
    BASIC_PLAN,
    KB_QUERY,
    build_http_client,
    call_tool,
    connect_mcp,
    issue_token,
    read_subscriber,
)


def test_issuer_token_verifies_with_its_published_keys():
    """The token is signed by a published key, for the server it names."""
    token = issue_token("anna-client", "crm")
    with build_http_client() as http:
        published_keys = jwt.PyJWKSet.from_dict(
            http.get(f"{config.ISSUER_URL}/jwks.json").json()
        )
    signing_key = published_keys[jwt.get_unverified_header(token)["kid"]]

    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        audience=config.RESOURCE_URI_BY_KEY["crm"],
        issuer=config.ISSUER_URL,
    )

    assert claims["sub"] == ANNA_SUB


@pytest.mark.usefixtures("clean_mocks")
def test_mocks_serve_the_demo_data():
    """The CRM, billing and ticket mocks answer with the demo data."""
    with build_http_client() as http:
        charges_response = http.get(
            f"{config.MOCK_CARRIER_URL}/mock/billing/charges",
            params={"sub": ANNA_SUB},
        )
        tickets_response = http.get(f"{config.MOCK_CARRIER_URL}/mock/tickets")

    assert read_subscriber(ANNA_SUB)["plan"] == BASIC_PLAN
    assert charges_response.json()["charges"]
    assert tickets_response.json() == {"tickets": []}


@pytest.mark.parametrize(
    ("resource_key", "expected_tool_names"),
    [
        ("crm", {"get_my_profile", "get_my_plan"}),
        ("billing", {"list_my_charges"}),
        ("kb", {"search_kb"}),
        (
            "actions",
            {"prepare_plan_change", "execute_action", "create_ticket"},
        ),
    ],
)
def test_token_for_the_server_opens_it(resource_key, expected_tool_names):
    """A token issued for an MCP server lists that server's tools."""

    async def list_tool_names() -> set[str]:
        token = issue_token("anna-client", resource_key)
        async with connect_mcp(
            resource_key=resource_key, token=token
        ) as mcp_client:
            listing = await mcp_client.list_tools()
        return {tool.name for tool in listing.tools}

    assert expected_tool_names <= asyncio.run(list_tool_names())


def test_kb_search_returns_articles():
    """A search answers with articles that name their source."""

    async def search() -> dict:
        token = issue_token("anna-client", "kb")
        async with connect_mcp(resource_key="kb", token=token) as mcp_client:
            return await call_tool(
                mcp_client,
                "search_kb",
                {"query": KB_QUERY, "limit": 2},
            )

    articles = asyncio.run(search())["results"]

    assert articles
    assert all(article["source"] for article in articles)
