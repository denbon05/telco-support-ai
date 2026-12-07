"""Action contracts: error codes, tool results and input normalization."""

from __future__ import annotations

import re
from enum import IntEnum, StrEnum
from typing import Any, NotRequired, TypedDict

from pydantic import TypeAdapter


class McpErrorCode(IntEnum):
    """JSON-RPC error codes of the action server."""

    # JSON-RPC leaves -32000..-32099 to the server. The stand's read servers
    # use -32003 for a role refusal, so an action refusal gets its own code.
    ACTION_REFUSED = -32002


class ErrorCode(StrEnum):
    """Why an action call was refused."""

    # Validation: the model can fix the call using the hints.
    UNKNOWN_TARIFF = "unknown_tariff"
    UNKNOWN_SERVICE = "unknown_service"
    BAD_PHONE = "bad_phone"
    BAD_EMAIL = "bad_email"
    NOTHING_TO_UPDATE = "nothing_to_update"
    UNKNOWN_ACTION = "unknown_action"
    BAD_DETAILS = "bad_details"
    # Business rules: the same call would be refused again.
    SAME_TARIFF = "same_tariff"
    TARIFF_NOT_AVAILABLE = "tariff_not_available"
    SERVICE_ALREADY_ON = "service_already_on"
    SERVICE_ALREADY_OFF = "service_already_off"
    SAME_CONTACTS = "same_contacts"


BUSINESS_RULE_CODES = frozenset(
    {
        ErrorCode.SAME_TARIFF,
        ErrorCode.TARIFF_NOT_AVAILABLE,
        ErrorCode.SERVICE_ALREADY_ON,
        ErrorCode.SERVICE_ALREADY_OFF,
        ErrorCode.SAME_CONTACTS,
    }
)


class ActionKind(StrEnum):
    """The actions a subscriber can confirm."""

    TARIFF_CHANGE = "tariff_change"
    SERVICE_TOGGLE = "service_toggle"
    CONTACTS_UPDATE = "contacts_update"


class Outcome(StrEnum):
    """What execute_action reports. The REST mocks decide every value."""

    EXECUTED = "executed"
    TOGGLED = "toggled"
    UPDATED = "updated"
    DUPLICATE = "duplicate"
    DAILY_LIMIT = "daily_limit"
    NOT_FOUND = "not_found"
    SAME_TARIFF = "same_tariff"
    UNKNOWN_TARIFF = "unknown_tariff"
    TARIFF_NOT_AVAILABLE = "tariff_not_available"
    UNKNOWN_SERVICE = "unknown_service"


class PreparedAction(TypedDict):
    """A checked action for a confirmation card. Nothing has changed yet."""

    ok: bool  # always true: a refused call raises ActionError instead
    action: str  # an ActionKind value
    details: dict  # what execute_action gets after the "yes"
    view: dict  # what the card shows: row label → value


class ExecutionResult(TypedDict):
    """What execute_action reports. Only the outcome is always there."""

    # An Outcome value. A plain str, so that an outcome a mock adds later
    # still reaches the backend instead of failing the call.
    outcome: str
    pending_id: NotRequired[str]  # the executed card, added by the server
    # The account's state before and after a change: tariff names, the
    # service's enabled flag, or the contacts that changed.
    before: NotRequired[Any]
    after: NotRequired[Any]
    # A tariff change.
    price_before: NotRequired[int]
    price_after: NotRequired[int]
    # A service toggle.
    service: NotRequired[str]
    enabled: NotRequired[bool]
    # A contacts update: the contacts the subscriber has now.
    phone: NotRequired[str | None]
    email: NotRequired[str | None]
    # Refusals: the daily limit, the current tariff, the closed tariff.
    limit: NotRequired[int]
    current: NotRequired[str]
    tariff: NotRequired[str]


class TicketResult(TypedDict):
    """An opened ticket."""

    ticket_id: NotRequired[str]  # missing when the ticket system failed
    status: NotRequired[str]


# Each checks data against its contract once, at the point where the data
# enters a process. A key the contract doesn't name is dropped, so a mock's
# extra fields don't leak further.
PREPARED_ACTION_ADAPTER = TypeAdapter(PreparedAction)
EXECUTION_RESULT_ADAPTER = TypeAdapter(ExecutionResult)
TICKET_RESULT_ADAPTER = TypeAdapter(TicketResult)


def parse_prepared_action(data: object) -> PreparedAction:
    """Return the data as a PreparedAction; raise ValidationError if it isn't."""
    return PREPARED_ACTION_ADAPTER.validate_python(data)


def parse_execution_result(data: object) -> ExecutionResult:
    """Return the data as an ExecutionResult; raise ValidationError if it isn't."""
    return EXECUTION_RESULT_ADAPTER.validate_python(data)


def parse_ticket_result(data: object) -> TicketResult:
    """Return the data as a TicketResult; raise ValidationError if it isn't."""
    return TICKET_RESULT_ADAPTER.validate_python(data)


class ActionError(Exception):
    """A refused action call: a machine-readable code, a message and hints."""

    def __init__(self, code: ErrorCode, message: str, **hints: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hints = hints

    def to_mcp_data(self) -> dict:
        """Return the refusal as data the model can act on."""
        return {
            "error": str(self.code),
            "detail": self.message,
            # Tells the model whether fixing the arguments can help.
            "retryable": self.code not in BUSINESS_RULE_CODES,
            **self.hints,
        }


# Quote marks the model may keep around a name: straight, curly, guillemets.
QUOTE_MARKS = re.compile(r"[\"'«»„“”‘’]")
# E.164: a plus, then the country code and the number, digit groups split by
# a single space or hyphen.
PHONE_SHAPE = re.compile(r"\+[1-9]\d*(?:[ -]\d+)*")
PHONE_SEPARATORS = re.compile(r"[ -]")
PHONE_MIN_DIGITS = 8
PHONE_MAX_DIGITS = 15
EMAIL_SHAPE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
PHONE_EXAMPLE = "+49 151 1111 2233"
EMAIL_EXAMPLE = "name@example.com"
# The word that may stand before or after a name: "the Gaming plan",
# "plan Gaming", "Music add-on".
TARIFF_KIND_WORD = "plan"
SERVICE_KIND_WORD = "add-on"


def clean_name(name: str, kind_word: str) -> str:
    """Return a name in a comparable form, without quotes, "the" and its kind word."""
    cleaned_name = " ".join(QUOTE_MARKS.sub("", name).casefold().split())
    cleaned_name = re.sub(r"^the\s+", "", cleaned_name)
    kind_pattern = re.escape(kind_word)
    return re.sub(rf"^{kind_pattern}\s+|\s+{kind_pattern}$", "", cleaned_name)


def normalize_tariff(tariff_name: str, tariff_catalog: list[dict]) -> str:
    """Return the catalog name of an available tariff the model named."""
    available_tariffs = [
        tariff["name"] for tariff in tariff_catalog if tariff["available"]
    ]
    comparable_name = clean_name(tariff_name, TARIFF_KIND_WORD)
    for tariff in tariff_catalog:
        if clean_name(tariff["name"], TARIFF_KIND_WORD) != comparable_name:
            continue
        if not tariff["available"]:
            raise ActionError(
                ErrorCode.TARIFF_NOT_AVAILABLE,
                f"The {tariff['name']} plan is no longer available.",
                available=available_tariffs,
            )
        return tariff["name"]
    raise ActionError(
        ErrorCode.UNKNOWN_TARIFF,
        f'There is no plan called "{tariff_name}".',
        available=available_tariffs,
    )


def normalize_service(service_name: str, service_catalog: list[str]) -> str:
    """Return the catalog name of a service the model named."""
    comparable_name = clean_name(service_name, SERVICE_KIND_WORD)
    for service in service_catalog:
        if clean_name(service, SERVICE_KIND_WORD) == comparable_name:
            return service
    raise ActionError(
        ErrorCode.UNKNOWN_SERVICE,
        f'This number has no add-on called "{service_name}".',
        available=service_catalog,
    )


def normalize_phone(phone: str) -> str:
    """Return an international number with its digit groups split by spaces."""
    cleaned_phone = phone.strip()
    digit_count = sum(character.isdigit() for character in cleaned_phone)
    if (
        not PHONE_SHAPE.fullmatch(cleaned_phone)
        or not PHONE_MIN_DIGITS <= digit_count <= PHONE_MAX_DIGITS
    ):
        raise ActionError(
            ErrorCode.BAD_PHONE,
            "The number must be international: a plus, the country code and "
            f"{PHONE_MIN_DIGITS} to {PHONE_MAX_DIGITS} digits in all.",
            example=PHONE_EXAMPLE,
        )
    return PHONE_SEPARATORS.sub(" ", cleaned_phone)


def extract_phone_digits(phone: str) -> str:
    """Return the digits of a phone number, without the plus and separators."""
    return re.sub(r"\D", "", phone)


def normalize_email(email: str) -> str:
    """Return the email trimmed and lowercased if it looks like an address."""
    cleaned_email = email.strip().lower()
    if not EMAIL_SHAPE.fullmatch(cleaned_email):
        raise ActionError(
            ErrorCode.BAD_EMAIL,
            "This doesn't look like an email address.",
            example=EMAIL_EXAMPLE,
        )
    return cleaned_email
