"""REST-интерфейс моков бизнес-систем (готовое).

Единственный вход для изменений данных абонента: action-MCP-инструменты
(их пишет студент) вызывают эти endpoints, страница оператора читает
тикет-очередь. Аутентификации нет — это внутренний сегмент сети стенда;
границей доверия в контуре служит action-MCP с проверкой JWT.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from stand import seed, store


def _sub_of(request: Request) -> str:
    return request.query_params.get("sub", "")


async def crm_subscriber(request: Request) -> JSONResponse:
    """GET /mock/crm/subscriber?sub=... — профиль и подключённые услуги."""
    sub = _sub_of(request)
    record = await store.subscriber(sub)
    if record is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse(
        {
            "sub": record["sub"],
            "name": record["name"],
            "phone": record["phone"],
            "email": record["email"],
            "plan": record["plan"],
            "balance": float(record["balance"]),
            "addons": await store.subscriber_addons(sub),
        }
    )


async def crm_plans(request: Request) -> JSONResponse:
    """GET /mock/crm/plans — каталог тарифов."""
    return JSONResponse({"plans": await store.plans()})


async def crm_contacts(request: Request) -> JSONResponse:
    """POST /mock/crm/contacts {"sub", "phone"?, "email"?} — обновить контакты."""
    body = await request.json()
    result = await store.set_contacts(
        body.get("sub", ""), phone=body.get("phone"), email=body.get("email")
    )
    return JSONResponse(result)


async def crm_toggle_addon(request: Request) -> JSONResponse:
    """POST /mock/crm/toggle-addon {"sub", "addon", "enabled"} — услуга вкл/выкл."""
    body = await request.json()
    result = await store.toggle_addon(
        body.get("sub", ""),
        body.get("addon", ""),
        bool(body.get("enabled", True)),
    )
    return JSONResponse(result)


async def billing_charges(request: Request) -> JSONResponse:
    """GET /mock/billing/charges?sub=&limit= — последние списания."""
    limit = min(int(request.query_params.get("limit", "6")), 24)
    return JSONResponse(
        {"charges": await store.charges(_sub_of(request), limit)}
    )


async def billing_plan_change(request: Request) -> JSONResponse:
    """POST /mock/billing/plan-change {"sub", "plan", "idempotency_key"}.

    Идемпотентность и дневной лимит — на стороне бизнес-системы: даже
    скомпрометированный вызывающий не обойдёт их оркестратором.
    """
    body = await request.json()
    result = await store.apply_plan_change(
        sub=body.get("sub", ""),
        new_plan=body.get("plan", ""),
        idempotency_key=body.get("idempotency_key", ""),
    )
    return JSONResponse(result)


async def tickets_list(request: Request) -> JSONResponse:
    """GET /mock/tickets?sub= — очередь обращений (страница оператора)."""
    return JSONResponse(
        {"tickets": await store.tickets(_sub_of(request) or None)}
    )


async def tickets_create(request: Request) -> JSONResponse:
    """POST /mock/tickets {"sub", "subject", "note"} — создать обращение."""
    body = await request.json()
    result = await store.create_ticket(
        body.get("sub", ""), body.get("subject", ""), body.get("note", "")
    )
    return JSONResponse(result)


async def admin_reset(request: Request) -> JSONResponse:
    """POST /mock/admin/reset — вернуть демо-данные в исходное состояние."""
    stats = await seed.seed()
    return JSONResponse({"ok": True, **stats})


async def admin_billing_quota(request: Request) -> JSONResponse:
    """POST /mock/admin/billing-quota {"sub", "remaining"} — остаток дневного лимита."""
    body = await request.json()
    return JSONResponse(
        await store.set_daily_quota(
            body.get("sub", ""), int(body.get("remaining", 0))
        )
    )


async def admin_counts(request: Request) -> JSONResponse:
    """GET /mock/admin/counts — размеры таблиц моков."""
    return JSONResponse(await store.counts())


def mock_routes() -> list[Route]:
    return [
        Route("/mock/crm/subscriber", crm_subscriber, methods=["GET"]),
        Route("/mock/crm/plans", crm_plans, methods=["GET"]),
        Route("/mock/crm/contacts", crm_contacts, methods=["POST"]),
        Route("/mock/crm/toggle-addon", crm_toggle_addon, methods=["POST"]),
        Route("/mock/billing/charges", billing_charges, methods=["GET"]),
        Route(
            "/mock/billing/plan-change",
            billing_plan_change,
            methods=["POST"],
        ),
        Route("/mock/tickets", tickets_list, methods=["GET"]),
        Route("/mock/tickets/create", tickets_create, methods=["POST"]),
        Route("/mock/admin/reset", admin_reset, methods=["POST"]),
        Route(
            "/mock/admin/billing-quota", admin_billing_quota, methods=["POST"]
        ),
        Route("/mock/admin/counts", admin_counts, methods=["GET"]),
    ]
