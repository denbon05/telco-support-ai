"""The action server over MCP with real tokens, on the mocks' data."""

import asyncio
import json

import pytest

from tests.e2e.clients import (
    ANNA_SUB,
    BASIC_TARIFF,
    FAMILY_TARIFF,
    GAMING_TARIFF,
    call_tool,
    connect_mcp,
    find_refusal,
    issue_token,
    read_subscriber,
)

# Argument names that would let a caller act for another subscriber.
IDENTITY_ARGUMENT_NAMES = {"sub", "user_id", "account", "subscriber", "msisdn"}


def test_action_tools_take_no_subscriber_argument():
    """Every action tool acts for the token's subject, never for an argument."""

    async def list_argument_names() -> set[str]:
        token = issue_token("anna-client", "actions")
        async with connect_mcp(
            resource_key="actions", token=token
        ) as mcp_client:
            listing = await mcp_client.list_tools()
        return {
            argument_name
            for tool in listing.tools
            for argument_name in tool.input_schema.get("properties", {})
        }

    assert not IDENTITY_ARGUMENT_NAMES & asyncio.run(list_argument_names())


@pytest.mark.usefixtures("clean_mocks")
def test_prepare_returns_a_card_and_changes_nothing():
    """A prepared change is a card to confirm; the account stays as it was."""

    async def prepare() -> dict:
        token = issue_token("anna-client", "actions")
        async with connect_mcp(
            resource_key="actions", token=token
        ) as mcp_client:
            return await call_tool(
                mcp_client, "prepare_tariff_change", {"tariff": FAMILY_TARIFF}
            )

    prepared_action = asyncio.run(prepare())

    assert prepared_action["ok"] is True
    assert prepared_action["action"] == "tariff_change"
    assert prepared_action["view"]
    assert read_subscriber(ANNA_SUB)["tariff"] == BASIC_TARIFF


@pytest.mark.usefixtures("clean_mocks")
def test_prepare_refuses_the_current_tariff():
    """The refusal reads the token subject's data and names its code."""

    async def prepare() -> object:
        # ben-readonly is on the Gaming plan in the demo data.
        token = issue_token("ben-readonly", "actions")
        async with connect_mcp(
            resource_key="actions", token=token
        ) as mcp_client:
            error = await find_refusal(
                mcp_client, "prepare_tariff_change", {"tariff": GAMING_TARIFF}
            )
        return error.data

    error_data = asyncio.run(prepare())

    assert isinstance(error_data, dict)
    assert error_data["error"] == "same_tariff"


@pytest.mark.usefixtures("clean_mocks")
def test_execution_with_a_used_key_changes_nothing():
    """The second call with the same key is a duplicate, not a second change."""
    execution_arguments = {
        "action": "tariff_change",
        "details_json": json.dumps(
            {"tariff": GAMING_TARIFF}, ensure_ascii=False
        ),
        "pending_id": "p_e2e",
        # The reset before the test forgets the keys billing has seen.
        "idempotency_key": "tariff_change:p_e2e",
    }

    async def execute_twice() -> list[str]:
        token = issue_token("anna-client", "actions")
        async with connect_mcp(
            resource_key="actions", token=token
        ) as mcp_client:
            first_result = await call_tool(
                mcp_client, "execute_action", execution_arguments
            )
            second_result = await call_tool(
                mcp_client, "execute_action", execution_arguments
            )
        return [first_result["outcome"], second_result["outcome"]]

    assert asyncio.run(execute_twice()) == ["executed", "duplicate"]
    assert read_subscriber(ANNA_SUB)["tariff"] == GAMING_TARIFF
