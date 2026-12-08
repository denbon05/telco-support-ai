"""The session's MCP connections recover from an expired token.

Stub servers stand in for the MCP servers, so no services are needed.
"""

import asyncio
from typing import Self

from mcp.types import CallToolResult, TextContent

from api.adapters import mcp_client
from api.adapters.mcp_client import McpPool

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
