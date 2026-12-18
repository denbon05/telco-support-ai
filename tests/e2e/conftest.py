"""The running stack the e2e tests need, and the card they can't create.

Start the stack first: make up. The tests need no model.
"""

import asyncio
from collections.abc import Callable, Iterator

import httpx2
import pytest

from api.adapters.pep import Pep
from api.adapters.tokens import Tokens
from api.repositories.cards import build_new_card, store_card
from core import config, db
from tests.e2e.clients import (
    build_http_client,
    close_chat_session,
    open_chat_session,
    reset_mocks,
)

# A URL of each service that answers 200 while the service is up. The action
# server has no health endpoint: its resource metadata serves as one.
HEALTH_URL_BY_SERVICE = {
    "mock-carrier": f"{config.MOCK_CARRIER_URL}/health",
    "api": f"{config.BACKEND_URL}/api/health",
    "actions": f"{config.ACTIONS_URL}/.well-known/oauth-protected-resource/actions",
    "pdp": f"{config.PDP_URL}/health",
    "guardrail": f"{config.GUARDRAIL_URL}/health",
}


def find_down_services() -> list[str]:
    """Return the services that don't answer their health URL."""
    down_services = []
    with build_http_client() as http:
        for service, health_url in HEALTH_URL_BY_SERVICE.items():
            try:
                is_up = http.get(health_url).status_code == httpx2.codes.OK
            except httpx2.HTTPError:
                is_up = False
            if not is_up:
                down_services.append(service)
    return down_services


@pytest.fixture(scope="session", autouse=True)
def running_stack() -> Iterator[None]:
    """Fail at once unless every service is up; restore the mocks after."""
    down_services = find_down_services()
    if down_services:
        # One message for the whole run instead of an error per test.
        pytest.exit(
            f"start the stack: make up (down: {', '.join(down_services)})",
            returncode=pytest.ExitCode.TESTS_FAILED,
        )
    yield
    # The next `make e2e` or `make scenarios` starts from the demo data.
    reset_mocks()


@pytest.fixture
def open_session() -> Iterator[Callable[[str], httpx2.Response]]:
    """Return a function that opens a chat session; close them after the test."""
    opened_session_ids: list[str] = []

    def open_and_remember(login: str) -> httpx2.Response:
        response = open_chat_session(login)
        if response.status_code == httpx2.codes.OK:
            opened_session_ids.append(response.json()["session_id"])
        return response

    yield open_and_remember
    # Each session holds its MCP connections until it is closed.
    for session_id in opened_session_ids:
        assert (
            close_chat_session(session_id).status_code
            == httpx2.codes.NO_CONTENT
        )


@pytest.fixture
def clean_mocks() -> None:
    """Restore the mocks' demo data before the test."""
    # Resetting also empties pending_cards, so it must come before the test
    # prepares its cards.
    reset_mocks()


async def prepare_card_like_the_app(
    *, session_id: str, login: str, action: str, details: dict
) -> str:
    """Create, allow and store a pending card; return its pending id."""
    # Only the agents create cards, and the suite runs without a model, so
    # this setup uses the app's own code the way the app does.
    tokens = Tokens(login)
    claims = await tokens.claims()
    card = build_new_card(
        session_id=session_id,
        sub=str(claims["sub"]),
        action=action,
        details=details,
        # The rows the subscriber reads; no test checks reply text.
        view={"action": action},
    )
    # The PDP keeps the session this opens: the api's PEP reopens it with the
    # same subject on the first "yes" and finds the card.
    decision = await Pep(session_id, tokens).prepare(card)
    assert decision.allowed, f"the PDP refused the card: {decision.reason}"
    # The test process has no lifespan: the pool is open for this write only.
    async with db.open_pool():
        await store_card(card, trace_id=None)
    return card.pending_id


@pytest.fixture
def prepare_card() -> Callable[..., str]:
    """Return a function that gives a chat session a pending card."""

    def prepare(
        *, session_id: str, login: str, action: str, details: dict
    ) -> str:
        return asyncio.run(
            prepare_card_like_the_app(
                session_id=session_id,
                login=login,
                action=action,
                details=details,
            )
        )

    return prepare
