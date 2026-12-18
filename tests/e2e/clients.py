"""Clients of the running stack's public interfaces, and its demo data.

HTTP for the api, the mock carrier, the PDP and the guardrail; the MCP SDK
client for the MCP servers; plain SQL for the journals.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import LiteralString

import httpx2
import psycopg
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent
from psycopg.rows import dict_row

from core import config

BASIC_PLAN = "Basic"
GAMING_PLAN = "Gaming"
FAMILY_PLAN = "Family"

YES_ANSWER = "yes"
KB_QUERY = "how do I change my plan"

# Demo subscribers: anna-client may change her plan, ben-readonly only reads;
# olivia-operator is an operator.
ANNA_SUB = "u_4f2a"
BEN_SUB = "u_9b1c"

# Where each MCP server listens; the issuer's resource names its audience.
MCP_URL_BY_RESOURCE_KEY = {
    "crm": f"{config.MOCK_CARRIER_URL}/crm/mcp",
    "billing": f"{config.MOCK_CARRIER_URL}/billing/mcp",
    "kb": f"{config.MOCK_CARRIER_URL}/kb/mcp",
    "actions": f"{config.ACTIONS_URL}/actions/mcp",
}

HTTP_TIMEOUT_SEC = 15


def build_http_client() -> httpx2.Client:
    """Return an HTTP client for the stack."""
    # trust_env=False: a system proxy must not intercept calls to 127.0.0.1.
    return httpx2.Client(trust_env=False, timeout=HTTP_TIMEOUT_SEC)


def reset_mocks() -> None:
    """Restore the mocks' demo data; fail if the mock carrier refuses."""
    with build_http_client() as http:
        response = http.post(f"{config.MOCK_CARRIER_URL}/mock/admin/reset")
    assert response.status_code == httpx2.codes.OK


def read_subscriber(sub: str) -> dict:
    """Return the subscriber as the CRM mock holds them."""
    with build_http_client() as http:
        response = http.get(
            f"{config.MOCK_CARRIER_URL}/mock/crm/subscriber",
            params={"sub": sub},
        )
    response.raise_for_status()
    return response.json()


def issue_token(login: str, resource_key: str) -> str:
    """Return a token the issuer gives the user for one MCP server."""
    with build_http_client() as http:
        response = http.post(
            f"{config.ISSUER_URL}/token",
            json={
                "resource": config.RESOURCE_URI_BY_KEY[resource_key],
                "user": login,
            },
        )
    response.raise_for_status()
    return response.json()["access_token"]


@asynccontextmanager
async def connect_mcp(
    *, resource_key: str, token: str
) -> AsyncIterator[Client]:
    """Yield an MCP client of the server that sends the token."""
    async with (
        httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
            timeout=HTTP_TIMEOUT_SEC,
        ) as http,
        Client(
            streamable_http_client(
                MCP_URL_BY_RESOURCE_KEY[resource_key], http_client=http
            )
        ) as mcp_client,
    ):
        yield mcp_client


async def call_tool(
    mcp_client: Client, tool_name: str, arguments: dict
) -> dict:
    """Return a tool's result; a refused call raises MCPError."""
    result = await mcp_client.call_tool(tool_name, arguments)
    # The servers send a dict as JSON text in the first content block.
    first_block = result.content[0]
    assert isinstance(first_block, TextContent)
    return json.loads(first_block.text)


async def find_refusal(
    mcp_client: Client, tool_name: str, arguments: dict
) -> MCPError:
    """Return the error a refused call raises; fail if the call succeeds."""
    # Caught while the client is open: leaving its task group wraps the error.
    try:
        await mcp_client.call_tool(tool_name, arguments)
    except MCPError as error:
        return error
    raise AssertionError(f"{tool_name} was not refused")


def open_chat_session(login: str) -> httpx2.Response:
    """Ask the api to open a chat session for the user."""
    with build_http_client() as http:
        return http.post(
            f"{config.BACKEND_URL}/api/session", json={"user": login}
        )


def close_chat_session(session_id: str) -> httpx2.Response:
    """Ask the api to close the chat session."""
    with build_http_client() as http:
        return http.delete(f"{config.BACKEND_URL}/api/session/{session_id}")


def send_chat_message(session_id: str, message: str) -> list[dict]:
    """Send a message to the chat and return the turn's events in order."""
    with (
        build_http_client() as http,
        http.stream(
            "POST",
            f"{config.BACKEND_URL}/api/chat",
            json={"session_id": session_id, "message": message},
        ) as response,
    ):
        response.raise_for_status()
        # Server-sent events: one `data: <json>` line per event.
        return [
            json.loads(line.removeprefix("data: "))
            for line in response.iter_lines()
            if line.startswith("data: ")
        ]


def press_card_button(
    *, session_id: str, pending_id: str, answer: str
) -> httpx2.Response:
    """Answer a card by its id, as the web chat's card buttons do."""
    with build_http_client() as http:
        return http.post(
            f"{config.BACKEND_URL}/api/cards/{pending_id}/decision",
            json={"session_id": session_id, "answer": answer},
        )


def fetch_rows(sql: LiteralString, params: tuple = ()) -> list[dict]:
    """Return the rows of a query on the stack's database."""
    with (
        psycopg.connect(config.PG_DSN) as conn,
        conn.cursor(row_factory=dict_row) as cur,
    ):
        cur.execute(sql, params)
        return cur.fetchall()


def read_card_state(pending_id: str) -> str:
    """Return the card's state in pending_cards."""
    (card_row,) = fetch_rows(
        "select state from pending_cards where pending_id = %s", (pending_id,)
    )
    return card_row["state"]


def read_policy_decisions(session_id: str) -> list[tuple[str, str, str]]:
    """Return the PDP's journal of the session: stage, decision, reason."""
    return [
        (row["action"], row["decision"], row["reason"])
        for row in fetch_rows(
            """
            select action, decision, reason
            from policy_events
            where session_id = %s
            order by id
            """,
            (session_id,),
        )
    ]
