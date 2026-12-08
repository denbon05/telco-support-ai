"""How chat sessions close: on request and when idle. No services are needed."""

import asyncio
import time

import pytest

from api import sessions
from api.sessions import Session
from api.turn import permissions
from core import config

IDLE_SEC = 5


class StubMcpPool:
    """Remembers whether the session closed its connections."""

    def __init__(self) -> None:
        self.is_closed = False

    async def close(self) -> None:
        self.is_closed = True


class StubPep:
    """Remembers whether the session asked the PDP to drop it."""

    def __init__(self) -> None:
        self.is_pdp_session_closed = False

    async def close_pdp_session(self) -> None:
        self.is_pdp_session_closed = True


def make_session(mcp_pool: StubMcpPool, pep: StubPep) -> Session:
    """Return anna's open session with stub connections and a stub PEP."""
    return Session(
        login="anna-client",
        user=config.USERS["anna-client"],
        # No tokens: closing needs none.
        tokens=None,  # pyright: ignore[reportArgumentType]
        mcp=mcp_pool,  # pyright: ignore[reportArgumentType]
        allowlist=permissions.build_allowlist({"role": "client"}),
        pep=pep,  # pyright: ignore[reportArgumentType]
    )


def test_close_waits_for_the_running_turn(monkeypatch):
    """The id is unknown at once; the connections close after the turn."""
    mcp_pool, pep = StubMcpPool(), StubPep()
    session = make_session(mcp_pool, pep)
    monkeypatch.setattr(sessions, "SESSIONS", {session.session_id: session})

    async def close_during_a_turn() -> tuple[bool, bool, bool]:
        async with session.turn_lock:
            closing = asyncio.create_task(
                sessions.close_session(session.session_id)
            )
            # Lets the close start and reach the lock the turn holds.
            await asyncio.sleep(0)
            is_found_during_turn = sessions.get(session.session_id) is not None
            is_closed_during_turn = mcp_pool.is_closed
        return is_found_during_turn, is_closed_during_turn, await closing

    assert asyncio.run(close_during_a_turn()) == (False, False, True)
    assert mcp_pool.is_closed
    assert pep.is_pdp_session_closed
    # A second close finds no session: the endpoint answers 404.
    assert asyncio.run(sessions.close_session(session.session_id)) is False


@pytest.mark.parametrize(
    ("idle_for_sec", "is_turn_running", "is_closed"),
    [
        (IDLE_SEC, False, True),
        (IDLE_SEC - 1, False, False),
        # A turn that runs longer than the timeout is not cut.
        (IDLE_SEC, True, False),
    ],
)
def test_idle_sweep_closes_sessions_without_activity(
    monkeypatch, idle_for_sec, is_turn_running, is_closed
):
    """A session idle for the timeout is closed and forgotten."""
    mcp_pool = StubMcpPool()
    session = make_session(mcp_pool, StubPep())
    session.last_active_at = time.monotonic() - idle_for_sec
    monkeypatch.setattr(sessions, "SESSIONS", {session.session_id: session})

    async def sweep() -> None:
        if is_turn_running:
            await session.turn_lock.acquire()
        await sessions.close_idle_sessions(idle_sec=IDLE_SEC)

    asyncio.run(sweep())

    assert mcp_pool.is_closed is is_closed
    assert (session.session_id in sessions.SESSIONS) is not is_closed
