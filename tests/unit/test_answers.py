"""Answers to a live card are classified by code. No services are needed."""

import pytest

from api.turn.answers import CardAnswer, classify_card_answer


@pytest.mark.parametrize(
    ("message", "answer"),
    [
        ("yes", CardAnswer.YES),
        ("Yes, please!", CardAnswer.YES),
        ("don't", CardAnswer.NO),
        ("do not", CardAnswer.NO),
        # A cancel wins over a yes.
        ("yes, no, cancel", CardAnswer.NO),
        ("get me an operator", CardAnswer.OPERATOR),
        # "yes" and "no" count only as whole words, not at the start or the
        # end of one.
        ("yesterday's charges", CardAnswer.TOPIC),
        ("I know the price", CardAnswer.TOPIC),
        ("nothing else", CardAnswer.TOPIC),
        # A yes word next to another request is no yes.
        ("sure, but Gaming instead", CardAnswer.TOPIC),
        # A question is never an answer, whatever words it has.
        ("sure, and how much is Family?", CardAnswer.TOPIC),
        ("can an operator refund the money?", CardAnswer.TOPIC),
        # A long message only mentions an operator.
        ("yesterday the operator took ages to answer", CardAnswer.TOPIC),
    ],
)
def test_classifies_answers(message, answer):
    """Only a plain answer counts; anything else is a topic for the agents."""
    assert classify_card_answer(message) is answer
