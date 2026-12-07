"""The editor's prompt and the citation checks around it.

No services or model are needed.
"""

import pytest

from api.agents.editor import (
    EDITOR_PROMPT,
    NO_REPORT,
    OPERATOR_EDITOR_PROMPT,
    build_editor_input,
    build_repair_input,
    choose_editor_prompt,
    has_citation,
    remove_unknown_citations,
)
from api.agents.llm import AgentRun, ToolCall
from api.agents.tools import ToolName


def test_empty_report_is_marked_without_raw_tool_results():
    """The editor learns a report is missing and never sees the raw article."""
    run = AgentRun("", [ToolCall(ToolName.SEARCH_KB, "raw article text")], 1.0)

    editor_input = build_editor_input("question", [run])

    assert NO_REPORT in editor_input
    assert "raw article text" not in editor_input


@pytest.mark.parametrize(
    ("user_role", "expected_prompt"),
    [
        # A subscriber reads about their own account.
        ("client", EDITOR_PROMPT),
        # An operator reads about the subscribers they asked about.
        ("operator", OPERATOR_EDITOR_PROMPT),
        # A role the editor doesn't know gets the subscriber's prompt.
        ("auditor", EDITOR_PROMPT),
    ],
)
def test_editor_prompt_follows_the_user_role(user_role, expected_prompt):
    """The role in the token tells who reads the reply."""
    assert choose_editor_prompt(user_role) == expected_prompt


def test_finds_a_citation():
    """A reply with a knowledge base citation needs no repair."""
    assert has_citation("The fee is charged on the 1st (source: charge_rules).")


def test_reply_without_citation_is_detected():
    """Parentheses alone are not a citation."""
    assert not has_citation("Charged €3 (for the Music add-on).")


def test_removes_a_citation_of_an_article_nobody_found():
    """Small models invent sources, and the subscriber must never see them."""
    text = "The Music add-on (source: 1). Charged on the 1st (source: charge_rules)."

    cleaned = remove_unknown_citations(text, ["charge_rules"])

    assert (
        cleaned
        == "The Music add-on. Charged on the 1st (source: charge_rules)."
    )


def test_without_found_articles_every_citation_goes():
    """With no search results, any citation in the reply is invented."""
    assert remove_unknown_citations("A plan (source: none).", []) == "A plan."


def test_repair_input_names_the_articles_found():
    """The model gets the exact citations, so it has nothing to invent."""
    repair_input = build_repair_input(
        "original input", "draft", ["charge_rules", "roaming"]
    )

    assert repair_input.startswith("original input")
    assert "draft" in repair_input
    assert "(source: charge_rules), (source: roaming)" in repair_input
