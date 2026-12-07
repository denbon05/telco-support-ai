"""A subscriber's "yes" to a card, through the chat: code and the PDP, no model."""

import httpx2
import pytest

from tests.e2e.clients import (
    ANNA_SUB,
    BASIC_TARIFF,
    GAMING_TARIFF,
    YES_ANSWER,
    fetch_rows,
    open_chat_session_id,
    press_card_button,
    read_card_state,
    read_policy_decisions,
    read_subscriber,
    send_chat_message,
)


@pytest.mark.usefixtures("clean_mocks")
def test_yes_executes_the_card_once(prepare_card):
    """A typed "yes" changes the tariff; the card's button then finds no card."""
    session_id = open_chat_session_id("anna-client")
    pending_id = prepare_card(
        session_id=session_id,
        login="anna-client",
        action="tariff_change",
        details={"tariff": GAMING_TARIFF},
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
    assert read_subscriber(ANNA_SUB)["tariff"] == GAMING_TARIFF
    assert fetch_rows(
        """
        select outcome, before, after, idempotency_key
        from audit_log
        where session_id = %s and what = 'tariff_change'
        order by id
        """,
        (session_id,),
    ) == [
        {
            "outcome": "executed",
            "before": BASIC_TARIFF,
            "after": GAMING_TARIFF,
            "idempotency_key": f"tariff_change:{pending_id}",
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
