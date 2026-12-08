"""Planner: proposes which worker agents a turn runs, before anything executes.

The plan is LLM output, so execution doesn't trust it: restrict_plan() keeps only what
code allows. Changes to a plan, add-on or contacts go through a confirmation
card and the permission policy, never straight from a plan.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from agents import Agent, TResponseInputItem
from pydantic import AliasChoices, BaseModel, Field, field_validator

from api.agents.llm import build_agent, run_agent
from api.agents.workers import AGENT_SPECS

# Only these agents may keep write access.
ACTION_AGENTS = ("change", "tickets")
MAX_PLAN_STEPS = 4

AGENT_LIST = "\n".join(
    f"- {agent_id}: {spec.description}"
    for agent_id, spec in AGENT_SPECS.items()
)

# A change goes to the change agent by what it asks for, not by the name: the
# planner knows no names, and the change agent's tools check them against the
# number's add-ons. An unclear question goes to kb, not to no steps: with no
# steps the editor answered with a greeting.
PLANNER_RULES = f"""You are the planner of a mobile carrier's support chat.
You never answer the subscriber. You decide which agents to run and what each
one must do.

Agents (agent_id):
{AGENT_LIST}

Rules:
- Write reasoning first: one or two sentences on what the subscriber needs and
  which agents that takes.
- Add a step for an agent only if its description covers part of the request.
- If the request needs both facts about this subscriber and a general rule, give
  each its own step, and keep the subscriber's own numbers out of the rule task.
- A greeting or thanks: no steps.
- A request to change something (switch a plan, turn an add-on on or off,
  add, remove): a change step, even for a name you don't know. The change
  agent checks the name.
- A question you can't place: a kb step.
- Use the conversation to resolve references like "the second one" or "it", and
  name the concrete thing in the task.
- Write each task as one short instruction. Write plan and add-on names
  capitalized: Family, Music.
- access_mode is "read" unless the step changes data.
- If the request is too unclear to plan, leave steps empty and put a clarifying
  question in question.
"""

# The add-on example says "turn on music" on purpose: a small model may read it
# as playing music and plan no change.
PLANNER_EXAMPLES = """
Examples:
Message: what address is on my contract?
{"reasoning": "This needs the subscriber's own details.", "steps": [{"agent_id": "data", "task": "get the subscriber's address", "access_mode": "read"}]}
Message: can I pause my number while I'm on holiday?
{"reasoning": "A question about general rules.", "steps": [{"agent_id": "kb", "task": "find the rules for pausing a number", "access_mode": "read"}]}
Message: why is my bill higher than usual this month?
{"reasoning": "This needs the subscriber's charges and the billing rules.", "steps": [{"agent_id": "data", "task": "show the latest charges", "access_mode": "read"}, {"agent_id": "kb", "task": "find the billing rules", "access_mode": "read"}]}
Message: I want to switch to the gaming plan
{"reasoning": "The subscriber asks to change the plan.", "steps": [{"agent_id": "change", "task": "switch the subscriber to the Gaming plan", "access_mode": "write"}]}
Message: turn on music
{"reasoning": "The subscriber asks to turn on an add-on.", "steps": [{"agent_id": "change", "task": "turn on the Music add-on", "access_mode": "write"}]}
Message: put me through to a real person
{"reasoning": "The subscriber asks for a human.", "steps": [{"agent_id": "tickets", "task": "pass the request to an operator: the subscriber asks to be contacted", "access_mode": "write"}]}
Message: thanks!
{"reasoning": "Thanks, no agents needed.", "steps": []}
"""

PLANNER_PROMPT = PLANNER_RULES + PLANNER_EXAMPLES


class AccessMode(StrEnum):
    READ = "read"
    WRITE = "write"


class Step(BaseModel):
    # Small models answer in their own dialect of field names.
    agent_id: str = Field(
        validation_alias=AliasChoices("agent_id", "agent", "agentName")
    )
    task: str = Field(validation_alias=AliasChoices("task", "job"))
    access_mode: AccessMode = AccessMode.READ

    @field_validator("access_mode", mode="before")
    @classmethod
    def treat_unknown_as_read(cls, value: object) -> AccessMode:
        # The gate has the last word, so a strange value must not fail a plan.
        return (
            AccessMode.WRITE if value == AccessMode.WRITE else AccessMode.READ
        )


class Plan(BaseModel):
    # First on purpose: the model writes JSON in field order, so this text is
    # written before the decision and improves it.
    reasoning: str
    # Required on purpose: with a default, a reply in the model's own shape
    # parsed as a silently empty plan.
    steps: list[Step]
    question: str | None = None


class DropReason(StrEnum):
    CLARIFICATION_REQUESTED = "clarification_requested"
    UNKNOWN_AGENT = "unknown_agent"
    DUPLICATE = "duplicate"
    TOO_MANY_STEPS = "too_many_steps"


@dataclass(frozen=True)
class DroppedStep:
    agent_id: str
    reason: DropReason


def find_drop_reason(
    step: Step, allowed_steps: list[Step]
) -> DropReason | None:
    """Return why the step can't join the allowed ones, or None if it can."""
    if step.agent_id not in AGENT_SPECS:
        return DropReason.UNKNOWN_AGENT
    if any(
        step.agent_id == allowed_step.agent_id
        and step.task == allowed_step.task
        for allowed_step in allowed_steps
    ):
        return DropReason.DUPLICATE
    if len(allowed_steps) >= MAX_PLAN_STEPS:
        return DropReason.TOO_MANY_STEPS
    return None


def restrict_access(step: Step) -> Step:
    """Return the step with write access removed unless its agent may write."""
    # Small models mark steps as writes generously, and a prompt can't fix that.
    if step.agent_id not in ACTION_AGENTS:
        return step.model_copy(update={"access_mode": AccessMode.READ})
    return step


def restrict_plan(plan: Plan) -> tuple[Plan, list[DroppedStep]]:
    """Return the plan code allows and the steps it removed."""
    question = (plan.question or "").strip()
    if question:
        # A clarifying question wins: nothing runs until the subscriber
        # answers it. The model asks and plans at once even when told not to,
        # so every step it added is dropped.
        dropped_steps = [
            DroppedStep(step.agent_id, DropReason.CLARIFICATION_REQUESTED)
            for step in plan.steps
        ]
        return plan.model_copy(
            update={"steps": [], "question": question}
        ), dropped_steps

    # No question: check the steps one by one, in the model's order. A step is
    # compared with the ones already allowed, so the first of two duplicates
    # stays and dropped steps don't count towards the step limit.
    allowed_steps: list[Step] = []
    dropped_steps = []
    for step in plan.steps:
        drop_reason = find_drop_reason(step, allowed_steps)
        if drop_reason is None:
            # The step will run, with write access only for an action agent.
            allowed_steps.append(restrict_access(step))
        else:
            dropped_steps.append(DroppedStep(step.agent_id, drop_reason))
    # A blank question is replaced with None: one value for "no question".
    return plan.model_copy(
        update={"steps": allowed_steps, "question": None}
    ), dropped_steps


def build_planner_agent() -> Agent:
    """Return the planner agent. It has no tools and returns a Plan."""
    return build_agent("planner", PLANNER_PROMPT, output_type=Plan)


async def propose_plan(
    planner: Agent, history: list[TResponseInputItem], message: str
) -> Plan:
    """Return the model's raw plan for the message"""
    run = await run_agent(
        planner, [*history, {"role": "user", "content": message}]
    )
    return run.output
