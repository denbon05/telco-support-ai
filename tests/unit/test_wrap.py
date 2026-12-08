"""The tool wrapper checks the allowlist and turns prepare results into cards.

Stubs stand in for the MCP servers and the PDP, so no services are needed.
"""

import asyncio
import json

import pytest
from agents import FunctionToolResult, ToolsToFinalOutputResult

from api.adapters.pep import Pep
from api.agents import wrap
from api.agents.tools import ToolName
from api.repositories.cards import Card
from api.sessions import Session
from api.turn import messages
from api.turn.permissions import Allowlist, Decision
from api.turn.state import Turn
from core import config

BEN_SUB = config.USERS["ben-readonly"].sub

PREPARE_SCHEMA = {
    "type": "object",
    "properties": {"plan": {"type": "string"}},
    "required": ["plan"],
}
READ_SCHEMA = {"type": "object", "properties": {}}
PREPARED = {
    "ok": True,
    "action": "plan_change",
    "details": {"plan": "Family"},
    "view": {"New": "Family, €30/month"},
}
# What anna's models may call of the tools these tests use.
ANNA_ALLOWLIST: Allowlist = frozenset(
    {ToolName.PREPARE_PLAN_CHANGE, ToolName.GET_MY_PLAN}
)


class StubMcpPool:
    """Answers like an MCP pool and remembers the arguments of each call."""

    def __init__(self, schema_by_tool: dict, result_by_tool: dict) -> None:
        self.schema_by_tool = schema_by_tool
        self.result_by_tool = result_by_tool
        self.call_arguments: list[dict] = []

    def list_tool_names(self) -> list[str]:
        return sorted(self.schema_by_tool)

    def get_tool_schema(self, tool_name: str) -> dict:
        return self.schema_by_tool[tool_name]

    def get_tool_description(self, tool_name: str) -> str:
        return tool_name

    def get_resource_key(self, _tool_name: str) -> str:
        return "actions"

    async def call(
        self, *, resource_key: str, tool_name: str, args: dict
    ) -> dict:
        del resource_key  # every stub tool answers alike
        self.call_arguments.append(args)
        return self.result_by_tool.get(tool_name, {})


class StubPep(Pep):
    """Gives every stage of a card the same decision, without a PDP."""

    def __init__(self, decision: Decision) -> None:
        # No PDP session and no tokens: nothing is sent.
        super().__init__(session_id="", tokens=None)  # pyright: ignore[reportArgumentType]
        self.decision = decision

    async def request_decision(
        self, action: str, card: Card, guard_ok: bool
    ) -> Decision:
        return self.decision


def make_turn(
    mcp_pool: StubMcpPool, allowlist: Allowlist = ANNA_ALLOWLIST
) -> Turn:
    """Return a turn of anna's session backed by the stub MCP pool.

    Its PEP allows every stage; a test may put another stub in `pep`.
    """
    return Turn(
        Session(
            login="anna-client",
            user=config.USERS["anna-client"],
            tokens=None,  # pyright: ignore[reportArgumentType]
            mcp=mcp_pool,  # pyright: ignore[reportArgumentType]
            allowlist=allowlist,
            pep=StubPep(Decision(allowed=True)),
        )
    )


def invoke(tool, arguments: dict) -> dict:
    """Run the wrapped tool the way the agent SDK does."""
    output = asyncio.run(tool.on_invoke_tool(None, json.dumps(arguments)))
    return json.loads(output)


def test_agent_gets_only_offered_and_visible_tools():
    """A tool the allowlist hides or no server offers is left out."""
    mcp_pool = StubMcpPool(
        {
            ToolName.PREPARE_PLAN_CHANGE: PREPARE_SCHEMA,
            ToolName.GET_MY_PLAN: READ_SCHEMA,
        },
        {},
    )
    # A session that may read but not prepare cards, like ben-readonly's.
    turn = make_turn(
        mcp_pool,
        allowlist=frozenset({ToolName.GET_MY_PLAN, ToolName.GET_MY_PROFILE}),
    )

    agent_tools = wrap.build_agent_tools(
        turn,
        [
            ToolName.PREPARE_PLAN_CHANGE,
            ToolName.GET_MY_PLAN,
            # Allowed, but no server of the session offers it.
            ToolName.GET_MY_PROFILE,
        ],
    )

    assert [tool.name for tool in agent_tools] == [ToolName.GET_MY_PLAN]


def test_denied_call_never_reaches_the_server():
    """A call naming a subscriber gets the denial instead of an answer."""
    mcp_pool = StubMcpPool(
        {ToolName.PREPARE_PLAN_CHANGE: PREPARE_SCHEMA},
        {ToolName.PREPARE_PLAN_CHANGE: PREPARED},
    )
    turn = make_turn(mcp_pool)
    tool = wrap.build_agent_tool(turn, ToolName.PREPARE_PLAN_CHANGE)

    # anna-client's session, but the model names ben-readonly.
    tool_output = invoke(tool, {"sub": BEN_SUB, "plan": "family"})

    assert tool_output == {
        "error": "denied",
        "reason": "object_from_arguments:sub",
        "retryable": False,
    }
    assert mcp_pool.call_arguments == []
    assert turn.used_tools == []


@pytest.mark.parametrize(
    ("prepare_decision", "expected_stored_details", "expected_run_end"),
    [
        # Allowed: the card is stored, and the model reads the notice.
        (
            Decision(allowed=True),
            [{"plan": "Family"}],
            ToolsToFinalOutputResult(is_final_output=False),
        ),
        # No decision from the PDP: no card, and the run ends with the text
        # for that reason.
        (
            Decision(allowed=False, reason="pdp_unavailable"),
            [],
            ToolsToFinalOutputResult(
                is_final_output=True, final_output=messages.CHANGE_UNAVAILABLE
            ),
        ),
    ],
)
def test_prepare_stores_a_card_the_policy_allows(
    monkeypatch, prepare_decision, expected_stored_details, expected_run_end
):
    """A card the policy refused never exists."""
    stored_cards: list[Card] = []

    async def store_card(card: Card, *, trace_id: str | None) -> None:
        stored_cards.append(card)

    monkeypatch.setattr(wrap.cards, "store_card", store_card)
    mcp_pool = StubMcpPool(
        {ToolName.PREPARE_PLAN_CHANGE: PREPARE_SCHEMA},
        {ToolName.PREPARE_PLAN_CHANGE: PREPARED},
    )
    turn = make_turn(mcp_pool)
    turn.session.pep = StubPep(prepare_decision)
    tool = wrap.build_agent_tool(turn, ToolName.PREPARE_PLAN_CHANGE)

    tool_output = invoke(tool, {"plan": "family"})

    assert [card.details for card in stored_cards] == expected_stored_details
    # The SDK passes the step's outputs to the run's stop check.
    tool_result = FunctionToolResult(
        tool=None,  # pyright: ignore[reportArgumentType]
        output=json.dumps(tool_output),
        run_item=None,  # pyright: ignore[reportArgumentType]
    )
    assert (
        wrap.stop_run_at_denial(None, [tool_result])  # pyright: ignore[reportArgumentType]
        == expected_run_end
    )


@pytest.mark.parametrize(
    ("tool_outputs", "expected_result"),
    [
        # A denial among the step's outputs ends the run with the fixed
        # report.
        (
            [
                json.dumps({"plan": "Basic"}),
                json.dumps(
                    {
                        "error": "denied",
                        "reason": "object_from_arguments:sub",
                        "retryable": False,
                    }
                ),
            ],
            ToolsToFinalOutputResult(
                is_final_output=True, final_output=messages.OPERATION_DENIED
            ),
        ),
        # The guardrail gave no verdict on this turn: a later try may pass.
        (
            [
                json.dumps(
                    {
                        "error": "denied",
                        "reason": "guard_not_ok",
                        "retryable": False,
                    }
                )
            ],
            ToolsToFinalOutputResult(
                is_final_output=True, final_output=messages.CHANGE_UNAVAILABLE
            ),
        ),
        # Without one the model reads the outputs, a server's refusal too.
        (
            [json.dumps({"error": "unknown_plan", "retryable": True})],
            ToolsToFinalOutputResult(is_final_output=False),
        ),
    ],
)
def test_denial_ends_the_agent_run(tool_outputs, expected_result):
    """The model never sees a denial, so it can't retry around it."""
    tool_results = [
        # The check reads only the output: no tool or run item is needed.
        FunctionToolResult(tool=None, output=tool_output, run_item=None)  # pyright: ignore[reportArgumentType]
        for tool_output in tool_outputs
    ]

    # The check reads no run context either.
    assert (
        wrap.stop_run_at_denial(None, tool_results)  # pyright: ignore[reportArgumentType]
        == expected_result
    )
