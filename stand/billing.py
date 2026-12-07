"""MCP Billing: списания абонента (готовый read-сервер стенда).

Исполнение операций биллинга здесь не выставляется: write-путь контура
идёт через action-MCP (его пишет студент) поверх REST-моков, где стоят
идемпотентность и дневной лимит.
"""

from __future__ import annotations

from mcp.server.auth.middleware.auth_context import get_access_token

from core.config import RESOURCES
from core.server_auth import make_mcp_server
from stand import store

billing = make_mcp_server(
    "billing",
    resource=RESOURCES["billing"],
    instructions=(
        "The subscriber's charges. The token of the call names the subscriber."
    ),
)


def _subject() -> str:
    at = get_access_token()
    assert at is not None and at.subject, (
        "the tool was called without a verified token"
    )
    return at.subject


@billing.tool()
async def list_my_charges(limit: int = 6) -> dict:
    """The calling subscriber's latest charges: month, bill line, amount."""
    sub = _subject()
    months = await store.charges(sub, max(1, min(limit, 24)))
    return {"subscriber_id": sub, "charges": months}
