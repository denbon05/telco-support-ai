"""Postgres: the process's connection pool, queries and migrations.

    python -m core.db migrate     # apply db/*.sql in order

Each process opens one pool for its lifetime: a service in its app's
lifespan, a command line entry point around its work (open_pool).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import LiteralString

import psycopg
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from core.config import PG_DSN, ROOT

DB_DIR = ROOT / "db"

# A demo serves a few chats at a time.
POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 4
# How long a query waits for a connection: with the database down, a query
# fails in seconds instead of the pool's default 30.
POOL_TIMEOUT_SEC = 5.0


type Pool = AsyncConnectionPool[psycopg.AsyncConnection[TupleRow]]

# The process's pool, set while open_pool's block runs.
POOL: Pool | None = None


@asynccontextmanager
async def open_pool() -> AsyncIterator[None]:
    """Open the process's pool for the block and close it after."""
    global POOL
    opened_pool: Pool = AsyncConnectionPool(
        PG_DSN,
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        timeout=POOL_TIMEOUT_SEC,
        # Opened below, in the running event loop: its workers are tasks.
        open=False,
    )
    # Without waiting for connections: a service starts while the database is
    # still down, and its queries fail until it is up.
    await opened_pool.open()
    POOL = opened_pool
    try:
        yield
    finally:
        POOL = None
        await opened_pool.close()


def read_pool() -> Pool:
    """Return the open pool; raise RuntimeError outside open_pool."""
    if POOL is None:
        raise RuntimeError("the database pool is closed: use db.open_pool()")
    return POOL


@asynccontextmanager
async def transaction() -> AsyncIterator[psycopg.AsyncCursor[TupleRow]]:
    """Yield a cursor whose statements commit together when the block ends.

    An exception in the block rolls them back.
    """
    async with (
        read_pool().connection() as connection,
        connection.cursor() as cursor,
    ):
        yield cursor


async def migrate() -> list[str]:
    """Apply db/*.sql in order; idempotent (create if not exists)."""
    applied = []
    async with transaction() as cursor:
        for sql_file in sorted(DB_DIR.glob("*.sql")):
            # Migration files are trusted SQL from this repository, not user input.
            await cursor.execute(sql_file.read_text(encoding="utf-8"))  # pyright: ignore[reportCallIssue, reportArgumentType]
            applied.append(sql_file.name)
    return applied


def _plain(row: tuple) -> tuple:
    """Return the row with numerics as floats: rows go into JSON answers."""
    return tuple(
        float(value) if isinstance(value, Decimal) else value for value in row
    )


async def fetchall(sql: LiteralString, params: tuple = ()) -> list[dict]:
    """Return the query's rows as dicts by column name."""
    async with transaction() as cursor:
        await cursor.execute(sql, params)
        cols = [column.name for column in cursor.description or []]
        return [dict(zip(cols, _plain(row))) for row in await cursor.fetchall()]


async def fetchone(sql: LiteralString, params: tuple = ()) -> dict | None:
    """Return the query's first row as a dict, or None without rows."""
    rows = await fetchall(sql, params)
    return rows[0] if rows else None


async def execute(sql: LiteralString, params: tuple = ()) -> None:
    """Run one statement and commit it."""
    async with transaction() as cursor:
        await cursor.execute(sql, params)


async def migrate_with_pool() -> list[str]:
    """Apply the migrations in a pool of their own."""
    async with open_pool():
        return await migrate()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "migrate":
        for name in asyncio.run(migrate_with_pool()):
            print(f"ok: {name}")
    else:
        print("usage: python -m core.db migrate")
