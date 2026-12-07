"""One turn: plan, worker agents, editor and the events for the browser."""

from __future__ import annotations

from api.agents.llm import AgentRun, run_agent
from api.agents.planner import (
    Plan,
    Step,
    build_planner_agent,
    propose_plan,
    restrict_plan,
)
from api.agents.workers import build_worker_agents
from api.repositories import cards
from api.repositories.cards import Card
from api.sessions import Session
from api.turn import messages
from api.turn.card_answers import apply_message_to_card
from api.turn.journal import is_input_safe, is_output_safe, start_turn
from api.turn.results import (
    Emit,
    collect_kb_sources,
    find_new_card,
    find_ticket_id,
    is_stopped_at_denial,
    send_code_and_editor_replies,
    write_reply,
)
from api.turn.state import Turn
from core.logging import get_logger

logger = get_logger(__name__)


async def make_plan(turn: Turn, message: str) -> Plan:
    """Return the gated plan and record what the gate removed."""
    # One planner per session, built on its first turn.
    if turn.session.planner is None:
        turn.session.planner = build_planner_agent()
    # The gate drops the steps the planner may not ask for, such as an
    # unknown agent or too many steps.
    plan, dropped_steps = restrict_plan(
        await propose_plan(
            turn.session.planner, turn.session.planner_messages, message
        )
    )
    turn.dropped_steps += dropped_steps
    logger.info(
        "plan_ready",
        agents=[step.agent_id for step in plan.steps],
        dropped_steps=[
            f"{dropped.agent_id}:{dropped.reason}" for dropped in dropped_steps
        ],
    )
    return plan


def build_plan_event(plan: Plan) -> dict:
    """Return the event that shows the plan to the browser."""
    return {
        "type": "plan",
        # The scenarios find an agent by its bracketed id, so a task that
        # mentions an agent's id doesn't count.
        "agents": [f"[{step.agent_id}] {step.task}" for step in plan.steps],
    }


async def run_steps(turn: Turn, steps: list[Step]) -> list[AgentRun]:
    """Run each step's agent. Agents see only their own task and tools."""
    # Each agent is built once, even if two steps use it.
    agent_ids = tuple(dict.fromkeys(step.agent_id for step in steps))
    worker_agents = build_worker_agents(turn, agent_ids)
    # The steps run one after another, in the plan's order.
    return [
        await run_agent(worker_agents[step.agent_id], step.task)
        for step in steps
    ]


async def send_reply(
    session: Session,
    message: str,
    text: str,
    sources: list[str],
    emit: Emit,
) -> None:
    """Send the reply and only then add the turn to the history."""
    await emit({"type": "reply", "text": text, "sources": sources})
    session.remember_turn(message, text)
    # Same fields as a turn with a card or a ticket, so every line matches.
    logger.info("turn_finished", sources=len(sources), card="", tickets=0)


async def run_agents(
    turn: Turn, message: str, latest_card: Card | None, emit: Emit
) -> None:
    """Plan the turn, run the worker agents and send the replies."""
    plan = await make_plan(turn, message)
    # The planner needs more details: its question is the whole reply.
    if plan.question:
        question = (
            plan.question
            if await is_output_safe(
                turn, plan.question, None, subscriber_message=message
            )
            else messages.OUTPUT_REFUSED
        )
        await send_reply(turn.session, message, question, [], emit)
        return
    # Show the browser which agents work on what.
    if plan.steps:
        await emit(build_plan_event(plan))

    worker_runs = await run_steps(turn, plan.steps)

    # Did the agents create a card or tickets, or meet a denial? Then code
    # writes those parts of the reply, and the editor only the rest.
    new_card = find_new_card(
        latest_card, await cards.find_latest_card(turn.session.session_id)
    )
    ticket_ids = [
        ticket_id for run in worker_runs if (ticket_id := find_ticket_id(run))
    ]
    denial_reports = [
        run.report for run in worker_runs if is_stopped_at_denial(run)
    ]
    if new_card is not None or ticket_ids or denial_reports:
        await send_code_and_editor_replies(
            turn,
            message,
            worker_runs=worker_runs,
            card=new_card,
            ticket_ids=ticket_ids,
            denial_reports=denial_reports,
            emit=emit,
        )
        return

    # Nothing was created: the editor writes the whole reply.
    sources = collect_kb_sources(worker_runs)
    reply = await write_reply(turn.session, message, worker_runs, sources)
    if not await is_output_safe(turn, reply, None, subscriber_message=message):
        reply, sources = messages.OUTPUT_REFUSED, []
    await send_reply(turn.session, message, reply, sources, emit)


async def run_turn(session: Session, message: str, emit: Emit) -> None:
    """Answer one subscriber message, reporting progress through emit."""
    # One turn at a time per session. A card button press waits here too.
    async with session.turn_lock:
        turn = start_turn(session)
        logger.info("turn_started")
        # The guardrail reads every message before anything else, a typed
        # "yes" too: the turn that executes a card must know whether the
        # guardrail answers.
        if not await is_input_safe(turn, message):
            # Not remembered: the message must not reach the planner on a
            # later turn. The card stays as it was.
            await emit(
                {"type": "reply", "text": messages.INPUT_REFUSED, "sources": []}
            )
            logger.info("turn_finished", sources=0, card="", tickets=0)
            return
        latest_card = await cards.find_latest_card(session.session_id)
        # First code checks whether the message answers a card.
        reply = await apply_message_to_card(turn, message, latest_card)
        if reply is not None and latest_card is not None:
            # It answered the card: code's reply is the whole answer, no
            # agent runs. The web chat disables the card's buttons.
            await emit(
                {"type": "card_answered", "pending_id": latest_card.pending_id}
            )
            await send_reply(session, message, reply, [], emit)
            return
        # Anything else goes to the agents, also a question asked while a
        # card waits.
        await run_agents(turn, message, latest_card, emit)
