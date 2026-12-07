"""Action contracts: normalization and refusal data. No services are needed."""

import pytest

from actions.contracts import (
    ActionError,
    ErrorCode,
    normalize_email,
    normalize_phone,
    normalize_service,
    normalize_tariff,
)

TARIFFS = [
    {"name": "Basic", "price": 15, "available": True},
    {"name": "Family", "price": 30, "available": True},
    {"name": "Pro", "price": 12, "available": False},
]
SERVICES = ["Music", "Roaming"]


@pytest.mark.parametrize(
    "spoken_name",
    ["family", "Family", " «Family» ", "the Family plan", '"FAMILY"'],
)
def test_tariff_name_as_the_model_heard_it(spoken_name):
    """Case, quotes, "the" and the word "plan" don't change the plan."""
    assert normalize_tariff(spoken_name, TARIFFS) == "Family"


def test_unknown_tariff_lists_only_available_ones():
    """The hint offers plans the subscriber can actually switch to."""
    with pytest.raises(ActionError) as error_info:
        normalize_tariff("luxe", TARIFFS)

    error_data = error_info.value.to_mcp_data()
    assert error_data["error"] == ErrorCode.UNKNOWN_TARIFF
    assert error_data["available"] == ["Basic", "Family"]
    assert error_data["retryable"] is True


def test_no_prefix_matching():
    """A partial name is unknown: a guess could change the wrong plan."""
    with pytest.raises(ActionError) as error_info:
        normalize_tariff("fam", TARIFFS)

    assert error_info.value.code == ErrorCode.UNKNOWN_TARIFF


def test_closed_tariff_is_a_business_rule():
    """Asking again for a closed plan can't help."""
    with pytest.raises(ActionError) as error_info:
        normalize_tariff("pro", TARIFFS)

    error_data = error_info.value.to_mcp_data()
    assert error_data["error"] == ErrorCode.TARIFF_NOT_AVAILABLE
    assert error_data["retryable"] is False


@pytest.mark.parametrize(
    ("spoken_name", "catalog_name"),
    [
        ("the «music» add-on", "Music"),
        ("add-on Music", "Music"),
        ("ROAMING", "Roaming"),
        ("call  blocking", "Call Blocking"),
    ],
)
def test_service_name_ignores_the_word_add_on(spoken_name, catalog_name):
    """ "the", "add-on", case and spacing don't change the add-on."""
    service_catalog = [*SERVICES, "Call Blocking"]

    assert normalize_service(spoken_name, service_catalog) == catalog_name


def test_unknown_service_lists_the_catalog():
    """The hint names every add-on the model may pass instead."""
    with pytest.raises(ActionError) as error_info:
        normalize_service("movies", SERVICES)

    assert error_info.value.to_mcp_data()["available"] == SERVICES


@pytest.mark.parametrize(
    ("spoken_phone", "stored_phone"),
    [
        ("+49 151 1111 2233", "+49 151 1111 2233"),
        (" +49-151-1111-2233 ", "+49 151 1111 2233"),
        ("+4915111112233", "+4915111112233"),
        ("+1 212 555 0100", "+1 212 555 0100"),
        # The shortest and the longest E.164 numbers: 8 and 15 digits.
        ("+290 12345", "+290 12345"),
        ("+86 138 0013 8000 12", "+86 138 0013 8000 12"),
    ],
)
def test_international_phone_keeps_its_digit_groups(spoken_phone, stored_phone):
    """Hyphens between digit groups become spaces."""
    assert normalize_phone(spoken_phone) == stored_phone


@pytest.mark.parametrize(
    "spoken_phone",
    [
        # No plus: a national number.
        "0151 1111 2233",
        # A country code can't start with 0.
        "+0 151 1111 2233",
        # 7 digits and 16 digits.
        "+49 151 11",
        "+49 151 1111 2233 445",
        # Separators other than one space or hyphen.
        "+49 (151) 1111 2233",
        "+49 151  1111 2233",
        "seven",
    ],
)
def test_bad_phone_gives_an_example(spoken_phone):
    """The model learns the expected shape from the example."""
    with pytest.raises(ActionError) as error_info:
        normalize_phone(spoken_phone)

    error_data = error_info.value.to_mcp_data()
    assert error_data["error"] == ErrorCode.BAD_PHONE
    assert error_data["example"]


def test_email_is_trimmed_and_lowercased():
    """The stored address doesn't depend on how it was typed."""
    assert normalize_email("  Anna@Example.COM ") == "anna@example.com"


@pytest.mark.parametrize(
    "spoken_email", ["anna", "anna@", "anna@example", "a b@c.com"]
)
def test_bad_email_gives_an_example(spoken_email):
    """Something that isn't an address is refused with an example."""
    with pytest.raises(ActionError) as error_info:
        normalize_email(spoken_email)

    error_data = error_info.value.to_mcp_data()
    assert error_data["error"] == ErrorCode.BAD_EMAIL
    assert error_data["example"]


def test_error_data_carries_code_detail_and_hints():
    """Everything the model needs is in one flat dict."""
    error = ActionError(ErrorCode.SAME_CONTACTS, "already set", field="email")

    assert error.to_mcp_data() == {
        "error": "same_contacts",
        "detail": "already set",
        "retryable": False,
        "field": "email",
    }
