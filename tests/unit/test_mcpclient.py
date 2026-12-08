"""The session's MCP connections: recovery from an expired token, refusals.

Stub servers stand in for the MCP servers, so no services are needed.
"""

import asyncio
from typing import Self

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent

from actions.contracts import McpErrorCode
from api.adapters import mcp_client
from api.adapters.mcp_client import FORBIDDEN_CODE, McpPool

EXPIRED_TOKEN = "expired-token"
FRESH_TOKEN = "fresh-token"


class StubTokens:
    """Gives an expired token until the pool asks for a new one."""

    def __init__(self) -> None:
        self.token = EXPIRED_TOKEN
        # The servers whose token the pool asked to issue again, in order.
        self.refreshed_resource_keys: list[str] = []

    async def get(self, _resource_key: str) -> str:
        return self.token

    async def refresh(self, resource_key: str) -> str:
        self.refreshed_resource_keys.append(resource_key)
        self.token = FRESH_TOKEN
        return self.token


class StubServer:
    """A server connection that turns an expired token away on a call."""

    def __init__(self, params: dict) -> None:
        self.token = params["headers"]["Authorization"].removeprefix("Bearer ")

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None

    async def list_tools(self) -> list:
        return []

    async def call_tool(
        self, _tool_name: str, _arguments: dict
    ) -> CallToolResult:
        if self.token != FRESH_TOKEN:
            raise ConnectionError("401 Unauthorized")
        return CallToolResult(
            content=[
                TextContent(type="text", text='{"subscriber_id": "u_9b1c"}')
            ]
        )


def test_expired_token_is_issued_again_and_the_call_repeated(monkeypatch):
    """The caller gets the result; only the token was renewed."""
    monkeypatch.setattr(mcp_client, "MCPServerStreamableHttp", StubServer)
    tokens = StubTokens()
    pool = McpPool(tokens, resource_keys=("crm",))

    async def call_with_an_expired_token() -> dict:
        await pool.connect()
        return await pool.call(
            resource_key="crm", tool_name="get_my_profile", args={}
        )

    assert asyncio.run(call_with_an_expired_token()) == {
        "subscriber_id": "u_9b1c"
    }
    assert tokens.refreshed_resource_keys == ["crm"]


class RefusingServer(StubServer):
    """A server connection that refuses every call with a set error code."""

    error_code = 0
    # Every connection opened, the first one included.
    opened_count = 0

    async def __aenter__(self) -> Self:
        RefusingServer.opened_count += 1
        return self

    async def call_tool(
        self, _tool_name: str, _arguments: dict
    ) -> CallToolResult:
        raise MCPError(self.error_code, "refused")


@pytest.mark.parametrize(
    "error_code",
    [
        # A read server refuses the role.
        FORBIDDEN_CODE,
        # The action server refuses the action, e.g. an add-on not on sale.
        McpErrorCode.ACTION_REFUSED,
    ],
)
def test_refusal_reaches_the_caller_without_a_retry(monkeypatch, error_code):
    """A refusal is no transport failure: no new token, no reconnect."""
    monkeypatch.setattr(mcp_client, "MCPServerStreamableHttp", RefusingServer)
    monkeypatch.setattr(RefusingServer, "error_code", error_code)
    monkeypatch.setattr(RefusingServer, "opened_count", 0)
    tokens = StubTokens()
    pool = McpPool(tokens, resource_keys=("actions",))

    async def call_a_refusing_server() -> None:
        await pool.connect()
        await pool.call(
            resource_key="actions", tool_name="execute_action", args={}
        )

    with pytest.raises(MCPError) as refusal:
        asyncio.run(call_a_refusing_server())

    assert refusal.value.code == error_code
    assert tokens.refreshed_resource_keys == []
    assert RefusingServer.opened_count == 1
