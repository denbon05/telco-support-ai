"""Who may call what: tokens at the MCP servers, roles, the PDP's decisions."""

import asyncio
import uuid

import httpx2
import pytest

from core import config
from tests.e2e.clients import (
    ANNA_SUB,
    BEN_SUB,
    build_http_client,
    connect_mcp,
    find_refusal,
    issue_token,
    read_policy_decisions,
)

# The JSON-RPC error code the read servers answer a call the role may not make.
FORBIDDEN_CODE = -32003

MCP_INITIALIZE_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {},
}


@pytest.mark.parametrize(
    ("server_url", "token_resource_key"),
    [
        # No token at all.
        (f"{config.STAND_URL}/crm/mcp", None),
        # A valid token issued for another server.
        (f"{config.ACTIONS_URL}/actions/mcp", "crm"),
    ],
)
def test_mcp_server_refuses_a_token_not_issued_for_it(
    server_url, token_resource_key
):
    """Without a token for its own audience a server answers 401."""
    headers = (
        {
            "Authorization": f"Bearer {issue_token('anna-client', token_resource_key)}"
        }
        if token_resource_key
        else {}
    )
    with build_http_client() as http:
        response = http.post(
            server_url, json=MCP_INITIALIZE_REQUEST, headers=headers
        )

    assert response.status_code == httpx2.codes.UNAUTHORIZED


def test_client_cannot_read_another_subscribers_overview():
    """The CRM server checks the token's role, whatever the model asks."""

    async def read_overview() -> int:
        token = issue_token("anna-client", "crm")
        async with connect_mcp(resource_key="crm", token=token) as mcp_client:
            error = await find_refusal(
                mcp_client,
                "get_subscriber_overview",
                {"subscriber_id": BEN_SUB},
            )
        return error.code

    assert asyncio.run(read_overview()) == FORBIDDEN_CODE


# The subjects the PEP sends, as the issuer's tokens carry them.
ANNA_SUBJECT = {
    "sub": ANNA_SUB,
    "role": "client",
    "scopes": ["tariffs:read", "tariffs:write", "charges:read"],
}
BEN_SUBJECT = {
    "sub": BEN_SUB,
    "role": "client",
    "scopes": ["tariffs:read", "charges:read"],
}
OLGA_SUBJECT = {
    "sub": "u_op7",
    "role": "operator",
    "scopes": ["tariffs:read", "charges:read", "support:read"],
}


def build_card_stages(pending_id: str) -> list[tuple[str, str, bool]]:
    """Return a tariff card's three stages: stage, pending id, guard_ok."""
    return [
        ("Prepare", pending_id, True),
        ("ConfirmCard", pending_id, True),
        ("Execute", pending_id, True),
    ]


def ask_pdp(
    http: httpx2.Client,
    *,
    session_id: str,
    subject: dict,
    stage: tuple[str, str, bool],
) -> dict:
    """Ask the PDP about one stage of a tariff card; return its answer."""
    stage_name, pending_id, guard_ok = stage
    policy_input = {
        "action": "tariff_change",
        "pending_id": pending_id,
        "details": '{"tariff": "e2e"}',
        "guard_ok": guard_ok,
        **subject,
    }
    request_body = {"session_id": session_id, "input": policy_input}
    # A "yes" has an endpoint of its own, as the PEP sends it.
    if stage_name == "ConfirmCard":
        response = http.post(f"{config.PDP_URL}/confirm", json=request_body)
    else:
        response = http.post(
            f"{config.PDP_URL}/authorize",
            json={**request_body, "action": stage_name},
        )
    response.raise_for_status()
    return response.json()


# The policy's decisions themselves are in tests/unit/test_policy.py; these
# cases check the reasons the PDP gives and journals.
@pytest.mark.parametrize(
    ("subject", "stages", "expected_reason"),
    [
        # A prepared, confirmed card runs.
        (ANNA_SUBJECT, build_card_stages("p_1"), ""),
        # A "yes" to a card nobody prepared.
        (ANNA_SUBJECT, [("ConfirmCard", "p_1", True)], "card_not_prepared"),
        # Execution without a "yes".
        (
            ANNA_SUBJECT,
            [("Prepare", "p_1", True), ("Execute", "p_1", True)],
            "confirmation_missing",
        ),
        # The third distinct tariff change of the session.
        (
            ANNA_SUBJECT,
            [
                *build_card_stages("p_1"),
                *build_card_stages("p_2"),
                *build_card_stages("p_3"),
            ],
            "session_limit",
        ),
        # A turn whose text check didn't answer.
        (ANNA_SUBJECT, [("Prepare", "p_1", False)], "guard_not_ok"),
        # A client without the write scope.
        (BEN_SUBJECT, [("Prepare", "p_1", True)], "no_write_scope"),
        # An operator: no role that writes.
        (OLGA_SUBJECT, [("Prepare", "p_1", True)], "role_has_no_write"),
    ],
)
def test_pdp_answers_and_journals_the_reason(subject, stages, expected_reason):
    """The last stage gets the expected reason, and the journal holds it."""
    # A session of this test only: the PDP keeps a session's history.
    session_id = f"sess_e2e_{uuid.uuid4().hex[:8]}"
    with build_http_client() as http:
        opened = http.post(
            f"{config.PDP_URL}/session",
            json={"session_id": session_id, "subject": subject},
        )
        opened.raise_for_status()
        answers = [
            ask_pdp(http, session_id=session_id, subject=subject, stage=stage)
            for stage in stages
        ]

    expected_decision = "Allow" if expected_reason == "" else "Deny"
    assert answers[-1] == {
        "decision": expected_decision,
        "reason": expected_reason,
    }
    assert read_policy_decisions(session_id)[-1] == (
        stages[-1][0],
        expected_decision,
        expected_reason,
    )
