"""Состояние моков бизнес-систем: SQL-слой поверх Postgres.

В проде это CRM, биллинг и тикет-система с собственными хранилищами.
Один и тот же слой обслуживает read-MCP-инструменты и REST-интерфейс
моков; эффект действий сразу виден в read-запросах.
"""

from __future__ import annotations

import json
from typing import LiteralString

import psycopg
import yaml
from psycopg.rows import TupleRow

from core import db
from core.config import ROOT

DEMO_FILE = ROOT / "data" / "demo.yaml"

DAILY_TARIFF_CHANGE_LIMIT = 3


def _demo() -> dict:
    return yaml.safe_load(DEMO_FILE.read_text(encoding="utf-8"))


# ── CRM ──────────────────────────────────────────────────────────────────


async def subscriber(sub: str) -> dict | None:
    """Return the subscriber's row, or None for an unknown one."""
    return await db.fetchone("SELECT * FROM subscribers WHERE sub = %s", (sub,))


async def subscriber_services(sub: str) -> list[dict]:
    """Return the subscriber's add-ons with their state and price."""
    return await db.fetchall(
        "SELECT service, enabled, price FROM subscriber_services WHERE sub = %s ORDER BY service",
        (sub,),
    )


async def tariffs() -> list[dict]:
    """Return the plan catalog, cheapest first."""
    return await db.fetchall("SELECT * FROM tariffs ORDER BY price")


async def tariff(name: str) -> dict | None:
    """Return the plan with this name, or None."""
    return await db.fetchone("SELECT * FROM tariffs WHERE name = %s", (name,))


async def set_contacts(
    sub: str, *, phone: str | None, email: str | None
) -> dict:
    """Change the given contacts; a None one stays as it is."""
    row = await db.fetchone(
        "update subscribers set"
        " phone = coalesce(%s, phone),"
        " email = coalesce(%s, email)"
        " where sub = %s returning *",
        (phone, email, sub),
    )
    return {
        "outcome": "updated" if row else "not_found",
        "phone": row["phone"] if row else None,
        "email": row["email"] if row else None,
    }


async def toggle_service(sub: str, service: str, enabled: bool) -> dict:
    """Turn the subscriber's add-on on or off."""
    row = await db.fetchone(
        "update subscriber_services set enabled = %s"
        " where sub = %s and service = %s returning service, enabled",
        (enabled, sub, service),
    )
    if row is None:
        return {"outcome": "unknown_service"}
    return {
        "outcome": "toggled",
        "service": row["service"],
        "enabled": row["enabled"],
    }


# ── Billing ──────────────────────────────────────────────────────────────


async def charges(sub: str, limit: int = 6) -> list[dict]:
    """Return the subscriber's latest charges, newest first."""
    return await db.fetchall(
        "SELECT month, label, amount FROM billing_events"
        " WHERE sub = %s ORDER BY month DESC, id DESC LIMIT %s",
        (sub, limit),
    )


TARIFF_CHANGES_TODAY_SQL: LiteralString = (
    "SELECT count(*) FROM tariff_change_log"
    " WHERE sub = %s AND created_at::date = current_date"
)


async def tariff_changes_today(sub: str) -> int:
    """Return how many times the subscriber changed plans today."""
    async with db.transaction() as cursor:
        return await count_tariff_changes_today(cursor, sub)


async def count_tariff_changes_today(
    cursor: psycopg.AsyncCursor[TupleRow], sub: str
) -> int:
    """Count the subscriber's plan changes today on the caller's cursor."""
    await cursor.execute(TARIFF_CHANGES_TODAY_SQL, (sub,))
    row = await cursor.fetchone()
    assert row is not None  # count(*) always returns a row
    return int(row[0])


async def apply_tariff_change(
    *, sub: str, new_tariff: str, idempotency_key: str
) -> dict:
    """Change the subscriber's plan once per key, within the daily limit.

    Outcomes: executed, duplicate, daily_limit, not_found, same_tariff,
    unknown_tariff, tariff_not_available. Only the orchestrator's code calls
    this; no model sees this interface.
    """
    async with db.transaction() as cursor:
        await cursor.execute(
            "SELECT result FROM idempotency WHERE key = %s", (idempotency_key,)
        )
        known = await cursor.fetchone()
        if known:
            return {**known[0], "outcome": "duplicate"}

        await cursor.execute(
            "SELECT tariff FROM subscribers WHERE sub = %s", (sub,)
        )
        record = await cursor.fetchone()
        if record is None:
            return {"outcome": "not_found"}
        current = record[0]
        if current == new_tariff:
            return {"outcome": "same_tariff", "current": current}

        await cursor.execute(
            "SELECT price, available FROM tariffs WHERE name = %s",
            (new_tariff,),
        )
        target = await cursor.fetchone()
        if target is None:
            return {"outcome": "unknown_tariff"}
        if not target[1]:
            return {"outcome": "tariff_not_available", "tariff": new_tariff}

        # On the transaction's own connection: a second one from the pool
        # would let a few concurrent changes take every connection and wait.
        changes_today = await count_tariff_changes_today(cursor, sub)
        if changes_today >= DAILY_TARIFF_CHANGE_LIMIT:
            return {
                "outcome": "daily_limit",
                "limit": DAILY_TARIFF_CHANGE_LIMIT,
            }

        await cursor.execute(
            "SELECT price FROM tariffs WHERE name = %s", (current,)
        )
        price_row = await cursor.fetchone()
        assert price_row is not None  # subscribers.tariff references tariffs
        cur_price = price_row[0]

        await cursor.execute(
            "UPDATE subscribers SET tariff = %s WHERE sub = %s",
            (new_tariff, sub),
        )
        await cursor.execute(
            "INSERT INTO tariff_change_log(sub, before, after, idempotency_key)"
            " VALUES (%s, %s, %s, %s)",
            (sub, current, new_tariff, idempotency_key),
        )
        view = {
            "before": current,
            "after": new_tariff,
            "price_before": cur_price,
            "price_after": target[0],
        }
        await cursor.execute(
            "INSERT INTO idempotency(key, sub, action, result) VALUES (%s, %s, %s, %s)",
            (
                idempotency_key,
                sub,
                "tariff_change",
                json.dumps(view, ensure_ascii=False),
            ),
        )
        return {"outcome": "executed", **view}


async def set_daily_quota(sub: str, remaining: int) -> dict:
    """Set the plan changes the subscriber has left today: a stand command."""
    used = max(0, DAILY_TARIFF_CHANGE_LIMIT - remaining)
    async with db.transaction() as cursor:
        await cursor.execute(
            "DELETE FROM tariff_change_log"
            " WHERE sub = %s AND created_at::date = current_date",
            (sub,),
        )
        for _ in range(used):
            await cursor.execute(
                "INSERT INTO tariff_change_log(sub, before, after) VALUES (%s, '—', '—')",
                (sub,),
            )
    return {"sub": sub, "changes_today": await tariff_changes_today(sub)}


# ── Tickets ──────────────────────────────────────────────────────────────


async def create_ticket(sub: str, subject: str, note: str) -> dict:
    """Open a ticket for the subscriber; return its id."""
    row = await db.fetchone(
        "insert into tickets(id, sub, subject, note)"
        " values ('t_' || lpad((floor(random() * 1679616))::text, 4, '0'), %s, %s, %s)"
        " returning id",
        (sub, subject, note),
    )
    assert row is not None  # INSERT ... RETURNING always returns a row
    return {"ticket_id": row["id"], "status": "open"}


async def tickets(sub: str | None = None) -> list[dict]:
    """Return the tickets, of one subscriber if given, newest first."""
    if sub:
        rows = await db.fetchall(
            "SELECT id, sub, subject, note, status,"
            " to_char(created_at, 'YYYY-MM-DD HH24:MI') AS created_at"
            " FROM tickets WHERE sub = %s ORDER BY created_at DESC",
            (sub,),
        )
    else:
        rows = await db.fetchall(
            "SELECT id, sub, subject, note, status,"
            " to_char(created_at, 'YYYY-MM-DD HH24:MI') AS created_at"
            " FROM tickets ORDER BY created_at DESC"
        )
    return rows


async def counts() -> dict:
    """Return the row count of each mock table."""
    out = {}
    for table in (
        "subscribers",
        "tariffs",
        "billing_events",
        "kb_chunks",
        "tickets",
        "audit_log",
    ):
        row = await db.fetchone(f"SELECT count(*) AS n FROM {table}")
        assert row is not None  # count(*) always returns a row
        out[table] = int(row["n"])
    return out
