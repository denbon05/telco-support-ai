"""Chat sessions: the user's identity, MCP connections, the planner's history.

A session belongs to one chat user. When it opens, the backend, a trusted
client, gets tokens from the issuer for every MCP server and keeps the
connections open. A token per server: RFC 8707 (resource indicators) makes
a token name the one server it is for.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field

from agents import Agent, TResponseInputItem

from api.adapters.mcp_client import McpPool
from api.adapters.pep import Pep
from api.adapters.tokens import Tokens
from api.turn import permissions
from core import config
from core.logging import get_logger

logger = get_logger(__name__)

# An even number: every turn adds a message and a reply, so the trimmed history
# still starts with the subscriber.
PLANNER_HISTORY_LIMIT = 20
# How often the api looks for idle sessions to close.
IDLE_CHECK_INTERVAL_SEC = 60


def new_session_id() -> str:
    """Return a new session id, such as sess_1a2b3c4d."""
    return f"sess_{uuid.uuid4().hex[:8]}"


# What a turn changes lives on its Turn (api/turn/state.py), so it can't leak
# into the next turn. Only the history grows, through remember_turn; the
# planner is set once.
@dataclass
class Session:
    login: str
    user: config.User
    tokens: Tokens
    mcp: McpPool
    # The operations the token's claims allow, fixed for the session's life.
    allowlist: permissions.Allowlist
    # Asks the policy service before each stage of a card.
    pep: Pep
    # The dialogue as the subscriber saw it, for resolving follow-up questions.
    planner_messages: list[TResponseInputItem] = field(default_factory=list)
    # Built on the first turn, not when the session opens: this module would
    # have to import the planner, whose worker agents import it back through
    # the Turn.
    planner: Agent | None = None
    # One turn or card decision at a time: two "yes" at once must not both
    # pass the idempotency check before either records its key.
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    session_id: str = field(default_factory=new_session_id)
    # When a turn or a card press last started, by time.monotonic(): the
    # idle sweep closes a session that has had none for a while.
    last_active_at: float = field(default_factory=time.monotonic)

    def mark_active(self) -> None:
        """Record that a turn or a card press starts now."""
        self.last_active_at = time.monotonic()

    def list_visible_tools(self) -> list[str]:
        """Return the tools of the session's servers its models may see."""
        return permissions.filter_visible_tools(
            self.allowlist, self.mcp.list_tool_names()
        )

    def remember_turn(self, message: str, reply: str) -> None:
        self.planner_messages.extend(
            [
                {"role": "user", "content": message},
                {"role": "assistant", "content": reply},
            ]
        )
        del self.planner_messages[:-PLANNER_HISTORY_LIMIT]


# Open sessions by id. Each holds its MCP connections, about four sockets:
# with no session ever closed, the backend ran out of the 256 open files macOS
# allows a process after about 60 sessions.
SESSIONS: dict[str, Session] = {}


async def open_session(login: str) -> Session:
    user = config.USERS.get(login)
    if user is None:
        raise KeyError(f"unknown user: {login}")

    tokens = Tokens(login)
    pool = McpPool(tokens, resource_keys=("crm", "billing", "kb", "actions"))
    await pool.connect()
    # The pool holds a token for each server by now, and every token carries
    # the same role and scope, so the default one will do.
    claims = await tokens.claims()
    allowlist = permissions.build_allowlist(claims)

    session_id = new_session_id()
    session = Session(
        login=login,
        user=user,
        tokens=tokens,
        mcp=pool,
        allowlist=allowlist,
        # Its constructor sends nothing: the PDP session opens on the first
        # request.
        pep=Pep(session_id, tokens),
        session_id=session_id,
    )
    SESSIONS[session.session_id] = session
    # The rights this session got: what its models will be able to see.
    logger.info(
        "session_opened",
        session_id=session.session_id,
        role=claims.get("role", ""),
        visible_tools=session.list_visible_tools(),
    )
    return session


def get(session_id: str) -> Session | None:
    """Return the open session."""
    return SESSIONS.get(session_id)


async def close(session: Session, *, reason: str) -> None:
    """Close the session's MCP connections and drop it from the PDP's memory."""
    # A running turn finishes first: cut between the billing call and the
    # audit record, an action would be done and unrecorded.
    async with session.turn_lock:
        await session.mcp.close()
    await session.pep.close_pdp_session()
    logger.info("session_closed", session_id=session.session_id, reason=reason)


async def close_session(session_id: str) -> bool:
    """Close the session and forget it; return whether it was open."""
    # Forgotten before the wait for its turn, so no new message reaches it.
    session = SESSIONS.pop(session_id, None)
    if session is None:
        return False
    await close(session, reason="client")
    return True


async def close_idle_sessions(*, idle_sec: float) -> None:
    """Close the sessions with no activity for idle_sec; skip a running turn."""
    now = time.monotonic()
    # Forgotten all at once, with no await in between, so no message reaches
    # a session after it was found idle.
    idle_sessions = [
        SESSIONS.pop(session_id)
        for session_id, session in list(SESSIONS.items())
        if now - session.last_active_at >= idle_sec
        and not session.turn_lock.locked()
    ]
    for session in idle_sessions:
        await close(session, reason="idle")


async def sweep_idle_sessions() -> None:
    """Close idle sessions every IDLE_CHECK_INTERVAL_SEC, until cancelled."""
    while True:
        await asyncio.sleep(IDLE_CHECK_INTERVAL_SEC)
        try:
            await close_idle_sessions(idle_sec=config.SESSION_IDLE_SEC)
        except Exception as error:  # noqa: BLE001 -- one failed sweep must not stop the next ones
            logger.error("idle_sweep_failed", error_type=type(error).__name__)
