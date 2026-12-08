"""The audit journal and a turn's trace, on the real tables."""

import asyncio

import pytest

from api.repositories import audit, telemetry
from api.turn import journal
from core.logging import make_trace_id
from pdp.service import _audit as record_policy_decision
from tests.integration.card_setup import store_plan_card
from tests.integration.pool import await_with_pool
from tests.integration.stub_mcp import StubMcpPool, make_turn

SUBSCRIBER_ID = "u_1111"
OTHER_SUBSCRIBER_ID = "u_2222"


def test_trace_lists_a_turns_records_in_time_order():
    """Every journal's rows of the turn; a card entry names its card's turn."""
    # A card created in an earlier turn, the one of card_turn: its row
    # keeps that turn's trace id. Only the trace id matters here.
    card_turn = make_turn(StubMcpPool({}))
    card = store_plan_card(card_turn)
    # The turn under test.
    trace_id = make_trace_id()

    # Six records of the turn, in this order: a model run, a tool call, the
    # PDP's decision, then three audit entries. Only the first entry is about
    # the card.
    async def record_the_turn() -> None:
        await telemetry.record_llm_call(
            trace_id=trace_id,
            agent="planner",
            model="test-model",
            provider="primary",
            input_tokens=812,
            output_tokens=64,
            cost_usd=0.0526,
            latency_ms=1820,
        )
        await telemetry.record_tool_call(trace_id, "get_my_plan", {}, "ok", 95)
        await record_policy_decision(
            session_id="sess_1a2b3c4d",
            sub=SUBSCRIBER_ID,
            action="Execute",
            decision="Allow",
            reason="",
            trace_id=trace_id,
            policy_input=None,
        )
        await audit.append(
            SUBSCRIBER_ID,
            "plan_change",
            "executed",
            trace_id=trace_id,
            idempotency_key=journal.build_idempotency_key(card),
        )
        await audit.append(
            OTHER_SUBSCRIBER_ID,
            "create_ticket",
            "escalated",
            trace_id=trace_id,
            detail="t_1674",
        )
        await audit.append(
            SUBSCRIBER_ID,
            "create_ticket",
            "escalated",
            trace_id=trace_id,
            detail="t_1675",
        )

    asyncio.run(await_with_pool(record_the_turn()))

    timeline = asyncio.run(await_with_pool(audit.trace(trace_id)))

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
        ("audit_log", card_turn.trace_id),
        ("audit_log", None),
        ("audit_log", None),
    ]
    # tail() keeps one subscriber's entries, oldest first: the other
    # subscriber's ticket t_1674 is left out.
    subscriber_entries = asyncio.run(
        await_with_pool(audit.tail(who=SUBSCRIBER_ID))
    )
    assert [entry["detail"] for entry in subscriber_entries] == [
        None,
        "t_1675",
    ]


def test_card_history_holds_every_answer_turn_whole():
    """A double "yes": the first answer's trace shows the second one's rows."""
    card_turn = make_turn(StubMcpPool({}))
    card = store_plan_card(card_turn)
    key = journal.build_idempotency_key(card)
    first_answer, second_answer = make_trace_id(), make_trace_id()

    async def record_the_turns() -> None:
        await telemetry.record_tool_call(
            card_turn.trace_id, "prepare_plan_change", {}, "card_created", 80
        )
        # Each answer turn: the PDP's decision, then the audit entry.
        for answer_trace_id, outcome in [
            (first_answer, "executed"),
            (second_answer, "duplicate_suppressed"),
        ]:
            await record_policy_decision(
                session_id=card_turn.session.session_id,
                sub=SUBSCRIBER_ID,
                action="Execute",
                decision="Allow",
                reason="",
                trace_id=answer_trace_id,
                policy_input=None,
            )
            await audit.append(
                SUBSCRIBER_ID,
                "plan_change",
                outcome,
                trace_id=answer_trace_id,
                idempotency_key=key,
            )

    async def read_the_first_answer() -> list[dict]:
        return await audit.add_card_histories(await audit.trace(first_answer))

    asyncio.run(await_with_pool(record_the_turns()))

    items = asyncio.run(await_with_pool(read_the_first_answer()))

    assert [(item["trace_id"], item["source"]) for item in items] == [
        (card_turn.trace_id, "tool_calls"),
        (first_answer, "policy_events"),
        (first_answer, "audit_log"),
        (second_answer, "policy_events"),
        (second_answer, "audit_log"),
    ]


def test_unknown_outcome_is_refused():
    """The set of outcomes is fixed, so nothing is written."""
    with pytest.raises(ValueError):
        asyncio.run(
            await_with_pool(
                audit.append(SUBSCRIBER_ID, "plan_change", "approved")
            )
        )

    assert asyncio.run(await_with_pool(audit.tail())) == []
