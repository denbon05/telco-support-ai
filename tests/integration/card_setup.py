"""A pending card in the database, stored the way the app stores one."""

import asyncio

from actions.contracts import ActionKind
from api.repositories import cards
from api.repositories.cards import Card
from api.turn.state import Turn
from tests.integration.pool import await_with_pool


def store_tariff_card(turn: Turn) -> Card:
    """Store a pending change to the Family plan in the turn; return it."""
    card = cards.build_new_card(
        session_id=turn.session.session_id,
        sub=turn.session.user.sub,
        action=ActionKind.TARIFF_CHANGE,
        details={"tariff": "Family"},
        view={"New": "Family, €30/month"},
    )
    asyncio.run(await_with_pool(cards.store_card(card, trace_id=turn.trace_id)))
    return card
