"""A subscriber's "yes" to a card, through the chat: code and the PDP, no model."""

import pytest

from tests.e2e.clients import (
    ANNA_SUB,
    BASIC_TARIFF,
    GAMING_TARIFF,
    YES_ANSWER,
    fetch_rows,
    open_chat_session_id,
    read_card_state,
    read_policy_decisions,
    read_subscriber,
    send_chat_message,
)

ALLOWED_YES = [("ConfirmCard", "Allow", ""), ("Execute", "Allow", "")]


@pytest.mark.usefixtures("clean_mocks")
def test_yes_executes_the_card_once(prepare_card):
    """The first "yes" changes the tariff; a repeated one changes nothing."""
    session_id = open_chat_session_id("anna-client")
    pending_id = prepare_card(
        session_id=session_id,
        login="anna-client",
        action="tariff_change",
        details={"tariff": GAMING_TARIFF},
    )

    turns = [send_chat_message(session_id, YES_ANSWER) for _ in range(2)]

    # Each "yes" gets one reply and ends; no error event.
    assert [[event["type"] for event in turn] for turn in turns] == [
        ["reply", "done"],
        ["reply", "done"],
    ]
    assert read_card_state(pending_id) == "confirmed"
    assert read_subscriber(ANNA_SUB)["tariff"] == GAMING_TARIFF
    idempotency_key = f"tariff_change:{pending_id}"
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
            "idempotency_key": idempotency_key,
        },
        {
            "outcome": "duplicate_suppressed",
            "before": None,
            "after": None,
            "idempotency_key": idempotency_key,
        },
    ]
    # The repeated "yes" takes no new slot of the limit: it is the same card.
    assert read_policy_decisions(session_id) == [
        ("Prepare", "Allow", ""),
        *ALLOWED_YES,
        *ALLOWED_YES,
    ]
    # The card path is code: neither turn called a model.
    turn_trace_ids = [turn[-1]["trace_id"] for turn in turns]
    assert not fetch_rows(
        "select id from llm_calls where trace_id = any(%s)", (turn_trace_ids,)
    )
