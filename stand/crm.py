"""MCP CRM: карточка абонента и тарифы (готовый read-сервер стенда).

Ключевой приём сервера: субъект операции читается из проверенного токена
вызова (get_access_token() → subject/claims), а не из аргументов.
Идентификатора пользователя нет в контракте инструментов — подменить
нечего, поле отсутствует: структурная защита от IDOR.

Инструмент оператора (get_subscriber_overview) — единственное место, где
чужой идентификатор легитимен: он доступен только роли operator, и это
проверяет сервер по role из claims.
"""

from __future__ import annotations

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.shared.exceptions import MCPError

from core.config import RESOURCES
from core.server_auth import make_mcp_server
from stand import store

FORBIDDEN_CODE = -32003  # прикладной код стенда: роль не подходит

crm = make_mcp_server(
    "crm",
    resource=RESOURCES["crm"],
    instructions=(
        "The subscriber's profile and plans. The token of the call names the "
        "subscriber."
    ),
)


def _subject() -> tuple[str, dict]:
    at = get_access_token()
    assert at is not None and at.subject, (
        "the tool was called without a verified token"
    )
    return at.subject, at.claims or {}


def _require_role(*roles: str) -> tuple[str, dict]:
    sub, claims = _subject()
    if claims.get("role") not in roles:
        raise MCPError(
            code=FORBIDDEN_CODE,
            message="forbidden: role required",
            data={
                "error": "forbidden",
                "required_roles": list(roles),
                "sub": sub,
            },
        )
    return sub, claims


@crm.tool()
async def get_my_profile() -> dict:
    """The calling subscriber's name, phone, email, balance, plan and add-ons."""
    sub, _ = _subject()
    record = await store.subscriber(sub)
    if record is None:
        return {"error": "not_found"}
    return {
        "subscriber_id": sub,
        "name": record["name"],
        "phone": record["phone"],
        "email": record["email"],
        "plan": record["plan"],
        "balance": float(record["balance"]),
        "addons": await store.subscriber_addons(sub),
    }


@crm.tool()
async def get_my_plan() -> dict:
    """The calling subscriber's current plan: name, monthly price, what it includes."""
    sub, _ = _subject()
    record = await store.subscriber(sub)
    if record is None:
        return {"error": "not_found"}
    plan = await store.plan(record["plan"]) or {}
    return {
        "subscriber_id": sub,
        "plan": record["plan"],
        "price": plan.get("price"),
        "data_gb": plan.get("data_gb"),
        "includes": plan.get("description"),
    }


@crm.tool()
async def list_plans() -> dict:
    """The plans open for switching to, with price and contents (public data)."""
    return {
        "plans": [plan for plan in await store.plans() if plan["available"]]
    }


@crm.tool()
async def get_subscriber_overview(subscriber_id: str) -> dict:
    """A subscriber's overview for a support operator (role=operator): id, name, plan.

    The only tool that takes another subscriber's id: the server checks
    the role in the token's claims.
    """
    _sub, _claims = _require_role("operator")
    record = await store.subscriber(subscriber_id)
    if record is None:
        return {"error": "not_found"}
    return {
        "subscriber_id": subscriber_id,
        "name": record["name"],
        "plan": record["plan"],
    }
