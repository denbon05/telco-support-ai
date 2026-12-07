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
  - живые события не несут таймстемпов (все ts=0) — окна formerly в live
    не закрываются, поэтому TTL карточки (prepare → «да») дополнительно
    проверяет сервис по wall clock; семантика окон закрыта replay-тестами;
  - вердикт биндинга — строка Allow/Deny без причины: reason у Deny
    синтезирует сервис из собственного журнала сессии.

Журнал решений — таблица policy_events в Postgres.
"""

from __future__ import annotations

import time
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


def _audit(
    session_id: str,
    sub: str,
    action: str,
    decision: str,
    reason: str,
    trace_id: str | None,
) -> None:
    logger.info(
        "policy_decision",
        session_id=session_id,
        action=action,
        decision=decision,
        reason=reason,
    )
    try:
        db.execute(
            "insert into policy_events("
            "session_id, sub, action, decision, reason, trace_id)"
            " values (%s, %s, %s, %s, %s, %s)",
            (session_id, sub, action, decision, reason, trace_id),
        )
    except Exception:  # A failed decision log must not bring the service down.
        logger.exception(
            "policy_event_write_failed", action=action, decision=decision
        )


# POST-QA: rename to PdpSession: app.sessions.Session is the chat's session,
# this is the PDP's state for it.
@dataclass
class Session:
    session_id: str
    subject: dict
    authorizer: native.NativeAuthorizer
    cards: dict[str, dict] = field(
        default_factory=dict
    )  # pending_id → {action, ts}
    confirmations: dict[str, dict] = field(default_factory=dict)
    execute_requests: int = 0
    last_seen: float = field(default_factory=time.monotonic)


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

    def _authorize(
        self,
        session: Session,
        action: str,
        payload: dict,
        trace_id: str | None,
    ) -> dict:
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
        _audit(
            session.session_id,
            session.subject["sub"],
            action,
            decision,
            reason,
            trace_id,
        )
        return {"decision": decision, "reason": reason}

    def prepare(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Prepare: решение политики; Allow фиксирует карточку в журнале."""
        session = self._session(session_id)
        result = self._authorize(session, "Prepare", payload, trace_id)
        if result["decision"] == "Allow":
            session.cards[payload["pending_id"]] = {
                "action": payload.get("action"),
                "ts": time.monotonic(),
            }
        return result

    def confirm(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """«Да» по карточке: сервисные факты → политика → событие в историю.

        Событие запроса пишется в историю политики даже при Deny — поэтому
        PDP не предлагает политике «да» без живой карточки: подтверждение
        без подготовленной карточки — не факт, и фантома в истории быть
        не должно. Живые события не несут таймстемпов, окно formerly
        Prepare в live не закрывается — время жизни карточки проверяет
        сервис.
        """
        session = self._session(session_id)
        pending_id = payload.get("pending_id") or ""
        card = session.cards.get(pending_id)
        if card is None:
            result = {"decision": "Deny", "reason": "card_not_prepared"}
        # POST-QA: the policy checks the deadline instead (see the POST-QA
        # note at rule 2 in policies/tariff.dw), and this branch goes.
        elif time.monotonic() - card["ts"] > CARD_TTL_SEC:
            result = {"decision": "Deny", "reason": "confirmation_expired"}
        else:
            # _authorize logs the policy's decision itself: one row per request.
            result = self._authorize(session, "ConfirmCard", payload, trace_id)
            if result["decision"] == "Allow":
                session.confirmations[pending_id] = {
                    "action": payload.get("action"),
                    "ts": time.monotonic(),
                }
            return result
        # The service's own refusals never reach the policy: logged here.
        _audit(
            session.session_id,
            session.subject["sub"],
            "ConfirmCard",
            result["decision"],
            result["reason"],
            trace_id,
        )
        return result

    def execute(
        self, session_id: str, payload: dict, trace_id: str | None = None
    ) -> dict:
        """Execute: решение политики (окно ConfirmCard + лимит — forbid)."""
        session = self._session(session_id)
        session.execute_requests += 1
        return self._authorize(session, "Execute", payload, trace_id)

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
        if action == "ConfirmCard":
            if payload.get("pending_id") not in session.cards:
                return "card_not_prepared"
            return "confirmation_mismatch"
        if action == "Execute":
            if session.execute_requests > TARIFF_CHANGE_LIMIT:
                return "session_limit"
            if payload.get("pending_id") not in session.confirmations:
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
            result = SERVICE.prepare(
                body["session_id"], body.get("input", {}), trace_id
            )
        else:
            result = SERVICE.execute(
                body["session_id"], body.get("input", {}), trace_id
            )
    except KeyError as error:
        return JSONResponse({"error": str(error)}, status_code=404)
    return JSONResponse(result)


async def confirm(request: Request) -> JSONResponse:
    body = await request.json()
    try:
        result = SERVICE.confirm(
            body["session_id"], body.get("input", {}), body.get("trace_id")
        )
    except KeyError as error:
        return JSONResponse({"error": str(error)}, status_code=404)
    return JSONResponse(result)


def build_app() -> Starlette:
    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/session", open_session, methods=["POST"]),
            Route("/authorize", authorize, methods=["POST"]),
            Route("/confirm", confirm, methods=["POST"]),
        ],
    )


if __name__ == "__main__":
    # один воркер: authorizer однопоточный (unsendable), журнал сессии живёт в процессе
    uvicorn.run(
        build_app(), host="127.0.0.1", port=config.PDP_PORT, log_level="warning"
    )
