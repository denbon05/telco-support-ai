"""The database pool for a coroutine a test runs in its own event loop."""

from collections.abc import Awaitable

from core import db


async def await_with_pool[T](awaitable: Awaitable[T]) -> T:
    """Await it with core.db's pool open, as a service's lifespan keeps it.

    A pool belongs to the event loop that opened it, and each asyncio.run
    starts a new loop, so every run opens a pool of its own.
    """
    async with db.open_pool():
        return await awaitable
