"""A pending card in the database, stored the way the app stores one."""

from actions.contracts import ActionKind
from api.repositories import cards
from api.repositories.cards import Card
from api.sessions import Session


def store_tariff_card(session: Session) -> Card:
    """Store a pending change to the Family plan for the session; return it."""
    card = cards.build_new_card(
        session_id=session.session_id,
        sub=session.user.sub,
        action=ActionKind.TARIFF_CHANGE,
        details={"tariff": "Family"},
        view={"New": "Family, €30/month"},
    )
    cards.store_card(card, trace_id=session.trace_id)
    return card
