"""Policy enforcement: asks the policy service before each stage of a card."""

from __future__ import annotations

import json
from enum import StrEnum

import httpx2

from api.adapters.tokens import Tokens
from api.repositories.cards import Card
from api.turn.permissions import Decision
from core import config
from core.logging import get_logger, read_trace_id

logger = get_logger(__name__)

# The PDP answers at once; a change must not hang the turn on a stuck one.
PDP_TIMEOUT_SEC = 3


class PolicyReason(StrEnum):
    """The refusal reasons code branches on."""

    SESSION_LIMIT = "session_limit"
    CONFIRMATION_EXPIRED = "confirmation_expired"
    CARD_NOT_PREPARED = "card_not_prepared"
    PDP_UNAVAILABLE = "pdp_unavailable"
    GUARD_NOT_OK = "guard_not_ok"


def build_pdp_client() -> httpx2.AsyncClient:
    """Return an HTTP client for the PDP."""
    # trust_env=False: a system proxy must not intercept calls to 127.0.0.1.
    return httpx2.AsyncClient(
        base_url=config.PDP_URL, trust_env=False, timeout=PDP_TIMEOUT_SEC
    )


def read_decision(response: httpx2.Response) -> Decision | None:
    """Return the decision in the PDP's answer, or None if it holds none."""
    if response.status_code != httpx2.codes.OK:
        return None
    try:
        answer = response.json()
    except ValueError:
        return None
    verdict = answer.get("decision") if isinstance(answer, dict) else None
    if verdict not in ("Allow", "Deny"):
        return None
    return Decision(
        allowed=verdict == "Allow", reason=str(answer.get("reason", ""))
    )


def refuse_as_unavailable(action: str, **failure: object) -> Decision:
    """Log why the PDP gave no decision and return a refusal."""
    logger.warning("pdp_unavailable", action=action, **failure)
    # Fail closed: without the PDP's answer nothing is written.
    return Decision(allowed=False, reason=PolicyReason.PDP_UNAVAILABLE)


class Pep:
    """Asks the PDP before each stage of a card and returns its decision.

    The PEP decides nothing itself: the caller does what the answer says.
    """

    def __init__(self, session_id: str, tokens: Tokens) -> None:
        self.session_id = session_id
        self.tokens = tokens
        self.is_pdp_session_open = False

    # guard_ok is whether the guardrail answered on the turn that asks; the
    # policy refuses every stage without it. True by default for code outside
    # a turn, such as the e2e tests' card setup. The app always passes the
    # turn's flag.
    async def prepare(self, card: Card, *, guard_ok: bool = True) -> Decision:
        """Ask whether the card may exist."""
        # The policy allows a client with the write scope. The PDP records an
        # allowed card in its journal: a later "yes" must match it.
        return await self.decide("Prepare", card, guard_ok)

    async def confirm(self, card: Card, *, guard_ok: bool = True) -> Decision:
        """Ask whether a "yes" may confirm the card."""
        # The PDP first checks its journal: the card was allowed. Then the
        # policy: the same card with the same details, before its deadline.
        return await self.decide("ConfirmCard", card, guard_ok)

    async def execute(self, card: Card, *, guard_ok: bool = True) -> Decision:
        """Ask whether the confirmed card may run."""
        # The policy allows a confirmed card before its deadline, unless it is
        # the session's third distinct plan change.
        return await self.decide("Execute", card, guard_ok)

    async def decide(self, action: str, card: Card, guard_ok: bool) -> Decision:
        """Ask the PDP about one stage of the card and log its decision."""
        decision = await self.request_decision(action, card, guard_ok)
        logger.info(
            "policy_decision",
            action=action,
            pending_id=card.pending_id,
            decision="Allow" if decision.allowed else "Deny",
            reason=str(decision.reason),
        )
        return decision

    async def request_decision(
        self, action: str, card: Card, guard_ok: bool
    ) -> Decision:
        """Send the PDP the request for one stage and return its decision."""
        request_body = {
            "session_id": self.session_id,
            "input": await self.build_policy_input(card, guard_ok),
            # The turn that asks, for the PDP's journal of decisions.
            "trace_id": read_trace_id(),
        }
        # A "yes" has an endpoint of its own: there the PDP checks its journal
        # of cards before the policy.
        if action == "ConfirmCard":
            path = "/confirm"
        else:
            path = "/authorize"
            request_body["action"] = action
        try:
            response = await self.post_in_pdp_session(path, request_body)
        except httpx2.HTTPError as error:
            # No connection, a timeout, or the session could not be opened.
            return refuse_as_unavailable(
                action, error_type=type(error).__name__
            )
        decision = read_decision(response)
        if decision is None:
            # Another status, or an answer without a decision.
            return refuse_as_unavailable(action, status=response.status_code)
        return decision

    async def post_in_pdp_session(
        self, path: str, request_body: dict
    ) -> httpx2.Response:
        """Post a request to the PDP, opening the PDP session when needed."""
        async with build_pdp_client() as pdp_client:
            # The PDP session is opened on the first decision, not with the
            # chat: reads never ask the PDP, so a chat that only reads works
            # while the PDP is down.
            if not self.is_pdp_session_open:
                await self.open_pdp_session(pdp_client)
            response = await pdp_client.post(path, json=request_body)
            if response.status_code == httpx2.codes.NOT_FOUND:
                # The PDP restarted and holds no session: opening it again
                # restores the session from the PDP's decision journal, then
                # the request is repeated once.
                self.is_pdp_session_open = False
                await self.open_pdp_session(pdp_client)
                response = await pdp_client.post(path, json=request_body)
        return response

    async def open_pdp_session(self, pdp_client: httpx2.AsyncClient) -> None:
        """Open the session in the PDP with the token's subject."""
        response = await pdp_client.post(
            "/session",
            json={
                "session_id": self.session_id,
                "subject": await self.read_subject(),
            },
        )
        response.raise_for_status()
        # Marked only after success, so a failed open is tried again on the
        # next request.
        self.is_pdp_session_open = True

    async def close_pdp_session(self) -> None:
        """Ask the PDP to drop the session from its memory; log a failure.

        The PDP keeps the session's journal: a later request restores it.
        """
        try:
            async with build_pdp_client() as pdp_client:
                response = await pdp_client.delete(
                    f"/session/{self.session_id}"
                )
        except httpx2.HTTPError as error:
            logger.warning(
                "pdp_session_close_failed", error_type=type(error).__name__
            )
            return
        # 404: the PDP doesn't hold the session, as when the chat never
        # asked for a decision.
        if response.status_code not in (
            httpx2.codes.NO_CONTENT,
            httpx2.codes.NOT_FOUND,
        ):
            logger.warning(
                "pdp_session_close_failed", status=response.status_code
            )
        self.is_pdp_session_open = False

    async def read_subject(self) -> dict:
        """Return the subject facts of the session's token."""
        claims = await self.tokens.claims()
        return {
            "sub": str(claims.get("sub", "")),
            "role": str(claims.get("role", "")),
            # `scope` is one space-separated string, as OAuth sends it.
            "scopes": str(claims.get("scope", "")).split(),
        }

    async def build_policy_input(self, card: Card, guard_ok: bool) -> dict:
        """Return what the policy reads: the card, the turn's flag, the subject."""
        subject = await self.read_subject()
        return {
            "action": card.action,
            "pending_id": card.pending_id,
            # The policy compares this string between the stages, and jsonb
            # returns keys in its own order: sorted keys give a card read
            # back from the database the same string as the new one.
            "details": json.dumps(
                card.details, ensure_ascii=False, sort_keys=True
            ),
            # Whether the guardrail answered on this turn.
            "guard_ok": guard_ok,
            **subject,
        }
