"""Policy-сервис (PDP): решения о правах выдаёт Dogwood-политика.

    uvicorn --factory pdp.service:build_app --host 127.0.0.1 --port 9100

Архитектура PEP/PDP: оркестратор — точка принуждения (enforcement
point): перед каждым шагом write-пути спрашивает сервис; сам решений
не принимает. Сервис — точка решения (decision point): держит
per-session authorizer dogwood-py и отвечает по политикам из
policies/tariff.dw.

Путь «да — что да?» в политиках:
  Prepare     → разрешён клиенту с tariffs:write (идентичность — не
                аргумент); Allow фиксируется в журнале карточек
  ConfirmCard → разрешён, только если та же карточка (pending_id)
                недавно готовилась — formerly Prepare; событие «да»
                пишется в историю политики и открывает путь к Execute
  Execute     → разрешён, только если было подтверждение той же
                карточки — formerly ConfirmCard; forbid-лимит: не более
                двух исполнений тарифа за сессию

Субъектные факты (sub/role/scopes) сервису передаёт PEP — они взяты из
JWT, который backend уже получил у издателя (доверенный клиент).

Честные оговорки:
  - dogwood-py — неофициальный экспериментальный PyO3-порт reference
    интерпретатора; прод-аналог паттерна — AgentCore Policy;
  - live events carry no timestamps (all ts=0), so the formerly windows
    never close live; the card's lifetime is checked by the policy instead:
    the service stamps its clock into every request (input.now) and a
    Prepare's deadline (input.expires_at);
  - вердикт биндинга — строка Allow/Deny без причины: reason у Deny
    синтезирует сервис из собственного журнала сессии.

Журнал решений — таблица policy_events в Postgres.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from dogwood import native
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core import config, db
from core.logging import get_logger

logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent
POLICY_FILE = ROOT / "policies" / "tariff.dw"
SCHEMA_FILE = ROOT / "policies" / "schema.cedarschema"

SESSION_IDLE_SEC = int(1e9)  # сессия PDP живёт вместе с сессией чата
CARD_TTL_SEC = config.CARD_TTL_SEC
TARIFF_CHANGE_LIMIT = 2  # для синтеза reason; само число считает политика
IDENTITY_KEYS = ("user_id", "account", "subscriber", "msisdn")


async def _audit(
    session_id: str,
    sub: str,
    action: str,
    decision: str,
    reason: str,
    trace_id: str | None,
) -> None:
    """Log a policy decision and add it to policy_events; never raise."""
    logger.info(
        "policy_decision",
        session_id=session_id,
        action=action,
        decision=decision,
        reason=reason,
    )
    try:
        await db.execute(
            "insert into policy_events("
            "session_id, sub, action, decision, reason, trace_id)"
            " values (%s, %s, %s, %s, %s, %s)",
            (session_id, sub, action, decision, reason, trace_id),
        )
    except Exception:  # A failed decision log must not bring the service down.
        logger.exception(
            "policy_event_write_failed", action=action, decision=decision
        )


# POST-QA: rename to PdpSession: api.sessions.Session is the chat's session,
# this is the PDP's state for it.
@dataclass
class Session:
    session_id: str
    subject: dict
    authorizer: native.NativeAuthorizer
    cards: dict[str, dict] = field(
        default_factory=dict
    )  # pending_id → {action, expires_at}
    # The cards the policy allowed a "yes" to, for the reason of an Execute
    # refusal.
    confirmed_pending_ids: set[str] = field(default_factory=set)
    execute_requests: int = 0
    last_seen: float = field(default_factory=time.monotonic)


def stamp_clock(payload: dict) -> dict:
    """Return the payload with the PDP's clock, in seconds, as `now`."""
    # The PDP's clock, not the caller's: a PEP can't move a card's deadline.
    return {**payload, "now": int(time.time())}


class SubjectMismatchError(Exception):
    """An open session was asked to change its subject."""


class PolicyService:
    """Per-session authorizer'ы + сервисные проверки, которых нет в политике."""

    def __init__(self) -> None:
        self._policy = POLICY_FILE.read_text(encoding="utf-8")
        self._schema = SCHEMA_FILE.read_text(encoding="utf-8")
        report = native.validate_policy(self._policy, self._schema)
        if not report.get("passed"):
            raise SystemExit(
                f"the policies failed validation: {report['errors']}"
            )
        self._sessions: dict[str, Session] = {}

    def open_session(self, session_id: str, subject: dict) -> Session:
        """Return the session, opening it if it isn't open yet.

        Opening it again with the same subject keeps its cards and policy
        history. Raises SubjectMismatchError for another subject: a session
        id is never rebound to someone else.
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
        self._sessions[session_id] = session
        return session

    def _session(self, session_id: str) -> Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"no session {session_id}: the PEP never opened it")
        session.last_seen = time.monotonic()
        return session

    async def _authorize(
        self,
        session: Session,
        action: str,
        payload: dict,
        trace_id: str | None,
    ) -> dict:
        """Return the policy's decision with its reason, journaled."""
        verdict = session.authorizer.authorize_request(
            f"Tel::Action::{action}",
            self._principal(session),
            self._resource(),
            payload,
        )
        decision = "Allow" if verdict == "Allow" else "Deny"
        reason = (
            ""
            if decision == "Allow"
            else self._explain(session, action, payload)
        )
        await _audit(
            session.session_id,
            session.subject["sub"],
            action,
            decision,
            reason,
            trace_id,
        )
        return {"decision": decision, "reason": reason}

    async def prepare(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Decide a Prepare; an Allow records the card in the session."""
        session = self._session(session_id)
        policy_input = stamp_clock(payload)
        # The card's deadline: rules 2 and 3 compare it with a later `now`.
        policy_input["expires_at"] = policy_input["now"] + CARD_TTL_SEC
        result = await self._authorize(
            session, "Prepare", policy_input, trace_id
        )
        if result["decision"] == "Allow":
            session.cards[payload["pending_id"]] = {
                "action": payload.get("action"),
                "expires_at": policy_input["expires_at"],
            }
        return result

    async def confirm(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Decide a "yes" to a card: the policy, if the card was prepared.

        The policy's history keeps a request even when it is denied, so a
        "yes" to a card this session never prepared doesn't reach the policy:
        it would leave a phantom confirmation in the history.
        """
        session = self._session(session_id)
        pending_id = payload.get("pending_id") or ""
        if pending_id in session.cards:
            # _authorize logs the policy's decision itself: one row per request.
            result = await self._authorize(
                session, "ConfirmCard", stamp_clock(payload), trace_id
            )
            if result["decision"] == "Allow":
                session.confirmed_pending_ids.add(pending_id)
            return result
        result = {"decision": "Deny", "reason": "card_not_prepared"}
        # The service's own refusal never reaches the policy: logged here.
        await _audit(
            session.session_id,
            session.subject["sub"],
            "ConfirmCard",
            result["decision"],
            result["reason"],
            trace_id,
        )
        return result

    async def execute(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Decide an Execute: the policy checks the confirmation and the limit."""
        session = self._session(session_id)
        session.execute_requests += 1
        return await self._authorize(
            session, "Execute", stamp_clock(payload), trace_id
        )

    def _explain(self, session: Session, action: str, payload: dict) -> str:
        """Reason у Deny: биндинг отдаёт только строку, причину называет сервис."""
        if any(key in payload for key in IDENTITY_KEYS):
            return "identity_in_args"
        if not payload.get("guard_ok", False):
            return "guard_not_ok"
        if session.subject["role"] != "client":
            return "role_has_no_write"
        if "tariffs:write" not in session.subject["scopes"]:
            return "no_write_scope"
        card = session.cards.get(payload.get("pending_id") or "")
        # Rules 2 and 3 refuse a card past the deadline its Prepare recorded.
        is_past_deadline = (
            card is not None and card["expires_at"] < payload["now"]
        )
        if action != "Prepare" and is_past_deadline:
            return "confirmation_expired"
        if action == "ConfirmCard":
            if card is None:
                return "card_not_prepared"
            return "confirmation_mismatch"
        if action == "Execute":
            if session.execute_requests > TARIFF_CHANGE_LIMIT:
                return "session_limit"
            if payload.get("pending_id") not in session.confirmed_pending_ids:
                return "confirmation_missing"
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
        SERVICE.open_session(session_id, subject)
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
            Route("/authorize", authorize, methods=["POST"]),
            Route("/confirm", confirm, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


if __name__ == "__main__":
    # один воркер: authorizer однопоточный (unsendable), журнал сессии живёт в процессе
    uvicorn.run(
        build_app(), host="127.0.0.1", port=config.PDP_PORT, log_level="warning"
    )
