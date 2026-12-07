"""Сид демо-данных в Postgres: пользователи, тарифы, абоненты, услуги,
списания, база знаний (статьи + векторы из снапшота).

    python -m stand.seed

Пересоздаёт доменные таблицы целиком (идемпотентно): удобно и для
первого запуска, и для `make seed` в любой момент.
"""

from __future__ import annotations

import asyncio
import json

import yaml

from core import db
from core.config import ROOT

DEMO_FILE = ROOT / "data" / "demo.yaml"
SNAPSHOT_FILE = ROOT / "data" / "kb" / "vectors.json"


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{component:.6f}" for component in vector) + "]"


async def seed() -> dict:
    """Replace the demo data and the knowledge base; return their sizes."""
    demo = yaml.safe_load(DEMO_FILE.read_text(encoding="utf-8"))

    async with db.transaction() as cursor:
        # The operator's domain is loaded anew; the cards and idempotency keys
        # are emptied too, so a reset brings back the initial demo.
        for table in (
            "billing_events",
            "tariff_change_log",
            "subscriber_services",
            "subscribers",
            "tariffs",
            "tickets",
            "kb_chunks",
            "idempotency",
            "pending_cards",
            "users",
        ):
            await cursor.execute(f"delete from {table}")

        for tariff in demo["tariffs"]:
            await cursor.execute(
                "insert into tariffs(name, price, data_gb, description, available)"
                " values (%s, %s, %s, %s, %s)",
                (
                    tariff["name"],
                    tariff["price"],
                    tariff["data_gb"],
                    tariff["description"],
                    tariff["available"],
                ),
            )

        login_by_sub: dict[str, str] = {}
        # все пользователи контура (включая оператора без абонентской записи)
        for user in _users():
            await cursor.execute(
                "insert into users(login, sub, name, role, scopes)"
                " values (%s, %s, %s, %s, %s)"
                " on conflict (login) do update set sub = excluded.sub,"
                " role = excluded.role, scopes = excluded.scopes",
                (
                    user["login"],
                    user["sub"],
                    user["name"],
                    user["role"],
                    user["scopes"],
                ),
            )
        for subscriber in demo["subscribers"]:
            await cursor.execute(
                "insert into subscribers(sub, login, name, phone, email, tariff, balance)"
                " values (%s, %s, %s, %s, %s, %s, %s)",
                (
                    subscriber["sub"],
                    subscriber["login"],
                    subscriber["name"],
                    subscriber["phone"],
                    subscriber.get("email"),
                    subscriber["tariff"],
                    subscriber["balance"],
                ),
            )
            login_by_sub[subscriber["sub"]] = subscriber["login"]
            for svc in subscriber.get("services", []):
                price = next(
                    (
                        catalog_item["price"]
                        for catalog_item in demo["service_catalog"]
                        if catalog_item["name"] == svc["name"]
                    ),
                    0,
                )
                await cursor.execute(
                    "insert into subscriber_services(sub, service, enabled, price)"
                    " values (%s, %s, %s, %s)",
                    (subscriber["sub"], svc["name"], svc["enabled"], price),
                )

        for charge in demo["charges"]:
            await cursor.execute(
                "insert into billing_events(sub, month, label, amount)"
                " values (%s, %s, %s, %s)",
                (
                    charge["sub"],
                    charge["month"],
                    charge["label"],
                    charge["amount"],
                ),
            )

        # база знаний: статьи + векторы из снапшота
        articles = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
        for article in articles:
            await cursor.execute(
                "insert into kb_chunks(source, title, body, embedding)"
                " values (%s, %s, %s, %s::vector)",
                (
                    article["source"],
                    article["title"],
                    article["body"],
                    _vector_literal(article["vector"]),
                ),
            )

    return {
        "users": len(demo["subscribers"]),
        "tariffs": len(demo["tariffs"]),
        "kb_chunks": len(articles),
    }


def _users() -> list[dict]:
    from core.config import USERS

    return [
        {
            "login": user.login,
            "sub": user.sub,
            "name": user.name,
            "role": user.role,
            "scopes": user.scopes,
        }
        for user in USERS.values()
    ]


async def seed_with_pool() -> dict:
    """Seed, as seed does, in a pool of its own."""
    async with db.open_pool():
        return await seed()


if __name__ == "__main__":
    print("seed:", asyncio.run(seed_with_pool()))
