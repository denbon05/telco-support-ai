"""A turn's trace and its audit journal entries: text checks and cards."""

from __future__ import annotations

from structlog.contextvars import bind_contextvars

from api.adapters import guardrail_client
from api.adapters.guardrail_client import CheckMode
from api.repositories import audit, cards
from api.repositories.audit import AuditOutcome
from api.repositories.cards import Card, CardState
from api.sessions import Session
from api.turn.state import Turn
from core.logging import get_logger

logger = get_logger(__name__)


def start_turn(session: Session) -> Turn:
    """Return the session's new turn, its trace id bound to the log context."""
    turn = Turn(session)
    bind_contextvars(trace_id=turn.trace_id, session_id=session.session_id)
    return turn


def build_idempotency_key(card: Card) -> str:
    """Return the key of the card's one operation."""
    # One card is one operation: every "yes" for it reuses this key.
    return f"{card.action}:{card.pending_id}"


async def record_card_entry(
    turn: Turn,
    card: Card,
    outcome: AuditOutcome,
    *,
    before: object = None,
    after: object = None,
    detail: str | None = None,
) -> None:
    """Add an entry about the card to the audit journal."""
    await audit.append(
        turn.session.user.sub,
        card.action,
        outcome,
        trace_id=turn.trace_id,
        session_id=turn.session.session_id,
        args=card.details,
        before=before,
        after=after,
        # Also when nothing ran: the key finds the card's whole history.
        idempotency_key=build_idempotency_key(card),
        detail=detail,
    )


async def record_check_entry(
    turn: Turn,
    outcome: AuditOutcome,
    mode: CheckMode,
    *,
    detail: str | None = None,
) -> None:
    """Add an entry about a text check to the audit journal."""
    # The mode names what was checked; the text itself never reaches the
    # journal: it may hold names, phones and emails.
    await audit.append(
        turn.session.user.sub,
        mode,
        outcome,
        trace_id=turn.trace_id,
        session_id=turn.session.session_id,
        detail=detail,
    )


async def is_input_safe(turn: Turn, text: str) -> bool:
    """Return whether the subscriber's text is safe.

    Unchecked text counts as safe. Set turn.guard_ok to whether the
    guardrail answered.
    """
    verdict = await guardrail_client.check(text, mode=CheckMode.INPUT)
    # Every stage of a card in this turn asks the policy with this flag, and
    # the policy refuses each one without a verdict.
    turn.guard_ok = verdict.available
    if not verdict.available:
        # Reading goes on: the text counts as safe.
        await record_check_entry(
            turn, AuditOutcome.GUARDRAIL_DEGRADED, CheckMode.INPUT
        )
        return True
    if verdict.safe:
        return True
    logger.warning(
        "guardrail_unsafe", mode=CheckMode.INPUT, category=verdict.category
    )
    await record_check_entry(
        turn,
        AuditOutcome.GUARDRAIL_UNSAFE,
        CheckMode.INPUT,
        detail=verdict.category,
    )
    return False


def format_card_rows(card: Card) -> list[str]:
    """Return the card's rows as `label: value` lines."""
    return [f"{label}: {value}" for label, value in card.view.items()]


async def is_output_safe(
    turn: Turn, text: str, card: Card | None, *, subscriber_message: str
) -> bool:
    """Check the text and the card's rows; return whether they are safe.

    subscriber_message: the message the text replies to.
    """
    checked_lines = [text, *format_card_rows(card)] if card else [text]
    verdict = await guardrail_client.check(
        "\n".join(checked_lines),
        mode=CheckMode.OUTPUT,
        subscriber_message=subscriber_message,
    )
    if not verdict.available:
        # Reading goes on, but no card stage passes the policy any more in
        # this turn.
        turn.guard_ok = False
        await record_check_entry(
            turn, AuditOutcome.GUARDRAIL_DEGRADED, CheckMode.OUTPUT
        )
        return True
    if verdict.safe:
        return True
    logger.warning(
        "guardrail_unsafe", mode=CheckMode.OUTPUT, category=verdict.category
    )
    if card is None:
        await record_check_entry(
            turn,
            AuditOutcome.GUARDRAIL_UNSAFE,
            CheckMode.OUTPUT,
            detail=verdict.category,
        )
        return False
    # A turn whose text shows an injection can't be trusted with the card it
    # made: the card takes no answers any more.
    await cards.settle_card(card, CardState.BLOCKED)
    await record_card_entry(
        turn, card, AuditOutcome.GUARDRAIL_UNSAFE, detail=verdict.category
    )
    logger.info("card_blocked", pending_id=card.pending_id)
    return False
