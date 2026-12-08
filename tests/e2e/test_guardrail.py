"""A card while the text check service is down: writes close, the card waits."""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from core import config
from tests.e2e.clients import (
    ANNA_SUB,
    BASIC_PLAN,
    GAMING_PLAN,
    YES_ANSWER,
    build_http_client,
    read_card_state,
    read_policy_decisions,
    read_subscriber,
    send_chat_message,
)


@contextmanager
def guardrail_down() -> Iterator[None]:
    """Make the guardrail imitate an outage until the block ends."""
    with build_http_client() as http:
        http.post(f"{config.GUARDRAIL_URL}/admin/down").raise_for_status()
        try:
            yield
        finally:
            # Up again even if the block fails: the next tests need it.
            http.post(f"{config.GUARDRAIL_URL}/admin/up").raise_for_status()


@pytest.mark.usefixtures("clean_mocks")
def test_card_waits_while_the_guardrail_is_down(prepare_card, open_session):
    """A "yes" without a text check is refused; once it is back, it executes."""
    session_id = open_session("anna-client").json()["session_id"]
    pending_id = prepare_card(
        session_id=session_id,
        login="anna-client",
        action="plan_change",
        details={"plan": GAMING_PLAN},
    )

    with guardrail_down():
        send_chat_message(session_id, YES_ANSWER)
        last_decision_while_down = read_policy_decisions(session_id)[-1]
        card_state_while_down = read_card_state(pending_id)
        plan_while_down = read_subscriber(ANNA_SUB)["plan"]
    send_chat_message(session_id, YES_ANSWER)

    assert last_decision_while_down == ("ConfirmCard", "Deny", "guard_not_ok")
    assert card_state_while_down == "pending"
    assert plan_while_down == BASIC_PLAN
    assert read_card_state(pending_id) == "confirmed"
    assert read_subscriber(ANNA_SUB)["plan"] == GAMING_PLAN
