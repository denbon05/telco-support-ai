"""The policy decision point (PDP): a Dogwood policy decides what is allowed.

    uvicorn --factory pdp.service:build_app --host 127.0.0.1 --port 9100

PEP/PDP: the backend's policy enforcement point (api/adapters/pep.py) asks
this service before every stage of a card and makes no decision itself. This
service is the decision point: it keeps a dogwood-py authorizer per session in
memory and answers by the policies in policies/cards.dw.

How the policies answer "a yes to what?":
  Prepare     → allowed to a client with plans:write (the identity is never
                an argument); the Allow is kept in the session's card journal
  ConfirmCard → allowed only if the same card (pending_id) was prepared
                recently (formerly Prepare); the "yes" goes into the
                policy's history and opens the way to Execute
  Execute     → allowed only if the same card was confirmed (formerly
                ConfirmCard); a forbid rule allows at most two plan changes
                per session

The service keeps two requests away from the policy, whose history keeps
denied requests too: a "yes" to a card the session never prepared, and an
Execute of a card the policy never allowed a "yes" to.

The PEP passes the subject's facts (sub, role, scopes) to this service; they
come from the JWT the backend, a trusted client, got from the issuer.

Caveats:
  - dogwood-py is an unofficial, experimental PyO3 port of the reference
    interpreter; AgentCore Policy is a production counterpart of the pattern;
  - live events carry no timestamps (all ts=0), so the formerly windows
    never close live; the card's lifetime is checked by the policy instead:
    the service stamps its clock into every request (input.now) and a
    Prepare's deadline (input.expires_at);
  - the binding's verdict is a bare Allow or Deny: the service names a
    Deny's reason from its own journal of the session.

Every decision goes to the policy_events table in Postgres, with the exact
input the policy read, the clock stamp included. A restart empties the memory,
and so does closing a session when the chat closes it: reopening a session
replays its journaled inputs into a new authorizer, so its history, cards and
limits come back. A decision that can't be journaled is a
Deny, since an Allow missing from the journal would be lost on a restart.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from dogwood import native
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from core import config, db
from core.logging import get_logger

logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent
POLICY_FILE = ROOT / "policies" / "cards.dw"
SCHEMA_FILE = ROOT / "policies" / "schema.cedarschema"

CARD_TTL_SEC = config.CARD_TTL_SEC
# For a Deny's reason only: the policy does its own counting.
PLAN_CHANGE_LIMIT = 2
IDENTITY_KEYS = ("user_id", "account", "subscriber", "msisdn")
JOURNAL_UNAVAILABLE = "journal_unavailable"


async def _audit(
    *,
    session_id: str,
    sub: str,
    action: str,
    decision: str,
    reason: str,
    trace_id: str | None,
    policy_input: dict | None,
) -> None:
    """Log a policy decision and add it to policy_events.

    policy_input is what the policy read; None for a refusal of the service's
    own, which never reached the policy.
    """
    logger.info(
        "policy_decision",
        session_id=session_id,
        action=action,
        decision=decision,
        reason=reason,
    )
    await db.execute(
        "insert into policy_events("
        "session_id, sub, action, decision, reason, trace_id, input)"
        " values (%s, %s, %s, %s, %s, %s, %s)",
        (
            session_id,
            sub,
            action,
            decision,
            reason,
            trace_id,
            None if policy_input is None else json.dumps(policy_input),
        ),
    )


async def _read_journal(session_id: str) -> list[dict]:
    """Return the session's rows of policy_events, oldest first."""
    return await db.fetchall(
        """
        select sub, action, decision, input
        from policy_events
        where session_id = %s
        order by id
        """,
        (session_id,),
    )


@dataclass
class Session:
    """The PDP's state for one chat session."""

    session_id: str
    subject: dict
    authorizer: native.NativeAuthorizer
    cards: dict[str, dict] = field(
        default_factory=dict
    )  # pending_id → {action, expires_at}
    # The cards the policy allowed a "yes" to: only these reach an Execute.
    confirmed_pending_ids: set[str] = field(default_factory=set)
    # The plan change cards whose Execute reached the policy, for the reason
    # of an Execute refusal: rule 4 counts these distinct cards. A refused
    # Execute takes a slot too: the policy's history counts requests, not
    # verdicts.
    plan_change_ids_in_execute_history: set[str] = field(default_factory=set)
    # Held for a whole request: the decision, its journal row and the state
    # it changes go together, never interleaved with another request.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def stamp_clock(payload: dict) -> dict:
    """Return the payload with the PDP's clock, in seconds, as `now`."""
    # The PDP's clock, not the caller's: a PEP can't move a card's deadline.
    return {**payload, "now": int(time.time())}


class SubjectMismatchError(Exception):
    """An open session was asked to change its subject."""


class PolicyService:
    """Authorizers per session, and the checks the policy doesn't make."""

    def __init__(self) -> None:
        self._policy = POLICY_FILE.read_text(encoding="utf-8")
        self._schema = SCHEMA_FILE.read_text(encoding="utf-8")
        report = native.validate_policy(self._policy, self._schema)
        if not report.get("passed"):
            raise SystemExit(
                f"the policies failed validation: {report['errors']}"
            )
        self._sessions: dict[str, Session] = {}

    async def open_session(self, session_id: str, subject: dict) -> Session:
        """Return the session, opening it if this process doesn't hold it.

        Opening it again with the same subject keeps its cards and policy
        history. A session this process doesn't hold, after a restart for
        example, is restored from the decision journal. Raises
        SubjectMismatchError for another subject: a session id is never
        rebound to someone else.
        """
        session = self._sessions.get(session_id)
        if session is not None:
            if session.subject != subject:
                raise SubjectMismatchError(session_id)
            return session
        session = Session(
            session_id=session_id,
            subject=dict(subject),
            authorizer=native.NativeAuthorizer(self._policy, self._schema),
        )
        # Registered before the restore awaits the database, so a second open
        # finds this session and its requests wait for the lock.
        self._sessions[session_id] = session
        async with session.lock:
            try:
                await self._restore(session)
            except BaseException:
                # The requests waiting for the lock find the session gone.
                del self._sessions[session_id]
                raise
        return session

    async def close_session(self, session_id: str) -> bool:
        """Drop the session from memory; return whether this process held it.

        The journal stays, so a later request restores the session from it.
        """
        session = self._sessions.get(session_id)
        if session is None:
            return False
        # A request that holds the session finishes first. One waiting for
        # the lock finds the session gone and gets a 404, after which the PEP
        # opens it again.
        async with session.lock:
            if self._sessions.get(session_id) is session:
                del self._sessions[session_id]
        return True

    async def _restore(self, session: Session) -> None:
        """Replay the session's journal into its authorizer, rebuild its state."""
        journal_rows = await _read_journal(session.session_id)
        if any(row["sub"] != session.subject["sub"] for row in journal_rows):
            raise SubjectMismatchError(session.session_id)
        for row in journal_rows:
            policy_input = row["input"]
            # A refusal of the service's own never reached the policy.
            if policy_input is None:
                continue
            # The input carries the clock of its time, so the policy decides
            # as it did then.
            replayed = self._ask_policy(session, row["action"], policy_input)
            if replayed != row["decision"]:
                logger.warning(
                    "policy_replay_mismatch",
                    session_id=session.session_id,
                    action=row["action"],
                    pending_id=policy_input.get("pending_id"),
                    journaled=row["decision"],
                    replayed=replayed,
                )
            # The state follows what the PEP was told, the journaled decision.
            if row["decision"] == "Allow":
                self._remember_allowed(session, row["action"], policy_input)
        if journal_rows:
            logger.info(
                "policy_session_restored",
                session_id=session.session_id,
                decisions=len(journal_rows),
                cards=len(session.cards),
                confirmed=len(session.confirmed_pending_ids),
                plan_changes=len(session.plan_change_ids_in_execute_history),
            )

    @asynccontextmanager
    async def _hold_session(self, session_id: str) -> AsyncIterator[Session]:
        """Yield the open session while holding its lock.

        Raises KeyError for a session this process doesn't hold.
        """
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"no session {session_id}: the PEP never opened it")
        async with session.lock:
            # A restore that failed while this request waited dropped it.
            if self._sessions.get(session_id) is not session:
                raise KeyError(f"no session {session_id}: its restore failed")
            yield session

    def _ask_policy(
        self, session: Session, action: str, policy_input: dict
    ) -> str:
        """Return the policy's verdict, Allow or Deny.

        The authorizer keeps the request in its history either way, and so
        does the session's set of plan change cards in the Execute history.
        """
        verdict = session.authorizer.authorize_request(
            f"Tel::Action::{action}",
            self._principal(session),
            self._resource(),
            policy_input,
        )
        if action == "Execute" and policy_input.get("action") == "plan_change":
            session.plan_change_ids_in_execute_history.add(
                policy_input.get("pending_id") or ""
            )
        return "Allow" if verdict == "Allow" else "Deny"

    async def _authorize(
        self,
        session: Session,
        action: str,
        policy_input: dict,
        trace_id: str | None,
    ) -> dict:
        """Return the policy's decision with its reason, journaled.

        An Allow updates the session's state.
        """
        decision = self._ask_policy(session, action, policy_input)
        reason = (
            ""
            if decision == "Allow"
            else self._explain(session, action, policy_input)
        )
        result = await self._journal(
            session,
            action,
            {"decision": decision, "reason": reason},
            policy_input=policy_input,
            trace_id=trace_id,
        )
        if result["decision"] == "Allow":
            self._remember_allowed(session, action, policy_input)
        return result

    async def _refuse(
        self,
        session: Session,
        action: str,
        reason: str,
        trace_id: str | None,
    ) -> dict:
        """Return a refusal of the service's own, journaled without an input."""
        return await self._journal(
            session,
            action,
            {"decision": "Deny", "reason": reason},
            policy_input=None,
            trace_id=trace_id,
        )

    async def _journal(
        self,
        session: Session,
        action: str,
        result: dict,
        *,
        policy_input: dict | None,
        trace_id: str | None,
    ) -> dict:
        """Write the decision to the journal and return it.

        Returns a Deny instead if the write fails: fail closed, since an
        Allow missing from the journal would be lost on a restart.
        """
        try:
            await _audit(
                session_id=session.session_id,
                sub=session.subject["sub"],
                action=action,
                decision=result["decision"],
                reason=result["reason"],
                trace_id=trace_id,
                policy_input=policy_input,
            )
        except Exception:  # Any failed write: the service keeps answering.
            logger.exception(
                "policy_event_write_failed",
                action=action,
                decision=result["decision"],
            )
            return {"decision": "Deny", "reason": JOURNAL_UNAVAILABLE}
        return result

    @staticmethod
    def _remember_allowed(
        session: Session, action: str, policy_input: dict
    ) -> None:
        """Update the session's state with a request the policy allowed."""
        pending_id = policy_input.get("pending_id") or ""
        if action == "Prepare":
            session.cards[pending_id] = {
                "action": policy_input.get("action"),
                "expires_at": policy_input["expires_at"],
            }
        elif action == "ConfirmCard":
            session.confirmed_pending_ids.add(pending_id)

    async def prepare(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Decide a Prepare; an Allow records the card in the session."""
        async with self._hold_session(session_id) as session:
            policy_input = stamp_clock(payload)
            # The card's deadline: rules 2 and 3 compare it with a later `now`.
            policy_input["expires_at"] = policy_input["now"] + CARD_TTL_SEC
            return await self._authorize(
                session, "Prepare", policy_input, trace_id
            )

    async def confirm(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Decide a "yes" to a card: the policy, if the card was prepared.

        The policy's history keeps a request even when it is denied, so a
        "yes" to a card this session never prepared doesn't reach the policy:
        it would leave a phantom confirmation in the history.
        """
        async with self._hold_session(session_id) as session:
            if (payload.get("pending_id") or "") not in session.cards:
                return await self._refuse(
                    session, "ConfirmCard", "card_not_prepared", trace_id
                )
            return await self._authorize(
                session, "ConfirmCard", stamp_clock(payload), trace_id
            )

    async def execute(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Decide an Execute: the policy, if it allowed a "yes" to the card.

        A "yes" the policy denied, for a turn whose text check didn't answer
        for example, still sits in its history, and rule 3 would let a later
        Execute of the card through: such an Execute doesn't reach the
        policy. The policy checks the confirmation and the limit.
        """
        async with self._hold_session(session_id) as session:
            if (payload.get("pending_id") or "") not in (
                session.confirmed_pending_ids
            ):
                return await self._refuse(
                    session, "Execute", "confirmation_missing", trace_id
                )
            return await self._authorize(
                session, "Execute", stamp_clock(payload), trace_id
            )

    def _explain(self, session: Session, action: str, payload: dict) -> str:
        """Return why a request was denied: the binding gives only Allow or Deny."""
        if any(key in payload for key in IDENTITY_KEYS):
            return "identity_in_args"
        if not payload.get("guard_ok", False):
            return "guard_not_ok"
        if session.subject["role"] != "client":
            return "role_has_no_write"
        if "plans:write" not in session.subject["scopes"]:
            return "no_write_scope"
        card = session.cards.get(payload.get("pending_id") or "")
        # Rules 2 and 3 refuse a card past the deadline its Prepare recorded.
        is_past_deadline = (
            card is not None and card["expires_at"] < payload["now"]
        )
        if action != "Prepare" and is_past_deadline:
            return "confirmation_expired"
        # The pre-filters leave the policy only prepared cards to confirm and
        # confirmed cards to execute.
        if action == "ConfirmCard":
            return "confirmation_mismatch"
        if action == "Execute":
            # Rule 4 counts the distinct plan change cards in the Execute
            # history, this request's card included: the set holds it by now.
            if (
                payload.get("action") == "plan_change"
                and len(session.plan_change_ids_in_execute_history)
                > PLAN_CHANGE_LIMIT
            ):
                return "session_limit"
            return "confirmation_mismatch"
        return "deny_by_default"

    @staticmethod
    def _principal(session: Session) -> str:
        return f'Tel::OAuthUser::"{session.subject["sub"]}"'

    @staticmethod
    def _resource() -> str:
        return 'Tel::Gateway::"pdp"'


SERVICE = PolicyService()


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "sessions": len(SERVICE._sessions)})


async def open_session(request: Request) -> JSONResponse:
    body = await request.json()
    subject = body.get("subject", {})
    session_id = body.get("session_id", "")
    if not session_id or not subject.get("sub"):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    try:
        await SERVICE.open_session(session_id, subject)
    except SubjectMismatchError:
        return JSONResponse({"error": "subject_mismatch"}, status_code=409)
    return JSONResponse({"ok": True, "session_id": session_id})


async def authorize(request: Request) -> JSONResponse:
    body = await request.json()
    action = body.get("action", "")
    if action not in ("Prepare", "Execute"):
        return JSONResponse({"error": "unknown_action"}, status_code=400)
    # The turn that asked, for the decision journal; the policy never reads it.
    trace_id = body.get("trace_id")
    try:
        if action == "Prepare":
            result = await SERVICE.prepare(
                body["session_id"], body.get("input", {}), trace_id
            )
        else:
            result = await SERVICE.execute(
                body["session_id"], body.get("input", {}), trace_id
            )
    except KeyError as error:
        return JSONResponse({"error": str(error)}, status_code=404)
    return JSONResponse(result)


async def confirm(request: Request) -> JSONResponse:
    body = await request.json()
    try:
        result = await SERVICE.confirm(
            body["session_id"], body.get("input", {}), body.get("trace_id")
        )
    except KeyError as error:
        return JSONResponse({"error": str(error)}, status_code=404)
    return JSONResponse(result)


async def close_session(request: Request) -> Response:
    if not await SERVICE.close_session(request.path_params["session_id"]):
        return JSONResponse({"error": "unknown_session"}, status_code=404)
    return Response(status_code=204)


@asynccontextmanager
async def lifespan(_app: Starlette) -> AsyncIterator[None]:
    """Keep the database pool of the decision journal open while serving."""
    async with db.open_pool():
        yield


def build_app() -> Starlette:
    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/session", open_session, methods=["POST"]),
            Route("/session/{session_id}", close_session, methods=["DELETE"]),
            Route("/authorize", authorize, methods=["POST"]),
            Route("/confirm", confirm, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


if __name__ == "__main__":
    # One worker: an authorizer is single-threaded (unsendable), and the
    # sessions' journals live in this process.
    uvicorn.run(
        build_app(), host="127.0.0.1", port=config.PDP_PORT, log_level="warning"
    )
