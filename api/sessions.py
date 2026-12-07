"""Сессии чата: identity, соединения с MCP, история планировщика.

Одна сессия = один пользователь чата. При открытии сессии backend —
доверенный клиент — выпускает у издателя токены для всех MCP-серверов
(по одному на resource, RFC 8707) и держит открытые соединения.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field

from agents import Agent, TResponseInputItem

from api.adapters.mcp_client import McpPool
from api.adapters.pep import Pep
from api.adapters.tokens import Tokens
from api.turn import permissions
from core import config, db
from core.logging import get_logger

logger = get_logger(__name__)

# An even number: every turn adds a message and a reply, so the trimmed history
# still starts with the subscriber.
PLANNER_HISTORY_LIMIT = 20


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

    def list_visible_tools(self) -> list[str]:
        """Return the tools of the session's servers its models may see."""
        return permissions.visible_tools(self.allowlist, self.mcp.tool_names())

    def remember_turn(self, message: str, reply: str) -> None:
        self.planner_messages.extend(
            [
                {"role": "user", "content": message},
                {"role": "assistant", "content": reply},
            ]
        )
        del self.planner_messages[:-PLANNER_HISTORY_LIMIT]


# Open sessions by id, the least recently used first: get() moves a session
# it finds to the end.
SESSIONS: dict[str, Session] = {}


def pop_least_recent[T](items: dict[str, T], *, max_remaining: int) -> list[T]:
    """Remove the oldest items until at most max_remaining are left; return them."""
    removed_items = []
    while len(items) > max_remaining:
        # A dict keeps insertion order, so its first key is the oldest.
        removed_items.append(items.pop(next(iter(items))))
    return removed_items


async def open_session(login: str) -> Session:
    user = config.USERS.get(login)
    if user is None:
        raise KeyError(f"unknown user: {login}")

    # A session keeps its MCP connections open, about four sockets, and no
    # client closes it. After about 60 sessions the backend ran out of the 256
    # open files macOS allows a process and failed every new one. A demo
    # limit is enough here; a real service would close a session when its
    # client leaves or after it has been idle.
    # Minus one: a place for the session being opened.
    for closed_session in pop_least_recent(
        SESSIONS, max_remaining=config.MAX_SESSIONS - 1
    ):
        await closed_session.mcp.close()
        logger.info(
            "session_closed",
            session_id=closed_session.session_id,
            reason="max_sessions",
        )

    tokens = Tokens(login)
    pool = McpPool(tokens, resource_keys=("crm", "billing", "kb", "actions"))
    await pool.connect()
    # The pool holds a token for each server by now, and every token carries
    # the same role and scope, so the default one will do.
    claims = await tokens.claims()
    allowlist = permissions.allowlist_from_claims(claims)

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
    db.execute(
        "insert into sessions(session_id, login, sub) values (%s, %s, %s)",
        (session.session_id, login, user.sub),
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
    """Return the open session; a found one becomes the most recently used."""
    session = SESSIONS.pop(session_id, None)
    if session is not None:
        SESSIONS[session_id] = session
    return session
