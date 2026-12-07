"""The audit journal and a turn's trace, on the real tables."""

import pytest

from app import audit, cards, orchestrator, telemetry
from core.logging import make_trace_id
from pdp.service import _audit as record_policy_decision
from tests.integration.stub_mcp import StubMcpPool, make_session

SUBSCRIBER_ID = "u_1111"
OTHER_SUBSCRIBER_ID = "u_2222"


def test_trace_lists_a_turns_records_in_time_order():
    """Every journal's rows of the turn; a card entry names its card's turn."""
    # A card created in an earlier turn, the one of card_session: its row
    # keeps that turn's trace id. Only the trace id matters here; create()
    # also needs details and a view, whatever they are.
    card_session = make_session(StubMcpPool({}))
    card = cards.create(
        card_session,
        "tariff_change",
        {"tariff": "Family"},
        {"New": "Family"},
    )
    # The turn under test.
    trace_id = make_trace_id()

    # Six records of the turn, in this order: a model run, a tool call, the
    # PDP's decision, then three audit entries. Only the first entry is about
    # the card.
    telemetry.record_llm_call(
        trace_id=trace_id,
        agent="planner",
        model="test-model",
        provider="primary",
        input_tokens=812,
        output_tokens=64,
        cost_usd=0.0526,
        latency_ms=1820,
    )
    telemetry.record_tool_call(trace_id, "get_my_tariff", {}, "ok", 95)
    record_policy_decision(
        "sess_1a2b3c4d", SUBSCRIBER_ID, "Execute", "Allow", "", trace_id
    )
    audit.append(
        SUBSCRIBER_ID,
        "tariff_change",
        "executed",
        trace_id=trace_id,
        idempotency_key=orchestrator.build_idempotency_key(card),
    )
    audit.append(
        OTHER_SUBSCRIBER_ID,
        "create_ticket",
        "escalated",
        trace_id=trace_id,
        detail="t_1674",
    )
    audit.append(
        SUBSCRIBER_ID,
        "create_ticket",
        "escalated",
        trace_id=trace_id,
        detail="t_1675",
    )

    timeline = audit.trace(trace_id)

    # The four tables come back as one list, in the order they were written.
    # Only the entry with the card's key points to the turn that created the
    # card; the other entries have None, and the other rows have no such
    # field.
    assert [
        (item["source"], item.get("card_trace_id")) for item in timeline
    ] == [
        ("llm_calls", None),
        ("tool_calls", None),
        ("policy_events", None),
        ("audit_log", card_session.trace_id),
        ("audit_log", None),
        ("audit_log", None),
    ]
    # tail() keeps one subscriber's entries, oldest first: the other
    # subscriber's ticket t_1674 is left out.
    assert [entry["detail"] for entry in audit.tail(who=SUBSCRIBER_ID)] == [
        None,
        "t_1675",
    ]


def test_card_history_holds_every_answer_turn_whole():
    """A double "yes": the first answer's trace shows the second one's rows."""
    card_session = make_session(StubMcpPool({}))
    card = cards.create(
        card_session,
        "tariff_change",
        {"tariff": "Family"},
        {"New": "Family"},
    )
    key = orchestrator.build_idempotency_key(card)
    telemetry.record_tool_call(
        card_session.trace_id, "prepare_tariff_change", {}, "card_created", 80
    )
    # Each answer turn: the PDP's decision, then the audit entry.
    first_answer, second_answer = make_trace_id(), make_trace_id()
    for answer_trace_id, outcome in [
        (first_answer, "executed"),
        (second_answer, "duplicate_suppressed"),
    ]:
        record_policy_decision(
            card_session.session_id,
            SUBSCRIBER_ID,
            "Execute",
            "Allow",
            "",
            answer_trace_id,
        )
        audit.append(
            SUBSCRIBER_ID,
            "tariff_change",
            outcome,
            trace_id=answer_trace_id,
            idempotency_key=key,
        )

    items = audit.add_card_histories(audit.trace(first_answer))

    assert [(item["trace_id"], item["source"]) for item in items] == [
        (card_session.trace_id, "tool_calls"),
        (first_answer, "policy_events"),
        (first_answer, "audit_log"),
        (second_answer, "policy_events"),
        (second_answer, "audit_log"),
    ]


def test_unknown_outcome_is_refused():
    """The set of outcomes is fixed, so nothing is written."""
    with pytest.raises(ValueError):
        audit.append(SUBSCRIBER_ID, "tariff_change", "approved")

    assert audit.tail() == []
