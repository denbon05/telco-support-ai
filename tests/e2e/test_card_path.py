"""A subscriber's "yes" to a card, through the chat: code and the PDP, no model."""

import httpx2
import pytest

from tests.e2e.clients import (
    ANNA_SUB,
    BASIC_PLAN,
    GAMING_PLAN,
    YES_ANSWER,
    fetch_rows,
    press_card_button,
    read_card_state,
    read_policy_decisions,
    read_subscriber,
    send_chat_message,
)


@pytest.mark.usefixtures("clean_mocks")
def test_yes_executes_the_card_once(prepare_card, open_session):
    """A typed "yes" changes the plan; the card's button then finds no card."""
    session_id = open_session("anna-client").json()["session_id"]
    pending_id = prepare_card(
        session_id=session_id,
        login="anna-client",
        action="plan_change",
        details={"plan": GAMING_PLAN},
    )

    turn = send_chat_message(session_id, YES_ANSWER)
    repeat = press_card_button(
        session_id=session_id, pending_id=pending_id, answer=YES_ANSWER
    )

    # The turn tells the web chat which card it answered, then replies.
    assert [event["type"] for event in turn] == [
        "card_answered",
        "reply",
        "done",
    ]
    assert turn[0]["pending_id"] == pending_id
    assert repeat.status_code == httpx2.codes.NOT_FOUND
    assert read_card_state(pending_id) == "confirmed"
    assert read_subscriber(ANNA_SUB)["plan"] == GAMING_PLAN
    assert fetch_rows(
        """
        select outcome, before, after, idempotency_key
        from audit_log
        where session_id = %s and what = 'plan_change'
        order by id
        """,
        (session_id,),
    ) == [
        {
            "outcome": "executed",
            "before": BASIC_PLAN,
            "after": GAMING_PLAN,
            "idempotency_key": f"plan_change:{pending_id}",
        }
    ]
    # The press reached neither the PDP nor the action server.
    assert read_policy_decisions(session_id) == [
        ("Prepare", "Allow", ""),
        ("ConfirmCard", "Allow", ""),
        ("Execute", "Allow", ""),
    ]
    # The card path is code: the turn called no model.
    assert not fetch_rows(
        "select id from llm_calls where trace_id = %s", (turn[-1]["trace_id"],)
    )
