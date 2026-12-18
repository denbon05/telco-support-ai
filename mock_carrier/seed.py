"""Seed the demo data into Postgres: users, plans, subscribers, add-ons,
charges and the knowledge base (articles with the snapshot's vectors).

    python -m mock_carrier.seed

Refills the domain tables whole, so it can run again at any time: on the
first start or as `make seed` later.
"""

from __future__ import annotations

import asyncio
import json

import yaml

from core import db
from core.config import ROOT, USERS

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
            "plan_change_log",
            "subscriber_addons",
            "subscribers",
            "plans",
            "tickets",
            "kb_chunks",
            "idempotency",
            "pending_cards",
            "users",
        ):
            await cursor.execute(f"delete from {table}")

        for plan in demo["plans"]:
            await cursor.execute(
                "insert into plans(name, price, data_gb, description, available)"
                " values (%s, %s, %s, %s, %s)",
                (
                    plan["name"],
                    plan["price"],
                    plan["data_gb"],
                    plan["description"],
                    plan["available"],
                ),
            )

        login_by_sub: dict[str, str] = {}
        # Every user, the operator without a subscriber record included.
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
                "insert into subscribers(sub, login, name, phone, email, plan, balance)"
                " values (%s, %s, %s, %s, %s, %s, %s)",
                (
                    subscriber["sub"],
                    subscriber["login"],
                    subscriber["name"],
                    subscriber["phone"],
                    subscriber.get("email"),
                    subscriber["plan"],
                    subscriber["balance"],
                ),
            )
            login_by_sub[subscriber["sub"]] = subscriber["login"]
            for addon in subscriber.get("addons", []):
                price = next(
                    (
                        catalog_item["price"]
                        for catalog_item in demo["addon_catalog"]
                        if catalog_item["name"] == addon["name"]
                    ),
                    0,
                )
                await cursor.execute(
                    "insert into subscriber_addons(sub, addon, enabled, price)"
                    " values (%s, %s, %s, %s)",
                    (subscriber["sub"], addon["name"], addon["enabled"], price),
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

        # The knowledge base: the articles with the snapshot's vectors.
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
        "plans": len(demo["plans"]),
        "kb_chunks": len(articles),
    }


def _users() -> list[dict]:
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
