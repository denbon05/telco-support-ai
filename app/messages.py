"""Fixed text the subscriber sees."""

from actions.contracts import ExecutionResult, Outcome
from core.config import CURRENCY

TURN_FAILED = "Something went wrong. Please try again."
UNKNOWN_SESSION = "Session not found. Please reload the page."
UNKNOWN_USER = "Unknown user."

CARD_READY = (
    'Please check the card above. Reply "yes" to confirm or "no" to cancel.'
)
CARD_REJECTED = "Cancelled, nothing has changed."
CARD_NOT_FOUND = "The card wasn't found or has expired."
CARD_EXPIRED = "The time to confirm has run out. Please ask again."
CARD_NOT_PREPARED = "The card wasn't found or has expired. Please ask again."
TICKET_CREATED = (
    "I've passed your request to an operator, ticket {ticket_id}. "
    "They will contact you."
)
TICKET_FAILED = "I couldn't pass your request to an operator. Please try again."
# The report of a run stopped by a denied tool call. It names no id and no
# reason, so it doesn't confirm that another subscriber exists.
OPERATION_DENIED = (
    "I can't do that: in this chat you can only work with your own account "
    "and the operations allowed to you."
)
# Policy refusals name no internal service: the reason stays in the journals.
# The number is the policy's limit of plan changes per session.
SESSION_TARIFF_LIMIT = (
    "You can change your plan at most twice in one chat. I can pass the "
    'request to an operator: just type "operator".'
)
CHANGE_UNAVAILABLE = (
    'I can\'t make this change right now. Please try later or type "operator".'
)
CHANGE_UNAVAILABLE_RETRY = (
    'I can\'t make this change right now. Reply "yes" later to try again, '
    'or type "operator".'
)
# Refusals after a text check don't say that the check exists or is down: the
# subscriber can't act on it, and it would tell an attacker the filter's state.
INPUT_REFUSED = (
    "I can't help with that. I can help with your plan, charges, add-ons "
    "and contact details."
)
OUTPUT_REFUSED = (
    "I couldn't prepare an answer. Please rephrase your question or type "
    '"operator".'
)

TARIFF_CHANGED = (
    "Done: your plan changed from {before} to {after}, "
    f"{CURRENCY}{{price_after}}/month."
)
SERVICE_ENABLED = "Done: the {service} add-on is on."
SERVICE_DISABLED = "Done: the {service} add-on is off."
CONTACTS_UPDATED = (
    "Done: your contacts are updated, phone {phone}, email {email}."
)
ACTION_DUPLICATE = "This change was already made; it wasn't repeated."
ACTION_DAILY_LIMIT = (
    "You've reached today's limit of plan changes. Please try tomorrow or "
    'type "operator".'
)
ACTION_FAILED = 'I couldn\'t make the change. Reply "yes" to try again.'
# Refusals at execution time: the state changed after the card was prepared.
EXECUTION_REFUSALS: dict[str, str] = {
    Outcome.SAME_TARIFF: "You're already on this plan, nothing to change.",
    Outcome.TARIFF_NOT_AVAILABLE: "This plan is no longer available.",
    Outcome.UNKNOWN_TARIFF: "There is no such plan.",
    Outcome.UNKNOWN_SERVICE: "This add-on isn't available on your number.",
    Outcome.NOT_FOUND: "Subscriber not found, nothing has changed.",
}


def build_execution_reply(result: ExecutionResult) -> str:
    """Return the reply for the outcome of an executed action."""
    outcome = result["outcome"]
    if outcome == Outcome.EXECUTED:
        return TARIFF_CHANGED.format(**result)
    if outcome == Outcome.TOGGLED:
        template = (
            SERVICE_ENABLED if result.get("enabled") else SERVICE_DISABLED
        )
        return template.format(**result)
    if outcome == Outcome.UPDATED:
        return CONTACTS_UPDATED.format(**result)
    if outcome == Outcome.DUPLICATE:
        return ACTION_DUPLICATE
    if outcome == Outcome.DAILY_LIMIT:
        return ACTION_DAILY_LIMIT
    return EXECUTION_REFUSALS.get(outcome, ACTION_FAILED)
