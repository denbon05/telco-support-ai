"""The write-path policy on the real Dogwood authorizer. No services are needed.

The PDP's own checks and its reasons are covered by the e2e tests.
"""

import pytest
from dogwood import native

from pdp.service import (
    CARD_TTL_SEC,
    POLICY_FILE,
    SCHEMA_FILE,
    PolicyService,
    SubjectMismatchError,
)

PRINCIPAL = 'Tel::OAuthUser::"u_4f2a"'
RESOURCE = 'Tel::Gateway::"pdp"'
TARIFF_DETAILS = '{"tariff": "Family"}'


def build_input(
    pending_id: str,
    action: str = "tariff_change",
    details: str = TARIFF_DETAILS,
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
        "scopes": ["tariffs:read", "tariffs:write", "charges:read"],
        "now": now,
    }


def build_prepare_input(pending_id: str, **input_fields) -> dict:
    """Return a Prepare's input: the PDP adds the card's deadline to it."""
    policy_input = build_input(pending_id, **input_fields)
    return {**policy_input, "expires_at": policy_input["now"] + CARD_TTL_SEC}


def build_card_requests(
    pending_id: str, action: str = "tariff_change", yes_count: int = 1
) -> list[tuple[str, dict]]:
    """Return a card's Prepare, then ConfirmCard and Execute for each "yes"."""
    policy_input = build_input(pending_id, action)
    return [
        ("Prepare", build_prepare_input(pending_id, action=action)),
        *[("ConfirmCard", policy_input), ("Execute", policy_input)] * yes_count,
    ]


TWO_TARIFF_CHANGES = [*build_card_requests("p_1"), *build_card_requests("p_2")]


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
        # The third distinct tariff card is over the limit.
        ([*TWO_TARIFF_CHANGES, *build_card_requests("p_3")], "Deny"),
        # A service toggle after the limit: the limit counts tariffs only.
        (
            [
                *TWO_TARIFF_CHANGES,
                *build_card_requests("p_3"),
                *build_card_requests("p_4", action="service_toggle"),
            ],
            "Allow",
        ),
        # A "yes" binds to the card as it was prepared, details included.
        (
            [
                ("Prepare", build_prepare_input("p_1")),
                (
                    "ConfirmCard",
                    build_input("p_1", details='{"tariff": "Gaming"}'),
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
    "scopes": ["tariffs:read", "tariffs:write", "charges:read"],
}


def test_reopening_a_session_keeps_it_for_the_same_subject_only():
    """A second open keeps the session's history; another subject is refused."""
    service = PolicyService()
    session = service.open_session("s_1", ANNA_SUBJECT)

    assert service.open_session("s_1", dict(ANNA_SUBJECT)) is session
    with pytest.raises(SubjectMismatchError):
        service.open_session("s_1", {**ANNA_SUBJECT, "sub": "u_9c1e"})
