"""What the tool wrapper records about a model's tool calls, on the real tables.

A stub MCP pool stands in for the MCP servers.
"""

import asyncio
import json

import pytest
from mcp.shared.exceptions import MCPError

from actions.contracts import ActionKind, McpErrorCode
from api.agents import wrap
from api.agents.tools import ToolName
from api.repositories import audit
from api.repositories.audit import AuditOutcome
from api.turn.state import Turn
from core import config
from tests.integration.pool import await_with_pool
from tests.integration.stub_mcp import StubMcpPool, make_turn

ANNA_SUB = config.USERS["anna-client"].sub
BEN_SUB = config.USERS["ben-readonly"].sub

PREPARED_ACTION = {
    "ok": True,
    "action": "tariff_change",
    "details": {"tariff": "Family"},
    "view": {"New": "Family, €30/month"},
}
# How the MCP client raises the action server's refusal.
UNKNOWN_TARIFF_REFUSAL = MCPError(
    code=McpErrorCode.ACTION_REFUSED,
    message="unknown_tariff",
    data={"error": "unknown_tariff", "retryable": True, "available": []},
)
# Longer than telemetry keeps of a string argument.
LONG_TEXT = "n" * 150


def call_wrapped_tool(turn: Turn, tool_name: str, input_json: str) -> None:
    """Call the tool through its wrapper, the way the agent SDK does."""
    tool = wrap.build_agent_tool(turn, tool_name)
    # The wrapper never reads the run context, so the test passes none.
    asyncio.run(
        await_with_pool(tool.on_invoke_tool(None, input_json))  # pyright: ignore[reportArgumentType]
    )


def fetch_recorded_rows(
    turn: Turn, table: str, fields: tuple[str, ...]
) -> list[dict]:
    """Return the chosen fields of the rows the turn left in a table."""
    # Each test's turn has a trace of its own, so only its rows come back.
    return [
        {field: item[field] for field in fields}
        for item in asyncio.run(await_with_pool(audit.trace(turn.trace_id)))
        if item["source"] == table
    ]


@pytest.mark.parametrize(
    ("tool_name", "input_json", "tool_result", "expected_row"),
    [
        # A result: the arguments as the model sent them, strings cut.
        (
            ToolName.SEARCH_KB,
            json.dumps({"query": LONG_TEXT}),
            {"results": []},
            {"outcome": "ok", "args": {"query": LONG_TEXT[:100]}},
        ),
        # A prepared action became a card.
        (
            ToolName.PREPARE_TARIFF_CHANGE,
            '{"tariff": "family"}',
            PREPARED_ACTION,
            {"outcome": "card_created", "args": {"tariff": "family"}},
        ),
        # The action server refused the call: its code.
        (
            ToolName.PREPARE_TARIFF_CHANGE,
            '{"tariff": "luxe"}',
            UNKNOWN_TARIFF_REFUSAL,
            {"outcome": "unknown_tariff", "args": {"tariff": "luxe"}},
        ),
        # The server is down. The note retells the subscriber: left out.
        (
            ToolName.CREATE_TICKET,
            '{"subject": "Plan", "note": "operator"}',
            RuntimeError("server is down"),
            {"outcome": "tool_failed", "args": {"subject": "Plan"}},
        ),
        # Arguments that aren't JSON: the start of the text the model wrote.
        (
            ToolName.CREATE_TICKET,
            "{" + LONG_TEXT,
            {},
            {
                "outcome": "bad_arguments",
                "args": {"raw": ("{" + LONG_TEXT)[:100]},
            },
        ),
        # JSON, but an array instead of an object: the same as above.
        (
            ToolName.PREPARE_TARIFF_CHANGE,
            '[{"tariff": "family"}]',
            PREPARED_ACTION,
            {
                "outcome": "bad_arguments",
                "args": {"raw": '[{"tariff": "family"}]'},
            },
        ),
    ],
)
def test_every_model_call_leaves_a_tool_call_row(
    tool_name, input_json, tool_result, expected_row
):
    """One row per call, whatever happened, with its outcome and arguments."""
    turn = make_turn(StubMcpPool({tool_name: tool_result}))

    call_wrapped_tool(turn, tool_name, input_json)

    tool_call_rows = fetch_recorded_rows(
        turn, "tool_calls", ("tool", "args", "outcome")
    )
    assert tool_call_rows == [{"tool": tool_name, **expected_row}]


@pytest.mark.parametrize(
    ("tool_name", "input_json", "tool_result", "expected_entry"),
    [
        # A refused prepare call: the action it prepares and the code.
        (
            ToolName.PREPARE_TARIFF_CHANGE,
            '{"tariff": "luxe"}',
            UNKNOWN_TARIFF_REFUSAL,
            {
                "what": ActionKind.TARIFF_CHANGE,
                "outcome": AuditOutcome.REJECTED_BY_CONTRACT,
                "args": {"tariff": "luxe"},
                "detail": "unknown_tariff",
            },
        ),
        # A call naming a subscriber is denied before the server: the action
        # it attempts and the reason. The identity key stays, the note goes.
        (
            ToolName.PREPARE_TARIFF_CHANGE,
            json.dumps({"sub": BEN_SUB, "tariff": "family", "note": "for Ben"}),
            PREPARED_ACTION,
            {
                "what": ActionKind.TARIFF_CHANGE,
                "outcome": AuditOutcome.DENIED,
                "args": {"sub": BEN_SUB, "tariff": "family"},
                "detail": "object_from_arguments:sub",
            },
        ),
        # An agent's ticket: the subject only, the note retells the subscriber.
        (
            ToolName.CREATE_TICKET,
            '{"subject": "Plan", "note": "I want to talk to a person"}',
            {"ticket_id": "t_1674"},
            {
                "what": ToolName.CREATE_TICKET,
                "outcome": AuditOutcome.ESCALATED,
                "args": {"subject": "Plan"},
                "detail": "t_1674",
            },
        ),
    ],
)
def test_refused_call_and_ticket_leave_an_audit_entry(
    tool_name, input_json, tool_result, expected_entry
):
    """The journal has the subscriber's attempts, not only executed changes."""
    turn = make_turn(StubMcpPool({tool_name: tool_result}))

    call_wrapped_tool(turn, tool_name, input_json)

    audit_entries = fetch_recorded_rows(
        turn, "audit_log", ("who", "what", "outcome", "args", "detail")
    )
    assert audit_entries == [{"who": ANNA_SUB, **expected_entry}]
