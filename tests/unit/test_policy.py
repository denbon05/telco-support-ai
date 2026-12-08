"""The write-path policy on the real Dogwood authorizer, and the PDP's checks
around it. No services are needed: the PDP's journal is stubbed.

The reasons the PDP journals over HTTP are covered by the e2e tests.
"""

import asyncio

import pytest
from dogwood import native

from pdp import service as pdp_service
from pdp.service import (
    CARD_TTL_SEC,
    JOURNAL_UNAVAILABLE,
    POLICY_FILE,
    SCHEMA_FILE,
    PolicyService,
    SubjectMismatchError,
)

PRINCIPAL = 'Tel::OAuthUser::"u_4f2a"'
RESOURCE = 'Tel::Gateway::"pdp"'
PLAN_DETAILS = '{"plan": "Family"}'


def build_input(
    pending_id: str,
    action: str = "plan_change",
    details: str = PLAN_DETAILS,
    *,
    guard_ok: bool = True,
    now: int = 0,
) -> dict:
    """Return the policy input for anna's card, stamped with the PDP's clock."""
    return {
        "action": action,
        "pending_id": pending_id,
        "details": details,
        "guard_ok": guard_ok,
        "sub": "u_4f2a",
        "role": "client",
        "scopes": ["plans:read", "plans:write", "charges:read"],
        "now": now,
    }


def build_prepare_input(pending_id: str, **input_fields) -> dict:
    """Return a Prepare's input: the PDP adds the card's deadline to it."""
    policy_input = build_input(pending_id, **input_fields)
    return {**policy_input, "expires_at": policy_input["now"] + CARD_TTL_SEC}


def build_card_requests(
    pending_id: str, action: str = "plan_change", yes_count: int = 1
) -> list[tuple[str, dict]]:
    """Return a card's Prepare, then ConfirmCard and Execute for each "yes"."""
    policy_input = build_input(pending_id, action)
    return [
        ("Prepare", build_prepare_input(pending_id, action=action)),
        *[("ConfirmCard", policy_input), ("Execute", policy_input)] * yes_count,
    ]


TWO_PLAN_CHANGES = [*build_card_requests("p_1"), *build_card_requests("p_2")]


@pytest.mark.parametrize(
    ("requests", "expected_last_decision"),
    [
        # Three "yes" to one card take one slot of the limit, so a second card
        # still runs.
        (
            [
                *build_card_requests("p_1", yes_count=3),
                *build_card_requests("p_2"),
            ],
            "Allow",
        ),
        # The third distinct plan card is over the limit.
        ([*TWO_PLAN_CHANGES, *build_card_requests("p_3")], "Deny"),
        # An add-on toggle after the limit: the limit counts plan changes only.
        (
            [
                *TWO_PLAN_CHANGES,
                *build_card_requests("p_3"),
                *build_card_requests("p_4", action="addon_toggle"),
            ],
            "Allow",
        ),
        # A "yes" binds to the card as it was prepared, details included.
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                (
                    "ConfirmCard",
                    build_input("p_1", details='{"plan": "Gaming"}'),
                ),
            ],
            "Deny",
        ),
        # A "yes" in the card's last second confirms it...
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                ("ConfirmCard", build_input("p_1", now=CARD_TTL_SEC)),
            ],
            "Allow",
        ),
        # ...a second later it doesn't...
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                ("ConfirmCard", build_input("p_1", now=CARD_TTL_SEC + 1)),
            ],
            "Deny",
        ),
        # ...and the refused "yes" in the history doesn't open Execute.
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                ("ConfirmCard", build_input("p_1", now=CARD_TTL_SEC + 1)),
                ("Execute", build_input("p_1", now=CARD_TTL_SEC + 1)),
            ],
            "Deny",
        ),
        # Every stage needs a turn whose text check answered: Prepare...
        ([("Prepare", build_prepare_input("p_1", guard_ok=False))], "Deny"),
        # ...ConfirmCard...
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                ("ConfirmCard", build_input("p_1", guard_ok=False)),
            ],
            "Deny",
        ),
        # ...and Execute.
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                ("ConfirmCard", build_input("p_1")),
                ("Execute", build_input("p_1", guard_ok=False)),
            ],
            "Deny",
        ),
    ],
)
def test_policy_decides_the_last_request(requests, expected_last_decision):
    """Each session's authorizer remembers its requests, allowed or denied."""
    authorizer = native.NativeAuthorizer(
        POLICY_FILE.read_text(encoding="utf-8"),
        SCHEMA_FILE.read_text(encoding="utf-8"),
    )

    decisions = [
        authorizer.authorize_request(
            f"Tel::Action::{action}", PRINCIPAL, RESOURCE, policy_input
        )
        for action, policy_input in requests
    ]

    assert decisions[-1] == expected_last_decision


ANNA_SUBJECT = {
    "sub": "u_4f2a",
    "role": "client",
    "scopes": ["plans:read", "plans:write", "charges:read"],
}
SESSION_ID = "s_1"


async def ask_service(
    service: PolicyService, requests: list[tuple[str, dict]]
) -> list[dict]:
    """Open anna's session and return the service's answer to each request."""
    await service.open_session(SESSION_ID, ANNA_SUBJECT)
    # The service stamps its own clock: the requests' `now` is replaced.
    method_by_stage = {
        "Prepare": service.prepare,
        "ConfirmCard": service.confirm,
        "Execute": service.execute,
    }
    return [
        await method_by_stage[stage](SESSION_ID, policy_input)
        for stage, policy_input in requests
    ]


ADDONS_AND_A_REPEAT = [
    *build_card_requests("a_1", action="addon_toggle"),
    *build_card_requests("a_2", action="addon_toggle"),
    ("Execute", build_input("a_1", action="addon_toggle")),
]


@pytest.mark.parametrize(
    ("requests", "expected_reason"),
    [
        # A "yes" the policy denied stays in its history, but doesn't open
        # Execute: the service refuses it before the policy.
        (
            [
                ("Prepare", build_input("p_1")),
                ("ConfirmCard", build_input("p_1", guard_ok=False)),
                ("Execute", build_input("p_1")),
            ],
            "confirmation_missing",
        ),
        # Add-on executions and a repeat take no plan change slot, so a
        # refused plan change gets its own reason...
        (
            [
                *ADDONS_AND_A_REPEAT,
                ("Prepare", build_input("p_1")),
                ("ConfirmCard", build_input("p_1")),
                ("Execute", build_input("p_1", details='{"plan": "Gaming"}')),
            ],
            "confirmation_mismatch",
        ),
        # ...and the third distinct plan change is over the limit.
        (
            [
                *ADDONS_AND_A_REPEAT,
                *TWO_PLAN_CHANGES,
                *build_card_requests("p_3"),
            ],
            "session_limit",
        ),
    ],
)
def test_service_refuses_the_last_request(requests, expected_reason):
    """The service's checks and reasons around the policy's decisions."""
    answers = asyncio.run(ask_service(PolicyService(), requests))

    assert answers[-1] == {"decision": "Deny", "reason": expected_reason}


def test_decision_the_journal_lacks_is_a_deny(monkeypatch):
    """Fail closed: an Allow that can't be journaled would be lost on restart."""

    async def fail_to_write(**_fields) -> None:
        raise OSError("the database is down")

    monkeypatch.setattr(pdp_service, "_audit", fail_to_write)

    answers = asyncio.run(
        ask_service(PolicyService(), [("Prepare", build_input("p_1"))])
    )

    assert answers == [{"decision": "Deny", "reason": JOURNAL_UNAVAILABLE}]


def test_requests_of_one_session_run_one_at_a_time(monkeypatch):
    """A "yes" sent while its card's Prepare is journaled waits for it."""

    async def write_slowly(**_fields) -> None:
        # Gives the event loop to the other request, as a database write does.
        await asyncio.sleep(0)

    monkeypatch.setattr(pdp_service, "_audit", write_slowly)
    service = PolicyService()

    async def prepare_and_confirm_at_once() -> tuple[dict, dict]:
        await service.open_session(SESSION_ID, ANNA_SUBJECT)
        return await asyncio.gather(
            service.prepare(SESSION_ID, build_input("p_1")),
            service.confirm(SESSION_ID, build_input("p_1")),
        )

    answers = asyncio.run(prepare_and_confirm_at_once())

    assert answers[1] == {"decision": "Allow", "reason": ""}


def test_reopening_a_session_keeps_it_for_the_same_subject_only():
    """A second open keeps the session's history; another subject is refused."""
    service = PolicyService()

    async def open_three_times() -> None:
        session = await service.open_session("s_1", ANNA_SUBJECT)
        assert await service.open_session("s_1", dict(ANNA_SUBJECT)) is session
        with pytest.raises(SubjectMismatchError):
            await service.open_session("s_1", {**ANNA_SUBJECT, "sub": "u_9c1e"})

    asyncio.run(open_three_times())
