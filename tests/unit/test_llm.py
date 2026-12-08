"""What an agent run reports. No services or model are needed."""

import pytest

from api.agents.llm import AgentRun, ToolCall, remove_thoughts
from api.agents.tools import ToolName


def test_report_is_the_agents_text():
    """The report is what the agent wrote, not what its tools returned."""
    tool_call = ToolCall(ToolName.GET_MY_PLAN, "{}")
    run = AgentRun("The Basic plan", [tool_call], 1.0)

    assert run.report == "The Basic plan"


def test_blank_output_is_an_empty_report():
    """Tool results never replace a report, even when the agent wrote nothing."""
    run = AgentRun("  ", [ToolCall(ToolName.SEARCH_KB, '{"results": []}')], 1.0)

    assert run.report == ""


@pytest.mark.parametrize(
    ("model_text", "report"),
    [
        # Reasoning before the answer goes; the answer stays.
        (
            (
                "<|channel>thought\nThe user wants Antivirus.<channel|>"
                "There is no add-on called Antivirus."
            ),
            "There is no add-on called Antivirus.",
        ),
        # A text without reasoning stays as it is.
        ("The Basic plan.", "The Basic plan."),
        # Reasoning the model never closed leaves no answer.
        ("<|channel>thought\nThe user wants", ""),
    ],
)
def test_reasoning_is_no_report(model_text, report):
    """The model's reasoning never reaches a report."""
    assert remove_thoughts(model_text) == report
