"""Names of the MCP tools the backend uses."""

from enum import StrEnum

from actions.contracts import ActionKind


class ToolName(StrEnum):
    GET_MY_PROFILE = "get_my_profile"
    GET_MY_PLAN = "get_my_plan"
    LIST_PLANS = "list_plans"
    LIST_MY_CHARGES = "list_my_charges"
    GET_SUBSCRIBER_OVERVIEW = "get_subscriber_overview"
    SEARCH_KB = "search_kb"
    PREPARE_PLAN_CHANGE = "prepare_plan_change"
    PREPARE_ADDON_TOGGLE = "prepare_addon_toggle"
    PREPARE_CONTACTS_UPDATE = "prepare_contacts_update"
    EXECUTE_ACTION = "execute_action"
    CREATE_TICKET = "create_ticket"


# The action each prepare tool prepares.
ACTION_BY_PREPARE_TOOL: dict[str, ActionKind] = {
    ToolName.PREPARE_PLAN_CHANGE: ActionKind.PLAN_CHANGE,
    ToolName.PREPARE_ADDON_TOGGLE: ActionKind.ADDON_TOGGLE,
    ToolName.PREPARE_CONTACTS_UPDATE: ActionKind.CONTACTS_UPDATE,
}
# A successful call of one of these creates a confirmation card.
PREPARE_TOOL_NAMES = frozenset(ACTION_BY_PREPARE_TOOL)
