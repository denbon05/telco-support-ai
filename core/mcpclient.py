"""Клиентская сторона MCP: соединения сессии и вызовы с JWT.

На каждую сессию — свои HTTP-соединения с MCP-серверами; в каждый запрос
вкладывается Authorization: Bearer <JWT> текущего пользователя (заголовок
ставится один раз в параметры соединения — он уходит и в подключение, и в
запрос списка инструментов, и в каждый вызов).

Вызов обёрнут в политику одного повтора: транспортный сбой или 401
истёкшего токена → перевыпуск токена у издателя, переподключение,
один повтор. Ошибка роли (forbidden) — не транспортная: она возвращается
вызывающему как есть.
"""

from __future__ import annotations

import json

import httpx2
from agents.mcp import MCPServerStreamableHttp
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent, Tool

from core import config
from core.logging import get_logger

logger = get_logger(__name__)

FORBIDDEN_CODE = -32003


def _client_factory(headers=None, timeout=None, auth=None, **kwargs):
    """httpx-клиент соединения: мимо системного прокси (trust_env=False)."""
    return httpx2.AsyncClient(
        headers=headers, timeout=timeout, auth=auth, trust_env=False
    )


class McpPool:
    """Соединения сессии с набором MCP-серверов (resource_key → сервер)."""

    def __init__(
        self,
        tokens,
        resource_keys: tuple[str, ...] = ("crm", "billing", "kb", "actions"),
    ) -> None:
        self.tokens = tokens
        self.resource_keys = resource_keys
        self._servers: dict[str, MCPServerStreamableHttp] = {}
        self._tools: dict[
            str, tuple[str, Tool]
        ] = {}  # имя → (resource_key, Tool)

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
        return f"{config.STAND_URL}/{key}/mcp"

    # POST-QA: name these lookups as verbs and their argument `tool_name`:
    # tool_names → list_tool_names, resource_of → get_resource_key,
    # tool_schema → get_tool_schema, tool_description → get_tool_description.

    # The names of every tool the connected servers offer, sorted.
    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    # The key of the server that hosts the tool, e.g. "actions" or "crm":
    # call() takes it to pick the connection.
    def resource_of(self, name: str) -> str:
        """Какому серверу принадлежит инструмент."""
        return self._tools[name][0]

    # The JSON schema of the tool's arguments, as its server lists it.
    def tool_schema(self, name: str) -> dict:
        tool = self._tools[name][1]
        schema = tool.input_schema
        return dict(schema)

    # The text the model reads to decide when to call the tool; the tool's
    # name when the server gives none.
    def tool_description(self, name: str) -> str:
        return self._tools[name][1].description or name

    async def call(
        self, resource_key: str, tool_name: str, args: dict | None = None
    ) -> dict:
        """Вызов инструмента с одной попыткой самовосстановления.

        Транспортная ошибка (включая 401 истёкшего токена) → refresh +
        переподключение + один повтор. Ошибки самого инструмента
        (например forbidden по роли) возвращаются вызывающему.
        """
        try:
            return await self._call_once(resource_key, tool_name, args)
        except MCPError as error:
            if getattr(error, "code", None) == FORBIDDEN_CODE:
                raise  # отказ самого инструмента (например, по роли) — не транспорт
            return await self._recover_and_retry(resource_key, tool_name, args)
        except Exception as error:  # noqa: BLE001 -- any other failure counts as transport: reconnect, retry once
            logger.warning(
                "mcp_call_failed_retrying",
                resource_key=resource_key,
                tool_name=tool_name,
                error_type=type(error).__name__,
            )
            return await self._recover_and_retry(resource_key, tool_name, args)

    async def _recover_and_retry(
        self, resource_key: str, tool_name: str, args: dict | None
    ) -> dict:
        await self.tokens.refresh(resource_key)
        # An expired token ends up here with no other line in the log.
        logger.info(
            "mcp_token_refreshed",
            resource_key=resource_key,
            tool_name=tool_name,
        )
        old = self._servers.pop(resource_key, None)
        if old is not None:
            try:
                await old.__aexit__(None, None, None)
            except Exception as error:  # noqa: BLE001 -- a failed close must not break the session
                logger.warning(
                    "mcp_connection_close_failed",
                    resource_key=resource_key,
                    error_type=type(error).__name__,
                )
        await self._connect(resource_key)
        return await self._call_once(resource_key, tool_name, args)

    async def _call_once(
        self, resource_key: str, tool_name: str, args: dict | None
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
