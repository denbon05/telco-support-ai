"""Classifies a message sent while a confirmation card is live."""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum

YES_WORDS = (
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "confirm",
    "confirmed",
    "correct",
    "proceed",
)
# Phrases may have several words: "do not".
NO_PHRASES = (
    "no",
    "nope",
    "nah",
    "cancel",
    "stop",
    "don't",
    "don’t",
    "do not",
    "never mind",
)
OPERATOR_PHRASES = (
    "operator",
    "human",
    "real person",
    "agent",
    "manager",
    "specialist",
    "support",
)
# Polite words that may come with a yes: "yes, please", "yes, thank you".
YES_FILLER_WORDS = ("please", "thanks", "thank", "you")
# A request for an operator is short: "get me an operator", "connect me to a
# human". A longer message only mentions one.
OPERATOR_REQUEST_MAX_WORDS = 5


class CardAnswer(StrEnum):
    """What a message means for the live card."""

    YES = "yes"
    NO = "no"
    OPERATOR = "operator"
    TOPIC = "topic"  # anything else: a normal turn, and the card stays live


def build_phrase_pattern(phrases: Iterable[str]) -> re.Pattern:
    """Return a pattern that finds any of the phrases as whole words."""
    # Longest first, so "do not" wins over a shorter phrase it contains.
    phrase_alternatives = "|".join(
        re.escape(phrase) for phrase in sorted(phrases, key=len, reverse=True)
    )
    # The lookarounds keep "no" from matching inside "know" or "nothing".
    return re.compile(rf"(?<!\w)(?:{phrase_alternatives})(?!\w)", re.IGNORECASE)


NO_PATTERN = build_phrase_pattern(NO_PHRASES)
OPERATOR_PATTERN = build_phrase_pattern(OPERATOR_PHRASES)
WORD_PATTERN = re.compile(r"\w+")


def is_pure_yes(words: list[str]) -> bool:
    """Return whether the words are a yes and nothing else."""
    # "sure, but Gaming instead" has a yes word, but asks for something else.
    allowed_words = set(YES_WORDS) | set(YES_FILLER_WORDS)
    return bool(set(words) & set(YES_WORDS)) and set(words) <= allowed_words


def classify_card_answer(message: str) -> CardAnswer:
    """Return what the message says about the live card."""
    # A question is never an answer, even with "sure" or "operator" in it:
    # the agents take it and the card waits.
    if "?" in message:
        return CardAnswer.TOPIC
    # "No" goes first, so "yes, no, stop" cancels: a wrong cancel is cheaper
    # than a wrong execution.
    if NO_PATTERN.search(message):
        return CardAnswer.NO
    words = WORD_PATTERN.findall(message.lower())
    if is_pure_yes(words):
        return CardAnswer.YES
    if (
        OPERATOR_PATTERN.search(message)
        and len(words) <= OPERATOR_REQUEST_MAX_WORDS
    ):
        return CardAnswer.OPERATOR
    return CardAnswer.TOPIC
