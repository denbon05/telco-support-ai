"""The billing MCP server: a subscriber's charges, read only.

Billing operations are not offered here: the write path goes through the
action server (actions/) to the REST mocks, which keep the idempotency
records and the daily limit.
"""

from __future__ import annotations

from mcp.server.auth.middleware.auth_context import get_access_token

from core.config import RESOURCE_URI_BY_KEY
from core.server_auth import make_mcp_server
from mock_carrier import store

billing = make_mcp_server(
    "billing",
    resource=RESOURCE_URI_BY_KEY["billing"],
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
