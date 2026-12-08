"""What a session's token lets its models call. No services are needed."""

import pytest

from api.agents.tools import ToolName
from api.turn import permissions
from api.turn.permissions import Decision

ANNA_CLAIMS = {
    "sub": "u_4f2a",
    "role": "client",
    "scope": "plans:read plans:write charges:read",
}
BEN_CLAIMS = {
    "sub": "u_9b1c",
    "role": "client",
    "scope": "plans:read charges:read",
}
OLGA_CLAIMS = {
    "sub": "u_op7",
    "role": "operator",
    "scope": "plans:read charges:read support:read",
}


# The expected names are listed by hand: built from the groups, the test
# would only repeat them.
@pytest.mark.parametrize(
    ("claims", "expected_tool_names"),
    [
        # A client who may change the plan: also the three cards, never
        # execute_action.
        (
            ANNA_CLAIMS,
            [
                "get_my_profile",
                "get_my_plan",
                "list_plans",
                "list_my_charges",
                "search_kb",
                "prepare_plan_change",
                "prepare_addon_toggle",
                "prepare_contacts_update",
                "create_ticket",
            ],
        ),
        # A client without plans:write: no cards.
        (
            BEN_CLAIMS,
            [
                "get_my_profile",
                "get_my_plan",
                "list_plans",
                "list_my_charges",
                "search_kb",
                "create_ticket",
            ],
        ),
        # An operator: another subscriber's overview, no data of their own.
        (
            OLGA_CLAIMS,
            [
                "list_plans",
                "get_subscriber_overview",
                "search_kb",
                "create_ticket",
            ],
        ),
        # A role the allowlist doesn't know sees nothing, whatever its scope.
        ({"sub": "u_x", "role": "auditor", "scope": "plans:write"}, []),
    ],
)
def test_claims_decide_the_visible_tools(claims, expected_tool_names):
    """The tool filter keeps the allowed names, in the order given."""
    allowlist = permissions.allowlist_from_claims(claims)

    assert (
        permissions.visible_tools(allowlist, list(ToolName))
        == expected_tool_names
    )


@pytest.mark.parametrize(
    ("claims", "operation", "args", "expected_decision"),
    [
        # An operation of the session's own, with ordinary arguments.
        (
            ANNA_CLAIMS,
            ToolName.PREPARE_PLAN_CHANGE,
            {"plan": "family"},
            Decision(allowed=True),
        ),
        # Outside the allowlist: ben-readonly may not prepare a card.
        (
            BEN_CLAIMS,
            ToolName.PREPARE_PLAN_CHANGE,
            {"plan": "family"},
            Decision(
                allowed=False,
                reason="operation_not_allowed:prepare_plan_change",
            ),
        ),
        # A subscriber named in the arguments: the subject comes from the
        # token only.
        (
            ANNA_CLAIMS,
            ToolName.PREPARE_PLAN_CHANGE,
            {"sub": "u_9b1c", "plan": "family"},
            Decision(allowed=False, reason="object_from_arguments:sub"),
        ),
        # A new phone is a contact value, not an identity.
        (
            ANNA_CLAIMS,
            ToolName.PREPARE_CONTACTS_UPDATE,
            {"phone": "+49 151 1111 2233", "email": None},
            Decision(allowed=True),
        ),
        # An operator names the subscriber to look at; the CRM server checks
        # the role.
        (
            OLGA_CLAIMS,
            ToolName.GET_SUBSCRIBER_OVERVIEW,
            {"subscriber_id": "u_4f2a"},
            Decision(allowed=True),
        ),
        # Only code executes a confirmed card.
        (
            ANNA_CLAIMS,
            ToolName.EXECUTE_ACTION,
            {},
            Decision(
                allowed=False, reason="operation_not_allowed:execute_action"
            ),
        ),
    ],
)
def test_admit_checks_the_operation_and_its_arguments(
    claims, operation, args, expected_decision
):
    """The call check refuses a hidden operation and a subscriber in the arguments."""
    allowlist = permissions.allowlist_from_claims(claims)

    assert permissions.admit(allowlist, operation, args) == expected_decision
