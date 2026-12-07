"""Chat sessions the api opens: who may open one and which tools it gets."""

import httpx2
import pytest

from tests.e2e.clients import open_chat_session


@pytest.mark.parametrize(
    ("login", "expected_status"),
    [
        ("anna-client", httpx2.codes.OK),
        # A login the issuer doesn't know.
        ("nobody", httpx2.codes.BAD_REQUEST),
    ],
)
def test_session_opens_for_known_users_only(login, expected_status):
    """A known user gets a session id, an unknown one a refusal."""
    response = open_chat_session(login)

    assert response.status_code == expected_status
    assert ("session_id" in response.json()) == (
        expected_status == httpx2.codes.OK
    )


# One tool per role decides the case; the full lists per claim are in
# tests/unit/test_permissions.py.
@pytest.mark.parametrize(
    ("login", "tool_name", "is_visible"),
    [
        # A client with the write scope sees the card tools.
        ("anna-client", "prepare_tariff_change", True),
        # A client without it doesn't.
        ("ben-readonly", "prepare_tariff_change", False),
        # An operator sees another subscriber's overview.
        ("olivia-operator", "get_subscriber_overview", True),
    ],
)
def test_session_shows_the_tools_its_token_allows(login, tool_name, is_visible):
    """The session's tools come from the claims of the user's real token."""
    response = open_chat_session(login)

    assert (tool_name in response.json()["visible_tools"]) == is_visible
