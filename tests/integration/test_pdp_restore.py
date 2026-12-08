"""A restarted PDP restores a session from its decision journal in Postgres."""

import asyncio

import pytest

from pdp.service import PolicyService, SubjectMismatchError
from tests.integration.pool import await_with_pool

ANNA_SUBJECT = {
    "sub": "u_4f2a",
    "role": "client",
    "scopes": ["plans:read", "plans:write", "charges:read"],
}
SESSION_ID = "s_restore"


def build_input(pending_id: str, action: str = "plan_change") -> dict:
    """Return what the PEP sends the PDP about anna's card."""
    return {
        "action": action,
        "pending_id": pending_id,
        "details": '{"plan": "Family"}',
        "guard_ok": True,
        **ANNA_SUBJECT,
    }


async def ask_service(
    service: PolicyService, requests: list[tuple[str, dict]]
) -> list[dict]:
    """Open anna's session and return the service's answer to each request."""
    await service.open_session(SESSION_ID, ANNA_SUBJECT)
    method_by_stage = {
        "Prepare": service.prepare,
        "ConfirmCard": service.confirm,
        "Execute": service.execute,
    }
    return [
        await method_by_stage[stage](SESSION_ID, policy_input)
        for stage, policy_input in requests
    ]


def build_card_requests(
    pending_id: str, action: str = "plan_change"
) -> list[tuple[str, dict]]:
    """Return a card's Prepare, ConfirmCard and Execute."""
    policy_input = build_input(pending_id, action)
    return [
        ("Prepare", policy_input),
        ("ConfirmCard", policy_input),
        ("Execute", policy_input),
    ]


def test_restarted_pdp_answers_as_before_the_restart():
    """The limit, the confirmations and the refusals survive a restart."""
    before_restart = [
        # Two plan changes: the session's limit.
        *build_card_requests("p_1"),
        *build_card_requests("p_2"),
        # Confirmed, not yet executed: a third plan change and an add-on.
        *build_card_requests("p_3")[:2],
        *build_card_requests("a_1", action="addon_toggle")[:2],
        # A "yes" to a card nobody prepared: the service's own refusal.
        ("ConfirmCard", build_input("p_4")),
    ]
    after_restart = [
        ("Execute", build_input("a_1", action="addon_toggle")),
        ("Execute", build_input("p_3")),
        ("Execute", build_input("p_4")),
        # The refused p_3 takes a slot too, so a repeat of p_1 is over the
        # limit.
        ("Execute", build_input("p_1")),
    ]
    asyncio.run(await_with_pool(ask_service(PolicyService(), before_restart)))

    # A new PolicyService holds no session, as the PDP after a restart.
    answers = asyncio.run(
        await_with_pool(ask_service(PolicyService(), after_restart))
    )

    assert answers == [
        {"decision": "Allow", "reason": ""},
        {"decision": "Deny", "reason": "session_limit"},
        {"decision": "Deny", "reason": "confirmation_missing"},
        {"decision": "Deny", "reason": "session_limit"},
    ]


def test_restarted_pdp_keeps_the_session_for_its_subject_only():
    """The journaled subject decides who may reopen the session."""
    asyncio.run(
        await_with_pool(
            ask_service(PolicyService(), [("Prepare", build_input("p_1"))])
        )
    )

    with pytest.raises(SubjectMismatchError):
        asyncio.run(
            await_with_pool(
                PolicyService().open_session(
                    SESSION_ID, {**ANNA_SUBJECT, "sub": "u_9c1e"}
                )
            )
        )


def test_closed_session_is_restored_by_the_next_open():
    """Closing drops the session from memory; its journal brings it back."""
    service = PolicyService()

    async def close_between_confirm_and_execute() -> tuple[bool, dict]:
        await ask_service(service, build_card_requests("p_1")[:2])
        is_closed = await service.close_session(SESSION_ID)
        with pytest.raises(KeyError):
            await service.execute(SESSION_ID, build_input("p_1"))
        [answer] = await ask_service(service, [("Execute", build_input("p_1"))])
        return is_closed, answer

    assert asyncio.run(
        await_with_pool(close_between_confirm_and_execute())
    ) == (True, {"decision": "Allow", "reason": ""})
