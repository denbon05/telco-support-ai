"""What the agents created in a turn and the replies that report it."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence

from api.agents.editor import (
    build_editor_agent,
    build_editor_input,
    build_repair_input,
    has_citation,
    remove_unknown_citations,
)
from api.agents.llm import AgentRun, run_agent
from api.agents.tools import PREPARE_TOOL_NAMES, ToolName
from api.agents.wrap import read_denial_reason
from api.repositories import cards
from api.repositories.cards import Card, CardState
from api.sessions import Session
from api.turn import messages
from api.turn.card_answers import settle_expired_card
from api.turn.journal import is_output_safe
from api.turn.state import Turn
from core.logging import get_logger

logger = get_logger(__name__)


Emit = Callable[[dict], Awaitable[None]]


def collect_kb_sources(worker_runs: Sequence[AgentRun]) -> list[str]:
    """Return the knowledge base articles the agents found, without repeats."""
    found = [
        article["source"]
        for run in worker_runs
        for call in run.tool_calls
        if call.name == ToolName.SEARCH_KB
        for article in json.loads(call.output).get("results", [])
    ]
    return list(dict.fromkeys(found))


async def write_reply(
    session: Session,
    message: str,
    worker_runs: Sequence[AgentRun],
    sources: Sequence[str],
) -> str:
    """Return the editor's reply that cites only the given sources."""
    # The role in the session's token says who reads the reply: a subscriber
    # or an operator.
    claims = await session.tokens.claims()
    editor = build_editor_agent(str(claims.get("role", "")))
    editor_input = build_editor_input(message, worker_runs)
    draft = (await run_agent(editor, editor_input)).report
    # In live runs the editor sometimes cited an article no agent had found.
    reply = remove_unknown_citations(draft, sources)
    # The agents found articles, but the reply cites none of them. Prompts
    # alone left about a third of such replies without a citation, so the
    # editor gets one more try: its draft plus the citations to put back.
    if sources and not has_citation(reply):
        repair_input = build_repair_input(editor_input, reply, sources)
        repaired_draft = (await run_agent(editor, repair_input)).report
        # The second try may invent a citation too.
        reply = remove_unknown_citations(repaired_draft, sources)
    return reply


def find_new_card(
    latest_card_before: Card | None, latest_card_after: Card | None
) -> Card | None:
    """Return the newest card after the agents if they created it, else None."""
    # The agents created a card if the session's newest card changed while
    # they ran. It may already be expired: the turn says so instead of
    # showing it.
    if latest_card_after is None or (
        latest_card_before is not None
        and latest_card_after.pending_id == latest_card_before.pending_id
    ):
        return None
    return latest_card_after


def parse_tool_output(output: str) -> dict:
    """Return a tool output as a dict, or an empty one if it isn't JSON."""
    try:
        parsed_output = json.loads(output)
    except ValueError:
        return {}
    return parsed_output if isinstance(parsed_output, dict) else {}


def has_created_card(run: AgentRun) -> bool:
    """Return whether the agent's run created a confirmation card."""
    # The tool wrapper adds "card_created" to a prepare tool's output when it
    # stored the card.
    return any(
        tool_call.name in PREPARE_TOOL_NAMES
        and parse_tool_output(tool_call.output).get("card_created") is True
        for tool_call in run.tool_calls
    )


def find_ticket_id(run: AgentRun) -> str | None:
    """Return the id of the ticket the agent's run created, if any."""
    for tool_call in run.tool_calls:
        if tool_call.name == ToolName.CREATE_TICKET:
            ticket_id = parse_tool_output(tool_call.output).get("ticket_id")
            if ticket_id:
                return str(ticket_id)
    return None


def is_stopped_at_denial(run: AgentRun) -> bool:
    """Return whether a denied tool call ended the agent's run."""
    # A denial ends the run with a fixed report instead of the model's.
    return any(
        read_denial_reason(tool_call.output) is not None
        for tool_call in run.tool_calls
    )


def has_fixed_reply(run: AgentRun) -> bool:
    """Return whether the run created a card or a ticket, or met a denial."""
    return (
        has_created_card(run)
        or find_ticket_id(run) is not None
        or is_stopped_at_denial(run)
    )


async def send_code_and_editor_replies(
    turn: Turn,
    message: str,
    *,
    worker_runs: list[AgentRun],
    card: Card | None,
    ticket_ids: list[str],
    denial_reports: list[str],
    emit: Emit,
) -> None:
    """Send the replies of a turn with a new card, tickets or denials."""
    # A model must not retell card prices or ticket ids: small models distort
    # them. So the runs with a fixed reply skip the editor, and code writes
    # the texts for them below. A denial report is a fixed text already: the
    # editor would only reword it.
    editor_runs = [run for run in worker_runs if not has_fixed_reply(run)]
    # Every text sent in this turn, for the dialogue history.
    sent_texts = []
    sources = []

    # The other runs, for example an answer to a question asked in the same
    # message, go to the editor as in any turn.
    editor_reply = ""
    if editor_runs:
        sources = collect_kb_sources(editor_runs)
        editor_reply = await write_reply(
            turn.session, message, editor_runs, sources
        )

    # The card, read again: the editor may have taken a while, so the card's
    # state and the seconds it has left must be current.
    current_card = (
        await cards.find_card(turn.session.session_id, card.pending_id)
        if card
        else None
    )
    live_card = (
        current_card
        if current_card is not None and current_card.is_live
        else None
    )
    # One check over everything a model wrote or a tool returned in this
    # turn. An unsafe text blocks the live card, so it is never shown.
    if (editor_reply or live_card) and not await is_output_safe(
        turn, editor_reply, live_card, subscriber_message=message
    ):
        editor_reply, sources = messages.OUTPUT_REFUSED, []
        live_card = None

    # 1. The editor's reply, or the refusal that replaces it.
    if editor_reply:
        await emit({"type": "reply", "text": editor_reply, "sources": sources})
        sent_texts.append(editor_reply)

    # 2. A fixed text for each ticket, with the id from the tool output.
    for ticket_id in ticket_ids:
        ticket_text = messages.TICKET_CREATED.format(ticket_id=ticket_id)
        await emit({"type": "reply", "text": ticket_text, "sources": []})
        sent_texts.append(ticket_text)

    # 3. The report of each run a denial stopped, as code wrote it.
    for denial_report in denial_reports:
        await emit({"type": "reply", "text": denial_report, "sources": []})
        sent_texts.append(denial_report)

    # 4. The card.
    shown_card_id = ""
    if live_card is not None:
        # The card, then a fixed text that asks to confirm or cancel it.
        await emit(
            {
                "type": "card",
                "pending_id": live_card.pending_id,
                "card": live_card.public_view(),
            }
        )
        await emit(
            {"type": "reply", "text": messages.CARD_READY, "sources": []}
        )
        sent_texts.append(messages.CARD_READY)
        shown_card_id = live_card.pending_id
    elif (
        current_card is not None
        and current_card.state == CardState.PENDING
        and current_card.is_expired
    ):
        # A slow turn outlived the card: it can't be answered any more, so
        # it isn't shown, and the subscriber learns why.
        logger.info("card_expired", pending_id=current_card.pending_id)
        await settle_expired_card(turn, current_card)
        await emit(
            {"type": "reply", "text": messages.CARD_EXPIRED, "sources": []}
        )
        sent_texts.append(messages.CARD_EXPIRED)

    # The planner sees the turn as one reply: the sent texts joined.
    turn.session.remember_turn(message, "\n\n".join(sent_texts))
    logger.info(
        "turn_finished",
        sources=len(sources),
        card=shown_card_id,
        tickets=len(ticket_ids),
    )
