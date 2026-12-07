"""Replies after execution are built by code. No services are needed."""

import pytest

from api.turn import messages


def test_tariff_change_reply_names_both_plans_and_the_price():
    """The reply comes from the billing result, not from a model."""
    reply = messages.build_execution_reply(
        {
            "outcome": "executed",
            "before": "Basic",
            "after": "Family",
            "price_before": 15,
            "price_after": 30,
        }
    )

    assert reply == "Done: your plan changed from Basic to Family, €30/month."


@pytest.mark.parametrize(
    "result",
    [
        {"outcome": "toggled", "service": "Music", "enabled": False},
        {"outcome": "toggled", "service": "Roaming", "enabled": True},
        {
            "outcome": "updated",
            "phone": "+49 151 1111 2233",
            "email": "a@b.com",
        },
    ],
)
def test_every_success_starts_with_done(result):
    """Scenarios look for "Done" after any successful change."""
    assert messages.build_execution_reply(result).startswith("Done")


@pytest.mark.parametrize(
    ("enabled", "expected_reply"),
    [
        (True, "Done: the Music add-on is on."),
        (False, "Done: the Music add-on is off."),
    ],
)
def test_service_toggle_reply_says_on_or_off(enabled, expected_reply):
    """The reply names the state the add-on ended in."""
    reply = messages.build_execution_reply(
        {"outcome": "toggled", "service": "Music", "enabled": enabled}
    )

    assert reply == expected_reply


def test_duplicate_reply_is_exact():
    """A repeated "yes" is told that nothing ran again."""
    assert (
        messages.build_execution_reply({"outcome": "duplicate"})
        == "This change was already made; it wasn't repeated."
    )


def test_daily_limit_reply_offers_an_operator():
    """The limit is a business outcome with a way forward."""
    assert "operator" in messages.build_execution_reply(
        {"outcome": "daily_limit"}
    )


def test_refusal_at_execution_is_readable():
    """A refusal from the mock becomes a sentence, not a code."""
    reply = messages.build_execution_reply({"outcome": "same_tariff"})

    assert reply == "You're already on this plan, nothing to change."


def test_unknown_outcome_offers_a_retry():
    """Anything unexpected is a failure the subscriber can retry with "yes"."""
    assert (
        messages.build_execution_reply({"outcome": "?"})
        == messages.ACTION_FAILED
    )
