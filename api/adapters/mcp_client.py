"""The MCP client side: a session's connections and calls with a JWT.

Each session has its own HTTP connections to the MCP servers. Every request
carries the user's `Authorization: Bearer <JWT>`: the header is set once in
the connection's parameters, so it goes with the connect, the tool list and
every call.

A call is retried once: after a transport failure or a 401 for an expired
token, the token is issued anew, the connection reopened and the call made
again. A server's refusal, by role or of an action, is not a transport
failure: it reaches the caller as it is.
"""

from __future__ import annotations

import json

import httpx2
from agents.mcp import MCPServerStreamableHttp
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent, Tool

from actions.contracts import McpErrorCode
from core import config
from core.logging import get_logger

logger = get_logger(__name__)

# The mock carrier's read servers refuse a role with this code.
FORBIDDEN_CODE = -32003
# The servers' own refusals: a repeat of the call would get the same answer.
REFUSAL_CODES = frozenset({FORBIDDEN_CODE, McpErrorCode.ACTION_REFUSED})


def _client_factory(headers=None, timeout=None, auth=None, **kwargs):
    """Return a connection's HTTP client; it bypasses any system proxy."""
    return httpx2.AsyncClient(
        headers=headers, timeout=timeout, auth=auth, trust_env=False
    )


class McpPool:
    """A session's connections to the MCP servers, by resource key."""

    def __init__(
        self,
        tokens,
        resource_keys: tuple[str, ...] = ("crm", "billing", "kb", "actions"),
    ) -> None:
        self.tokens = tokens
        self.resource_keys = resource_keys
        self._servers: dict[str, MCPServerStreamableHttp] = {}
        # Tool name → (resource key, Tool).
        self._tools: dict[str, tuple[str, Tool]] = {}

    async def connect(self) -> None:
        for key in self.resource_keys:
            await self._connect(key)
        for key, server in self._servers.items():
            for tool in await server.list_tools():
                self._tools[tool.name] = (key, tool)

    async def _connect(self, key: str) -> MCPServerStreamableHttp:
        token = await self.tokens.get(key)
        url = self._url(key)
        server = MCPServerStreamableHttp(
            params={
                "url": url,
                "headers": {"Authorization": f"Bearer {token}"},
                "httpx_client_factory": _client_factory,
            },
        )
        await server.__aenter__()
        self._servers[key] = server
        return server

    def _url(self, key: str) -> str:
        if key == "actions":
            return f"{config.ACTIONS_URL}/actions/mcp"
        return f"{config.MOCK_CARRIER_URL}/{key}/mcp"

    def list_tool_names(self) -> list[str]:
        """Return the names of every tool the connected servers offer, sorted."""
        return sorted(self._tools)

    def get_resource_key(self, tool_name: str) -> str:
        """Return the key of the server that hosts the tool, e.g. "crm"."""
        # call() takes this key to pick the connection.
        return self._tools[tool_name][0]

    def get_tool_schema(self, tool_name: str) -> dict:
        """Return the JSON schema of the tool's arguments, as its server lists it."""
        return dict(self._tools[tool_name][1].input_schema)

    def get_tool_description(self, tool_name: str) -> str:
        """Return the text the model reads to decide when to call the tool."""
        # The tool's name when the server gives no description.
        return self._tools[tool_name][1].description or tool_name

    async def call(
        self, *, resource_key: str, tool_name: str, args: dict | None = None
    ) -> dict:
        """Call a tool; after a transport failure, reconnect and retry once.

        A 401 for an expired token counts as a transport failure. The
        servers' own refusals, of a role or of an action, are raised as they
        are.
        """
        try:
            return await self._call_once(
                resource_key=resource_key, tool_name=tool_name, args=args
            )
        except MCPError as error:
            if error.code in REFUSAL_CODES:
                raise  # the server's own refusal: not transport
            return await self._recover_and_retry(
                resource_key=resource_key, tool_name=tool_name, args=args
            )
        except Exception as error:  # noqa: BLE001 -- any other failure counts as transport: reconnect, retry once
            logger.warning(
                "mcp_call_failed_retrying",
                resource_key=resource_key,
                tool_name=tool_name,
                error_type=type(error).__name__,
            )
            return await self._recover_and_retry(
                resource_key=resource_key, tool_name=tool_name, args=args
            )

    async def _recover_and_retry(
        self, *, resource_key: str, tool_name: str, args: dict | None
    ) -> dict:
        await self.tokens.refresh(resource_key)
        # An expired token ends up here with no other line in the log.
        logger.info(
            "mcp_token_refreshed",
            resource_key=resource_key,
            tool_name=tool_name,
        )
        stale_server = self._servers.pop(resource_key, None)
        if stale_server is not None:
            try:
                await stale_server.__aexit__(None, None, None)
            except Exception as error:  # noqa: BLE001 -- a failed close must not break the session
                logger.warning(
                    "mcp_connection_close_failed",
                    resource_key=resource_key,
                    error_type=type(error).__name__,
                )
        await self._connect(resource_key)
        return await self._call_once(
            resource_key=resource_key, tool_name=tool_name, args=args
        )

    async def _call_once(
        self, *, resource_key: str, tool_name: str, args: dict | None
    ) -> dict:
        result = await self._servers[resource_key].call_tool(
            tool_name, args or {}
        )
        if not result.content:
            text = "{}"
        elif isinstance(first := result.content[0], TextContent):
            text = first.text
        else:
            raise TypeError(
                f"{tool_name} returned {type(first).__name__}, expected text"
            )
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return {"raw": text}

    async def close(self) -> None:
        for resource_key, server in self._servers.items():
            try:
                await server.__aexit__(None, None, None)
            except Exception as error:  # noqa: BLE001 -- a failed close must not break the session
                logger.warning(
                    "mcp_connection_close_failed",
                    resource_key=resource_key,
                    error_type=type(error).__name__,
                )
        self._servers.clear()
