"""Answers to a live confirmation card and what they do."""

from __future__ import annotations

import json

from actions.contracts import (
    ActionKind,
    ExecutionResult,
    Outcome,
    parse_execution_result,
    parse_ticket_result,
)
from api.adapters.pep import PolicyReason
from api.agents.tools import ToolName
from api.repositories import audit, cards, idempotency
from api.repositories.audit import AuditOutcome
from api.repositories.cards import Card, CardState
from api.sessions import Session
from api.turn import messages
from api.turn.answers import CardAnswer, classify_card_answer
from api.turn.journal import (
    build_idempotency_key,
    format_card_rows,
    is_input_safe,
    record_card_entry,
    start_turn,
)
from api.turn.state import Turn
from core.logging import get_logger

logger = get_logger(__name__)


# Ticket subjects the operator reads.
TICKET_SUBJECTS: dict[str, str] = {
    ActionKind.TARIFF_CHANGE: "Plan change",
    ActionKind.SERVICE_TOGGLE: "Add-on on or off",
    ActionKind.CONTACTS_UPDATE: "Contact details change",
}
# The ticket note's line about the card's execution attempts.
TICKET_ATTEMPTS_LINE = "Execution attempts: {attempts}"
TICKET_NO_ATTEMPTS_LINE = "No execution attempts"
# How a card button press appears in the planner history, as if the
# subscriber had typed it.
ANSWER_MESSAGES = {CardAnswer.YES: "yes", CardAnswer.NO: "no"}

# Execution outcomes after which the account has the change.
EXECUTED_OUTCOMES = frozenset(
    {Outcome.EXECUTED, Outcome.TOGGLED, Outcome.UPDATED}
)
# Refusals by the mocks at execution time: the account or the catalog changed
# after the card was prepared.
REFUSED_AT_EXECUTION_OUTCOMES = frozenset(
    {
        Outcome.SAME_TARIFF,
        Outcome.TARIFF_NOT_AVAILABLE,
        Outcome.UNKNOWN_TARIFF,
        Outcome.UNKNOWN_SERVICE,
        Outcome.NOT_FOUND,
    }
)
BILLING_RETRY_DETAIL = "billing had the key: the call was retried"
TICKET_FAILED_DETAIL = "ticket_failed"
# The reply to a "yes" the policy refused, by the refusal's reason. Any other
# reason gets messages.OPERATION_DENIED.
REFUSAL_REPLY_BY_REASON: dict[str, str] = {
    PolicyReason.SESSION_LIMIT: messages.SESSION_TARIFF_LIMIT,
    PolicyReason.PDP_UNAVAILABLE: messages.CHANGE_UNAVAILABLE_RETRY,
    # The guardrail gave no verdict on this turn: a later "yes" may pass.
    PolicyReason.GUARD_NOT_OK: messages.CHANGE_UNAVAILABLE_RETRY,
    PolicyReason.CARD_NOT_PREPARED: messages.CARD_NOT_PREPARED,
}


def classify_execution(
    execution_outcome: str,
) -> tuple[AuditOutcome, str | None]:
    """Return the audit outcome and detail for an execution outcome."""
    if execution_outcome in EXECUTED_OUTCOMES:
        return AuditOutcome.EXECUTED, None
    if execution_outcome == Outcome.DAILY_LIMIT:
        return AuditOutcome.SERVER_LIMIT, execution_outcome
    if execution_outcome in REFUSED_AT_EXECUTION_OUTCOMES:
        return AuditOutcome.REJECTED_BY_CONTRACT, execution_outcome
    return AuditOutcome.ERROR, execution_outcome


async def call_execute_action(
    session: Session, card: Card, idempotency_key: str
) -> ExecutionResult:
    """Call the action server to execute the card."""
    execution_answer = await session.mcp.call(
        # The key of the server that hosts the tool: here "actions".
        session.mcp.resource_of(ToolName.EXECUTE_ACTION),
        ToolName.EXECUTE_ACTION,
        {
            "action": card.action,
            "details_json": json.dumps(card.details, ensure_ascii=False),
            "pending_id": card.pending_id,
            "idempotency_key": idempotency_key,
        },
    )
    # An answer that breaks the contract raises here, before idempotency
    # could store it, and execute_pending treats it as a failed call.
    return parse_execution_result(execution_answer)


# POST-QA: rename to execute_confirmed_card.
async def execute_pending(turn: Turn, card: Card) -> str:
    """Execute a confirmed card at most once and return the reply."""
    idempotency_key = build_idempotency_key(card)
    # idempotency.execute calls the action server only if the key has no
    # stored result yet.
    try:
        stored_result = await idempotency.execute(
            idempotency_key,
            turn.session.user.sub,
            card.action,
            lambda: call_execute_action(turn.session, card, idempotency_key),
        )
    except Exception as error:  # noqa: BLE001 -- any failure must end as a reply
        logger.error(
            "action_failed",
            action=card.action,
            pending_id=card.pending_id,
            error_type=type(error).__name__,
        )
        await record_card_entry(
            turn, card, AuditOutcome.ERROR, detail=type(error).__name__
        )
        # The card stays pending and the key stays free, so the next "yes"
        # tries again with the same key.
        return messages.ACTION_FAILED
    result: ExecutionResult
    if stored_result.is_duplicate:
        # A repeat gets the duplicate reply, whatever the first run returned.
        result = {"outcome": Outcome.DUPLICATE}
        audit_outcome, audit_detail = AuditOutcome.DUPLICATE_SUPPRESSED, None
    elif stored_result.result.get("outcome") == Outcome.DUPLICATE:
        # Our key was free, yet billing knew it. Billing stores the key in
        # the transaction that changes the tariff, so McpPool must have
        # retried a call whose response was lost: the tariff changed once,
        # during this "yes". Billing's answer carries the change.
        result = parse_execution_result(
            {**stored_result.result, "outcome": Outcome.EXECUTED}
        )
        audit_outcome = AuditOutcome.EXECUTED
        audit_detail = BILLING_RETRY_DETAIL
    else:
        # idempotency keeps plain mappings: parsing gives the result its type
        # back. call_execute_action has checked it already, so this can't fail.
        result = parse_execution_result(stored_result.result)
        audit_outcome, audit_detail = classify_execution(result["outcome"])
    # Only a changed account has `before` and `after` in its result.
    await record_card_entry(
        turn,
        card,
        audit_outcome,
        before=result.get("before"),
        after=result.get("after"),
        detail=audit_detail,
    )
    # The card is confirmed only once the account has the change. After a
    # refusal (daily limit, a tariff closed meanwhile) or an unknown outcome
    # it stays pending: while it lives, the subscriber may answer it again or
    # hand it to an operator with its details.
    if result["outcome"] in idempotency.ACCOUNT_CHANGED_OUTCOMES:
        await cards.settle_card(card, CardState.CONFIRMED)
    logger.info(
        "action_executed",
        action=card.action,
        pending_id=card.pending_id,
        outcome=result["outcome"],
    )
    # Code writes the reply from the outcome, no model retells it.
    return messages.build_execution_reply(result)


async def settle_expired_card(turn: Turn, card: Card) -> None:
    """Record that the card's lifetime ended before it was confirmed."""
    await cards.settle_card(card, CardState.EXPIRED)
    await record_card_entry(turn, card, AuditOutcome.EXPIRED)


async def refuse_confirmation(turn: Turn, card: Card, reason: str) -> str:
    """Record the policy's refusal of a "yes" and return the reply for it."""
    if reason == PolicyReason.CONFIRMATION_EXPIRED:
        # The card was live when read, but the policy's deadline, counted in
        # whole seconds from the Prepare, comes up to a second before the
        # database's: a "yes" at the very end of the lifetime gets here.
        await settle_expired_card(turn, card)
        return messages.CARD_EXPIRED
    # The card stays pending: "operator" can still turn it into a ticket, and
    # its note lists this refusal among the attempts.
    await record_card_entry(turn, card, AuditOutcome.DENIED, detail=reason)
    return REFUSAL_REPLY_BY_REASON.get(reason, messages.OPERATION_DENIED)


async def confirm_and_execute(turn: Turn, card: Card) -> str:
    """Execute the card if the policy allows the "yes"; return the reply."""
    pep = turn.session.pep
    # The PDP decides each stage: first whether the "yes" confirms this card,
    # then whether the confirmed card may run.
    decision = await pep.confirm(card, guard_ok=turn.guard_ok)
    if decision.allowed:
        decision = await pep.execute(card, guard_ok=turn.guard_ok)
    if not decision.allowed:
        return await refuse_confirmation(turn, card, decision.reason)
    return await execute_pending(turn, card)


def format_attempt(entry: dict) -> str:
    """Return an audit entry as `outcome (detail)`."""
    if entry["detail"]:
        return f"{entry['outcome']} ({entry['detail']})"
    return entry["outcome"]


async def build_ticket_note(card: Card) -> str:
    """Return the card's rows, then a line with its execution attempts."""
    card_rows = "; ".join(format_card_rows(card))
    attempts = [
        format_attempt(entry)
        for entry in await audit.find_card_entries(build_idempotency_key(card))
    ]
    attempts_line = (
        TICKET_ATTEMPTS_LINE.format(attempts=", ".join(attempts))
        if attempts
        else TICKET_NO_ATTEMPTS_LINE
    )
    return f"{card_rows}\n{attempts_line}"


async def escalate_card(turn: Turn, card: Card) -> str:
    """Hand the card's action to an operator and return the reply."""
    # The ticket's note lists the card's rows, so the operator sees what was
    # offered, and what happened when the subscriber confirmed it.
    ticket_answer = await turn.session.mcp.call(
        # The key of the server that hosts the tool: here "actions".
        turn.session.mcp.resource_of(ToolName.CREATE_TICKET),
        ToolName.CREATE_TICKET,
        {
            "subject": TICKET_SUBJECTS.get(card.action, card.action),
            "note": await build_ticket_note(card),
        },
    )
    ticket_id = parse_ticket_result(ticket_answer).get("ticket_id")
    if not ticket_id:
        # No ticket was opened: the card stays live and the subscriber may
        # ask again.
        logger.error("ticket_failed", pending_id=card.pending_id)
        await record_card_entry(
            turn, card, AuditOutcome.ERROR, detail=TICKET_FAILED_DETAIL
        )
        return messages.TICKET_FAILED
    # Rejected only once the ticket exists, so a failure leaves the card live.
    await cards.settle_card(card, CardState.REJECTED)
    await record_card_entry(
        turn, card, AuditOutcome.ESCALATED, detail=str(ticket_id)
    )
    logger.info("ticket_created", ticket_id=ticket_id)
    return messages.TICKET_CREATED.format(ticket_id=ticket_id)


async def apply_card_answer(
    turn: Turn, card: Card | None, answer: CardAnswer
) -> str | None:
    """Carry out an answer about the card and return the reply.

    Return None when code has nothing to do, also for a card that isn't live:
    the agents take a typed message, and the card endpoint answers 404.
    """
    # Only a live card takes answers. After a card is confirmed, rejected,
    # replaced or expired, a typed "yes" is a normal turn for the agents: the
    # history shows them how the card ended.
    if card is None or not card.is_live:
        return None

    logger.info(
        "card_decision",
        action=card.action,
        pending_id=card.pending_id,
        answer=str(answer),
    )
    if answer is CardAnswer.TOPIC:
        # Not an answer to the card: the agents take the message and the card
        # stays live.
        return None
    # "yes" executes the card if the policy allows, "get me an operator" turns
    # it into a ticket.
    if answer is CardAnswer.YES:
        return await confirm_and_execute(turn, card)
    if answer is CardAnswer.OPERATOR:
        return await escalate_card(turn, card)
    # "no" cancels the card.
    await cards.settle_card(card, CardState.REJECTED)
    await record_card_entry(turn, card, AuditOutcome.REJECTED_BY_USER)
    return messages.CARD_REJECTED


async def apply_message_to_card(
    turn: Turn, message: str, latest_card: Card | None
) -> str | None:
    """Return the reply if the message answers the card, or None if not."""
    # Code reads the message, no model: yes, no, operator or another topic.
    answer = classify_card_answer(message)
    return await apply_card_answer(turn, latest_card, answer)


async def decide_card(
    session: Session, pending_id: str, answer: CardAnswer
) -> str | None:
    """Apply an answer to the session's card with this id and return the reply.

    Return None if the session has no such card to answer.
    """
    # The same lock as a turn, so an answer never runs in the middle of one.
    async with session.turn_lock:
        turn = start_turn(session)
        # Checked like a typed answer. The words can't be unsafe, but the
        # check tells whether the guardrail answers now, on the turn that
        # executes.
        if not await is_input_safe(turn, ANSWER_MESSAGES[answer]):
            return messages.INPUT_REFUSED
        # The id names the card exactly; the same rules as for a typed answer
        # decide what the press does.
        card = await cards.find_card(session.session_id, pending_id)
        reply = await apply_card_answer(turn, card, answer)
        if reply is None:
            return None
        # The planner sees the press as a typed "yes" or "no" and its reply.
        session.remember_turn(ANSWER_MESSAGES[answer], reply)
        return reply
