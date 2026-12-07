"""Actions on a subscriber's account, carried out through the REST mocks."""

from __future__ import annotations

import json

import httpx2

from actions.contracts import (
    ActionError,
    ActionKind,
    ErrorCode,
    ExecutionResult,
    Outcome,
    PreparedAction,
    TicketResult,
    extract_phone_digits,
    normalize_email,
    normalize_phone,
    normalize_service,
    normalize_tariff,
    parse_execution_result,
    parse_ticket_result,
)
from core import config

MOCK_TIMEOUT_SEC = 15


async def request_mock(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    body: dict | None = None,
) -> dict:
    """Send one request to a REST mock and return its JSON body."""
    # trust_env=False: a system proxy must not intercept calls to 127.0.0.1.
    async with httpx2.AsyncClient(
        base_url=config.STAND_URL, trust_env=False, timeout=MOCK_TIMEOUT_SEC
    ) as http:
        response = await http.request(method, path, params=params, json=body)
    response.raise_for_status()
    return response.json()


async def fetch_subscriber(sub: str) -> dict:
    """Return the subscriber's profile, tariff and services from the CRM."""
    return await request_mock(
        "GET", "/mock/crm/subscriber", params={"sub": sub}
    )


def build_prepared_action(
    action: ActionKind, details: dict, view: dict
) -> PreparedAction:
    """Return a prepared action: what to execute and what the card shows."""
    return {
        "ok": True,
        "action": str(action),
        "details": details,
        "view": view,
    }


def format_price(price: int) -> str:
    """Return a monthly price as text."""
    return f"{config.CURRENCY}{price}/month"


def format_price_difference(difference: int) -> str:
    """Return a change of a monthly price as text, with its sign."""
    sign = "+" if difference >= 0 else "-"
    return f"{sign}{format_price(abs(difference))}"


async def prepare_tariff_change(sub: str, tariff: str) -> PreparedAction:
    """Check a tariff change and describe it for a confirmation card."""
    subscriber = await fetch_subscriber(sub)
    tariff_catalog = (await request_mock("GET", "/mock/crm/tariffs"))["tariffs"]
    new_tariff = normalize_tariff(tariff, tariff_catalog)
    current_tariff = subscriber["tariff"]
    if new_tariff == current_tariff:
        raise ActionError(
            ErrorCode.SAME_TARIFF,
            f"The subscriber is already on the {current_tariff} plan.",
            current=current_tariff,
        )
    price_by_tariff = {
        catalog_tariff["name"]: catalog_tariff["price"]
        for catalog_tariff in tariff_catalog
    }
    current_price = price_by_tariff[current_tariff]
    new_price = price_by_tariff[new_tariff]
    # The web chat shows the keys as row labels.
    view = {
        "Now": f"{current_tariff}, {format_price(current_price)}",
        "New": f"{new_tariff}, {format_price(new_price)}",
        "Difference": format_price_difference(new_price - current_price),
    }
    return build_prepared_action(
        ActionKind.TARIFF_CHANGE, {"tariff": new_tariff}, view
    )


async def prepare_toggle_service(
    sub: str, service: str, should_enable: bool
) -> PreparedAction:
    """Check turning a service on or off and describe it for a card."""
    subscriber = await fetch_subscriber(sub)
    # The CRM mock toggles only the services listed for the subscriber, so
    # that list is the catalog.
    service_by_name = {
        service_row["service"]: service_row
        for service_row in subscriber["services"]
    }
    service_name = normalize_service(service, list(service_by_name))
    is_enabled_now = service_by_name[service_name]["enabled"]
    if is_enabled_now and should_enable:
        raise ActionError(
            ErrorCode.SERVICE_ALREADY_ON,
            f"The {service_name} add-on is already on.",
        )
    if not is_enabled_now and not should_enable:
        raise ActionError(
            ErrorCode.SERVICE_ALREADY_OFF,
            f"The {service_name} add-on is already off.",
        )
    price = format_price(service_by_name[service_name]["price"])
    view = {
        "Add-on": f"{service_name}, {price}",
        "Now": "off" if should_enable else "on",
        "New": "on" if should_enable else "off",
    }
    return build_prepared_action(
        ActionKind.SERVICE_TOGGLE,
        {"service": service_name, "enabled": should_enable},
        view,
    )


def is_same_contact(field: str, new_value: str, current_value: str) -> bool:
    """Return whether a new contact is the current one, maybe written otherwise."""
    # A phone may come with other digit groups than the stored one.
    if field == "phone":
        return extract_phone_digits(new_value) == extract_phone_digits(
            current_value
        )
    return new_value == current_value


def nullify_blank(value: str | None) -> str | None:
    """Return None for a null or blank value, and any other value unchanged."""
    return value if value and value.strip() else None


async def prepare_contacts_update(
    sub: str, phone: str | None, email: str | None
) -> PreparedAction:
    """Check new contact details and describe the change for a card."""
    phone = nullify_blank(phone)
    email = nullify_blank(email)
    if phone is None and email is None:
        raise ActionError(
            ErrorCode.NOTHING_TO_UPDATE, "A new phone or email is needed."
        )
    new_contacts = {
        "phone": normalize_phone(phone) if phone is not None else None,
        "email": normalize_email(email) if email is not None else None,
    }
    subscriber = await fetch_subscriber(sub)
    # Only the profile fields that really change go to the card and to execution.
    details = {
        field: new_value
        for field, new_value in new_contacts.items()
        if new_value is not None
        and not is_same_contact(field, new_value, subscriber[field])
    }
    if not details:
        raise ActionError(
            ErrorCode.SAME_CONTACTS, "The profile already has these contacts."
        )
    field_labels = {"phone": "Phone", "email": "Email"}
    view = {
        field_labels[field]: f"{subscriber[field]} → {new_value}"
        for field, new_value in details.items()
    }
    return build_prepared_action(ActionKind.CONTACTS_UPDATE, details, view)


def parse_details(details_json: str) -> dict:
    """Return the card details passed to execution as a JSON string."""
    try:
        details = json.loads(details_json)
    except ValueError:
        details = None
    if not isinstance(details, dict):
        raise ActionError(
            ErrorCode.BAD_DETAILS, "details_json must be a JSON object."
        )
    return details


async def execute_tariff_change(
    sub: str, details: dict, idempotency_key: str
) -> ExecutionResult:
    """Change the tariff in the billing; its answer has `before` and `after`."""
    # The billing mock keeps its own idempotency record and daily limit, so a
    # retried key never changes the tariff twice.
    billing_answer = await request_mock(
        "POST",
        "/mock/billing/tariff-change",
        body={
            "sub": sub,
            "tariff": details.get("tariff", ""),
            "idempotency_key": idempotency_key,
        },
    )
    return parse_execution_result(billing_answer)


async def execute_service_toggle(sub: str, details: dict) -> ExecutionResult:
    """Turn a service on or off; a change also reports `before` and `after`."""
    service_name = details.get("service", "")
    # The CRM's answer has only the new state, so the old one is read first.
    subscriber = await fetch_subscriber(sub)
    toggle_result = parse_execution_result(
        await request_mock(
            "POST",
            "/mock/crm/toggle-service",
            body={
                "sub": sub,
                "service": service_name,
                "enabled": details.get("enabled", True),
            },
        )
    )
    if toggle_result["outcome"] != Outcome.TOGGLED:
        return toggle_result
    enabled_by_service = {
        service_row["service"]: service_row["enabled"]
        for service_row in subscriber["services"]
    }
    toggle_result["before"] = enabled_by_service.get(service_name)
    toggle_result["after"] = toggle_result.get("enabled")
    return toggle_result


async def execute_contacts_update(sub: str, details: dict) -> ExecutionResult:
    """Set new contacts; a change also reports the fields before and after."""
    new_contacts = {
        "phone": details.get("phone"),
        "email": details.get("email"),
    }
    # The CRM's answer has only the new contacts, so the old ones are read
    # first.
    subscriber = await fetch_subscriber(sub)
    update_result = parse_execution_result(
        await request_mock(
            "POST", "/mock/crm/contacts", body={"sub": sub, **new_contacts}
        )
    )
    if update_result["outcome"] != Outcome.UPDATED:
        return update_result
    contacts_now = {
        "phone": update_result.get("phone"),
        "email": update_result.get("email"),
    }
    # The CRM keeps a contact sent as null, so only the others change.
    changed_fields = [
        field
        for field, new_value in new_contacts.items()
        if new_value is not None
    ]
    update_result["before"] = {
        field: subscriber[field] for field in changed_fields
    }
    update_result["after"] = {
        field: contacts_now[field] for field in changed_fields
    }
    return update_result


async def execute_action(
    sub: str, action: str, details_json: str, idempotency_key: str
) -> ExecutionResult:
    """Execute a confirmed action and return the mock's outcome."""
    details = parse_details(details_json)
    # Preconditions are not checked again: the mocks refuse what they can't
    # do, and setting a service or contact to its current value is harmless.
    match action:
        case ActionKind.TARIFF_CHANGE:
            return await execute_tariff_change(sub, details, idempotency_key)
        case ActionKind.SERVICE_TOGGLE:
            return await execute_service_toggle(sub, details)
        case ActionKind.CONTACTS_UPDATE:
            return await execute_contacts_update(sub, details)
    raise ActionError(
        ErrorCode.UNKNOWN_ACTION,
        f'Unknown action "{action}".',
        available=[str(kind) for kind in ActionKind],
    )


async def create_ticket(sub: str, subject: str, note: str) -> TicketResult:
    """Open a support ticket for a human operator."""
    ticket_answer = await request_mock(
        "POST",
        "/mock/tickets/create",
        body={"sub": sub, "subject": subject, "note": note},
    )
    return parse_ticket_result(ticket_answer)
