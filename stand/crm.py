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
    """The calling subscriber's name, phone, email, balance, plan (tariff) and add-ons (services)."""
    sub, _ = _subject()
    record = await store.subscriber(sub)
    if record is None:
        return {"error": "not_found"}
    return {
        "subscriber_id": sub,
        "name": record["name"],
        "phone": record["phone"],
        "email": record["email"],
        "tariff": record["tariff"],
        "balance": float(record["balance"]),
        "services": await store.subscriber_services(sub),
    }


@crm.tool()
async def get_my_tariff() -> dict:
    """The calling subscriber's current plan (tariff): name, monthly price, what it includes."""
    sub, _ = _subject()
    record = await store.subscriber(sub)
    if record is None:
        return {"error": "not_found"}
    tariff = await store.tariff(record["tariff"]) or {}
    return {
        "subscriber_id": sub,
        "tariff": record["tariff"],
        "price": tariff.get("price"),
        "data_gb": tariff.get("data_gb"),
        "includes": tariff.get("description"),
    }


@crm.tool()
async def list_tariffs() -> dict:
    """The plans (tariffs) open for switching to, with price and contents (public data)."""
    return {
        "tariffs": [
            tariff for tariff in await store.tariffs() if tariff["available"]
        ]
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
        "tariff": record["tariff"],
    }
